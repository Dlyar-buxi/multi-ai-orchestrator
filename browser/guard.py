"""Guard：页面健康探针（ChatGPT P0）+ Cloudflare 5 组合检测（ChatGPT P1）

对外 API：
    HealthMonitor(pool, interval_sec=30)
        启动一个 asyncio 后台任务：每 30s 对每个 group 拿一个探针 tab → 调 evaluate("document.title")。
        连续 2 次失败 → 调用 pool.revive_group(group, escalate=True) 走状态机。

    detect_cloudflare(page) -> str | None
        返回命中的原因说明（CF iframe / turnstile / 关键词 / Just a moment title / challenge url），
        没命中返回 None。driver/ensure_page 在任何跳转后都要调一次，
        命中则抛 CloudflareChallenge（上层可以停住请你手动过滑块）。

    process_alive(pid) -> bool  （psutil 包装，ChatGPT P0 Firefox 进程级监控）
"""
from __future__ import annotations

import asyncio
import re
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .pool import BrowserPool

try:
    import psutil  # type: ignore
    _HAS_PSUTIL = True
except Exception:  # pragma: no cover
    _HAS_PSUTIL = False


# ---------- Cloudflare ----------
_CF_IFRAME_RE = re.compile(r"<iframe[^>]+src=[\"'](https?:)?//[^\"']*(challenges\.cloudflare\.com|turnstile)[^\"']*[\"']",
                           re.IGNORECASE)
_CF_WORDS = (
    "Verify you are human",
    "Checking your browser",
    "Security verification",
    "Access denied",
    "请完成验证以继续",
    "安全验证",
    "需要验证您是真人",
)
_CF_TITLE = ("Just a moment", "稍等", "验证你是真人")
_CF_URL_HINT = ("/challenge", "/cdn-cgi/", "challenges.cloudflare")


class CloudflareChallenge(RuntimeError):
    """检测到 Cloudflare 人机验证后抛出。上层可暂停并打印提示。"""


async def detect_cloudflare(page) -> str | None:
    """ChatGPT P1 建议的 5 种组合检测。返回命中说明；None=未命中。
    关键词/iframe 只看【可见渲染层】，避免把内嵌 JS 源码里的字符串当挑战（实测 chatgpt.com
    的 inline script 里有 'Security verification' 字样，raw HTML 全文匹配会永久误报）。"""
    # 5. URL（先做，最便宜）
    try:
        u = page.url or ""
    except Exception:
        u = ""
    if any(h in u for h in _CF_URL_HINT):
        return f"URL 命中 CF: {u[:80]}"

    # 4. title
    try:
        title = await page.title()
    except Exception:
        title = ""
    if title and any(t.lower() in title.lower() for t in _CF_TITLE):
        return f"标题命中 CF: {title[:80]}"

    # 1+2: 挑战 iframe —— 必须是【可见且 ≥150x150】的挂件（隐藏 turnstile 是登录流程的正常组件）
    try:
        frames = page.locator(
            "iframe[src*='challenges.cloudflare.com'], iframe[src*='turnstile']")
        n = await frames.count()
        for i in range(min(n, 5)):
            try:
                box = await frames.nth(i).bounding_box()
                if box and box.get("width", 0) >= 150 and box.get("height", 0) >= 150:
                    return "命中可见 CF 挑战 iframe (challenges.cloudflare / turnstile)"
            except Exception:
                continue
    except Exception:
        pass

    # 3. 关键词：只看 body 可见文本（inner_text），且大小写不敏感
    try:
        body_text = (await page.locator("body").inner_text(timeout=3000))[:6000].lower()
    except Exception:
        body_text = ""
    if body_text:
        for w in _CF_WORDS:
            if w.lower() in body_text:
                return f"命中 CF 可见关键词: {w}"
    return None


# ---------- 进程级健康 ----------
def process_alive(pid: int | None) -> bool:
    """ChatGPT P0：psutil 检查 pid 存活+非 dead。无 psutil 时退化成 True（兼容）。"""
    if not pid:
        return False
    if not _HAS_PSUTIL:
        return True
    try:
        p = psutil.Process(pid)
        if not p.is_running():
            return False
        st = p.status()
        # psutil.STATUS_DEAD 在少数平台不暴露，直接按字符串比较
        if st in ("dead", "zombie", "stop") or str(st).lower() in ("dead", "zombie"):
            return False
        return True
    except Exception:
        return False


# ---------- 健康探针后台任务 ----------
class HealthMonitor:
    """每 interval_sec 对每个 group 做一次轻量健康检查。
    pool.start() 之后调 monitor.start()，pool.stop() 之前调 monitor.stop()。"""

    def __init__(self, pool: "BrowserPool", interval_sec: float = 30):
        self.pool = pool
        self.interval = max(10.0, float(interval_sec))
        self._task: asyncio.Task | None = None
        # group → 连续失败计数（连续 2 次才 escalate，防偶发网络抖动误杀）
        self._fails: dict[str, int] = {}

    # 单组探针：**只读探测，绝不 new_page/set content/导航任何页面**——
    # 之前每次 new_page 都会在窗口里多一个空白 New Tab，还会在 Firefox 刚启动时
    # 撞 delayedStartupPromise 假阴性，且会误杀 driver 正在用的健康实例。
    # 现在只对任意一个已有页面 evaluate title。
    async def _probe_group(self, group: str) -> bool:
        ctx = self.pool.contexts.get(group)
        if ctx is None:
            return False
        # 进程级检查：只在记录了 PID 且确实死了才判失败（拿不到 PID 不致命，跳过）
        pid = self.pool.group_pids.get(group) if hasattr(self.pool, "group_pids") else None
        if pid and not process_alive(pid):
            return False
        try:
            # 如果 driver 最近在该组活动（在途请求），主动跳过探针，绝不误杀
            if hasattr(self.pool, "group_busy") and self.pool.group_busy(group):
                return True
            page = None
            for p in ctx.pages:
                if not p.is_closed():
                    page = p
                    break
            if page is None:
                return False
            await asyncio.wait_for(page.evaluate("() => document.title"), timeout=5)
            return True
        except Exception:
            return False

    async def _loop(self):
        # revive 冷却：同组 180s 内只允许复活一次，防误判风暴连环杀实例
        min_revive_gap = 180.0
        last_revive: dict[str, float] = {}
        while True:
            await asyncio.sleep(self.interval)
            for group in list(self.pool.contexts.keys()):
                ok = await self._probe_group(group)
                if ok:
                    self._fails[group] = 0
                    continue
                cnt = self._fails.get(group, 0) + 1
                self._fails[group] = cnt
                print(f"[guard] group={group} 健康探针失败（连续{cnt}次）")
                if cnt >= 2:
                    self._fails[group] = 0
                    if time.time() - last_revive.get(group, 0) < min_revive_gap:
                        print(f"[guard] group={group} 处于复活冷却期，跳过本次")
                        continue
                    last_revive[group] = time.time()
                    try:
                        # force=True：HealthMonitor 连续探针失败 = 整组确实无响应，
                        # 这是**唯一**有资格无视连坐保护的调用方。
                        # （driver 的 escalate 只代表"这一家自己没救回来"，不许连坐。）
                        await self.pool.revive_group(group, escalate=True, force=True)
                    except Exception as e:
                        print(f"[guard] group={group} 复活失败: {type(e).__name__}: {e}")

    def start(self):
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop())

    async def stop(self):
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
