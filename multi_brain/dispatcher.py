"""调度器：ChatGPT 做高层 Task Router，本地规则做校正与兜底。

两层分工（ChatGPT 咨询结论）：
- ChatGPT 高层：拆任务、指定 brain_id（严格 JSON 契约，白名单校验）
- 本地规则层：它不可用/输出不合格时兜底；执行阶段按评分在具体脑之间 fallback
"""
from __future__ import annotations

from .brains.base import Brain
from .tasks import (Task, DispatchPlan, ROUTER_PROMPT,
                    parse_plan, rule_fallback_plan)


def rule_score(task: Task, brain: Brain) -> float:
    """规则式打分：能力匹配加分，延迟与成本减分，可靠性加权。"""
    c = brain.capability
    score = 0.0
    if task.requires_code:
        score += c.get("coding", 0) * 40
    if task.requires_reasoning:
        score += c.get("reasoning", 0) * 40
    if task.requires_web:
        score += c.get("web", 0) * 20
    score += c.get("reliability", 0) * 10
    score += c.get("quality", 0.8) * 20      # 验收驱动的历史质量分（EMA 写回）
    score -= c.get("latency_ms", 0) / 1000.0
    score -= c.get("cost_score", 0)
    return score


def pick_brain(task: Task, registry: dict[str, Brain],
               prefer: str | None = None,
               exclude: set[str] | None = None) -> Brain | None:
    """在可用脑里挑一个。

    prefer 是 ChatGPT 指定的 brain_id，可用就优先尊重；
    exclude 是本轮已经试过（且失败）的脑——**必须排除**，
    否则 fallback 会把同一个失败脑再挑回来，循环直接退出，
    根本轮不到其他候选（2026-09-02 实测前代码评审发现）。
    """
    exclude = exclude or set()
    if (prefer and prefer in registry
            and registry[prefer].available and prefer not in exclude):
        return registry[prefer]
    candidates = [(rule_score(task, b), b) for b in registry.values()
                  if b.available and b.brain_id not in exclude]
    if not candidates:
        return None
    return max(candidates, key=lambda x: x[0])[1]


async def route(task: Task, registry: dict[str, Brain],
                router_brain: Brain | None, valid_ids: list[str]) -> DispatchPlan:
    """先问 ChatGPT 要调度计划；失败则规则兜底。

    router_brain 通常是 chatgpt_web。它本身也可能挂（网页自动化），
    所以整个路由必须能优雅降级。
    """
    if router_brain is not None and router_brain.available:
        brain_list = "\n".join(f"- {bid}" for bid in valid_ids)
        prompt = ROUTER_PROMPT.format(brain_list=brain_list, task=task.goal)
        r = await router_brain.ask(prompt, timeout=180)
        if r.ok:
            try:
                plan = parse_plan(r.answer, set(valid_ids))
                plan.source = "chatgpt"
                return plan
            except ValueError:
                # 输出不合格 → 落兜底，不无条件相信
                pass
    # 兜底：整任务给规则评分最高的脑
    best = pick_brain(task, registry)
    default = best.brain_id if best else (valid_ids[0] if valid_ids else "glm52")
    return rule_fallback_plan(task, default)
