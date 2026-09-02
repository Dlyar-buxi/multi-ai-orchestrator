"""SessionManager —— 站点会话复用 + 按 turns/chars 自动轮换。

替代原来纯 `uses` 计数（config 里上限曾设 10000，几乎从不触发）：
长期复用同一会话会累积 DOM nodes / React state / 缓存，导致页面变慢、
且历史消息越多抽取越容易污染。ChatGPT 第9轮优先级 b（part3 问题 8）建议改为
`max_turns` / `max_chars` 双阈值，任一超限即 rotate 开新会话。

设计要点：
- 状态持久化在 state/session_urls.json（gitignore，跨进程保留），字段：
  ``{agent: {url, turns, chars}}``（旧 ``{url, uses}`` 兼容：读不到 turns/chars 视为 0）。
- ``chars`` 按每次成功回复的字符数增量累加，作为"上下文膨胀"的估算代理
  （我们侧只持有回复文本，prompt 通常远小于累计回复，故以回复长度为代理足够）。
- rotate 只负责"返回 None 让 ensure_page 开新会话"，真正的 close + new_page + goto
  在 pool.ensure_page 里完成（不在此处碰 Playwright 对象）。
- on_rotate 回调用于 observability 埋点，便于统计"哪个站点最容易触顶轮换"。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Callable, Optional

from agents.registry import Adapter

STATE_PATH = str((Path(__file__).resolve().parent.parent / "state" / "session_urls.json"))

# 这些 URL 模式才是"可复用/可记忆的真实会话页"，首页/登录页不记。
_CHAT_URL_MARKERS = ("/chat", "/c/", "/a/chat")


def is_chat_url(url: str) -> bool:
    return any(m in (url or "") for m in _CHAT_URL_MARKERS)


class SessionManager:
    def __init__(
        self,
        *,
        enabled: bool,
        max_turns: int,
        max_chars: int,
        state_path: str = STATE_PATH,
        on_rotate: Optional[Callable[[str, str], None]] = None,
    ):
        self.enabled = enabled
        self.max_turns = max_turns
        self.max_chars = max_chars
        self.state_path = state_path
        self.on_rotate = on_rotate
        self._sessions = self._load()

    # ---------- 持久化 ----------
    def _load(self) -> dict:
        try:
            with open(self.state_path, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, json.JSONDecodeError):
            return {}

    def _save(self):
        os.makedirs(os.path.dirname(self.state_path), exist_ok=True)
        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump(self._sessions, f, ensure_ascii=False, indent=2)

    # ---------- 查询 ----------
    def remembered_session(self, adapter: Adapter) -> Optional[str]:
        """返回要复用的会话 URL；若已触顶需轮换则清除记录并返回 None（调用方开新会话）。"""
        if not self.enabled:
            return None
        # CF 高危站点（session_reuse: false）永不复用深链：ensure_page 的优先级是
        # remembered_session > adapter.url，一旦这里返回深链，yaml 里绕 CF 的根首页
        # 就被整个盖掉。详见 agents/registry.py Adapter.session_reuse。
        if not getattr(adapter, "session_reuse", True):
            return None
        rec = self._sessions.get(adapter.name)
        if not rec or "url" not in rec:
            return None
        if self._should_rotate(rec):
            reason = self._rotate_reason(rec)
            self._sessions.pop(adapter.name, None)
            self._save()
            if self.on_rotate:
                try:
                    self.on_rotate(adapter.name, reason)
                except Exception:
                    pass
            return None
        return rec["url"]

    def _should_rotate(self, rec: dict) -> bool:
        return rec.get("turns", 0) >= self.max_turns or rec.get("chars", 0) >= self.max_chars

    def _rotate_reason(self, rec: dict) -> str:
        parts = []
        if rec.get("turns", 0) >= self.max_turns:
            parts.append(f"turns={rec.get('turns', 0)}>={self.max_turns}")
        if rec.get("chars", 0) >= self.max_chars:
            parts.append(f"chars={rec.get('chars', 0)}>={self.max_chars}")
        return "rotate: " + ", ".join(parts)

    # ---------- 写回 ----------
    def remember_session(self, adapter: Adapter, url: str, *, reply_chars: int = 0):
        """一轮成功回复后写回：更新 url、turns+1、chars+reply_chars。"""
        if not self.enabled or not is_chat_url(url):
            return
        # 写侧同样要挡：只删 session_urls.json 里的深链只能顶一轮，
        # 下次成功回复后又会把深链写回来，下轮再撞 CF。必须读写两侧一起关。
        if not getattr(adapter, "session_reuse", True):
            return
        rec = self._sessions.get(adapter.name, {})
        rec["url"] = url
        rec["turns"] = rec.get("turns", 0) + 1
        rec["chars"] = rec.get("chars", 0) + max(0, int(reply_chars))
        self._sessions[adapter.name] = rec
        self._save()

    def forget(self):
        self._sessions = {}
        self._save()

    # ---------- 诊断 ----------
    def peek(self, adapter: Adapter) -> Optional[dict]:
        """只读查看当前会话记录（测试/运维用）。"""
        return self._sessions.get(adapter.name)
