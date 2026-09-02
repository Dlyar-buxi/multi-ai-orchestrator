"""网页脑登录态每日巡检（只读，不注入 cookie）。

跑法（项目根目录 D:\\diedai）：
    python -m multi_brain.health_check

做什么（2026-09-02 ChatGPT 拍板「定时深检 + 调度前轻检」的深检半边）：
- 复用 diedai import_cookies_batch 的 VERIFY_URLS / 分组配置，启动各 profile
  逐一访问站点首页，判定 AUTH_OK / AUTH_EXPIRED / AUTH_CHALLENGE / UNKNOWN
- 结果写 multi_brain/data/runtime/brain_health.json（运行态，绝不写 brains.json）
- dispatcher 每次 run() 启动时读这份文件做熔断联动：AUTH_EXPIRED / AUTH_CHALLENGE 的脑
  直接 OPEN，调度不再白烧它（直到巡检恢复或试探成功）

三态说明（2026-09-03 修正，见 ISSUES.md「巡检 CF 假绿」）：
- AUTH_EXPIRED：看到登录按钮/URL 带 login —— 脑的凭证失效，用户重导 cookie 才能恢复
- AUTH_CHALLENGE：卡在 Cloudflare / 滑块验证页 —— 环境阻塞，需人工过验证或等风控解除
- AUTH_OK：以上都不是
**为什么必须分开**：CF 挑战页既没有登录按钮、URL 也不带 login，旧判据会把它算成
AUTH_OK（实测 claude 的 title="Just a moment..." 却被判健康），比不巡检更危险——
调度会继续挑它、每次真实提问才撞 LoginExpired，白烧一整轮。
- 有任一 AUTH_EXPIRED → 退出码 1（供定时任务告警）

触发：WorkBuddy 每日自动化 / 手动。不做常驻 daemon，不做每次调度前全量巡检。
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import datetime, timezone, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from import_cookies_batch import VERIFY_URLS, SITE_TO_GROUP, load_settings  # noqa: E402

try:  # 复用 diedai 成熟的 5 组合 CF 检测，不另写一套判据
    from browser.guard import detect_cloudflare
except Exception:  # 巡检不能因为 import 失败整个挂掉
    detect_cloudflare = None

# guard 不可用时的最小降级判据（标题级，够用且不误伤）
_FALLBACK_CF_TITLE = ("just a moment", "稍等", "验证你是真人", "verify you are human")

# 关掉 Firefox 崩溃/会话恢复。与 browser/pool.py 的 NO_SESSION_RESTORE_PREFS 同源：
# profile 带 recovery.jsonlz4 时 Firefox 会去恢复崩溃前的标签页（含卡 CF 的站点），
# 启动握手 180s 都完不成 → 巡检全体 UNKNOWN。登录态靠 cookies，不受影响。
# 这里不 import pool（避免把巡检绑死在 diedai 核心依赖上），两份常量需同步。
NO_SESSION_RESTORE_PREFS = {
    "browser.sessionstore.resume_from_crash": False,
    "browser.sessionstore.max_resumed_crashes": 0,
    "browser.startup.page": 0,
    "browser.startup.homepage": "about:blank",
}

HEALTH_DIR = os.path.join(ROOT, "multi_brain", "data", "runtime")
HEALTH_PATH = os.path.join(HEALTH_DIR, "brain_health.json")

# VERIFY_URLS 的域名键 → multi_brain 的 brain_id
DOMAIN_TO_BRAIN = {
    "chatglm.cn": "chatglm",
    "kimi.com": "kimi",
    "yuanbao.tencent.com": "yuanbao",
    "deepseek.com": "deepseek",
    "doubao.com": "doubao",
    "qianwen.com": "qwen",
    "claude.ai": "claude",
    "chatgpt.com": "chatgpt",
}

TZ8 = timezone(timedelta(hours=8))


async def _challenge_reason(page, title: str) -> str | None:
    """卡在人机验证页？返回原因，否则 None。"""
    if detect_cloudflare is not None:
        try:
            return await detect_cloudflare(page)
        except Exception as e:
            print(f"     (CF 检测异常，降级标题判据: {type(e).__name__})")
    t = (title or "").lower()
    return next((f"标题命中验证页: {title[:60]}" for w in _FALLBACK_CF_TITLE if w in t), None)


async def check_all() -> dict:
    settings = load_settings()
    b = settings["browser"]
    groups_cfg = b.get("groups", {})
    # 本次巡检涉及哪些 group
    groups_needed = {SITE_TO_GROUP.get(site, "normal") for site in VERIFY_URLS}
    from playwright.async_api import async_playwright
    pw = await async_playwright().start()
    contexts: dict = {}
    health: dict = {}
    try:
        for gname in sorted(groups_needed):
            gcfg = groups_cfg.get(gname)
            if not gcfg:
                continue
            profile = os.path.abspath(os.path.join(ROOT, gcfg["profile"]))
            if not os.path.isdir(profile):
                print(f"[skip] group={gname} profile 不存在: {profile}")
                continue
            launcher = pw.firefox
            kwargs = {"headless": b.get("headless", False),
                      "viewport": {"width": 1200, "height": 700},
                      "firefox_user_prefs": dict(NO_SESSION_RESTORE_PREFS)}
            if gcfg.get("proxy"):
                kwargs["proxy"] = {"server": gcfg["proxy"]}
            if gcfg.get("user_agent"):
                kwargs["user_agent"] = gcfg["user_agent"]
            try:
                contexts[gname] = await launcher.launch_persistent_context(profile, **kwargs)
                print(f"[✓] group={gname} 启动 OK")
            except Exception as e:
                print(f"[✗] group={gname} 启动失败: {type(e).__name__}: {str(e)[:100]}")

        for site, (url, login_text) in sorted(VERIFY_URLS.items()):
            brain_id = DOMAIN_TO_BRAIN.get(site, site)
            g = SITE_TO_GROUP.get(site, "normal")
            ts = datetime.now(TZ8).isoformat(timespec="seconds")
            if g not in contexts:
                health[brain_id] = {"status": "UNKNOWN", "checked_at": ts,
                                    "reason": f"group={g} 未启动"}
                print(f"  {brain_id:10s} -> [?] group 未启动")
                continue
            try:
                page = await contexts[g].new_page()
                await page.goto(url, wait_until="domcontentloaded", timeout=60000)
                await asyncio.sleep(7)
                title = (await page.title()) or ""
                # 判据顺序要紧：先看验证页，再看登录标志。
                # CF 挑战页没有登录按钮、URL 也不带 login，放后面会被算成健康。
                cf_reason = await _challenge_reason(page, title)
                has_login = (
                    (await page.locator(f"text={login_text}").count() > 0)
                    or ("login" in page.url.lower())
                )
                if cf_reason:
                    status, mark = "AUTH_CHALLENGE", "[⚠]验证页"
                elif has_login:
                    status, mark = "AUTH_EXPIRED", "[!]过期"
                else:
                    status, mark = "AUTH_OK", "[✓]"
                rec = {"status": status, "checked_at": ts, "title": title[:70]}
                if cf_reason:
                    rec["reason"] = cf_reason[:120]
                if has_login:
                    rec["url"] = page.url[:120]
                health[brain_id] = rec
                print(f"  {brain_id:10s} -> {mark} {title[:50]}"
                      + (f"  ({cf_reason[:40]})" if cf_reason else ""))
                await page.close()
            except Exception as e:
                health[brain_id] = {"status": "UNKNOWN", "checked_at": ts,
                                    "reason": f"{type(e).__name__}: {str(e)[:80]}"}
                print(f"  {brain_id:10s} -> [✗] 检查失败: {type(e).__name__}")
    finally:
        for ctx in contexts.values():
            try:
                await ctx.close()
            except Exception:
                pass
        await pw.stop()
    return health


def main():
    health = asyncio.run(check_all())
    os.makedirs(HEALTH_DIR, exist_ok=True)
    with open(HEALTH_PATH, "w", encoding="utf-8") as f:
        json.dump(health, f, ensure_ascii=False, indent=2)
    st = lambda s: [k for k, v in health.items() if v.get("status") == s]  # noqa: E731
    expired, challenged = st("AUTH_EXPIRED"), st("AUTH_CHALLENGE")
    print(f"\n巡检完成 → {HEALTH_PATH}")
    print(f"AUTH_OK {len(st('AUTH_OK'))} 站 / "
          f"AUTH_EXPIRED {len(expired)} 站 / "
          f"AUTH_CHALLENGE {len(challenged)} 站 / "
          f"UNKNOWN {len(st('UNKNOWN'))} 站")
    if expired:
        print(f"登录过期: {', '.join(expired)} —— 请重新导出这些站的 cookie 后 "
              f"跑 import_cookies_batch.py")
    if challenged:
        print(f"卡人机验证: {', '.join(challenged)} —— 需在浏览器里手工过一次验证 "
              f"（CF 是环境阻塞，不是 cookie 问题，重导 cookie 无效）")
    if expired or challenged:
        sys.exit(1)


if __name__ == "__main__":
    main()
