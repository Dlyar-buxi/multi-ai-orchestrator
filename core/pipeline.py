"""五阶段协同 pipeline：解决用户两大痛点
    1) 分派时不带背景 → 统一框架+4段式分派prompt(需求/框架/子任务/他子任务概览)
    2) 串行等待关页面   → 组级并发(normal/private独立worker,组内串行)+组间并行
    3) 模型间有鸿沟     → 讨论会(全体交叉评审→协调员合并→统一框架+1版本→修订迭代→收敛自动停)

五阶段循环:
    PHASE1 KICKOFF   全员讨论统一框架v0.1(技术栈/目录/命名/模块边界/数据流)
    PHASE2 DECOMPOSE 协调员分解子任务(指派+交付物)
    PHASE3 PRODUCE   子任务并行产出(每个worker带足4段背景)
    PHASE4 REVIEW    讨论会: 所有产出→发给所有模型交叉评审→协调员合并"冲突/缺漏/接口"
        → 若问题数≤阈值: 收敛,退出循环
    PHASE5 REVISE    每个模型根据评审意见+新版本统一框架,修订自己的交付物
        → 回到 PHASE4, 直到收敛或达到最大循环次数
"""
import asyncio
import json
import os
import re
import time
from dataclasses import dataclass, field, asdict
from types import SimpleNamespace

from agents.registry import Registry, Adapter
from browser.pool import BrowserPool
from core.blackboard import Blackboard, SchemaError, summarize_deliverable
from core.concurrency import group_concurrent
from core.models import Reply, SessionLog
from core.reply_validator import human_reason, validate_reply
# Q1-③ 恢复 prompt 构造器（ChatGPT 第5轮） + 统一结构化事件日志（Q4）
from core.recovery import recovery_prompt
from core.observability import emit as obs_emit
from local_llm.cloud_client import CloudClient
from local_llm.ollama_client import OllamaClient

STAGE_EMOJI = {"kickoff": "🎯", "decompose": "✂️", "produce": "⚒️", "review": "🔍", "revise": "🔧", "final": "🏁"}

# ---------- 提示词模板 ----------

KICKOFF_PROMPT = """你是项目架构师。我们有多个AI共同完成项目。请你作为其中一员，先给出你认同的【统一开发框架】。

项目需求原文:
{requirement}

参与的AI助手: {names}
你是: {who}

请从以下几个维度直接输出 Markdown 文档:
1. 项目目标一句话澄清
2. 建议的技术栈选型 + 理由
3. 模块拆分及职责边界(推荐3~8个模块,并说明每个模块属于谁的专业领域)
4. 目录结构草案(树状)
5. 模块间数据流/接口约定(关键的入参/出参形态)
6. 命名规范/约定(文件/变量/错误码)
7. 里程碑顺序(从V0.1到V1.0分哪些阶段)
8. 风险点(你认为最可能踩坑的2~3处)

直接输出Markdown,不要写"好的""如下"等开场白。"""


DECOMPOSE_PROMPT = """你是项目经理。根据完整需求和当前统一框架, 分解成若干子任务并指派给最合适的AI助手。
可用助手(按专业方向给你参考):
{ref}

只输出 JSON 数组, 每项格式: {{"subtask": "<一句话任务名>", "assignee": "<助手名>", "deliverable": "<具体交付物说明>", "background_note": "<给该助手的特别提醒,可空>"}}
不要输出其他文字。

项目需求原文:
{requirement}

当前统一框架 v{fv}:
{framework}"""


# ------------------------------------------------------------------ C 项 · 影子模式（决策权迁移前的并行验证）
#
# 【第 3 轮全员咨询 · C 项 · 2026-08-31】
# 5 家在第 2 轮一致要求 C「最后做」，qwen 进一步要求「先跑 3 个周期并行验证再切换」。
# 第 3 轮 qwen / doubao / yuanbao 三家给的可行做法一致：
#   "**影子分解 + 结构比对（不执行）**——ChatGPT manager 也跑一遍分解，
#    写入 state/shadow_decompose.json 但不注入 P3、不影响流水线，
#    纯 Python 算结构相似度，连续 3 周期一致后再切换决策权。"
# chatgpt 给的比对维度：task_count / dependency_valid / missing_task_count / owner_conflict_count。
#
# 关键：**只记录、不切换**。本框架当前真实决策权仍归 Ollama（self.coord），
# 这里只是让 ChatGPT manager 在同一份需求上平行做一遍分解，留档供离线比对。
# 真切换决策权是另一回事（要替换 self.coord），那一步只在影子达标后才做。
SHADOW_PROMPT = """你是项目经理（manager）。现在走**影子模式**：同一份需求和框架，
请你独立做一遍任务分解——目的只是和当前协调员的实际分解做结构比对，你的结果**不会被执行**。

可用助手(按专业方向给你参考):
{ref}

只输出 JSON 数组, 每项格式: {{"subtask": "<一句话任务名>", "assignee": "<助手名>", "deliverable": "<具体交付物说明>", "background_note": "<给该助手的特别提醒,可空>"}}
不要输出其他文字。

项目需求原文:
{requirement}

当前统一框架 v{fv}:
{framework}"""


ASSIGN_PROMPT = """【协作总原则】你是{who},参与的全体AI为: {names}。
所有人都在同一个项目下工作, 每人负责自己的子任务, 但必须遵循【统一框架】(有版本号)。
所有交付物输出后, 会被发给全体AI评审(包括你), 评审意见会导致统一框架升级, 再让每个人修订自己的交付物。

■ 项目需求原文
{requirement}

■ 当前统一框架 v{fv} (所有AI都在这份框架下工作,若发现错误/缺漏, 最后在你的交付物末尾写【建议】区块单独列出, 不要擅自改框架内容来适配你的代码)
{framework}

■ 其他AI负责的子任务概览(让你知道别人在做什么, 接口对齐时需要)
{others}

■ 你的子任务
任务名: {subtask}
交付物要求: {deliverable}
协调员备注: {note}

■ 你的输出格式要求
1) 先输出一段"## 任务理解",用1~2句话复述你对自己职责和与其他模块接口的理解
2) 输出交付物本体(代码/文档/设计方案,按上面要求)
3) 如果统一框架和你的交付物存在矛盾, 或你需要其他模块补充接口/修改约定, 在末尾"## 【对统一框架的建议】"单独列出

直接输出Markdown,不要写"好的"开场白。"""


REVIEW_PROMPT = """你是{who}。现在是项目全体讨论会环节。
所有AI的子任务交付物都已产出。请你作为【交叉评审者】, 通读全部交付物并给出独立评审意见。
评审只针对: 1)交付物之间的冲突/矛盾  2)接口约定不匹配/缺失  3)重大遗漏/偏离统一框架  4)潜在风险
不要做重复"我觉得写得不错"这类无意义的客套话。

■ 项目需求
{requirement}

■ 统一框架 v{fv}
{framework}

■ 各AI的交付物(你负责评审,不是重写它们的产出)
{deliverables}

输出格式(严格按此结构):
## 总体打分(1~10)
X分: <一句话理由>

## 发现的问题(编号列出,每条单独列出)
1. <问题主体是哪两个模块/哪份交付物> → <具体冲突/缺漏/风险描述> → <建议修复方向>
2. ...

## 我自己交付物的修正承诺(如果你发现你自己的产出需要改,也写在这里)
- ...

没发现的地方写"暂无"。不要改动别人的交付物,只给评审意见。直接输出Markdown。"""

# 黑板版评审提示（2026-08-31 全员两轮咨询落地）：不再把 n 份全文塞给每个评审者。
# 原实现 d_block = 全部交付物全文 → O(n²) token，且模型看到他人全文后产生锚定效应、
# 结论趋同、丧失独立判断（chatgpt / deepseek / qwen 在第 1 轮一致指出）。
# 改为：结构化黑板（全局状态）+ 全部摘要 + 轮转分到的 {k} 份全文。
REVIEW_PROMPT_BB = """你是{who}。现在是项目全体讨论会环节。
-请作为【交叉评审者】给出独立评审意见。评审只针对:
  1)交付物之间的冲突/矛盾  2)接口约定不匹配/缺失  3)重大遗漏/偏离统一框架  4)潜在风险
-不要做"我觉得写得不错"这类无意义的客套话。
-**重要**: 为控制篇幅, 你手上只有轮转分到的 {k} 份**全文**; 其余交付物请看下方黑板摘要。
  摘要看不出问题就不要臆测; 需要看全文才能判断的, 在问题里写"建议调阅<站点>全文"。

■ 项目需求
{requirement}

■ 统一框架 v{fv}
{framework}

■ 共享黑板(全局状态: 任务/未决问题/已定决策 — 所有 AI 看到的是同一份)
{blackboard}

■ 全体交付物摘要
{briefs}

■ 你分到的全文(负责精读这几份)
{deliverables}

输出格式(严格按此结构):
## 总体打分(1~10)
X分: <一句话理由>

## 发现的问题(编号列出,每条单独列出)
1. <问题主体是哪两个模块/哪份交付物> → <具体冲突/缺漏/风险描述> → <建议修复方向> → <建议由谁修(填站点名)>
2. ...

## 我自己交付物的修正承诺(如果你发现你自己的产出需要改,也写在这里)
- ...

没发现的地方写"暂无"。不要改动别人的交付物,只给评审意见。直接输出Markdown。"""


MERGE_REVIEW_PROMPT = """你是项目主持人(协调员)。多个AI给出了独立的交叉评审意见。
请你:
1) 把所有评审中提到的"问题"做去重合并(同样或同类问题只保留一条最清晰的描述,并注明被提到次数)
2) 给出"建议修复方向"时, 明确指定"由哪个AI负责改"(如果该问题只涉及单个AI的交付物, 指派给它; 如果是跨模块接口, 指派给涉及双方中的一方作为主责+另一方配合)
3) 统计合并后总问题数 N
4) 输出 JSON (不要写其他文字):
{{
  "total_issues": N,
  "issues": [
    {{"id": 1, "summary": "一句话问题", "description": "详细描述", "fix_by": "指派的AI名(或'all'全体修改接口规范)", "action": "一句话如何改"}},
    ...
  ]
}}

合并后的评审意见总数:
{counts}

所有评审原文(按AI分开):
{reviews}"""


REVISE_PROMPT = """你是{who}。这是项目修订轮。
上一轮你交付了一个产出, 然后全体AI开了讨论会, 协调员合并出了N条问题清单。请你据此修订你的交付物。

【协作原则】
- 统一框架已由协调员根据上轮评审升级到了新版本(v{fv}), 以它为准
- 只有被指派给你(或主责/配合含你)的问题, 你需要改自己的交付物
- 其他问题(属于别人的), 你只需确保自己的接口/约束和修复方向一致, 不必替别人改

■ 项目需求
{requirement}

■ 统一框架 v{fv}
{framework}

■ 你上一轮的交付物
{last}

■ 本轮总问题清单(所有问题都在这里, 你只改跟你有关的条目)
{issues}

■ 你的输出
1) 先输出"## 修订说明": 列出你采纳并修改了哪些问题(只列你负责的), 编号引用上面清单的id
2) 然后输出【修订后的完整交付物】(重新整份输出, 不要只输出diff)
3) 末尾"## 【遗留/风险】": 如果你认为有问题无法按现有信息解决, 写在这里"""


UPDATE_FRAMEWORK_PROMPT = """你是项目协调员。当前统一框架 v{old_fv}。
多个AI交叉评审后合并出了以下问题清单, 请你根据这些问题把统一框架升级为新版本 v{new_fv}。
修改原则:
- 只改被问题影响到的章节(模块拆分/接口/目录/命名/里程碑), 不要重写全文
- 对于模块责任归属变化/接口新增或修改, 要明确写入(这就是让大家对齐的依据)
- 末尾追加一个"## v{new_fv}变更记录"小节, 列清楚你这次改了什么

旧框架全文:
{old_framework}

问题清单(每条都标了fix_by):
{issues}

直接输出新版完整 Markdown 框架, 不要写其他说明。"""


# ---------- 数据结构 ----------

@dataclass
class Subtask:
    subtask: str
    assignee: str
    deliverable: str
    background_note: str = ""


@dataclass
class Issue:
    id: int
    summary: str
    description: str
    fix_by: str
    action: str


@dataclass
class PipelineResult:
    requirement: str
    framework: str            # 最终版统一框架全文
    framework_version: int
    deliverables: dict[str, str]  # agent -> 最终交付物
    review_rounds: int
    final_issue_count: int
    log: list[dict] = field(default_factory=list)

    def to_markdown(self) -> str:
        md = [f"# 项目产出 — {self.requirement[:40]}",
              f"- 统一框架版本: v{self.framework_version}",
              f"- 讨论会循环轮次: {self.review_rounds}",
              f"- 收敛时剩余问题数: {self.final_issue_count}",
              "",
              "---",
              "## 统一框架 v%d\n\n" % self.framework_version + self.framework,
              ""]
        for agent, body in self.deliverables.items():
            md.append(f"## 交付物 — {agent}\n\n{body}\n")
        return "\n".join(md)


# ---------- 主 orchestrator 混入 ----------

class PipelineEngine:
    def __init__(self, orchestrator, settings: dict, registry: Registry, pool: BrowserPool, coordinator):
        self.orch = orchestrator
        self.settings = settings
        self.registry = registry
        self.pool = pool
        self.coord = coordinator          # OllamaClient | CloudClient
        self.log = SessionLog(settings.get("log_file", "./logs/session.jsonl"))
        pl = settings.get("pipeline", {})
        self.max_rounds = pl.get("max_rounds", 3)         # 最大讨论会循环轮次
        self.converge_under = pl.get("converge_under", 2) # 问题数<=此值即收敛
        self.progress_cb = pl.get("progress_cb")          # 可选回调 fn(stage, payload)
        # 共享黑板（全员两轮咨询 ROI 排第 1）。use_blackboard=False 可整体回退到旧的全量广播。
        self.use_blackboard = bool(pl.get("use_blackboard", True))
        self.review_full_texts = int(pl.get("review_full_texts", 2))
        self.bb_max_summary = int(pl.get("blackboard_summary_chars", 200))
        self.blackboard: Blackboard | None = None         # run() 里按 project_dir 初始化
        # 假成功校验（第 2 轮全员咨询，5 家一致排实施清单第一）
        self.guard_enabled = bool(pl.get("guard_enabled", True))
        self.guard_retry = int(pl.get("guard_retry", 1))   # doubao: 最多 2 次重试 = 首问 + 1 重问
        self.guard_min_chars = int(pl.get("guard_min_chars", 0)) or None
        self._round_idx = 0        # 当前讨论会轮次，黑板写入时用作 issue 的轮次戳
        self._last_round_summary = ""   # Q1-③：上一轮摘要，revive 后 prepend 给模型"接上"用

    # ---------- 假成功校验（Fake-Success Guard） ----------

    async def _ask_guarded(self, who: str, prompt: str,
                           framework: str | None = None,
                           last_summary: str | None = None) -> tuple[Reply, str]:
        """发一次问 + 内容有效性校验；不通过就**把判定原因告诉模型**并重问。

        为什么必须做（第 2 轮全员咨询，chatgpt / doubao / deepseek / qwen 一致排第一）：
          驱动层只能证明"发送成功 + 页面稳定"，证明不了"内容完整"。第 1 轮咨询里
          yuanbao 返回 ok=True 但正文 4 个字符、doubao 截断在半句，这些垃圾一路
          流进 P4 评审和黑板，污染所有其他 agent 的判断。
          chatgpt 原话："降级链和假成功校验应放在黑板改造之前，否则错误回复可能
          进入共享状态，污染后续所有 agent。"

        Q1-③ 恢复 prompt（ChatGPT 第5轮）：若该 agent 页面上一轮被 revive 过
        （pool.consume_revived 返回 True），在发问前 prepend 恢复上下文
        （黑板 + 当前框架 + 上一轮摘要），让模型"接上"而不是"重来"。
        只触发一次、纯增量——正常轮（flag 为 False）走原 prompt，零回归。

        返回 (reply, reason)：reason 为空串表示通过，否则是最后一次判定的原因码。
        """
        # Q1-③：页面刚被 revive，DOM/会话历史可能已丢，先把"项目状态"塞回去再发当前任务。
        # 防御：pool 缺 consume_revived（测试/异常构造的引擎）时静默跳过，不中断流水线。
        revived = False
        if self.blackboard is not None and self.pool is not None:
            consume = getattr(self.pool, "consume_revived", None)
            if consume is not None:
                revived = bool(consume(who))
        if revived:
            rec = recovery_prompt(
                board=self.blackboard.as_json_text(self.bb_max_summary),
                framework=framework or "",
                last_summary=last_summary or self._last_round_summary or "(无历史轮次)",
                task=prompt,
            )
            prompt = rec + "\n\n---\n\n" + prompt
            obs_emit(who, "RECOVERY", "INJECT_PROMPT", reason="page revived since last ask")

        if not self.guard_enabled:
            return await self.orch.ask_one(who, prompt), ""

        last = await self.orch.ask_one(who, prompt)
        if not last.ok:
            return last, ""          # 真失败（登录过期/超时/Cloudflare）不走内容校验
        ok, why = validate_reply(last.text, min_chars=self.guard_min_chars)

        for attempt in range(self.guard_retry):
            if ok:
                break
            print(f"[guard] {who} 回复被判无效（{why} = {human_reason(why)}），"
                  f"重问 {attempt + 1}/{self.guard_retry}")
            retry_prompt = (
                prompt + "\n\n---\n【系统提示】你上一条回复未被采纳。"
                f"机器判定原因：{human_reason(why)}（判据码 {why}）。\n"
                "请**重新完整输出**整份交付物，特别注意：\n"
                "1. 一次性输出全部内容，不要分多条、不要中途停止；\n"
                "2. 用到代码块时务必写完整并以 ``` 闭合；\n"
                "3. 用到表格时每一行都要写完整（含右侧竖线）；\n"
                "4. 结尾给出明确结论，不要停在半句或冒号上。"
            )
            last = await self.orch.ask_one(who, retry_prompt)
            if not last.ok:
                break
            ok, why = validate_reply(last.text, min_chars=self.guard_min_chars)

        if ok and why == "ok":
            why = ""
        return last, ("" if ok else why)

    # ---------- 工具: 并发模型 ----------

    async def _group_concurrent(self, names: list[str], worker):
        """按 group 分桶, 每桶独立串行worker, 桶间并行。return {name: result}

        为什么不 asyncio.gather 全并发? 同一 BrowserContext 下Playwright是单线程的,
        gather(同一实例的多个标签页) 实际上还是轮询切, 而且更容易被 DOM 状态互相踩。
        只有组间(normal vs private)是两个独立 Firefox 进程, 真正并行。

        实现已抽到 core/concurrency.group_concurrent —— orchestrator.broadcast
        曾经自己写了一份全并发版本，结果全员咨询每轮都大面积"未找到元素"。
        这条规则现在只有一处实现，两处共用。
        """
        return await group_concurrent(
            names,
            group_of=lambda n: self.registry.get(n).group,
            worker=worker,
            max_parallel=2,          # ChatGPT 第二轮建议：Semaphore(2)，防 CPU/IO/Websocket 峰值
        )

    def _workers(self, names: list[str]) -> list[str]:
        """从名单里剔除 manager，只留可接执行任务的 worker。

        【第 3 轮全员咨询 · A 项 2026-08-31】角色隔离只做这一层过滤，不建权限体系。
        manager 仍然参与 P1 框架讨论、P4 交叉评审、P5 汇总——评审本来就是它的职责，
        把它排除在评审外反而损失了最强的评审能力。

        两个防御性细节：
          * `registry.role_of()` 对不存在的名字返回 "worker"，避免站点被临时禁用时
            这里抛 KeyError 把整条流水线打断；
          * 全被过滤光时**退回原名单**，宁可角色隔离失效，也不能出现"没人干活"。
            宁可降级也不要中断，这条和降级链是同一个原则。
        """
        try:
            workers = [n for n in names
                       if getattr(self.registry, "role_of", lambda x: "worker")(n) != "manager"]
        except Exception:
            return list(names)
        if not workers:
            print(f"[role] 名单 {names} 过滤后没有 worker，本次放弃角色隔离（宁可降级也不中断）")
            return list(names)
        return workers

    def _progress(self, stage: str, payload: dict):
        if self.progress_cb:
            try:
                self.progress_cb(stage, payload)
            except Exception:
                pass
        short = payload.pop("__short__", None)
        print(f"[pipeline · {STAGE_EMOJI.get(stage, '·')} {stage}]", short or "")

    # ---------- P1 Kickoff ----------

    async def kickoff(self, requirement: str, names: list[str]) -> str:
        self._progress("kickoff", {"__short__": f"统一框架讨论, 参与={len(names)}模型"})

        async def _kick(who: str) -> Reply:
            return await self.orch.ask_one(who, KICKOFF_PROMPT.format(
                requirement=requirement, names=", ".join(names), who=who,
            ))

        kick_replies = await self._group_concurrent(names, _kick)

        # 协调员合并为 v0.1 统一框架
        answers_block = "\n\n".join(
            f"## {n}\n{r.text if r.ok else f'(失败: {r.error})'}"
            for n, r in kick_replies.items()
        )
        prompt = (
            "你是项目主持人。多个AI给出了各自对统一框架的看法。\n"
            "请把它们合并成一份综合版本：冲突处采用更合理的；缺失的维度补上；\n"
            "保持8个章节的结构(项目目标/技术栈/模块拆分/目录/接口约定/命名规范/里程碑/风险)。\n\n"
            f"# 项目需求\n{requirement}\n\n# 各AI的框架草案\n{answers_block}\n\n直接输出最终Markdown。"
        )
        framework_v1 = await self.coord.chat(prompt, system="输出一份完整的Markdown文档, 用中文。") or answers_block
        self.log.write({"kind": "pipeline", "phase": "kickoff",
                        "framework_v1_length": len(framework_v1)})
        return framework_v1

    # ---------- P2 Decompose ----------

    async def decompose(self, requirement: str, framework: str, framework_v: int, names: list[str]) -> list[Subtask]:
        # A 项角色隔离：给协调员的**可指派名单**里不出现 manager。
        # 这是最省事也最有效的一刀——协调员只会按它看到的名单派活，
        # 从源头就不会把子任务分给 ChatGPT。比事后再矫正更干净。
        worker_names = self._workers(names)
        ref_lines = []
        for n in worker_names:
            ref_lines.append(f"- {n} ({self.registry.get(n).info or '综合'})")
        ref = "\n".join(ref_lines)
        skipped = [n for n in names if n not in worker_names]
        short = f"协调员分解子任务(指派给{len(worker_names)}个worker"
        if skipped:
            short += f", manager {','.join(skipped)} 不接执行任务"
        self._progress("decompose", {"__short__": short + ")"})

        raw = await self.coord.chat(
            DECOMPOSE_PROMPT.format(ref=ref, requirement=requirement,
                                    framework=framework, fv=framework_v),
            system="只输出合法JSON数组。不要解释。",
        )
        try:
            js = json.loads(raw[raw.index("["): raw.rindex("]") + 1])
            tasks = []
            for item in js:
                tasks.append(Subtask(
                    subtask=str(item.get("subtask", "")).strip(),
                    assignee=str(item.get("assignee", names[0])).strip(),
                    deliverable=str(item.get("deliverable", "")).strip(),
                    background_note=str(item.get("background_note", "")).strip(),
                ))
            # 指派矫正。两种情况都要处理：
            #   ① 指派了名单外的人（协调员幻觉出站点名，实测发生过）
            #   ② 指派给了 manager —— 即使上面已经把 manager 从候选名单里剔除了，
            #      协调员仍可能坚持写它（比如 JSON 里手滑、或它自己知道 ChatGPT 是谁）。
            #      **改派而不是丢弃**：丢掉一个子任务比派错人严重得多，
            #      前者会让这个模块直接没有产出。
            for t in tasks:
                if t.assignee not in worker_names:
                    old = t.assignee
                    t.assignee = worker_names[0]
                    if old in names:
                        print(f"[role] 子任务原指派给 manager「{old}」，已改派给 worker「{t.assignee}」")
                    else:
                        print(f"[role] 子任务原指派给未知站点「{old}」，已改派给「{t.assignee}」")
            # 至少保证一个子任务
            if not tasks:
                tasks.append(Subtask("整体设计", worker_names[0], "输出完整方案文档", ""))
            return tasks
        except (ValueError, json.JSONDecodeError, IndexError):
            # 兜底: 每个 worker 一份"出方案"子任务（同样不含 manager）
            return [Subtask(f"方案({n})", n, f"从你的专业视角给出完整方案: {requirement}", "")
                    for n in worker_names]

    # ---------- P3 Produce (带 4 段式 prompt) ----------

    async def produce(self, requirement: str, framework: str, framework_v: int,
                      tasks: list[Subtask], revision_hint: dict | None = None) -> dict[str, str]:
        """revision_hint={agent: (last_text, [负责的Issue])} 为非空时走修订提示词"""
        names = [t.assignee for t in tasks]
        self._progress("produce", {"__short__": (
            f"修订·子任务{len(tasks)}个" if revision_hint else f"子任务并行产出 {len(tasks)}个"
        )})

        other_by_agent: dict[str, str] = {}
        for t in tasks:
            others = [f"- {o.assignee} 负责《{o.subtask}》, 交付: {o.deliverable}"
                      for o in tasks if o.assignee != t.assignee]
            other_by_agent[t.assignee] = "\n".join(others) or "（你是唯一参与者）"

        task_by_agent = {t.assignee: t for t in tasks}

        async def _worker(who: str) -> Reply:
            t = task_by_agent[who]
            if revision_hint and who in revision_hint:
                last_text, my_issues = revision_hint[who]
                issues_block = "\n".join(
                    f"- #{i.id} [{i.fix_by}] {i.summary}: {i.description} → {i.action}"
                    for i in my_issues
                ) or "（本次无指派给你的问题, 你只需基于新框架做格式一致性检查并重新输出整份交付物）"
                prompt = REVISE_PROMPT.format(
                    who=who, fv=framework_v, requirement=requirement,
                    framework=framework, last=last_text, issues=issues_block,
                )
            else:
                prompt = ASSIGN_PROMPT.format(
                    who=who, names=", ".join(names), requirement=requirement,
                    fv=framework_v, framework=framework,
                    others=other_by_agent[who], subtask=t.subtask,
                    deliverable=t.deliverable, note=t.background_note or "无",
                )
            return await self._ask_guarded(
                who, prompt, framework=framework,
                last_summary=self._last_round_summary)

        replies = await self._group_concurrent(names, _worker)
        out: dict[str, str] = {}
        bad: list[SimpleNamespace] = []
        for who, (r, why) in replies.items():
            if not r.ok:
                out[who] = f"(失败 {r.error})"
                continue
            out[who] = r.text
            if why:
                # 重问仍然无效 —— 不能假装成功，要变成黑板上一条**有 owner 的** issue
                bad.append(SimpleNamespace(
                    id=f"GUARD-{who.upper()}-R{self._round_idx}",
                    summary=f"{who} 的交付物未通过有效性校验（{human_reason(why)}）",
                    description=f"判据码 {why}，实际 {len(r.text or '')} 字符。"
                                f"已带原因重问 {self.guard_retry} 次仍不达标。"
                                f"该交付物**不可作为评审依据**。",
                    fix_by=who, action="重新完整输出交付物",
                    severity="high",
                ))
        if bad and self.blackboard is not None:
            async with self.blackboard.locked("pipeline.produce"):
                self.blackboard.sync_issues(
                    list(self.blackboard.data.issues) + bad, self._round_idx)
                self.blackboard.safe_save()
            print(f"[guard] {len(bad)} 份交付物未通过校验，已记入黑板")
        return out

    # ---------- P4 Review (全体交叉评审) ----------

    async def review_all(self, requirement: str, framework: str, framework_v: int,
                         deliverables: dict[str, str]) -> tuple[list[Issue], dict[str, str]]:
        names = list(deliverables.keys())
        self._progress("review", {"__short__": f"全体交叉评审 · {len(names)}模型"})

        use_bb = self.use_blackboard and self.blackboard is not None
        if use_bb:
            bb_text = self.blackboard.as_json_text(self.bb_max_summary)
            briefs = self.blackboard.briefs_block(self.bb_max_summary)
            # 轮转分配全文：第 i 个评审者精读 [i, i+k) 环形取 k 份。
            # 效果：每份交付物恰好被 k 个人精读（不会没人看），
            # 而每个人只看 k 份而不是 n 份 —— token 从 O(n²) 降到 O(n·k)。
            k = max(1, min(self.review_full_texts, len(names)))
            assign: dict[str, list[str]] = {}
            for i, who in enumerate(names):
                assign[who] = [names[(i + j) % len(names)] for j in range(k)]
        else:
            d_block = "\n\n".join(f"## 交付物 — {n}\n{body}" for n, body in deliverables.items())
            assign, k = {}, 0

        async def _r(who: str) -> Reply:
            if use_bb:
                picked = "\n\n".join(
                    f"## 交付物 — {n}\n{deliverables[n]}" for n in assign[who])
                prompt = REVIEW_PROMPT_BB.format(
                    who=who, k=k, requirement=requirement, fv=framework_v,
                    framework=framework, blackboard=bb_text, briefs=briefs,
                    deliverables=picked,
                )
            else:
                prompt = REVIEW_PROMPT.format(
                    who=who, requirement=requirement, fv=framework_v,
                    framework=framework, deliverables=d_block,
                )
            reply, why = await self._ask_guarded(
                who, prompt, framework=framework,
                last_summary=self._last_round_summary)
            if why:
                print(f"[guard] {who} 的评审意见未通过校验（{human_reason(why)}），"
                      f"按原文采纳但标记为低置信")
            return reply

        reviews_reply = await self._group_concurrent(names, _r)
        reviews_text = {n: (r.text if r.ok else f"(失败 {r.error})") for n, r in reviews_reply.items()}

        # 协调员合并问题
        counts = "\n".join(f"- {n}: {len(t)}字符" for n, t in reviews_text.items())
        reviews_block = "\n\n".join(f"## {n}\n{t}" for n, t in reviews_text.items())
        raw = await self.coord.chat(
            MERGE_REVIEW_PROMPT.format(counts=counts, reviews=reviews_block),
            system="只输出合法JSON对象。不要写其他文字。",
        )
        issues: list[Issue] = []
        try:
            js = json.loads(raw[raw.index("{"): raw.rindex("}") + 1])
            for item in js.get("issues", []):
                issues.append(Issue(
                    id=int(item.get("id", 0) or len(issues) + 1),
                    summary=str(item.get("summary", "")).strip(),
                    description=str(item.get("description", "")).strip(),
                    fix_by=str(item.get("fix_by", "all")).strip(),
                    action=str(item.get("action", "")).strip(),
                ))
        except (ValueError, json.JSONDecodeError, IndexError):
            # 兜底: 直接把评审原文作为 1 条 issue
            issues.append(Issue(id=1, summary="协调员合并失败,请人工检查评审原文",
                                description=reviews_block[:800], fix_by="all", action="重跑"))
        return issues, reviews_text

    # ---------- 框架升级 ----------

    async def _shadow_manager(self, requirement: str, framework: str, fv: int,
                              names: list[str]) -> None:
        """C 项影子模式（决策权迁移前的并行验证 · 第 3 轮咨询一致建议）。

        让 ChatGPT manager 在同一份需求上**平行做一遍分解**，结果写入
        `state/shadow_decompose.json`，**不注入 P3、不替换 self.coord、不影响任何真实产出**。
        连续若干轮结构相似度达标后，决策权迁移那一步才单独做（且要先人工确认）。

        【防呆 · 这一刀最关键】
        影子分解一旦抛异常或 ChatGPT 这轮挂了（LoginExpired / 禁用），
        **绝不能**向上冒泡打断真实流水线。所有失败都吞掉只打日志。
        yaml 里 `pipeline.shadow_enabled` 不配则整个方法连 ChatGPT 都不问。
        """
        pl = self.settings.get("pipeline", {})
        if not pl.get("shadow_enabled"):
            return
        if "chatgpt" not in self.registry.names():
            return
        if self.registry.role_of("chatgpt") != "manager":
            # 角色配置变了（ChatGPT 不再是 manager）时不强行影子
            return
        try:
            worker_names = self._workers(names)
            ref_lines = [f"- {n} ({self.registry.get(n).info or '综合'})"
                         for n in worker_names]
            prompt = SHADOW_PROMPT.format(
                ref="\n".join(ref_lines), requirement=requirement,
                framework=framework, fv=fv)
            r = await self.orch.ask_one("chatgpt", prompt)
            if not r.ok:
                print(f"[shadow] ChatGPT 影子分解失败（忽略，不影响流水线）: {r.error}")
                return
            try:
                js = json.loads(r.text[r.text.index("["): r.text.rindex("]") + 1])
            except (ValueError, IndexError):
                print("[shadow] ChatGPT 影子分解返回值非合法 JSON（忽略）")
                return
            # 追加式留档
            try:
                import hashlib
                req_hash = hashlib.md5(
                    requirement.encode("utf-8", "ignore")).hexdigest()[:12]
            except Exception:
                req_hash = str(len(requirement))
            rec = {
                "fv": fv,
                "requirement_md5": req_hash,
                "n_tasks": len(js),
                "tasks": js,
                "ts": time.time(),
            }
            root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            sp = os.path.join(root, "state", "shadow_decompose.json")
            try:
                hist = json.loads(open(sp, encoding="utf-8").read()) if os.path.exists(sp) else []
            except Exception:
                hist = []
            hist.append(rec)
            os.makedirs(os.path.dirname(sp), exist_ok=True)
            tmpf = sp + ".tmp"
            with open(tmpf, "w", encoding="utf-8") as f:
                json.dump(hist, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmpf, sp)
            print(f"[shadow] ChatGPT manager 影子分解已留档：{len(js)} 个任务 → {sp}")
        except Exception as e:
            print(f"[shadow] 影子分解异常（忽略，不影响流水线）: {type(e).__name__}: {str(e)[:80]}")

    async def update_framework(self, old_framework: str, old_fv: int, new_fv: int,
                               issues: list[Issue]) -> str:
        issues_block = "\n".join(
            f"- #{i.id} fix_by={i.fix_by} | {i.summary} | 修复方向: {i.action}"
            for i in issues
        ) or "（无问题）"
        prompt = UPDATE_FRAMEWORK_PROMPT.format(
            old_fv=old_fv, new_fv=new_fv, old_framework=old_framework, issues=issues_block,
        )
        new_fw = await self.coord.chat(prompt, system="输出完整Markdown, 中文。")
        if not new_fw or len(new_fw) < 100:
            # 协调员没写, 手动加版本号段落兜底
            new_fw = old_framework + f"\n\n## v{new_fv} 变更记录\n" + issues_block
        return new_fw

    # ---------- 入口 ----------

    async def run(self, requirement: str, names: list[str],
                  project_dir: str | None = None) -> PipelineResult:
        names = names or self.registry.names()
        pdir = project_dir
        if pdir:
            os.makedirs(pdir, exist_ok=True)

        # 共享黑板初始化（第 1 轮咨询 chatgpt 给的 ROI 第 1 名）
        if self.use_blackboard:
            base = pdir or os.path.dirname(
                os.path.abspath(self.settings.get("log_file", "./logs/session.jsonl")))
            self.blackboard = Blackboard(os.path.join(base, "blackboard.json"))
            print(f"[blackboard] 已启用：{self.blackboard.path}")

        # PHASE1 框架讨论
        framework = await self.kickoff(requirement, names)
        fv = 1
        self._dump(pdir, f"framework_v{fv:02d}.md", framework)

        # PHASE2 任务分解
        tasks = await self.decompose(requirement, framework, fv, names)
        self._dump(pdir, "tasks.json",
                   json.dumps([asdict(t) for t in tasks], ensure_ascii=False, indent=2))
        if self.blackboard is not None:
            async with self.blackboard.locked("pipeline.decompose"):
                self.blackboard.sync_tasks(tasks)
                self.blackboard.safe_save()
        # Q1-③：首轮产出前的"上一轮摘要"占位（revive 后给模型接上使用）
        self._last_round_summary = "（已完成 P2 子任务分解，等待首轮产出）"

        # C 项 · 影子模式（决策权迁移前的并行验证）：让 ChatGPT manager 平行做一遍分解留档，
        # 不注入 P3、不影响真实产出。失败静默吞掉，绝不打断流水线。
        # 开关在 settings.pipeline.shadow_enabled；默认关。
        await self._shadow_manager(requirement, framework, fv, names)

        # 循环: P3 -> P4 -> (收敛?) -> (P5 修订+框架升级) -> 回到 P3
        deliverables: dict[str, str] = {}
        revision_hint: dict | None = None
        round_idx = 0
        last_issues: list[Issue] = []
        while True:
            round_idx += 1
            self._round_idx = round_idx
            # PHASE3 产出/修订
            deliverables = await self.produce(requirement, framework, fv, tasks, revision_hint)
            self._dump_deliverables(pdir, round_idx, deliverables)

            if self.blackboard is not None:
                # 各站产出 -> 黑板摘要。这一步是 qwen 第 2 轮点名的漏项：
                # 「共识第 1 条已定『每轮输出结构化摘要、下轮只注入摘要』，但清单里
                #   没有任何一条对应实现，否则 manager 上下文膨胀无解。」
                async with self.blackboard.locked("pipeline.produce"):
                    for who, body in deliverables.items():
                        ok = bool(body) and not body.startswith("(失败")
                        self.blackboard.mark_task(who, body, ok, round_idx)
                        brief = await summarize_deliverable(
                            self.coord, who, body, self.bb_max_summary)
                        self.blackboard.set_summary(who, brief)
                    self.blackboard.safe_save()

            # PHASE4 全体评审
            issues, reviews = await self.review_all(requirement, framework, fv, deliverables)
            last_issues = issues
            # Q1-③：更新"上一轮摘要"，供下一轮（若该 agent 被 revive）恢复 prompt 使用
            self._last_round_summary = (
                f"第{round_idx}轮评审完成：合并出 {len(issues)} 条问题，"
                f"统一框架当前 v{fv}。")
            if self.blackboard is not None:
                async with self.blackboard.locked("pipeline.review"):
                    self.blackboard.sync_issues(issues, round_idx)
                    self.blackboard.safe_save()
                    dangling = self.blackboard.dangling_issues(round_idx, max_idle=2)
                    if dangling:
                        # 硬约束 2 的落地：两轮没进展的问题由 manager 重新分配，
                        # 而不是继续等一个根本不动的 owner。
                        print(f"[blackboard] 悬空问题 {len(dangling)} 条，"
                              f"已标记待 manager 重新分配："
                              f"{', '.join(i.id for i in dangling)}")
            self._dump(pdir, f"round_{round_idx:02d}_reviews.md",
                       "\n\n".join(f"## {n}\n{r}" for n, r in reviews.items()))
            self._dump(pdir, f"round_{round_idx:02d}_issues.json",
                       json.dumps([asdict(i) for i in issues], ensure_ascii=False, indent=2))

            self._progress("review", {"__short__": f"合并出 {len(issues)} 条问题"})
            # 收敛判断
            if len(issues) <= self.converge_under or round_idx >= self.max_rounds:
                break

            # PHASE5 框架升级 + 构造修订提示
            new_fv = fv + 1
            framework = await self.update_framework(framework, fv, new_fv, issues)
            fv = new_fv
            self._dump(pdir, f"framework_v{fv:02d}.md", framework)
            self._progress("revise", {
                "__short__": f"统一框架升到v{fv}, 准备修订·剩{len(issues)}条问题"
            })

            # 每个 agent 算出自己负责的 issue
            revision_hint = {}
            for t in tasks:
                who = t.assignee
                my_issues = [i for i in issues
                             if i.fix_by == who or i.fix_by == "all"
                             or (isinstance(i.fix_by, str) and who in i.fix_by)]
                revision_hint[who] = (deliverables.get(who, ""), my_issues)

        # 最终
        self._progress("final", {
            "__short__": f"收敛·循环{round_idx}轮·v{fv}·剩{len(last_issues)}条问题"
        })
        result = PipelineResult(
            requirement=requirement,
            framework=framework,
            framework_version=fv,
            deliverables=deliverables,
            review_rounds=round_idx,
            final_issue_count=len(last_issues),
        )
        self._dump(pdir, "final.md", result.to_markdown())
        return result

    # ---------- 落盘 ----------

    def _dump(self, pdir: str | None, name: str, body: str):
        if not pdir:
            return
        with open(os.path.join(pdir, name), "w", encoding="utf-8") as f:
            f.write(body)

    def _dump_deliverables(self, pdir: str | None, rnd: int, deliverables: dict[str, str]):
        if not pdir:
            return
        d = os.path.join(pdir, f"round_{rnd:02d}_deliverables")
        os.makedirs(d, exist_ok=True)
        for agent, body in deliverables.items():
            with open(os.path.join(d, f"{agent}.md"), "w", encoding="utf-8") as f:
                f.write(body)
