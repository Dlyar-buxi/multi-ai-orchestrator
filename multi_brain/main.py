"""多大脑调度系统 MVP 入口。

用法:
    python -m multi_brain.main "任务描述"
    python -m multi_brain.main --no-router "任务描述"   # 跳过 ChatGPT 总调度，纯规则
    python -m multi_brain.main --exec "任务描述"        # 标记需要执行（写代码+运行）

闭环：用户任务 → ChatGPT 拆任务/指脑 → 本地规则校正 → 脑回答 → 机检验收
      （引号字面值，不达标视同失败换脑）→（需要执行的）WorkBuddy 沙盒执行 →
      执行输出再过验收 → 真实质量分 EMA 写回画像 → runs.jsonl 留痕
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from multi_brain.tasks import Task
from multi_brain.registry import build_registry, brain_ids_for_router, load_capabilities, DATA
from multi_brain.dispatcher import (route, pick_brain,
                                    record_success, record_failure,
                                    record_interaction_cf,
                                    load_health_into_circuits,
                                    persist_unavailable, restore_unavailable)
from multi_brain.execution.workbuddy import WorkBuddy
from multi_brain.execution.guards import Decision
from multi_brain.brains.base import BrainState
from multi_brain.blackboard import Blackboard
from multi_brain.result import classify_run, classify_failure, RunStatus
from multi_brain.util import redact, atomic_write_json


def repo_root() -> str:
    """多脑框架仓库根（multi_brain/ 的上一级）。"""
    return str(Path(__file__).resolve().parent.parent)
from multi_brain.brains.web_brain import shutdown_browsers

RUNS = os.path.join(DATA, "runs.jsonl")


def _sanitize(record: dict) -> dict:
    """写盘前脱敏：trace 里的 error/output/reason/answer_head 与 goal 可能含凭证/原始响应。"""
    rec = dict(record)
    trace = rec.get("trace")
    if isinstance(trace, list):
        clean = []
        for e in trace:
            if isinstance(e, dict):
                e = dict(e)
                for k in ("error", "output", "reason", "answer_head"):
                    if isinstance(e.get(k), str):
                        e[k] = redact(e[k])
            clean.append(e)
        rec["trace"] = clean
    if isinstance(rec.get("goal"), str):
        rec["goal"] = redact(rec["goal"])
    return rec


def log_run(record: dict):
    os.makedirs(DATA, exist_ok=True)
    with open(RUNS, "a", encoding="utf-8") as f:
        f.write(json.dumps(_sanitize(record), ensure_ascii=False) + "\n")


def update_capability(brain_id: str, ok: bool, latency_ms: int,
                      quality: float | None = None, alpha: float = 0.2):
    """EMA 更新能力画像：success_rate / latency_ms / quality / samples。

    quality 为 None 表示本次没有质量信号（如传输层失败），不污染质量分；
    只有真正拿到答案并被机检验收打过分时才 EMA 写回 quality 字段。
    """
    path = os.path.join(DATA, "brains.json")
    caps = load_capabilities()
    if brain_id not in caps:
        return
    c = caps[brain_id]
    c["samples"] = c.get("samples", 0) + 1
    c["success_rate"] = round(c.get("success_rate", 0.8) * (1 - alpha) + (1.0 if ok else 0.0) * alpha, 4)
    c["latency_ms"] = int(c.get("latency_ms", 1000) * (1 - alpha) + latency_ms * alpha)
    if quality is not None:
        c["quality"] = round(c.get("quality", 0.8) * (1 - alpha) + quality * alpha, 4)
    atomic_write_json(path, caps)   # P1-6 原子写，避免半截 JSON


# 验收标准里『引号包裹的字面值』视为必须出现在答案/输出里的关键结果，
# 例如：验收标准写「输出包含 "PASS"」→ 答案或执行输出里必须真出现 PASS。
_QUOTE_RE = re.compile(r'["“”「『](.*?)["“”」』]')


def acceptance_check(acceptance: str, *texts: str) -> tuple[bool, list[str]]:
    """机检验收：验收标准中的所有引号字面值都必须出现在 texts 里。

    没有引号 → 没有可机检项，直接放行（不阻断，留给成功率兜底）。
    返回 (是否通过, 缺失的字面值列表)。
    """
    expects = [s for s in (x.strip() for x in _QUOTE_RE.findall(acceptance or "")) if s]
    if not expects:
        return True, []
    blob = "\n".join(t for t in texts if t)
    missing = [e for e in expects if e not in blob]
    return (not missing), missing


def extract_python(text: str) -> str | None:
    m = re.search(r"```python\s*\n(.*?)```", text, re.S)
    return m.group(1) if m else None


# 写代码类意图关键词：命中其一即视为"需要生成代码再跑"，而非把 goal 当命令直接 shell。
_WRITE_CODE_HINTS = (
    "写", "实现", "编写", "创建", "生成", "函数", "脚本", "代码",
    "def ", "class ", "function", "compute", "calculate",
)
_SHELL_CMD_HINTS = ("python ", "bash ", "run ", "cd ", "pip ", "npm ", "node ", "git ")


def _wants_code_generated(goal: str) -> bool:
    """判断一个 workbuddy 子任务的 goal 是要"写代码再跑"还是"直接跑命令"。

    保守策略：goal 以可执行命令开头（python/bash/run/cd/pip/...）→ 直接命令（False）；
    否则若含写代码关键词 → 需要先生成代码（True）；都不确定时默认 False（保持旧 shell 行为），
    避免把本就该直接跑的 goal 误改成"生成代码"。
    """
    g = (goal or "").strip()
    low = g.lower()
    if any(g.startswith(h) or low.startswith(h) for h in _SHELL_CMD_HINTS):
        return False
    return any(h in g for h in _WRITE_CODE_HINTS)


async def _generate_code(goal: str, registry: dict, st, out) -> str | None:
    """让 coding 能力最强的可用脑按 goal 生成 Python，返回抽取出的代码或 None。

    只用 coding × success_rate 排序（SubTask 没有 requires_code/requires_reasoning 等
    Task 专属字段，不能调 rule_score）。熔断 OPEN 的脑跳过。失败静默返回 None 落到 shell 兜底。
    """
    try:
        from multi_brain.dispatcher import circuit_available
        best = None
        best_score = -1.0
        for b in registry.values():
            if b.brain_id == "workbuddy" or not b.available or not circuit_available(b.brain_id):
                continue
            coding = b.capability.get("coding") or 0.0
            if coding < 0.5:
                continue
            sr = b.capability.get("success_rate", 0.8)
            score = coding * 0.8 + sr * 0.2
            if score > best_score:
                best_score, best = score, b
        if best is None:
            return None
        out(f"  → 用 {best.brain_id} 生成代码 …")
        prompt = (f"请只输出可直接运行的 Python 代码（用 ```python 代码块包裹，不要额外解释），"
                  f"满足下面需求，并在代码里 print 关键结果以便验收：\n{goal}")
        r = await best.ask(prompt, timeout=min(getattr(st, "expected_seconds", 60) + 120, 300))
        if not r.ok:
            return None
        return extract_python(r.answer)
    except Exception:
        return None


async def run(goal: str, use_router: bool = True, needs_execution: bool = False,
              needs_web: bool = False,
              registry: dict | None = None, quiet: bool = False):
    trace: list[dict] = []
    run_id = time.strftime("%Y%m%d-%H%M%S")   # 全链路追踪 ID（P1-3，ChatGPT 审计）
    if registry is None:
        registry = build_registry()
        valid_ids = brain_ids_for_router()
    else:
        # 测试注入 registry 时，白名单从注入的脑推导
        valid_ids = list(registry.keys()) + ["workbuddy"]
    # 每日巡检联动：AUTH_EXPIRED 的脑直接熔断 OPEN，调度不再白烧它
    load_health_into_circuits(os.path.join(DATA, "runtime", "brain_health.json"))
    # 冷启动恢复：把上次运行持久化的「不可用记忆」恢复为 OPEN，避免首轮撞墙（P1-1）
    restore_unavailable(os.path.join(DATA, "runtime", "circuits.json"))
    # 启动自检：把「静态配置 + 运行态会话」合成为最终生效入口并打印来源，
    # 一眼可见"yaml 改了但被运行态深链无声盖掉"这类隐性 bug（2026-09-03 踩过）
    try:
        from browser.session import SessionManager
        from multi_brain.effective_config import effective_config
        from agents.registry import Registry as AdapterRegistry
        _sm = SessionManager(
            enabled=True, max_turns=40, max_chars=200000,
            state_path=os.path.join(repo_root(), "state", "session_urls.json"))
        # 注意：上面的 registry 是 Brain 对象（url 在底层 Adapter 上），
        # 自检要的是 raw 适配器（含 url / session_reuse），单独加载。
        _adapters = AdapterRegistry(os.path.join(repo_root(), "config", "adapters"))
        effective_config(_adapters, _sm)
    except Exception as e:  # 自检只是可观测性，绝不阻塞主流程
        print(f"[effective_config] 自检跳过：{e}")
    task = Task(
        goal=goal,
        requires_code=True,
        requires_reasoning=True,
        requires_execution=needs_execution,
        requires_web=needs_web,
    )

    def out(*a):
        if not quiet:
            print(*a)

    out(f"[任务] {goal}")
    router = registry.get("chatgpt") if use_router else None
    plan = await route(task, registry, router, valid_ids)
    out(f"[调度] 来源={plan.source}，子任务 {len(plan.tasks)} 个")
    for st in plan.tasks:
        out(f"  · {st.id} → {st.brain_id}: {st.goal[:60]}")

    wb = WorkBuddy()
    answers: list[str] = []      # 所有脑的历史回答（执行时从最新往回找代码）
    bb = Blackboard()            # 跨脑结构化共享上下文（Q4 · ChatGPT MVP）
    final = None
    all_ok = True
    any_blocked = False       # 命中硬护栏（危险命令被拒）→ run 终态 BLOCKED
    any_ambiguous = False     # 执行超时/被杀 → run 终态 EXECUTED_UNKNOWN（P0-3）

    for st in plan.tasks:
        # workbuddy 子任务：执行之前脑给出的代码（从最新回答往回找）
        if st.brain_id == "workbuddy" or st.needs_execution:
            # 若该子任务要求"写代码并运行"（而非"直接跑某条命令"），但前面没有脑给出过代码，
            # 则先让一个 coding 脑按 st.goal 生成 Python，再执行——避免把自然语言当 shell 命令跑（127）。
            wants_code = _wants_code_generated(st.goal)
            code = None
            for ans in reversed(answers):
                code = extract_python(ans)
                if code:
                    break
            if not code and wants_code:
                out(f"[调度] {st.id} 要求写代码但尚无脑给出代码，先让 coding 脑生成 …")
                code = await _generate_code(st.goal, registry, st, out)
            if code:
                out(f"[执行] {st.id} 运行大脑给出的代码 …")
                er = await wb.run_python(code, filename=f"{st.id}.py",
                                         timeout=min(st.expected_seconds + 60, 300),
                                         task_id=st.id)
            else:
                out(f"[执行] {st.id} 没有可执行代码，跑目标命令 …")
                er = await wb.run_shell(st.goal, timeout=min(st.expected_seconds + 60, 300),
                                        task_id=st.id)
            passed, missing = acceptance_check(st.acceptance, er.output, *answers)
            out(f"  决策={er.decision.value} 成功={er.ok} {er.reason}")
            if not passed:
                out(f"  ✗ 机检验收未过，输出缺少: {missing}")
            if er.output:
                out("  输出:", er.output[:400].replace("\n", "\n       "))
            if er.decision is Decision.BLOCK:
                any_blocked = True
            if er.ambiguous:
                any_ambiguous = True
                out(f"  ⚠️ 执行超时，副作用是否发生不确定 → 标记 EXECUTED_UNKNOWN，不再重试")
            trace.append({"subtask": st.id, "actor": "workbuddy",
                          "decision": er.decision.value, "ok": er.ok,
                          "reason": er.reason, "output": er.output[:500],
                          "command": er.command, "exit_code": er.exit_code,
                          "ambiguous": er.ambiguous,
                          "acceptance_passed": passed, "acceptance_missing": missing,
                          "run_id": run_id})
            if not (er.ok and passed):
                all_ok = False
            final = er
            continue

        # 脑子任务：优先尊重计划指定的脑，失败或验收不达标则规则 fallback
        brain = pick_brain(task, registry, prefer=st.brain_id)
        if brain is None:
            out(f"[调度] 没有可用脑，任务 {st.id} 跳过")
            trace.append({"subtask": st.id, "ok": False, "error": "no_brain", "run_id": run_id})
            all_ok = False
            continue

        tried = set()
        result = None
        accepted = False
        attempt = 0
        while brain is not None and brain.brain_id not in tried:
            tried.add(brain.brain_id)
            attempt += 1
            # 链式子任务：把前序脑的回答 + 跨脑黑板带给当前脑（审查/续写才有上下文）
            prompt = st.goal
            ctx_parts: list[str] = []
            if len(bb):
                ctx_parts.append(
                    f"【跨脑共享黑板（已确认事实/决策/产物/待问）】\n{bb.summary()}")
            if answers:
                ctx = "\n\n".join(a[:2000] for a in answers[-2:])
                ctx_parts.append(f"【前序子任务的大脑回答，供参考/审查】\n{ctx}")
            if ctx_parts:
                prompt = f"{st.goal}\n\n" + "\n\n".join(ctx_parts)
            out(f"[提问] {st.id} → {brain.brain_id} …")
            result = await brain.ask(prompt, timeout=min(st.expected_seconds + 120, 300))
            q = None
            accepted = False
            missing: list[str] = []
            if result.ok:
                accepted, missing = acceptance_check(st.acceptance, result.answer)
                q = 1.0 if accepted else 0.0   # 拿到答案才有质量信号
            update_capability(brain.brain_id, result.ok, result.latency_ms, quality=q)
            # 熔断记账：成功+验收过 → 复位；失败/不达标 → 连败 +1（登录过期直接 OPEN 30min）
            if result.ok and accepted:
                # 把该脑回答灌进跨脑黑板，供后续子任务/审查共享结构化上下文
                bb.ingest(result.answer, st.id, heuristic=True)
                if not quiet:
                    out(f"  🧭 黑板已记录 {len(bb)} 条（事实/决策/产物/待问）")
                record_success(brain.brain_id)
            else:
                auth_exp = (brain.state == BrainState.AUTH_EXPIRED
                            or "loginexpired" in (result.error or "").lower()
                            or "登录过期" in (result.error or ""))
                # 真实交互级 CF（首页能开、send 被 Turnstile 拦）：一次即 OPEN 30min，
                # 权重高于巡检成功（Q3 主方案）。首页 AUTH_OK + 最近真实交互 = CF 即判不可用。
                interaction_cf = (brain.state == BrainState.CAPTCHA
                                 or "cloudflare" in (result.error or "").lower()
                                 or "turnstile" in (result.error or "").lower()
                                 or "captcha" in (result.error or "").lower())
                if interaction_cf:
                    record_interaction_cf(brain.brain_id)
                    out(f"  ⚠️ 交互级 CF（首页能开但发送被拦）→ 该脑熔断 30min，本轮不再选")
                else:
                    record_failure(brain.brain_id, auth_expired=auth_exp)
            trace.append({"subtask": st.id, "brain": brain.brain_id, "ok": result.ok,
                          "latency_ms": result.latency_ms, "error": redact(result.error),
                          "accepted": accepted, "acceptance_missing": missing,
                          "answer_head": result.answer[:200],
                          "run_id": run_id, "attempt": attempt,
                          "failure_reason": (classify_failure(
                              getattr(brain.state, "name", ""), result.error).to_dict()
                              if not (result.ok and accepted) else None)})
            if result.ok and accepted:
                out(f"  ✓ {result.latency_ms}ms，回 {len(result.answer)} 字符，验收通过")
                break
            if result.ok:
                out(f"  ✗ 答案缺验收字面值 {missing}，尝试下一个脑 …")
            else:
                out(f"  ✗ {result.error}，尝试下一个脑 …")
            brain = pick_brain(task, registry, exclude=tried)   # fallback：排除已试过的

        if result and result.ok and accepted:
            answers.append(result.answer)
            final = result
        else:
            out(f"[失败] 子任务 {st.id} 所有候选脑都不可用/不达标")
            log_run({"run_id": run_id, "goal": goal, "plan_source": plan.source,
                     "trace": trace, "final_ok": False,
                     "run_status": classify_run(False, any_blocked, any_ambiguous).value})
            return False

    ok = all_ok and bool(final) and getattr(final, "ok", False)
    # 关机前把「不可用记忆」落盘，供下次冷启动恢复（P1-1，只持久化 auth/challenge/CF 档）
    persist_unavailable(os.path.join(DATA, "runtime", "circuits.json"))
    status = classify_run(ok, any_blocked, any_ambiguous)
    log_run({"run_id": run_id, "goal": goal, "plan_source": plan.source,
             "trace": trace, "final_ok": ok, "run_status": status.value})
    out(f"\n[完成] 整体 {'成功' if ok else '失败'} · 终态={status.value}")
    out(f"\n[完成] 整体 {'成功' if ok else '失败'}，留痕 {RUNS}")
    if answers:
        out("\n----- 大脑最终答案（截断） -----\n" + answers[-1][:800])
    return ok


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("goal", help="任务描述")
    ap.add_argument("--no-router", action="store_true", help="跳过 ChatGPT 总调度")
    ap.add_argument("--exec", dest="exec_", action="store_true", help="标记需要执行")
    ap.add_argument("--web", action="store_true", help="标记需要联网检索（web 维度参与打分）")
    args = ap.parse_args()
    try:
        ok = asyncio.run(run(args.goal, not args.no_router, args.exec_, args.web))
    finally:
        try:
            asyncio.run(shutdown_browsers())
        except Exception:
            pass
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
