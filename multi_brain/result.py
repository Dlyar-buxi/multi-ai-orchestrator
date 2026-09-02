"""BrainResult — 大脑返回的统一结果对象。"""
from __future__ import annotations

import time
from dataclasses import dataclass, field, asdict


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
