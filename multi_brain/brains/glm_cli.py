"""GLM 大脑 —— 直连智谱 Anthropic 兼容端点。

这是 Claude Code 当前在用的后端，拿来做"执行脑/代码脑"。
Key 从 ~/.claude/settings.json 读（就是 cc-use 写进去的那份），
不在本项目里另存一份，避免两处不一致。
"""
from __future__ import annotations

import asyncio
import json
import os
import urllib.request
import urllib.error

from .base import Brain, BrainState
from ..result import BrainResult, timed_call

SETTINGS = os.path.join(os.path.expanduser("~"), ".claude", "settings.json")


def _load_glm_config() -> tuple[str, str, str]:
    """从 Claude Code 的配置里拿 base_url / key / 目标模型。"""
    with open(SETTINGS, encoding="utf-8") as f:
        s = json.load(f)
    env = s.get("env", {})
    base = env.get("ANTHROPIC_BASE_URL", "").rstrip("/")
    key = env.get("ANTHROPIC_AUTH_TOKEN") or env.get("ANTHROPIC_API_KEY", "")
    # 实际模型：modelOverrides 的映射目标（所有值应一致）
    model = ""
    ov = s.get("modelOverrides") or {}
    if ov:
        model = next(iter(ov.values()))
    if not (base and key and model):
        raise RuntimeError("~/.claude/settings.json 缺少 base_url/key/modelOverrides")
    return base, key, model


class GLMBrain(Brain):
    def __init__(self, brain_id: str, capability: dict):
        super().__init__(brain_id, capability)
        self._base, self._key, self._model = _load_glm_config()

    def _post_sync(self, prompt: str, timeout: int) -> dict:
        body = json.dumps({
            "model": self._model,
            "max_tokens": 4096,
            "messages": [{"role": "user", "content": prompt}],
        }).encode("utf-8")
        req = urllib.request.Request(
            f"{self._base}/v1/messages",
            data=body,
            headers={
                "x-api-key": self._key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    async def ask(self, prompt: str, timeout: int = 300) -> BrainResult:
        ms = timed_call()
        try:
            # urlopen 是阻塞的，丢到线程池避免卡住事件循环
            j = await asyncio.wait_for(
                asyncio.to_thread(self._post_sync, prompt, timeout),
                timeout=timeout + 5,
            )
        except asyncio.TimeoutError:
            self.state = BrainState.TIMEOUT
            return BrainResult.failure(self.brain_id, f"超时({timeout}s)", ms())
        except urllib.error.HTTPError as e:
            code = e.code
            if code in (401, 403):
                self.state = BrainState.AUTH_EXPIRED
            elif code in (429, 529):
                self.state = BrainState.DEGRADED   # 限流，没死
            return BrainResult.failure(self.brain_id, f"HTTP {code}", ms())
        except Exception as e:                      # noqa: BLE001
            return BrainResult.failure(self.brain_id, f"{type(e).__name__}: {e}", ms())

        self.state = BrainState.READY
        text = "".join(b.get("text", "") for b in j.get("content", []))
        usage = j.get("usage", {})
        return BrainResult.success(
            self.brain_id, text, ms(),
            confidence=0.85,
            usage={"model": j.get("model"), "usage": usage},
        )
