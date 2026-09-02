"""网页大脑 —— 复用 diedai 的 Playwright+Firefox 编排器驱动网页版模型。

一个 WebBrain 实例对应 diedai registry 里的一个站点（chatgpt / claude / qwen / ...）。
浏览器池很重量级（会起 Firefox），所以全进程共享一个编排器，按需懒启动、用完统一关。
"""
from __future__ import annotations

import asyncio
import os
import sys

from .base import Brain, BrainState
from ..result import BrainResult, timed_call

DIEDAI_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if DIEDAI_ROOT not in sys.path:
    sys.path.insert(0, DIEDAI_ROOT)


class _SharedOrchestrator:
    """懒加载的 diedai 编排器单例。只有真的用到网页脑才起浏览器。"""
    _orch = None
    _started = False

    @classmethod
    async def get(cls):
        if cls._orch is None:
            from cli import load_settings, build_orchestrator  # diedai 顶层模块
            cls._orch = build_orchestrator(load_settings())
        if not cls._started:
            await cls._orch.pool.start()
            cls._started = True
        return cls._orch

    @classmethod
    async def shutdown(cls):
        if cls._orch is not None and cls._started:
            try:
                await cls._orch.pool.stop()
            except Exception:
                pass
            cls._started = False


class WebBrain(Brain):
    """对应 diedai 里的一个网页站点。"""

    def __init__(self, brain_id: str, site_name: str, capability: dict):
        super().__init__(brain_id, capability)
        self.site_name = site_name      # diedai registry 里的名字

    async def ask(self, prompt: str, timeout: int = 300) -> BrainResult:
        ms = timed_call()
        try:
            orch = await _SharedOrchestrator.get()
        except Exception as e:                          # noqa: BLE001
            self.state = BrainState.OFFLINE
            return BrainResult.failure(
                self.brain_id, f"浏览器编排器启动失败: {type(e).__name__}: {e}", ms())

        try:
            r = await asyncio.wait_for(
                orch.ask_one(self.site_name, prompt),
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            self.state = BrainState.TIMEOUT
            return BrainResult.failure(self.brain_id, f"超时({timeout}s)", ms())
        except Exception as e:                          # noqa: BLE001
            return BrainResult.failure(self.brain_id, f"{type(e).__name__}: {e}", ms())

        if r.ok:
            self.state = BrainState.READY
            return BrainResult.success(self.brain_id, r.text, ms(), confidence=0.8)
        err = (r.error or "").lower()
        if "cloudflare" in err or "captcha" in err:
            self.state = BrainState.CAPTCHA
        elif "auth" in err or "login" in err or "登录" in err:
            self.state = BrainState.AUTH_EXPIRED
        return BrainResult.failure(self.brain_id, r.error or "未知错误", ms())


async def shutdown_browsers():
    """一轮调度结束后统一关浏览器池。main 的 finally 里必须调。"""
    await _SharedOrchestrator.shutdown()
