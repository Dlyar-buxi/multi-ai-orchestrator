"""WebAgentDriver —— 按 ChatGPT P1 建议改造
核心改进：
  1. ask() 外层升级成**三层状态机恢复**（page reload → pool.revive_group → escalate profile rollback），
     不是简单 3 次 retry（ChatGPT P0 明确要求）；
  2. _send 加 **write→read-back 验证**：写入后立即读回 value/textContent，不一致用 Ctrl+A/Backspace 重写；
     （ChatGPT P1：textarea 用 input_value，tiptap contenteditable 用 innerText/textContent 匹配包含关系）
  3. tiptap（Claude/Edge 时代 ProseMirror）：
     click→Ctrl+A→Backspace→type→Enter 的四步保险（ChatGPT P1）
  4. 确保 _ensure_mode 后重新聚焦 + 发送失败清空输入框再写（ChatGPT P1）
  5. CF 检测命中 CloudflareChallenge 直接让 driver 把提示打印（pool.ensure_page 已处理）
"""
from __future__ import annotations

import asyncio
import re
import time

from playwright.async_api import Locator, Page, TimeoutError as PWTimeout

from agents.registry import Adapter
from browser.pool import BrowserPool, GroupBlocked
from browser.guard import detect_cloudflare
from browser import block_detector


class WebAgentDriver:
    def __init__(self, pool: BrowserPool, adapter: Adapter, settings: dict):
        self.pool = pool
        self.adapter = adapter
        b = settings["browser"]
        self.stability_ms = int(b.get("stability_ms", 2500))
        self.poll_ms = int(b.get("poll_interval_ms", 800))
        self.reply_timeout = int(b.get("reply_timeout", 300))

    # ---------- 对外主流程（ChatGPT P0 状态机恢复） ----------
    def _plan_mode(self, prompt: str) -> tuple[bool | None, int]:
        """动态模式规划（ChatGPT 第二轮建议·DeepSeek DeepThink 策略）：
        YAML 配了 mode_keywords → prompt 命中 = 开 + deepthink_timeout(900s)，
        未命中 = 关 + normal_timeout(300s)；没配 = 不动模式、用全局 reply_timeout。"""
        ad = self.adapter.__dict__
        kws = ad.get("mode_keywords") or []
        if not kws:
            return None, self.reply_timeout
        if any(k in prompt for k in kws):
            return True, int(ad.get("deepthink_timeout") or 900)
        return False, int(ad.get("normal_timeout") or self.reply_timeout)

    async def ask(self, prompt: str) -> str:
        """三层升级恢复（attempt 0-3）：正常 → page.reload → revive → revive escalate。
        每次发送前跑 BlockDetector（草稿 dialog 自动 Discard / 登录过期 / error page）；
        GroupBlocked（CF 冷却）不做无谓重试，直接上抛。"""
        self._desired_mode, self._reply_timeout_eff = self._plan_mode(prompt)
        self.pool.note_activity(self.adapter.group)  # 在途请求标记：HealthMonitor 活动期禁 revive
        if self._desired_mode is not None:
            print(f"[driver] {self.adapter.name} 动态模式: "
                  f"{'DeepThink ON' if self._desired_mode else 'DeepThink OFF'} "
                  f"(timeout={self._reply_timeout_eff}s)")
        last_err: Exception | None = None
        for attempt in range(4):
            try:
                page = await self.pool.ensure_page(self.adapter)
                # ChatGPT 第二轮第一优先：发送前阻塞检测（能自动处理的自动处理）
                blocker = await block_detector.handle(page, self.adapter)
                if blocker == "login_expired":
                    raise RuntimeError(f"[{self.adapter.name}] 登录过期（URL 命中 login_hints），需重新注入 cookie")
                if blocker == "site_verification":
                    raise RuntimeError(
                        f"[{self.adapter.name}] 站点滑块验证拦截（Access Verification）——"
                        f"需人工过滑块或更换入口 URL"
                    )
                if blocker == "error_page":
                    raise RuntimeError(f"[{self.adapter.name}] Error page（5xx/出错了），稍后重试")
                url_before = page.url or ""
                # 指纹锚点：必须等渲染稳定后再取，否则 hydration 刷出的历史消息会被当成新回复
                anchor = await self._stable_anchor(page)

                if attempt == 1:
                    # attempt1：尝试 reload 页面（轻量恢复：刷新 React 状态/清理残帧）
                    try:
                        await page.reload(timeout=30000)
                        await asyncio.sleep(2.5)
                        anchor = await self._stable_anchor(page)
                        url_before = page.url or ""
                    except Exception as e:
                        last_err = e
                        continue

                if attempt >= 2:
                    # attempt2+：升级到 pool.revive_group；attempt3 escalate=True（profile rollback）
                    try:
                        await self.pool.revive_group(self.adapter.group, escalate=(attempt >= 3))
                    except Exception as e:
                        last_err = e
                        continue
                    page = await self.pool.ensure_page(self.adapter)
                    anchor = await self._stable_anchor(page)
                    url_before = page.url or ""

                await self._send(page, prompt, anchor)
                jumped = False
                for _ in range(6):
                    await asyncio.sleep(0.5)
                    if (page.url or "") != url_before:
                        jumped = True
                        break
                if jumped:
                    anchor = {"count": 0, "text": ""}   # 跳到新会话页：页面上是空的
                await self._wait_reply(page, anchor)
                text = await self._extract(page)
                self.pool.remember_session(self.adapter, page.url)
                return text
            except GroupBlocked:
                raise  # CF 冷却期：重试无意义，快速失败
            except Exception as e:
                last_err = e
                print(f"[driver] {self.adapter.name} ask fail(attempt={attempt}/3): {type(e).__name__}: {str(e)[:120]}")
        assert last_err is not None
        raise last_err

    # ---------- 定位 ----------
    async def _locate(self, page: Page, selectors: list[str], timeout: int = 20000,
                      editable: bool = False) -> Locator:
        """ChatGPT 第二轮建议：候选过滤用 visible + editable + enabled 组合
        （不在 selector 字符串里加 :visible，保持 Playwright 扩展语法兼容性）。
        editable 只对输入框开启——发送按钮是 button，不是 editable。"""
        self.last_hit_selector = None
        deadline = time.time() + timeout / 1000
        while time.time() < deadline:
            for sel in selectors:
                loc = page.locator(sel).last
                try:
                    if not await loc.count():
                        continue
                    if not await loc.is_visible():
                        continue
                    if editable:
                        # 排除 aria-hidden 隐藏 fallback（如 chatgpt 的同名 fallback textarea）
                        try:
                            if await loc.get_attribute("aria-hidden") == "true":
                                continue
                        except Exception:
                            pass
                        if not await loc.is_editable():
                            continue
                    if not await loc.is_enabled():
                        continue
                    self.last_hit_selector = sel
                    return loc
                except PWTimeout:
                    continue
            await asyncio.sleep(0.3)
        raise RuntimeError(
            f"[{self.adapter.name}] 未找到元素，候选选择器全部失效: {selectors}"
        )

    async def _count_assistant_blocks(self, page: Page) -> int:
        try:
            loc = page.locator(self.adapter.assistant_selectors[0])
            return await loc.count()
        except PWTimeout:
            return 0

    # ---------- 回复锚点（指纹比对，替代纯 count 基线） ----------
    # 纯 count 基线在 React hydration 重挂载时会失效：SSR 先渲染 N 个节点、hydration 后
    # reconcile 变少 → 发送后的新块 count 永远追不上虚高 baseline → 假超时（ChatGPT 实测 ~50%）。
    # 锚点 = (块数, 末块非空文本)。判定"有新回复" = 末块文本与锚点不同，不再要求 count > baseline。
    async def _anchor(self, page: Page) -> dict:
        try:
            count = await self._count_assistant_blocks(page)
        except Exception:
            count = 0
        return {"count": count, "text": await self._last_nonempty_text(page)}

    async def _stable_anchor(self, page: Page, timeout: float = 12.0) -> dict:
        """等页面渲染稳定后再取锚点：连续两次采样（间隔 1.5s）完全一致才采用。
        必须在发送前调用——若 goto 返回后 hydration 未完成就取锚点，会取到空锚点，
        之后 hydration 刷出历史消息，历史消息会被误判成"新回复"。"""
        prev = await self._anchor(page)
        deadline = time.time() + timeout
        while time.time() < deadline:
            await asyncio.sleep(1.5)
            cur = await self._anchor(page)
            if cur["count"] == prev["count"] and cur["text"] == prev["text"]:
                return cur
            prev = cur
        return prev

    async def _streaming(self, page: Page) -> bool:
        """是否处于流式生成中（YAML streaming_hints 任一命中即真）。未配则恒 False。"""
        for sel in list(self.adapter.__dict__.get("streaming_hints") or []):
            try:
                if await page.locator(sel).count():
                    return True
            except Exception:
                continue
        return False

    NOISE_RE = re.compile(
        r"^(you are providing feedback|claude responded:|正在提供反馈|请提供反馈|复制|重新生成|收起|展开|"
        r"分享|点赞|点踩|举报|继续|换一个|换一批|今天 \d{1,2}:\d{2}|昨天 \d{1,2}:\d{2}|"
        r"\d{4}-\d{2}-\d{2})",
        re.IGNORECASE,
    )

    # 图标字体私有区字符（U+E000-U+F8FF）：整行兜底选择器会把操作栏图标当文本抓进来
    _PUA_RE = re.compile(r"[\ue000-\uf8ff]")
    # screen-reader 前缀：整行选择器会连同 sr-only 标签一起抓（实测 claude 行 = "Claude responded: 收到  收到"）。
    # 这类前缀要**剥离**，不能整块丢弃——否则 NOISE_RE 会把合法回复一并过滤掉。
    _SR_PREFIX_RE = re.compile(r"^\s*(Claude responded|Claude said|You said)\s*[:：]\s*", re.IGNORECASE)

    @classmethod
    def _clean(cls, raw: str) -> str:
        t = cls._PUA_RE.sub("", raw or "")
        t = cls._SR_PREFIX_RE.sub("", t)
        return t.strip()

    async def _last_nonempty_text(self, page: Page) -> str:
        blocks = page.locator(self.adapter.assistant_selectors[0])
        count = await blocks.count()
        for i in range(count - 1, max(-1, count - 15), -1):
            el = blocks.nth(i)
            try:
                if not await el.is_visible():
                    continue
                text = self._clean(await el.inner_text())
                if text and not self.NOISE_RE.match(text[:60]):
                    return text
            except PWTimeout:
                continue
        return ""

    # ---------- 模式切换（保持原有 _ensure_mode 逻辑，兼容旧/新 YAML） ----------
    async def _ensure_mode(self, page: Page, desired: bool | None = None):
        """desired=True 保证开 / False 保证关 / None 保持旧行为（未激活就点）。
        开关式（DeepSeek DeepThink 等 aria-pressed 按钮）支持开与关双向切换。"""
        ad = self.adapter.__dict__
        trigger = ad.get("mode_trigger")
        text = ad.get("mode_text")
        if trigger and text:
            await self._switch_dropdown_mode(page, trigger, text)
            return
        selectors = list(ad.get("mode_selectors") or [])
        if text and not selectors:
            selectors = [f"text={text}"]
        if not selectors:
            return
        for sel in selectors:
            loc = page.locator(sel)
            try:
                n = await loc.count()
            except PWTimeout:
                continue
            for i in range(min(n, 5)):
                el = loc.nth(i)
                try:
                    if not await el.is_visible():
                        continue
                    state = await el.evaluate(
                        """e => {
                            let x = e;
                            for (let d = 0; x && d < 4; d++, x = x.parentElement) {
                                const p = x.getAttribute('aria-pressed') ?? x.getAttribute('aria-checked');
                                if (p === 'true') return true;
                                if (p === 'false') return false;
                            }
                            return null;
                        }"""
                    )
                    if state is True:
                        if desired is False:  # 需要关但现在是开 → 点掉
                            await el.click()
                            await asyncio.sleep(0.6)
                        return
                    if state is False and desired is False:
                        return  # 需要关且已经是关
                    if state is True and desired is not False:
                        return
                    await el.click()
                    await asyncio.sleep(0.6)
                    return
                except PWTimeout:
                    continue

    async def _switch_dropdown_mode(self, page: Page, trigger: str, option: str):
        opt = page.locator(f"text={option}")
        try:
            n = await opt.count()
        except PWTimeout:
            return
        for i in range(min(n, 5)):
            try:
                if await opt.nth(i).is_visible():
                    return
            except PWTimeout:
                continue
        try:
            await page.locator(f"text={trigger}").first.click(timeout=5000)
            await asyncio.sleep(0.8)
        except PWTimeout:
            return
        try:
            n = await opt.count()
            for i in range(min(n, 5)):
                el = opt.nth(i)
                try:
                    if await el.is_visible():
                        await el.click()
                        await asyncio.sleep(0.6)
                        return
                except PWTimeout:
                    continue
        except PWTimeout:
            pass
        try:
            await page.keyboard.press("Escape")
        except Exception:
            pass

    # ---------- 聚焦 ----------
    async def _focus_input(self, page: Page, box: Locator):
        try:
            await box.click(timeout=8000)
        except PWTimeout:
            try:
                await box.focus()
            except Exception:
                pass

    # ---------- 读回：textarea=value, contenteditable=textContent+innerText 组合 ----------
    async def _read_back(self, page: Page, box: Locator) -> str:
        try:
            raw = await box.evaluate(
                """e => {
                    if (e.tagName === 'TEXTAREA' || e.tagName === 'INPUT') return (e.value ?? '').toString();
                    // contenteditable (tiptap / ProseMirror)
                    const t = (e.innerText ?? e.textContent ?? '').toString();
                    return t.replace(/\\u200b/g, '').replace(/\\u00a0/g, ' ');
                }"""
            )
            return (raw or "").strip()
        except Exception:
            return ""

    async def _clear_box(self, page: Page, box: Locator):
        """ChatGPT P1 建议 tiptap/ProseMirror 清空套路：Ctrl+A → Backspace。
        textarea 兼容使用同一套路。"""
        try:
            await self._focus_input(page, box)
            await asyncio.sleep(0.15)
            await page.keyboard.press("Control+A")
            await asyncio.sleep(0.15)
            await page.keyboard.press("Backspace")
            await asyncio.sleep(0.25)
        except Exception:
            pass

    async def _write_and_verify(self, page: Page, box: Locator, prompt: str) -> bool:
        """写入后读回；若不匹配则清掉重写。返回是否验证通过。
        对比规则：空白不敏感（ProseMirror 会把 \\n\\n 渲染为空格/单换行，innerText 读回后
        与原文逐字比必挂）——先把两边所有空白字符去掉再比相等/包含。"""
        ws = lambda s: "".join(str(s).split())
        want = ws(prompt)
        # 先确保焦点
        await self._focus_input(page, box)
        await asyncio.sleep(0.2)
        # insert_text：文本式写入，剪贴板通道，中文/换行/多段文本可靠
        try:
            await page.keyboard.insert_text(prompt)
        except Exception:
            # insert_text 在少数 input 不可用时退化 type
            await page.keyboard.type(prompt, delay=10)
        await asyncio.sleep(0.35)
        got = ws(await self._read_back(page, box))
        if want and (got == want or want in got):
            return True
        # 第一次不通过 → 清掉再重写一次（Ctrl+A/Backspace/重写）
        await self._clear_box(page, box)
        await asyncio.sleep(0.3)
        try:
            await page.keyboard.insert_text(prompt)
        except Exception:
            await page.keyboard.type(prompt, delay=10)
        await asyncio.sleep(0.35)
        got2 = ws(await self._read_back(page, box))
        return bool(want) and (got2 == want or want in got2)

    # ---------- 发送：write-read-back + 发送确认3判据 + 3次整段重试 ----------
    async def _send(self, page: Page, prompt: str, anchor: dict | None = None):
        # Claude tiptap / ChatGPT ProseMirror 等：等 contenteditable 真 ready
        init_fn = self.adapter.__dict__.get("ready_function")
        if init_fn:
            try:
                await page.wait_for_function(init_fn, timeout=15000)
            except Exception:
                pass

        box = await self._locate(page, self.adapter.input_selectors, editable=True)
        await self._focus_input(page, box)
        await self._ensure_mode(page, desired=getattr(self, "_desired_mode", None))
        await self._focus_input(page, box)  # 模式下拉 click 会抢走焦点

        if anchor is None:
            anchor = await self._anchor(page)
        anchor_count = int(anchor.get("count", 0))
        anchor_text = (anchor.get("text") or "").strip()
        url_before = page.url or ""

        for attempt in range(3):
            # 每次写入前必清残留（上次失败可能把乱码/半截文本留在框里）
            await self._clear_box(page, box)
            ok = await self._write_and_verify(page, box, prompt)
            if not ok:
                print(f"[driver] {self.adapter.name} send attempt={attempt+1}/3 写入后 read-back 未通过，重试")
                continue
            # 发送：按钮优先，enter 兜底
            try:
                btn = await self._locate(page, self.adapter.send_selectors, timeout=3000)
                try:
                    await btn.click(timeout=5000)
                except PWTimeout:
                    await page.keyboard.press(self.adapter.send_key)
            except RuntimeError:
                await page.keyboard.press(self.adapter.send_key)

            # 3 判据发送确认（原有的 3.5s 窗口）。
            # 第 3 判据改用指纹：块数涨 OR 末块文本变化（count>baseline 在 hydration 期同样不可靠）
            for _ in range(7):
                await asyncio.sleep(0.5)
                content = await self._read_back(page, box)
                if not content or (page.url or "") != url_before:
                    return
                try:
                    if await self._count_assistant_blocks(page) > anchor_count:
                        return
                except Exception:
                    pass
                txt = await self._last_nonempty_text(page)
                if txt and txt.strip() != anchor_text:
                    return
            print(f"[driver] {self.adapter.name} attempt={attempt+1}/3 发送未生效，重试")
        raise RuntimeError(f"[{self.adapter.name}] 消息发送失败（write-read-back + 发送确认 3 次重试全未通过）")

    # ---------- 等待回复 ----------
    async def _wait_reply(self, page: Page, anchor: dict):
        """等待新回复。判据（两条互补，都不依赖 count > baseline）：
          A. 流式站点（YAML 配了 streaming_hints）：hint 出现即生成开始 → 之后走文本稳定判定；
          B. 通用指纹：末块文本 != 锚点文本 → 视为新回复 → 连续 stability_ms 不变即完成。
        count 基线已废弃：SPA hydration 会重挂载 DOM，count 可能先虚高后回落，
        导致新块永远追不上 baseline（ChatGPT 假超时的根因）。"""
        timeout = getattr(self, "_reply_timeout_eff", None) or self.reply_timeout
        start = time.time()
        stable_deadline = self.stability_ms / 1000
        anchor_text = (anchor.get("text") or "").strip()
        has_stream = bool(self.adapter.__dict__.get("streaming_hints"))
        last_text, stable_since = "", None
        polls = 0
        while time.time() - start < timeout:
            polls += 1
            # 等回复也算组活动（DeepThink 可等 900s），期间 HealthMonitor 不复活本组
            if polls % 10 == 0:
                self.pool.note_activity(self.adapter.group)
            # ChatGPT 第二轮建议：等待中周期跑 BlockDetector（草稿 dialog 自动 Discard / 登录过期 / error page）
            if polls % 10 == 0:
                try:
                    blocker = await block_detector.handle(page, self.adapter)
                except Exception:
                    blocker = None
                if blocker in ("login_expired", "error_page"):
                    raise RuntimeError(f"[{self.adapter.name}] 等待回复时检测到阻塞: {blocker}")

            # A. 流式判据：生成中 → 清空锚点（后续任何非空文本都算新回复）并重置稳定计时
            if has_stream and await self._streaming(page):
                anchor_text = ""
                last_text, stable_since = "", None
                await asyncio.sleep(self.poll_ms / 1000)
                continue

            # B. 指纹判据
            text = await self._last_nonempty_text(page)
            if text and text != anchor_text:
                if text == last_text:
                    if stable_since and time.time() - stable_since >= stable_deadline:
                        return
                else:
                    stable_since = time.time()
                    last_text = text
            await asyncio.sleep(self.poll_ms / 1000)
        raise TimeoutError(f"[{self.adapter.name}] 等待回复超时({timeout}s)")

    # ---------- 抽取 ----------
    async def _extract(self, page: Page) -> str:
        text = await self._last_nonempty_text(page)
        if not text:
            raise RuntimeError(f"[{self.adapter.name}] 页面上没有可抽取的回复")
        return text
