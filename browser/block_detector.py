"""BlockDetector —— 通用网页阻塞检测器（ChatGPT 第二轮建议·第一优先）

统一处理「页面状态变化导致任务永远等待」的隐藏失败源：
  1. Cloudflare 挑战        → 交给 pool._check_cf 的等待/冷却机制（这里只识别）
  2. 登录过期（login_hints） → 识别（无法自动修，调用方走 cookie 重注入/报错）
  3. Claude 草稿 dialog      → 【自动 Discard】——任务系统里 draft 无价值（ChatGPT 明确策略）
  4. Error page（5xx/出错了） → 识别
  5. Cookie/CN 提示条        → 只在遮挡输入框时点关闭（保守：不做）

driver.ask 在进入发送前和等待回复中周期调用 handle()。
"""
from __future__ import annotations

import re

from agents.registry import Adapter

_DISCARD_BTN_RE = re.compile(r"discard|放弃|丢弃|不保存", re.IGNORECASE)
_DRAFT_TEXT_RE = re.compile(r"unsent|未发送的|草稿", re.IGNORECASE)
_ERROR_TITLE_RE = re.compile(r"50[23]|error|出错了|服务(?:暂时)?不可用", re.IGNORECASE)
_ERROR_TEXT_RE = re.compile(
    r"Something went wrong|Access denied|服务暂时不可用|页面不存在| Internal Server Error",
    re.IGNORECASE,
)
# 站点自带滑块人机验证（如智谱 chatglm 的 Access Verification，非 Cloudflare）
_SITE_VERIFY_TITLE_RE = re.compile(r"verification", re.IGNORECASE)
_SITE_VERIFY_TEXT_RE = re.compile(
    r"slide to verify|slide to complete|请(?:拖动|滑动)滑块|完成(?:滑块)?验证|Verification failed",
    re.IGNORECASE,
)


def _url_hit(adapter: Adapter, url: str) -> str | None:
    hints = adapter.__dict__.get("login_hints") or []
    for h in hints:
        if h and h.lower() in (url or "").lower():
            return h
    return None


async def handle(page, adapter: Adapter) -> str | None:
    """自动处理能处理的阻塞（草稿 dialog），返回 None=页面干净可用；
    返回字符串=存在无法自动处理的阻塞（cloudflare / login_expired / error_page）。"""
    # 1) 登录过期（最便宜：只看 URL）
    try:
        hit = _url_hit(adapter, page.url or "")
    except Exception:
        hit = None
    if hit:
        return "login_expired"

    # 2) 草稿 dialog：页面出现 unsent 文案 + Discard 按钮 → 自动点 Discard
    try:
        btn = page.locator("button", has_text=_DISCARD_BTN_RE).last
        if await btn.count():
            try:
                visible = await btn.is_visible()
            except Exception:
                visible = False
            if visible:
                body_txt = ""
                try:
                    body_txt = (await page.locator("body").inner_text(timeout=2000))[:3000]
                except Exception:
                    pass
                # 有 unsent/草稿 文案，或就是 Claude 站（其 discard 按钮只在 dialog 里出现）才点
                if _DRAFT_TEXT_RE.search(body_txt or "") or adapter.name == "claude":
                    try:
                        await btn.click(timeout=3000)
                        print(f"[blocker] {adapter.name} 检测到草稿 dialog，已自动 Discard")
                        await page.wait_for_timeout(800)
                        return None
                    except Exception:
                        pass
    except Exception:
        pass

    # 3) 站点自带滑块验证（title=Verification / 正文 slide to verify）
    try:
        title = await page.title()
        if title and _SITE_VERIFY_TITLE_RE.search(title):
            body_txt = ""
            try:
                body_txt = (await page.locator("body").inner_text(timeout=2000))[:2000]
            except Exception:
                pass
            if _SITE_VERIFY_TEXT_RE.search(body_txt or ""):
                return "site_verification"
    except Exception:
        pass

    # 4) Error page
    try:
        title = await page.title()
        if title and _ERROR_TITLE_RE.search(title):
            return "error_page"
    except Exception:
        title = ""
    try:
        body_txt = (await page.locator("body").inner_text(timeout=2000))[:2000]
        if _ERROR_TEXT_RE.search(body_txt or ""):
            return "error_page"
    except Exception:
        pass

    # 4) CF（复用 guard 的五组合；这里只识别报告，等待/冷却由 pool._check_cf 负责）
    from .guard import detect_cloudflare
    try:
        cf = await detect_cloudflare(page)
    except Exception:
        cf = None
    if cf:
        return "cloudflare"
    return None
