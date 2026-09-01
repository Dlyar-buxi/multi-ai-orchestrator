# -*- coding: utf-8 -*-
"""Agent 会话状态机（#223 / R10 裁决，chatgpt 20260901-1221 问题 3）。

设计（来源：state/ISSUES.md L244-251 R10 咨询结论）：
  状态：HEALTHY / RECOVERING / SESSION_SUSPECT / LOGIN_REQUIRED
  转移：
    HEALTHY →(context closed)        RECOVERING    →(success)HEALTHY /(fail)SESSION_SUSPECT
    HEALTHY →(proxy 身份变化)         SESSION_SUSPECT →(revalidate OK)HEALTHY /(LoginExpired)LOGIN_REQUIRED
    SESSION_SUSPECT →(revalidated)    HEALTHY
    LOGIN_REQUIRED →(login_ok)        HEALTHY

关键不变量（R10 明确要求）：proxy 身份变化进入 SESSION_SUSPECT 后，恢复动作是
`revalidate`（重新 ensure_page / 重新登录 / 重新注入 session），**绝不能是 `fix_cf_clearance`**——
出口 IP 一变，旧 cf_clearance 必然失效，去"修"它（保留/复用旧值）只会反复撞 CF 重挑战。
`recovery_action()` 返回当前态期望的处置动作，orchestrator 据此决定怎么办。

本模块纯逻辑、无浏览器依赖，可单测（state/_test_commitC.py）。
"""
from __future__ import annotations

from typing import Optional

from core.observability import emit as obs_emit

HEALTHY = "HEALTHY"
RECOVERING = "RECOVERING"
SESSION_SUSPECT = "SESSION_SUSPECT"
LOGIN_REQUIRED = "LOGIN_REQUIRED"


# 事件 → (下一态, 恢复动作)。恢复动作取值：
#   "revive"      重建 context/page（TargetClosed 自救，pool.revive_group）
#   "revalidate"  重新校验会话（proxy 身份变化 → 重新 ensure_page / 重新注入 session，
#                  不碰旧 cf_clearance）
#   "relogin"     需要重新登录（LoginExpired 升级）
#   None          无需额外动作（已回 HEALTHY）
_TRANSITIONS: dict[str, dict[str, tuple[str, Optional[str]]]] = {
    HEALTHY: {
        "target_closed": (RECOVERING, "revive"),
        "proxy_identity_change": (SESSION_SUSPECT, "revalidate"),
    },
    RECOVERING: {
        "recovered": (HEALTHY, None),
        "revive_failed": (SESSION_SUSPECT, "revalidate"),
    },
    SESSION_SUSPECT: {
        "revalidated": (HEALTHY, None),
        "login_expired": (LOGIN_REQUIRED, "relogin"),
    },
    LOGIN_REQUIRED: {
        "login_ok": (HEALTHY, None),
    },
}


class SessionStateTracker:
    """按 agent 名跟踪会话状态机；转移时发 obs 事件便于归因。"""

    def __init__(self) -> None:
        self._states: dict[str, str] = {}
        self._actions: dict[str, Optional[str]] = {}

    def state(self, agent: str) -> str:
        return self._states.get(agent, HEALTHY)

    def transition(self, agent: str, event: str) -> str:
        cur = self.state(agent)
        spec = _TRANSITIONS.get(cur, {}).get(event)
        if spec is None:
            # 非法转换（如 RECOVERING 收到 proxy_identity_change）：保持现状，记一笔防静默吞
            obs_emit(agent, "SESSION", "BAD_TRANSITION",
                     reason=f"{cur}--{event} (ignored)")
            return cur
        nxt, action = spec
        self._states[agent] = nxt
        self._actions[agent] = action
        obs_emit(agent, "SESSION", nxt, reason=event,
                 extra={"action": action or ""} if action else None)
        return nxt

    def recovery_action(self, agent: str) -> Optional[str]:
        """当前态期望的处置动作；orchestrator 据此执行 revive / revalidate / relogin。"""
        return self._actions.get(agent)

    def is_suspect(self, agent: str) -> bool:
        return self.state(agent) in (SESSION_SUSPECT, LOGIN_REQUIRED)
