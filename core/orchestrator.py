"""编排器：单发 / 广播 / 辩论 / 流水线 四种协作模式"""
import asyncio
import json
import sys
import threading
import time
from pathlib import Path

from agents.registry import Registry
from browser.driver import WebAgentDriver
from browser.pool import BrowserPool
from core.aggregator import summarize
from core.concurrency import group_concurrent
from core.errors import CloudflareChallenge, TargetClosedError
from core.models import Reply, SessionLog
from core.session_state import SessionStateTracker, HEALTHY, RECOVERING, SESSION_SUSPECT
from core.observability import emit as obs_emit
from core.pipeline import PipelineEngine
from local_llm.cloud_client import CloudClient
from local_llm.ollama_client import OllamaClient

DECOMPOSE_PROMPT = """你是项目经理。把下面的任务分解成若干子任务，并指派给最合适的 AI 助手。
可用助手: {names}
只输出 JSON 数组，格式: [{{"subtask": "...", "assignee": "助手名"}}]，不要输出其他内容。

任务: {task}"""


class Orchestrator:
    def __init__(self, pool: BrowserPool, registry: Registry, settings: dict):
        self.pool = pool
        self.registry = registry
        self.settings = settings
        b = settings["ollama"]
        ollama = OllamaClient(b["base_url"], b["model"], b.get("enabled", True))
        c = settings.get("coordinator", {})
        provider = c.get("provider", "auto")  # auto | ollama | cloud
        cloud = CloudClient(
            c.get("api_key_file", "zhipu_key.txt"),
            c.get("base_url", "https://open.bigmodel.cn/api/paas/v4"),
            c.get("model", "glm-4-flash"),
        ) if provider in ("auto", "cloud") else None
        # provider 选择: cloud 优先(有key时)；显式 ollama 则只用本地；cloud 无 key 自动回退 ollama
        if provider == "ollama":
            self.ollama = ollama
        elif cloud and cloud.available():
            self.ollama = cloud
        else:
            self.ollama = ollama
        self.log = SessionLog(settings.get("log_file", "./logs/session.jsonl"))
        # #223 / R10：agent 级会话状态机（TargetClosed 重建 + proxy 身份变化→revalidate 禁冒泡）
        self._session_states = SessionStateTracker()

    def _driver(self, name: str) -> WebAgentDriver:
        return WebAgentDriver(self.pool, self.registry.get(name), self.settings)

    async def ask_one(self, name: str, prompt: str) -> Reply:
        """单发；带 prompt 长度摘要记录到会话日志。同一命令内复用 driver → 无需关页面。

        优先级 c：driver.ask 抛 CloudflareChallenge（CF 滑块/Turnstile 拦截，action="manual_required"）
        时，不静默吞成失败——进入人工暂停循环：打开的浏览器窗口停在验证页，等用户手动过验证后
        给信号（终端 ENTER 或写 state/cf_{name}.cleared），清整组 CF 冷却，重试最多 2 次；
        仍过不了则降级为失败 Reply 跳过该 agent（不阻塞整轮）。

        #223 / R10（commit C）：agent 层捕获 TargetClosedError —— 重建 context/page + revalidate，
        **禁冒泡**（不让单个页面/context 关闭拖垮整轮 pipeline）。proxy 出口身份变化 →
        SESSION_SUSPECT → revalidate（重新 ensure_page / 重新注入 session），**绝不修旧 cf_clearance**
        （出口 IP 一变旧 clearance 必然失效，去"修"它只会反复撞 CF 重挑战）。
        """
        r = Reply(agent=name, prompt=prompt[:200] + ("..." if len(prompt) > 200 else ""))
        t0 = time.time()
        group = self.registry.get(name).group
        # #223：proxy 出口身份变化 → SESSION_SUSPECT → revalidate（重新 ensure_page，不碰旧 cf_clearance）
        if self.pool.check_proxy_identity(group):
            self._session_states.transition(name, "proxy_identity_change")
            try:
                await self.pool.revive_group(group, culprit=name)
            except Exception:
                pass
        max_cf_pauses = 2
        for attempt in range(max_cf_pauses + 1):
            try:
                r.text = await self._driver(name).ask(prompt)
                r.ok = True
                st = self._session_states.state(name)
                if st == RECOVERING:
                    self._session_states.transition(name, "recovered")
                elif st == SESSION_SUSPECT and self._session_states.recovery_action(name) == "revalidate":
                    # proxy 身份变化→revalidate 后确认可用：标回 HEALTHY（不修旧 cf_clearance）
                    self._session_states.transition(name, "revalidated")
                break
            except CloudflareChallenge as cf:
                if attempt >= max_cf_pauses:
                    # 重试耗尽仍被拦：降级为失败 Reply（本轮该 agent 跳过），不无限阻塞
                    r.error = f"{type(cf).__name__}: {cf}（人工验证仍未能通过，本轮跳过）"
                    break
                await self._pause_for_human(name, cf)
                # 用户已手动过验证 → 解除整组 CF 冷却，允许重试时 ensure_page 重新检测
                g = getattr(cf, "group", None)
                if g:
                    self.pool.clear_cf_cooldown(g)
                # 循环重试：driver.ask 会重新 ensure_page → _check_cf 复查是否已放行
                continue
            except TargetClosedError as te:
                if attempt >= max_cf_pauses:
                    # 重建 context/page 后仍失败：标 SESSION_SUSPECT，降级为失败 Reply，
                    # **禁冒泡**（不 raise，不让单页关闭拖垮整轮 pipeline）
                    self._session_states.transition(name, "revive_failed")
                    r.error = (f"{type(te).__name__}: {te}"
                               f"（上下文重建后仍失败，标记 SESSION_SUSPECT，本轮跳过）")
                    r.ok = False
                    break
                # 重建 context/page + revalidate（driver.ask 重试会重新 ensure_page 重新校验会话）
                self._session_states.transition(name, "target_closed")
                try:
                    await self.pool.revive_group(group, culprit=name)
                except Exception:
                    pass
                # 循环重试：下一轮 ask 重新 ensure_page → 新 context 上重新加载会话
                continue
            except Exception as e:
                r.error = f"{type(e).__name__}: {e}"
                break
        r.elapsed = round(time.time() - t0, 1)
        self.log.write_reply(r)
        return r

    async def _pause_for_human(self, name: str, cf: CloudflareChallenge) -> None:
        """CF 人工暂停：打印提示，等用户在浏览器窗口过验证后给信号。

        信号支持两种（任一即放行）：
          ① 终端按 ENTER（交互 stdin 可用时）；
          ② 外部进程写入哨兵文件 `state/cf_{name}.cleared`（适配 stdout 被管道接管、
             input() 会 EOFError 的非交互场景）。

        带 600s 超时轮询：超时后回到 ask_one 循环，由 max_cf_pauses 决定是否再等或降级。
        input() 放到后台 daemon 线程跑，避免阻塞事件循环；管道下 EOFError 直接忽略本 tick。
        """
        sentinel = Path("state") / f"cf_{name}.cleared"
        try:
            sentinel.unlink(missing_ok=True)
        except Exception:
            pass
        sys.stderr.write(
            f"\n⚠️  {name} 站点需要人工验证（Cloudflare Turnstile / 滑块）。\n"
            f"   浏览器窗口已打开并停留在验证页，请在窗口里完成验证。\n"
            f"   完成后：在终端按 ENTER，或执行  echo > state/cf_{name}.cleared\n"
            f"   正在等待信号…（超时 600s 后自动重试）\n"
        )
        sys.stderr.flush()
        obs_emit(name, "CF", "PAUSE_FOR_HUMAN", attempt=0, reason=str(cf))

        _enter_flag = {"done": False}

        def _wait_enter():
            try:
                input("完成验证后按 ENTER 继续（或直接放行）: ")
                _enter_flag["done"] = True
            except EOFError:
                pass  # 非交互管道：input 立即 EOF，忽略本线程
            except Exception:
                pass

        t = threading.Thread(target=_wait_enter, daemon=True)
        t.start()

        challenge_start = time.time()  # 哨兵新鲜度基线：只接受本次 challenge 之后新建/修改的哨兵文件
        deadline = time.time() + 600
        while time.time() < deadline:
            if _enter_flag["done"]:
                sys.stderr.write("✓ 收到终端 ENTER 放行信号，继续。\n")
                sys.stderr.flush()
                return
            if sentinel.exists():
                # 防旧哨兵残留（ChatGPT 20260831-2037 指出）：只接受 mtime >= 本次 challenge
                # 开始的哨兵文件；否则视为过期残留，清掉不留坑。
                try:
                    if sentinel.stat().st_mtime >= challenge_start:
                        sentinel.unlink(missing_ok=True)  # 消费后删除，避免下次误放行
                        sys.stderr.write("✓ 收到哨兵文件放行信号，继续。\n")
                        sys.stderr.flush()
                        return
                except OSError:
                    pass
                try:
                    sentinel.unlink(missing_ok=True)
                except Exception:
                    pass
            await asyncio.sleep(1.0)
        # 超时：回到 ask_one 循环，由 max_cf_pauses 决定是否再等或降级
        sys.stderr.write("⏱  人工验证等待超时，返回重试判定。\n")
        sys.stderr.flush()

    async def broadcast(self, prompt: str, names: list[str] | None = None) -> dict[str, Reply]:
        """同一问题发给多个网页模型 —— **组内串行、组间并行**。

        【重大修复 2026-08-31】这里原来是 `asyncio.gather` 全并发，注释还写着
        "每个站点各一个标签页，互不干扰"——**这句话是错的**。同组站点共用
        同一个 BrowserContext，Playwright 在那个 context 里是单线程的，
        多个标签页的 DOM 操作会互相踩。

        后果：每一轮全员咨询，normal 组的 qwen / yuanbao / chatglm / doubao 都会
        在第 0 次尝试集体报「未找到元素，候选选择器全部失效」，而用串行探针
        逐个查时 5 个站点的输入框**全都在**、登录态**全正常**。
        误导性极强，排查时一度以为是 selector 过期或掉登录。

        现在改用与 pipeline 完全相同的分桶调度（core/concurrency.group_concurrent）。
        """
        names = names or self.registry.names()
        replies = await group_concurrent(
            names,
            group_of=lambda n: self.registry.get(n).group,
            worker=lambda n: self.ask_one(n, prompt),
            max_parallel=2,
        )
        out = {}
        for n in names:
            r = replies.get(n)
            out[n] = r if isinstance(r, Reply) else Reply(
                agent=n, prompt=prompt, ok=False,
                error=str(r) if r is not None else "分组整体失败，未返回结果",
            )
        return out

    async def debate(self, prompt: str, proponent: str, critic: str, rounds: int = 1) -> str:
        """提出者作答 → 评审者挑毛病 → 本地模型合并出最终结论"""
        r1 = await self.ask_one(proponent, prompt)
        r2 = await self.ask_one(
            critic,
            f"评审以下方案，指出错误、遗漏和风险，给出改进建议：\n\n任务：{prompt}\n\n方案：\n{r1.text}",
        )
        return await summarize(
            prompt, {"proponent": r1, "critic": r2}, self.ollama
        )

    async def pipeline(self, task: str, names: list[str] | None = None,
                       project_dir: str | None = None) -> str:
        """五阶段协同 pipeline: kickoff→decompose→produce→review→revise 循环直至收敛"""
        names = names or self.registry.names()
        engine = PipelineEngine(self, self.settings, self.registry, self.pool, self.ollama)
        result = await engine.run(task, names, project_dir=project_dir)
        self.log.write({"kind": "pipeline", "task": task, "framework_v": result.framework_version,
                        "rounds": result.review_rounds, "issues": result.final_issue_count})
        return result.to_markdown()

    async def _decompose(self, task: str, names: list[str]) -> list[dict] | None:
        if not self.ollama.available():
            return None
        raw = await self.ollama.chat(
            DECOMPOSE_PROMPT.format(names=", ".join(names), task=task),
            system="只输出合法 JSON，不要解释。",
        )
        try:
            plan = json.loads(raw[raw.index("["): raw.rindex("]") + 1])
            return plan if isinstance(plan, list) and plan else None
        except (ValueError, json.JSONDecodeError):
            return None
