"""Brain 基类与状态枚举。所有大脑（API / CLI / 网页自动化）统一这个接口，
dispatcher 只认 Brain.ask() 与 health()，不关心底层是 HTTP 还是 Firefox。"""
from __future__ import annotations

import abc
from enum import Enum

from ..result import BrainResult


class BrainState(Enum):
    READY = "ready"
    BUSY = "busy"
    AUTH_EXPIRED = "auth_expired"
    CAPTCHA = "captcha"
    TIMEOUT = "timeout"
    DEGRADED = "degraded"
    OFFLINE = "offline"


class Brain(abc.ABC):
    """统一大脑接口。"""

    def __init__(self, brain_id: str, capability: dict):
        self.brain_id = brain_id
        # capability 来自 data/brains.json：
        # {coding, reasoning, web, summarization, speed, reliability,
        #  cost_score, concurrency, latency_ms, success_rate, samples}
        self.capability = capability
        self.state = BrainState.READY

    @property
    def available(self) -> bool:
        return self.state in (BrainState.READY, BrainState.DEGRADED)

    @abc.abstractmethod
    async def ask(self, prompt: str, timeout: int = 300) -> BrainResult:
        """向大脑提问，返回答案。实现方自己处理超时与异常，失败也要返回
        BrainResult.failure 而不是抛异常——调度器靠 ok 标志做 fallback。"""
        raise NotImplementedError

    async def health(self) -> BrainState:
        """轻量健康检查，默认只报当前状态。网页脑可重写为真探测。"""
        return self.state
