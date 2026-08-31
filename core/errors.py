"""统一错误类型——driver 分类 raise, orchestrator 选择恢复策略。

约定（来源：chatgpt 8 问题清单 part1 + part3 明早优先级 1）：
- driver 不抛 Playwright 原始异常 → 转换为本模块子类
- driver 不包装所有 Exception → 只分类明确可恢复的几种，其它原样 raise（吞代码 bug 是大忌）
- 错误分类在 driver 完成（最近现场最清楚 page / URL / selector / 网络状态）
- 恢复策略由 orchestrator 完成（driver 不应知道 BrowserPool 生命周期 / pipeline 阶段）

设计：
- `AgentRuntimeError`：所有 Agent 异常基类。orchestrator except 这个可以兜底。
- `RecoverableError`：可在 Agent 内部或 orchestrator 层恢复（含 agent/group 元数据 + retryable 标记）。
- `SelectorBroken`：不继承 Recoverable（adapter yaml bug，不是临时故障）→ 直接 fail pipeline。
- `GroupBlocked`：CF 冷却期信号，独立于本模块（仍在 browser/pool.py，避免循环依赖），
  已被 orchestrator 用于"按 group 冷却"。本模块对 GroupBlocked 不重定义。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


class AgentRuntimeError(Exception):
    """所有 Agent 错误基类——orchestrator 可 except 这个做兜底。"""
    pass


@dataclass
class RecoverableError(AgentRuntimeError):
    """可由 driver 内部或 orchestrator 选择恢复策略的错误。

    `retryable=False` 表示"单次 retry ack 没有意义"（如 CF 挑战 / 登录过期），
    orchestrator 应当触发等待 / 暂停 / 重新登录等人工介入路径。
    """
    message: str
    agent: Optional[str] = None
    group: Optional[str] = None
    retryable: bool = True

    def __str__(self) -> str:
        return self.message


@dataclass
class TargetClosedError(RecoverableError):
    """Browser / Page / Context 被关闭——orchestrator 应 `pool.revive_group`。"""
    reason: str = "target_closed"


@dataclass
class ProxyDownError(RecoverableError):
    """SOCKS5/HTTP 代理不可用——orchestrator 应 `wait_proxy` 或切回直连。"""
    reason: str = "proxy_down"


@dataclass
class CloudflareChallenge(RecoverableError):
    """站点滑块 / Turnstile 拦截——orchestrator 应 `pause_for_human`（人工暂停）；
    `retryable=False`（单次 ack 没意义，需人工过滑块后重启）。
    `action="manual_required"` 提示上层必须等用户手动过验证，不要静默重试。"""
    action: str = "manual_required"
    retryable: bool = False


@dataclass
class LoginExpired(RecoverableError):
    """Cookie / session 失效——orchestrator 应重新注入或刷新登录；
    `retryable=False`（涉及手动交互）。"""
    retryable: bool = False


@dataclass
class RateLimited(RecoverableError):
    """站点限流——orchestrator 应 backoff 等待。"""
    reason: str = "rate_limited"


@dataclass
class SelectorBroken(AgentRuntimeError):
    """YAML / CSS 选择器失效——adapter 配置 bug，不属于临时恢复范畴。

    直接 fail pipeline，等人工修 adapter；不要让 driver/orchestrator 重试。
    """
    selector: str
    agent: str
