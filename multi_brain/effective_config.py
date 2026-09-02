"""effective_config —— 把「静态配置 + 运行态状态」合成为可观测的最终行为。

【2026-09-03 踩坑后加 · ChatGPT Q3b-② 建议】
今天发现：claude/chatglm 的 yaml `url` 改成了根首页绕 CF，但 `pool.ensure_page`
的取址优先级是 `remembered_session > adapter.url`，`state/session_urls.json`
残留的历史深链把 yaml 改动整个盖掉 —— yaml 改对了、py 改对了、json 也"正确"，
但**三者合成后的 effective behavior 是错的**。grep 源码永远查不出这种 bug。

所以启动时把每个 adapter 的最终生效入口打出来，附带「来源是谁」，一眼可见
到底是谁覆盖了谁。这是"静态配置 vs 运行态状态"覆盖坑的通用防呆。

registry 入参兼容两种形态：
- `build_registry()` 返回的 dict（键=name，值=Adapter 对象）
- 以及任何有 `.names()` / `.get(name)` 的 Registry 对象
（测试里常用后者的最小 mock）。

用法：
    from effective_config import effective_config
    effective_config(registry, session_manager)        # 打印 + 返回 (rows, warnings)
    ok, warnings = doctor_effective_config(registry, session_manager)  # doctor 检查项
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

from browser.session import SessionManager

log = logging.getLogger("diedai.effective_config")


@dataclass
class EffectiveURL:
    agent: str
    url: str
    source: str          # "adapter.url" | "remembered_session"
    session_reuse: bool


def _iter_adapters(registry):
    """兼容 dict 与 Registry 对象两种形态。"""
    if hasattr(registry, "names"):
        for name in registry.names():
            try:
                yield name, registry.get(name)
            except Exception:
                continue
    else:  # 普通 dict
        for name, a in registry.items():
            yield name, a


def resolve(registry, sm: SessionManager) -> list[EffectiveURL]:
    """合成每个 adapter 的最终生效入口 URL 与来源。

    registry 里既有网页 Adapter（有 url / session_reuse），也有 GLMBrain /
    WorkBuddy 等对象（无 url，不进浏览器、不参与会话复用）——后者直接跳过。
    """
    rows: list[EffectiveURL] = []
    for name, a in _iter_adapters(registry):
        if not hasattr(a, "url") or not hasattr(a, "session_reuse"):
            continue  # 非网页脑（API / 执行端），无浏览器入口
        try:
            resume = sm.remembered_session(a) if sm else None
        except Exception:
            resume = None
        if resume:
            rows.append(EffectiveURL(name, resume, "remembered_session",
                                     bool(a.session_reuse)))
        else:
            rows.append(EffectiveURL(name, a.url, "adapter.url",
                                     bool(a.session_reuse)))
    return rows


def effective_config(registry, sm: SessionManager) -> tuple[list[EffectiveURL], list[str]]:
    """打印每个 adapter 的最终生效入口（含来源），返回 (rows, warnings)。"""
    rows = resolve(registry, sm)
    warnings: list[str] = []
    print("\n=== effective_config（最终生效入口 / 来源 / 复用开关）===")
    for r in rows:
        flag = "" if r.source == "adapter.url" else "  ⚠️"
        print(f"  {r.agent:10} url={r.url}")
        print(f"  {'':10}   source={r.source}  session_reuse={r.session_reuse}{flag}")
        # 覆盖告警——真正的 bug 签名是「开了复用，但运行态深链盖掉了 adapter.url」：
        #   session_reuse=true 且 remembered_session 返回了深链（≠ adapter.url）。
        # 这正是"yaml 改了却没生效"的那类坑（2026-09-03 claude/chatglm 首页改动被
        # session_urls.json 残留深链整个盖掉）。session_reuse=false 的站点走 adapter.url，
        # 不会进此分支，所以 claude/chatglm 这种已关复用的不会被误报。
        if r.source == "remembered_session" and r.session_reuse:
            try:
                adapter_url = r.url  # fallback
                for n, a in _iter_adapters(registry):
                    if n == r.agent:
                        adapter_url = a.url
                        break
            except Exception:
                adapter_url = r.url
            if r.url.rstrip("/") != adapter_url.rstrip("/"):
                msg = (f"{r.agent}: 运行态会话深链覆盖了 adapter.url "
                       f"（{r.url} ≠ {adapter_url}）——若你近期改过该站的 url 想绕 CF，"
                       f"这条深链会无声盖掉改动，需清掉 session_urls.json 对应记录或置 session_reuse=false")
                warnings.append(msg)
    if warnings:
        print("  ⚠️ WARNING:")
        for w in warnings:
            print(f"     - {w}")
    else:
        print("  ✓ 无覆盖冲突")
    print("=" * 52)
    return rows, warnings


def doctor_effective_config(registry, sm: SessionManager) -> tuple[bool, list[str]]:
    """doctor 检查项：effective_config 静态 OK 不代表行为 OK，这里专门查覆盖冲突。"""
    _, warnings = effective_config(registry, sm)
    return (len(warnings) == 0, warnings)
