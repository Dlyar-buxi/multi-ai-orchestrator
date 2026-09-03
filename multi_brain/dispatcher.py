"""调度器：ChatGPT 做高层 Task Router，本地规则做校正与兜底。

两层分工（ChatGPT 咨询结论）：
- ChatGPT 高层：拆任务、指定 brain_id（严格 JSON 契约，白名单校验）
- 本地规则层：它不可用/输出不合格时兜底；执行阶段按评分在具体脑之间 fallback

可靠性双机制（2026-09-02 ChatGPT 拍板，职责分开）：
- success_rate ×30 进 rule_score → 影响「选谁」（EMA 近期加权，慢性降权）
- CircuitBreaker 连败熔断 → 决定「现在还能不能选」（防每轮白烧失败脑的耗时）
运行态只存内存，**绝不写 brains.json**（画像是画像，运行态是运行态）。
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from datetime import datetime

from .brains.base import Brain
from .tasks import (Task, DispatchPlan, ROUTER_PROMPT,
                    parse_plan, rule_fallback_plan)


def rule_score(task: Task, brain: Brain) -> float:
    """规则式打分：能力匹配加分，延迟与成本减分，可靠性/质量/成功率加权。"""
    c = brain.capability
    score = 0.0
    if task.requires_code:
        score += c.get("coding", 0) * 40
    if task.requires_reasoning:
        score += c.get("reasoning", 0) * 40
    if task.requires_web:
        score += c.get("web", 0) * 20
    score += c.get("reliability", 0) * 10
    score += c.get("quality", 0.8) * 20       # 验收驱动的历史质量分（EMA 写回）
    score += c.get("success_rate", 0.8) * 30  # 近期成功率（EMA，慢性降权）
    score -= c.get("latency_ms", 0) / 1000.0
    score -= c.get("cost_score", 0)
    samples = c.get("samples", 0)
    # 轻量探索：低样本脑给一点额外分，防「早期碰巧成功 → 越选越集中」的画像自我强化
    # （ChatGPT 审计 P2-2）。OPEN/不可用脑已在 pick_brain 被熔断排除，这里只调排序。
    score += 0.1 / (samples ** 0.5 + 1)
    return score


# ---------- 连败熔断（CircuitBreaker，内存 only） ----------
# ChatGPT 拍板参数：3 连败 → OPEN 5min；HALF_OPEN 试探失败 → 冷却翻倍
# （10/20/40/60min 上限）；AUTH_EXPIRED → 直接 OPEN 30min；成功一次 → 立即复位。

@dataclass
class Circuit:
    failures: int = 0
    opened_at: float | None = None     # time.time()；None = CLOSED
    cooldown_s: int = 300
    last_success: float = 0.0          # 最近一次成功时刻（巡检联动防旧数据覆盖新成功）
    interaction_cf: int = 0            # 真实交互级 CF 连续命中计数（见 record_interaction_cf）

    def available(self) -> bool:
        """CLOSED 或冷却结束（HALF_OPEN 允许一次试探）→ 可用。"""
        if self.opened_at is None:
            return True
        return (time.time() - self.opened_at) >= self.cooldown_s

    def success(self):
        self.failures = 0
        self.opened_at = None
        self.cooldown_s = 300
        self.last_success = time.time()
        self.interaction_cf = 0

    def failure(self, auth_expired: bool = False):
        if auth_expired:
            # 登录态失效：连败没意义，直接 OPEN 30min（等用户/巡检恢复）
            self.failures += 1
            self.opened_at = time.time()
            self.cooldown_s = 1800
            return
        self.failures += 1
        if self.opened_at is not None:
            # HALF_OPEN 试探失败 → 立刻再 OPEN，冷却翻倍（上限 60min）
            self.opened_at = time.time()
            self.cooldown_s = min(self.cooldown_s * 2, 3600)
        elif self.failures >= 3:
            self.opened_at = time.time()   # 首次 OPEN，冷却保持 300s

    def interaction_cf_hit(self):
        """真实 send 阶段撞 Cloudflare/Turnstile（首页能开、交互被拦）。

        【2026-09-03 Q3 主方案 · ChatGPT 建议】
        轻量巡检永远证明不了"下一次真实 send 一定不触发 CF"，所以真实交互失败的
        权重必须高于巡检成功：首页 AUTH_OK + 最近一次真实交互 = CF → 直接判不可用。
        一次撞到就 OPEN 30min（与 AUTH_EXPIRED/CHALLENGE 同档，属"需人工/等风控解除"），
        不像普通失败要累计 3 次——交互级 CF 是稳定信号，不会"偶发一次就自己好"。
        """
        self.interaction_cf += 1
        self.failures += 1
        self.opened_at = time.time()
        self.cooldown_s = 1800


_CIRCUITS: dict[str, Circuit] = {}


def circuit_for(brain_id: str) -> Circuit:
    if brain_id not in _CIRCUITS:
        _CIRCUITS[brain_id] = Circuit()
    return _CIRCUITS[brain_id]


def circuit_available(brain_id: str) -> bool:
    return circuit_for(brain_id).available()


def record_success(brain_id: str):
    circuit_for(brain_id).success()


def record_failure(brain_id: str, auth_expired: bool = False):
    circuit_for(brain_id).failure(auth_expired=auth_expired)


def record_interaction_cf(brain_id: str):
    """真实交互级 CF 命中：一次即 OPEN 30min（首页能开但 send 被拦）。"""
    circuit_for(brain_id).interaction_cf_hit()


# ---------- 不可用状态冷启动恢复（P1-1，ChatGPT 审计） ----------
# 只持久化「需人工 / 等风控解除」的不可用记忆（AUTH_EXPIRED / AUTH_CHALLENGE / 交互级 CF，
# 冷却同档 1800s），不持久化 BUSY / 连败计数等瞬态。进程崩溃重启后，仍在冷却期内的脑
# 直接 OPEN，避免首轮又撞 CF / 登录过期白烧一轮。

def persist_unavailable(path: str):
    """把仍在冷却期内的不可用脑落盘（原子写 temp+replace）。"""
    data = {}
    for bid, c in _CIRCUITS.items():
        if c.opened_at is None or c.cooldown_s < 1800:
            continue
        data[bid] = {"opened_at": c.opened_at, "cooldown_s": c.cooldown_s,
                     "reason": "unavailable"}
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except Exception:
        pass


def restore_unavailable(path: str):
    """冷启动：把上次持久化的、仍在冷却期内的不可用脑恢复为 OPEN。"""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return
    now = time.time()
    for bid, d in (data or {}).items():
        if now < d.get("opened_at", 0) + d.get("cooldown_s", 1800):
            c = circuit_for(bid)
            c.opened_at = d["opened_at"]
            c.cooldown_s = d["cooldown_s"]


# 巡检判定为「不可用」的状态 → 熔断冷却秒数。
# 两者都是「代码无法自愈、必须人工介入」，所以同为 30min；分开写是为了
# 以后若发现 CF 通常几十秒自愈、cookie 失效则要几小时，可以只改一个值。
UNHEALTHY_COOLDOWN = {
    "AUTH_EXPIRED": 1800,    # 凭证失效：等用户重导 cookie
    "AUTH_CHALLENGE": 1800,  # 卡人机验证：等人工过验证或风控解除
}


def load_health_into_circuits(path: str):
    """每日巡检结果 → 熔断联动：不可用的脑按巡检时刻 OPEN（见 UNHEALTHY_COOLDOWN）。

    两类都算不可用，但**原因不同、恢复动作也不同**，告警文案必须分开：
    - AUTH_EXPIRED：凭证失效 → 用户重导 cookie 才能恢复
    - AUTH_CHALLENGE：卡 Cloudflare/滑块 → 人工过一次验证（重导 cookie 无效）
    2026-09-03 补上 CHALLENGE：此前只认 EXPIRED，claude 卡 CF 页却被巡检判健康，
    调度照挑它、每次真实提问才撞 LoginExpired（详见 ISSUES.md「巡检 CF 假绿」）。

    只当巡检时刻晚于该脑最近一次成功时才生效——防止「巡检后用户已重导 cookie
    且已有成功记录」被旧巡检数据重新熔断（自恢复优先）。
    """
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return
    for brain_id, h in (data or {}).items():
        status = h.get("status") if isinstance(h, dict) else None
        if status not in UNHEALTHY_COOLDOWN:
            continue
        try:
            checked = datetime.fromisoformat(h["checked_at"]).timestamp()
        except Exception:
            continue
        c = circuit_for(brain_id)
        if checked > c.last_success:
            c.opened_at = checked
            c.cooldown_s = UNHEALTHY_COOLDOWN[status]


def pick_brain(task: Task, registry: dict[str, Brain],
               prefer: str | None = None,
               exclude: set[str] | None = None) -> Brain | None:
    """在可用脑里挑一个。

    prefer 是 ChatGPT 指定的 brain_id，可用就优先尊重；
    exclude 是本轮已经试过（且失败）的脑——**必须排除**，
    否则 fallback 会把同一个失败脑再挑回来，循环直接退出，
    根本轮不到其他候选（2026-09-02 实测前代码评审发现）。
    熔断 OPEN 中的脑同样跳过（防每轮白烧 30s 级失败耗时）。
    """
    exclude = exclude or set()
    if (prefer and prefer in registry
            and registry[prefer].available and prefer not in exclude
            and circuit_available(prefer)):
        return registry[prefer]
    candidates = [(rule_score(task, b), b) for b in registry.values()
                  if b.available and b.brain_id not in exclude
                  and circuit_available(b.brain_id)]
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
