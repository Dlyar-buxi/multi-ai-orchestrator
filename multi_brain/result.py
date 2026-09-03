"""BrainResult — 大脑返回的统一结果对象。

另含运行态状态机与失败分类（P0-4 / P1-4 / P1-5，ChatGPT 落地前审计）：
- RunStatus：一次 run 的终态枚举，取代裸 bool，杜绝「既成功又失败」歧义。
- FailureReason：把散落的 error 字符串结构化成 {cause, is_retryable, is_auth}，
  供熔断/告警/自愈决策，而不是到处 if "cloudflare" in error。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field, asdict
from enum import Enum


@dataclass
class BrainResult:
    brain_id: str
    ok: bool
    answer: str = ""
    error: str = ""
    confidence: float = 0.0
    latency_ms: int = 0
    usage: dict = field(default_factory=dict)

    @classmethod
    def success(cls, brain_id: str, answer: str, latency_ms: int,
                confidence: float = 0.8, usage: dict | None = None):
        return cls(brain_id=brain_id, ok=True, answer=answer,
                   latency_ms=latency_ms, confidence=confidence,
                   usage=usage or {})

    @classmethod
    def failure(cls, brain_id: str, error: str, latency_ms: int = 0):
        return cls(brain_id=brain_id, ok=False, error=error,
                   latency_ms=latency_ms, confidence=0.0)

    def to_dict(self):
        return asdict(self)


def timed_call():
    """返回一个记录起始时间的闭包，调用得毫秒数。"""
    t0 = time.time()
    return lambda: int((time.time() - t0) * 1000)


class RunStatus(Enum):
    """一次 run 的终态枚举（P0-4 / P1-5，取代裸 bool）。

    SUCCESS       所有子任务成功且验收通过
    BLOCKED       命中硬护栏（危险命令被拒），需人工移除护栏/改方案
    EXECUTED_UNKNOWN  执行超时/被杀，副作用是否发生不确定（P0-3）
    NEEDS_HUMAN   全部候选脑失败或验收不达标，需人工介入/改 prompt
    PARTIAL_FAIL  部分子任务失败（预留，当前 main 失败即整体失败）
    ALL_FAIL      全部子任务失败（预留，当前等价于 NEEDS_HUMAN）
    """

    SUCCESS = "success"
    BLOCKED = "blocked"
    EXECUTED_UNKNOWN = "executed_unknown"
    NEEDS_HUMAN = "needs_human"
    PARTIAL_FAIL = "partial_fail"
    ALL_FAIL = "all_fail"


@dataclass
class FailureReason:
    """结构化失败原因（P1-4），取代散落 error 字符串。"""
    cause: str            # auth_expired | cf_challenge | timeout | rejected | model_error | unknown
    is_retryable: bool    # 换脑/重试能否解决（auth/challenge 需人工，不可重试）
    is_auth: bool         # 是否凭证/人机验证类（决定自愈动作）

    def to_dict(self) -> dict:
        return asdict(self)


def classify_failure(state: str = "", error: str = "") -> FailureReason:
    """从 BrainState 名称 + 错误串推断结构化失败原因（P1-4）。

    state 传 brain.state 的字符串形式（如 "AUTH_EXPIRED"），error 传 result.error。
    纯字符串匹配，避免与 brains.base 形成导入环。
    """
    s = (state or "").upper()
    e = (error or "").lower()
    if s == "AUTH_EXPIRED" or "loginexpired" in e or "登录过期" in e:
        return FailureReason("auth_expired", is_retryable=False, is_auth=True)
    if s in ("AUTH_CHALLENGE", "CAPTCHA") or any(k in e for k in ("cloudflare", "turnstile", "captcha")):
        return FailureReason("cf_challenge", is_retryable=False, is_auth=True)
    if "超时" in error or "timeout" in e:
        return FailureReason("timeout", is_retryable=True, is_auth=False)
    if "硬护栏" in error or "guard" in e:
        return FailureReason("rejected", is_retryable=False, is_auth=False)
    return FailureReason("model_error", is_retryable=True, is_auth=False)


def classify_run(final_ok: bool, any_blocked: bool = False,
                any_ambiguous: bool = False) -> RunStatus:
    """根据运行轨迹推导 run 终态（P0-4 / P1-5）。

    优先级：BLOCKED > EXECUTED_UNKNOWN > SUCCESS > NEEDS_HUMAN。
    命中护栏最高优先（说明有危险操作被拦）；执行超时次之（副作用不确定）；
    都无则看整体是否成功；失败统一归 NEEDS_HUMAN（不再静默返回空/False）。
    """
    if any_blocked:
        return RunStatus.BLOCKED
    if any_ambiguous:
        return RunStatus.EXECUTED_UNKNOWN
    if final_ok:
        return RunStatus.SUCCESS
    return RunStatus.NEEDS_HUMAN
