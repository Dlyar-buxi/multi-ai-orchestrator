"""网页脑登录态每日巡检（只读，不注入 cookie）。

跑法（项目根目录 D:\\diedai）：
    python -m multi_brain.health_check

做什么（2026-09-02 ChatGPT 拍板「定时深检 + 调度前轻检」的深检半边）：
- 复用 diedai import_cookies_batch 的 VERIFY_URLS / 分组配置，启动各 profile
  逐一访问站点首页，看「登录」标志是否可见，判定 AUTH_OK / AUTH_EXPIRED / UNKNOWN
- 结果写 multi_brain/data/runtime/brain_health.json（运行态，绝不写 brains.json）
- dispatcher 每次 run() 启动时读这份文件做熔断联动：AUTH_EXPIRED 的脑直接 OPEN，
  调度不再白烧它（直到巡检恢复或试探成功）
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
                      "viewport": {"width": 1200, "height": 700}}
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
                has_login = (
                    (await page.locator(f"text={login_text}").count() > 0)
                    or ("login" in page.url.lower())
                )
                status = "AUTH_EXPIRED" if has_login else "AUTH_OK"
                title = (await page.title()) or ""
                health[brain_id] = {"status": status, "checked_at": ts,
                                    "title": title[:70]}
                if has_login:
                    health[brain_id]["url"] = page.url[:120]
                mark = "[!]过期" if has_login else "[✓]"
                print(f"  {brain_id:10s} -> {mark} {title[:50]}")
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
    expired = [k for k, v in health.items() if v.get("status") == "AUTH_EXPIRED"]
    print(f"\n巡检完成 → {HEALTH_PATH}")
    print(f"AUTH_OK {sum(1 for v in health.values() if v.get('status') == 'AUTH_OK')} 站 / "
          f"AUTH_EXPIRED {len(expired)} 站 / "
          f"UNKNOWN {sum(1 for v in health.values() if v.get('status') == 'UNKNOWN')} 站")
    if expired:
        print(f"登录过期: {', '.join(expired)} —— 请重新导出这些站的 cookie 后 "
              f"跑 import_cookies_batch.py")
        sys.exit(1)


if __name__ == "__main__":
    main()
