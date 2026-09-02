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
# 顶层 import，不用函数体内 inline import —— inline import 在模块加载时不执行，
# `import browser.driver` 烟测会假通过（2026-08-31 TargetClosedError 事故）
from core.models import ReplyState
# 结构完整性校验（第 2 轮全员咨询：判"说完了"不能只看 DOM 稳定）
from core.reply_validator import structural_complete
# 统一结构化事件日志（ChatGPT 第5轮 Q4 插队项）：qwen 超时路径 emit
from core.observability import emit as obs_emit
# 顶层 import，不要写成函数体内 inline import ——
# 【踩坑】inline import 在模块加载时不执行，py_compile / import 都是假绿，
# 只有真正跑到那行才会暴露 ImportError。
from browser.mdextract import extract_markdown_safe


# ---------- Q1-④ 输入框定位评分器常量（ChatGPT 第6轮建议） ----------
# 历史消息树选择器：命中即排除候选（负向证据，非硬门槛）。
HISTORY_SELECTORS = (
    "[data-message-id]",
    ".message",
    "[role='article']",
)

# 明显属于输入/编辑区域的语义信号，只用于加分，不作为硬依赖。
COMPOSER_HINTS = (
    "[data-testid*='composer']",
    "[class*='composer']",
    "[class*='prompt']",
    "[class*='input']",
    "[class*='editor']",
    "[contenteditable='true']",
)

# 规范化的可编辑元素选择器集合（参考用；硬性可编辑判定仍走 _truly_editable）。
EDITABLE_SELECTOR = (
    "textarea, "
    "input:not([type='hidden']), "
    "[contenteditable='true']"
)


class SendAckTimeout(Exception):
    """Q3 ①：发送后 15s 内未能确认 send-ack（输入框清空 + 新 assistant 容器出现）。

    语义是「提交可能已成功但 DOM 未确认」。上层**不应**自动重发同一 prompt——
    重发会造成重复提问，比 300s 超时更严重（ChatGPT 第7轮明确警告）。
    """


class NewContainerTimeout(Exception):
    """Q3 ②：发送成功后 30s 内 assistant 新容器（count N→N+1）未出现。

    同样不应自动重发——消息很可能已经提交，只是新容器没渲染出来。
    """


def looks_complete(text: str) -> bool:
    """E1 弱负信号（R10 #1②）：文本是否「明显未完成 / 被截断」。

    只查廉价、明显的中断标记（不替代 structural_complete 的围栏/表格校验）：
      - 以 `:` / `：` / `-` / `•` / `*` / `>` / `…` 结尾 → 大概率还在写（半截列表/标题/引用）；
      - 末尾出现奇数个 ```（未闭合代码围栏）→ 截断。
    返回 True = 看起来不完整（继续等），False = 无明显截断。
    """
    if not text:
        return False
    s = text.rstrip()
    if len(s) < 4:
        return False
    if s[-1] in ":-：•*>…":
        return True
    if s.count("```") % 2 == 1:
        return True
    return False


class WebAgentDriver:
    def __init__(self, pool: BrowserPool, adapter: Adapter, settings: dict):
        self.pool = pool
        self.adapter = adapter
        b = settings["browser"]
        self.stability_ms = int(b.get("stability_ms", 2500))
        self.poll_ms = int(b.get("poll_interval_ms", 800))
        self.reply_timeout = int(b.get("reply_timeout", 300))
        self.last_reply_state = None     # 末次结束判定的评分详情，便于排查误判
        self._wait_profile = None        # R10 #1③：调用方可设 "normal"(2500ms) / "long"(策略默认)；默认 None=保守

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
        GroupBlocked（CF 冷却）不做无谓重试，直接上抛。

        【错误分类】（chatgpt 明早优先级 1，2026-08-31 落地）
        - 明确可分类的（PWTargetClosed / block_detector 命中 / 4 次自救后按 string match）
          以 core.errors.RecoverableError 子类抛出；orchestrator 看到 RecoverableError 可
          按错误类型路由到 revive_group / wait_proxy / pause_human / refresh_login。
        - 未分类的 Exception 原样 raise——**不**包装（吞代码 bug 是大忌，参见 chatgpt ⚠️ 坑 1）。
        - 内层 4 次自救（reload / revive_group / escalate）只覆盖"瞬时抖动"，
          决定性恢复留给 orchestrator（参考 chatgpt part3 明早优先级 1）。
        """
        # 【踩坑 2026-08-31】TargetClosedError 不在 playwright.async_api 的公开导出里
        # （那里只有 Error / TimeoutError / WebError），实际定义在内部模块
        # playwright._impl._errors。照 chatgpt 示例写 `from playwright.async_api import
        # TargetClosedError` 会 ImportError。
        # 更坑的是：这是函数体内 inline import，模块加载时不执行，所以 `import browser.driver`
        # 烟测会假通过——必须跑真实 e2e 调用链才能暴露。
        from playwright._impl._errors import TargetClosedError as PWTargetClosed
        from core.errors import (
            AgentRuntimeError,
            CloudflareChallenge,
            LoginExpired,
            ProxyDownError,
            TargetClosedError,
        )

        self._desired_mode, self._reply_timeout_eff = self._plan_mode(prompt)
        self.pool.note_activity(self.adapter.group)  # 在途请求标记：HealthMonitor 活动期禁 revive
        if self._desired_mode is not None:
            print(f"[driver] {self.adapter.name} 动态模式: "
                  f"{'DeepThink ON' if self._desired_mode else 'DeepThink OFF'} "
                  f"(timeout={self._reply_timeout_eff}s)")
        name, group = self.adapter.name, self.adapter.group
        last_err: Exception | None = None
        for attempt in range(4):
            try:
                page = await self.pool.ensure_page(self.adapter)
                # ChatGPT 第二轮第一优先：发送前阻塞检测（能自动处理的自动处理）
                blocker = await block_detector.handle(page, self.adapter)
                if blocker == "login_expired":
                    raise LoginExpired(
                        message=f"[{name}] 登录过期（block_detector 命中）",
                        agent=name, group=group,
                    )
                if blocker == "site_verification":
                    raise CloudflareChallenge(
                        message=f"[{name}] 站点滑块验证拦截（Access Verification）",
                        agent=name, group=group,
                    )
                if blocker == "error_page":
                    # 暂不归类为 RecoverableError——语义是"服务端 5xx"还是"adapter 适配失败"
                    # 都不一定可恢复（取决于站点稳定性），先当未分类走 4 次自救兜底
                    raise RuntimeError(f"[{name}] Error page（5xx/出错了），稍后重试")
                url_before = page.url or ""
                # 指纹锚点：必须等渲染稳定后再取，否则 hydration 刷出的历史消息会被当成新回复
                anchor = await self._stable_anchor(page)
                anchor["message_ids"] = await self._message_ids(page)

                if attempt == 1:
                    # attempt1：尝试 reload 页面（轻量恢复：刷新 React 状态/清理残帧）
                    try:
                        await page.reload(timeout=30000)
                        await asyncio.sleep(2.5)
                        anchor = await self._stable_anchor(page)
                        anchor["message_ids"] = await self._message_ids(page)
                        url_before = page.url or ""
                    except Exception as e:
                        last_err = e
                        continue

                if attempt >= 2:
                    # attempt2+：升级到 pool.revive_group；attempt3 escalate=True（profile rollback）
                    # 传 culprit + only_page：让 revive 知道是我（name）触发的、
                    # 我这一页要 reload，而**别人的页面不能碰**。
                    # 【事故 2026-08-31】不传的话 revive 会无差别 reload 全组页面、
                    # 甚至 close 整个 context，同组其他站点正在生成的回复全部被干掉
                    # （doubao 一家失败 → qwen/yuanbao/chatglm 三家 70.2s TargetClosedError）。
                    try:
                        await self.pool.revive_group(
                            self.adapter.group, escalate=(attempt >= 3),
                            culprit=name, only_page=page,
                        )
                    except Exception as e:
                        last_err = e
                        continue
                    page = await self.pool.ensure_page(self.adapter)
                    anchor = await self._stable_anchor(page)
                    anchor["message_ids"] = await self._message_ids(page)
                    url_before = page.url or ""

                await self._send(page, prompt, anchor)
                # 发送后检测是否跳转到新会话页（URL 变化）
                jumped = False
                for _ in range(6):
                    await asyncio.sleep(0.5)
                    if (page.url or "") != url_before:
                        jumped = True
                        break
                if jumped:
                    # 跳到新会话页：历史基线失效、页面是空的；标记 jumped 供 gate/评分使用
                    anchor = {"count": 0, "text": "", "jumped": True}
                # 登记"我正在等回复"：revive 靠它避免把我的页面当成别人的一起 reload/关掉
                self.pool.mark_busy(group, name, page)
                try:
                    # Q3 ②：进入评分前先确认新容器出现（jumped 直接放行，旧基线无意义）
                    await self._wait_new_assistant_gate(page, anchor)
                    await self._wait_reply(page, anchor, wait_profile=getattr(self, "_wait_profile", None))
                finally:
                    self.pool.mark_idle(group, name)
                text = await self._extract(page)
                # 优先级 b：把本轮回复长度一并写入会话记录，供 SessionManager 按 max_chars 轮换
                self.pool.remember_session(self.adapter, page.url, reply_chars=len(text or ""))
                return text
            except GroupBlocked:
                raise  # CF 冷却期：重试无意义，快速失败（已在 browser/pool.py 定义）
            except SendAckTimeout:
                raise  # 可能已提交但不确认，绝不在 revive 循环里重发
            except NewContainerTimeout:
                raise  # 消息很可能已提交，绝不在 revive 循环里重发
            except AgentRuntimeError:
                # 已经是分类好的（RecoverableError / SelectorBroken）——raise 给 orchestrator
                raise
            except PWTargetClosed as e:
                # Playwright 原始异常 → 转我们的 TargetClosedError
                raise TargetClosedError(
                    message=f"[{name}] playwright target closed: {str(e)[:200]}",
                    agent=name, group=group,
                ) from e
            except Exception as e:
                last_err = e
                print(f"[driver] {name} ask fail(attempt={attempt}/3): {type(e).__name__}: {str(e)[:120]}")
        assert last_err is not None
        # 4 次自救后仍失败，按 string match 分类 raise（给 orchestrator 一眼能看懂的错误）
        msg = str(last_err).lower()
        if "proxy" in msg or "socks5" in msg or "tunnel" in msg or "err_proxy" in msg:
            raise ProxyDownError(
                message=f"[{name}] 4 次自救后仍失败（疑似代理）: {str(last_err)[:200]}",
                agent=name, group=group,
            ) from last_err
        if "cloudflare" in msg or "challenge" in msg or "just a moment" in msg:
            raise CloudflareChallenge(
                message=f"[{name}] 4 次自救后仍失败（疑似 CF）: {str(last_err)[:200]}",
                agent=name, group=group,
            ) from last_err
        raise last_err

    # ---------- 定位（Q1-④ 评分器版，ChatGPT 第6轮建议） ----------
    async def _locate(self, page: Page, selectors: list[str], timeout: int = 20000,
                      editable: bool = False) -> Locator:
        """ChatGPT 第6轮建议（方案 b）：`_locate` 保持**无副作用的候选发现器**，
        只读取 DOM 评分，不写哨兵串（写回验证留给 `_send._write_and_verify`）。

        逻辑：收集每个 selector 的全部候选 → 过滤（可见/历史树排除/focusable/
        truly_editable/enabled）→ 评分（面积 + activeElement + composer 语义 +
        viewport 底部弱信号）→ 取最高分。editable=True 走严格 `_score_inputs`，
        editable=False（如发送按钮）走轻量评分（仅可见+enabled+面积+active），
        保持原 selector 语义不被破坏。

        【必须有】visible / enabled / _truly_editable / 历史树排除 / 候选重新查询 /
        最终 `_write_and_verify` 验证。
        【可后置】activeElement / composer 语义 / viewport 底部 / 面积归一化（皆是排序信号）。

        【重大修复 2026-08-31】原名"从后往前挑第一个真正可编辑的"仍可能命中历史只读块
        （doubao 实测 `.tiptap.ProseMirror` 命中 contenteditable='false' 的祖先，
        Playwright is_editable 照回 True → 读回 0 字符）。改评分器后，历史树命中直接排除，
        且面积/active/composer 把真 composer 推到最前。
        """
        self.last_hit_selector = None
        deadline = time.time() + timeout / 1000
        while time.time() < deadline:
            candidates: list[tuple[str, int, Locator]] = []
            for sel in selectors:
                try:
                    base = page.locator(sel)
                    n = await base.count()
                    for i in range(n):
                        candidates.append((sel, i, base.nth(i)))
                except PWTimeout:
                    continue
                except Exception:
                    continue

            if candidates:
                if editable:
                    scored = await self._score_inputs(page, candidates)
                else:
                    scored = []
                    for sel, i, cand in candidates:
                        try:
                            if not await cand.is_visible():
                                continue
                            if not await cand.is_enabled():
                                continue
                            area = await self._visible_area(cand)
                            active = await self._is_active_element(page, cand)
                            score = area ** 0.5
                            if active:
                                score += 120.0
                            scored.append((score, cand,
                                           {"selector": sel, "index": i,
                                            "area": area, "active": active}))
                        except Exception:
                            continue
                    scored.sort(
                        key=lambda x: (x[0], x[2]["active"], x[2]["area"]),
                        reverse=True,
                    )

                if scored:
                    _, best, meta = scored[0]
                    sel = meta["selector"]
                    index = meta["index"]
                    self.last_hit_selector = (
                        f"{sel}[{index}]" if await page.locator(sel).count() > 1 else sel
                    )
                    return best

            await asyncio.sleep(0.3)
        raise RuntimeError(
            f"[{self.adapter.name}] 未找到元素，候选选择器全部失效: {selectors}"
        )

    @staticmethod
    async def _truly_editable(loc: Locator) -> bool:
        """严格判定"这个元素真的能打字"。

        Playwright 的 is_editable() 不够：它只看元素自身属性，
        而 contenteditable 是可继承的——任一祖先写了 contenteditable='false'，
        整棵子树都不可编辑，is_editable() 却可能照样返回 True。
        """
        try:
            return bool(await loc.evaluate("""e => {
                if (e.tagName === 'TEXTAREA' || e.tagName === 'INPUT')
                    return !e.disabled && !e.readOnly;
                // 逐层向上：任一祖先显式 false → 不可编辑
                let n = e;
                while (n && n.nodeType === 1) {
                    if (n.getAttribute && n.getAttribute('contenteditable') === 'false')
                        return false;
                    n = n.parentElement;
                }
                return e.isContentEditable === true;
            }"""))
        except Exception:
            return False

    # ---------- Q1-④ 评分器 helper（ChatGPT 第6轮建议） ----------
    @staticmethod
    async def _in_history_tree(loc: Locator) -> bool:
        """候选本身或任一祖先是否命中明显的历史消息树。异常保守返 False（保留候选）。"""
        try:
            return bool(await loc.evaluate(
                """(el, selectors) => {
                    if (!el) return true;
                    for (const sel of selectors) {
                        if (el.matches(sel) || el.closest(sel)) return true;
                    }
                    return false;
                }""",
                list(HISTORY_SELECTORS),
            ))
        except Exception:
            return False

    @staticmethod
    async def _is_focusable(loc: Locator) -> bool:
        """元素是否具备成为真正输入目标的基本聚焦条件。"""
        try:
            return bool(await loc.evaluate(
                """el => {
                    if (!el || !el.isConnected) return false;
                    const s = getComputedStyle(el);
                    if (s.display === 'none' ||
                        s.visibility === 'hidden' ||
                        s.pointerEvents === 'none') return false;
                    if (el.matches(':disabled')) return false;
                    const tag = el.tagName.toLowerCase();
                    const ce = el.isContentEditable;
                    if (tag === 'textarea' || tag === 'input') {
                        if (el.readOnly) return false;
                        if (el.disabled) return false;
                    }
                    if (ce) return true;
                    if (tag === 'textarea' || tag === 'input') return true;
                    return el.tabIndex >= 0;
                }"""
            ))
        except Exception:
            return False

    @staticmethod
    async def _visible_area(loc: Locator) -> float:
        """可见 bounding box 面积；拿不到时返 0，不淘汰候选。"""
        try:
            box = await loc.bounding_box()
            if not box:
                return 0.0
            w = max(0.0, float(box.get("width", 0)))
            h = max(0.0, float(box.get("height", 0)))
            if w <= 0 or h <= 0:
                return 0.0
            return w * h
        except Exception:
            return 0.0

    @staticmethod
    async def _is_active_element(page, loc: Locator) -> bool:
        """候选是否为当前 document.activeElement（用 locator.evaluate 比对自身
        ownerDocument，规避 iframe 跨域取不到 activeElement 的坑）。"""
        try:
            return bool(await loc.evaluate(
                """el => {
                    const root = el.ownerDocument;
                    const active = root.activeElement;
                    if (active === el) return true;
                    if (active && el.contains(active)) return true;
                    if (active && active.contains(el)) return true;
                    return false;
                }"""
            ))
        except Exception:
            return False

    async def _composer_score(self, page, loc: Locator, area: float,
                              active: bool) -> float:
        """软评分：面积(sqrt 上限 500) + active(+120) + composer 语义(+80) +
        viewport 底部弱信号(≤40)。"""
        score = 0.0
        score += min(area ** 0.5, 500.0)
        if active:
            score += 120.0
        try:
            info = await loc.evaluate(
                """(el, hints) => {
                    let composer = false;
                    for (const sel of hints) {
                        if (el.matches(sel) || el.closest(sel)) { composer = true; break; }
                    }
                    const r = el.getBoundingClientRect();
                    const vh = window.innerHeight || 0;
                    let bottom = 0;
                    if (vh > 0 && r.height > 0) {
                        const distance = Math.max(0, vh - r.bottom);
                        bottom = Math.max(0, 40 - Math.min(distance, 40));
                    }
                    return { composer, bottom };
                }""",
                list(COMPOSER_HINTS),
            )
            if info.get("composer"):
                score += 80.0
            score += float(info.get("bottom", 0))
        except Exception:
            pass
        return score

    async def _score_inputs(self, page,
                            candidates: list[tuple[str, int, Locator]]) -> list:
        """editable 候选过滤 + 评分，返回 [(score, locator, meta), ...] 降序。

        过滤链（硬判据）：可见 → 排除 aria-hidden fallback → 排除历史树 → focusable
        → truly_editable → enabled。通过者按面积/active/composer/viewport 软评分排序。
        """
        scored: list = []
        for sel, index, cand in candidates:
            try:
                if not await cand.is_visible():
                    continue
                # 排除 aria-hidden 隐藏 fallback（如 chatgpt 同名 fallback textarea）
                try:
                    if await cand.get_attribute("aria-hidden") == "true":
                        continue
                except Exception:
                    pass
                if await self._in_history_tree(cand):
                    continue
                if not await self._is_focusable(cand):
                    continue
                if not await self._truly_editable(cand):
                    continue
                if not await cand.is_enabled():
                    continue
                area = await self._visible_area(cand)
                active = await self._is_active_element(page, cand)
                score = await self._composer_score(cand, page, area, active)
                scored.append((score, cand,
                               {"selector": sel, "index": index,
                                "area": area, "active": active}))
            except Exception:
                # SPA 重渲染导致 stale/detached，跳过瞬时候选
                continue
        scored.sort(
            key=lambda x: (x[0], x[2]["active"], x[2]["area"]),
            reverse=True,
        )
        return scored

    async def _count_assistant_blocks(self, page: Page) -> int:
        try:
            loc = page.locator(self.adapter.assistant_selectors[0])
            return await loc.count()
        except PWTimeout:
            return 0

    async def _message_ids(self, page: Page) -> set[str]:
        """当前 DOM 中所有 [data-message-id] 的 id 集合（"新回复身份确认"最强证据）。

        ChatGPT 第9轮 / 待办 e：用"出现发送前不存在的 data-message-id"判定发送成功 / 新回复，
        而非单纯 assistant 容器 count（count 在 DOM 重排时会虚高/虚低，会把旧容器误判成"新容器"
        → 误 ack / 误把旧块当新回复）。无 id（旧页面/部分站点）时调用方退化为 count 比较。
        """
        try:
            # 【修复 2026-08-31】只收 assistant 块的 id：排除我们自己刚发送的 user 消息
            # （user 块也有 data-message-id，旧写法 new_ids 恒为 2 个 → len!=1 → E0 永不锁定）
            res = await page.evaluate(
                "() => { const els = document.querySelectorAll("
                "  '[data-message-id]:not([data-message-author-role=\"user\"])');"
                " const out = []; for (const e of els) {"
                "   const id = e.getAttribute('data-message-id'); if (id) out.push(id); }"
                " return out; }"
            )
            return set(res or [])
        except Exception:
            return set()

    async def _message_text_by_id(self, page: Page, msg_id: str) -> str:
        """抽取**指定** data-message-id 元素的 Markdown 文本（隔离对话增长 / 其他块的 DOM 抖动）。

        用于 _wait_reply 的 E0 完成判据：直接锁定发送后新出现的唯一回复块，
        而不是扫"全局末块"，从而对话越长、其他消息的 React reconcile 越不会污染本块的稳定判定。
        复用 _last_nonempty_text 的抽取路径（DOM→Markdown 保真），退化即空串。
        """
        try:
            safe = msg_id.replace("\\", "\\\\").replace('"', '\\"')
            loc = page.locator(f'[data-message-id="{safe}"]')
            if not await loc.count():
                return ""
            return self._clean(await extract_markdown_safe(loc, loc.inner_text))
        except Exception:
            return ""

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
        """等页面渲染稳定后再取锚点：连续两次采样（间隔 1.5s）完全一致**且非空**才采用。
        必须在发送前调用——若 goto 返回后 hydration 未完成就取锚点，会取到空锚点，
        之后 hydration 刷出历史消息，历史消息会被误判成"新回复"。

        【非空约束是必须的】原实现只判"两次一致"，但页面冷启动时连续两次采样都会是
        {count:0, text:""}——"两次都是空"同样满足"两次一致"，于是被误判为"已稳定"
        并返回空锚点。空锚点一旦传入 _wait_reply，指纹判据 `text != anchor_text`
        对任何非空文本都成立，页面上一条陈年残留消息（如 probe 留下的"收到"）会立刻
        被当成"本次新回复"返回——实测 cli.py ask chatgpt 冷启动 15.8s 返回"收到"就是这个原因。
        （同浏览器内第二次调用页面已热，反而正常，所以这个 bug 只在冷启动首现。）
        """
        prev = await self._anchor(page)
        deadline = time.time() + timeout
        while time.time() < deadline:
            await asyncio.sleep(1.5)
            cur = await self._anchor(page)
            stable = cur["count"] == prev["count"] and cur["text"] == prev["text"]
            # 空锚点 = 历史消息尚未渲染，不等于"稳定"，必须继续等
            if stable and (cur["count"] > 0 or cur["text"]):
                return cur
            prev = cur
        return prev

    # ---------- 结束判定配置归一化（chatgpt 2026-08-31「判定」咨询） ----------
    def _stream_cfg(self) -> dict:
        """归一化 streaming 配置，兼容两种 YAML 写法：
          列表式（旧，7 个站点在用）：streaming_hints: ["button[aria-label='Stop generating']"]
          字典式（新）：            streaming_hints:
                                      stop_selectors: [...]
                                      send_selectors: [...]
                                      generating_selectors: [...]   # 可选
        返回 {"generating": [...], "stop": [...], "send": [...]}。"""
        sh = self.adapter.__dict__.get("streaming_hints") or []
        if isinstance(sh, dict):
            stop = list(sh.get("stop_selectors") or [])
            send = list(sh.get("send_selectors") or [])
            gen = list(sh.get("generating_selectors") or sh.get("hints") or [])
            # 未显式给 generating 时，stop 命中即视为"生成中"，与旧列表语义一致
            return {"generating": gen or stop, "stop": stop, "send": send}
        return {"generating": list(sh), "stop": [], "send": []}

    def _reply_policy(self) -> dict:
        """读取 adapter 的 reply_policy（可不配，用默认值）。
        stability_ms 不再一刀切 2500：长文本中途停 3~5s 很正常（GPT 长推理 /
        Claude 长文档 / DeepSeek 思考模式），按已生成长度分级。"""
        rp = self.adapter.__dict__.get("reply_policy") or {}
        st = rp.get("stability") or {}
        thr = rp.get("confidence_threshold") or {}
        return {
            "short_chars": int(st.get("short_chars", 2000)),
            "normal_chars": int(st.get("normal_chars", 8000)),
            "short_ms": int(st.get("short_ms", self.stability_ms)),
            "normal_ms": int(st.get("normal_ms", max(self.stability_ms, 4000))),
            "long_ms": int(st.get("long_ms", max(self.stability_ms, 7000))),
            "grace_ms": int(rp.get("grace_ms", 1500)),
            "observe_grace_ms": int(rp.get("observe_grace_ms", 8000)),
            # 优先级 a：Stop→Send 状态机去抖窗口。必须 > 工具栏 rerender 间隙(300~800ms)，
            # 否则 Stop 消失→Send 出现之间「两者都不可见」的间隙会误触发（见 _stop_send_eval）。
            "stop_send_settle_ms": int(rp.get("stop_send_settle_ms", 600)),
            # 【第 3 轮全员咨询 · qwen / deepseek / yuanbao 三家一致】
            # 无任何 DOM 信号的站点（既没有 stop/send 选择器、streaming hint 也没命中过）
            # 专用收尾阈值。默认 8s。
            # 为什么要单独一条：doubao 每次都要靠 15s 的 force finish 才收尾（conf=0.46），
            # 因为 doubao.yaml 是旧列表式写法，stop/send 选择器都是空的，
            # .stop-button 也从未命中 → saw_stream 恒 False → w_stop 贡献 0 →
            # 归一化后最高只有 0.35/0.85 + 0.05 = 0.46，永远够不着 0.90。
            # 三家建议一致：别指望 selector，改用**长度增量停滞**当主判据：
            #   qwen:     每 500ms 采样，连续 4 次无增长且总长 >= 80 字符即完成
            #   deepseek: 长度增量轮询 + 硬超时 180s + 连续 5s 无变化即收尾
            #   yuanbao:  selector 降级为快通道，无信号判据做成主判据，按站点配置化
            # 取值 8s 是折中：qwen 说 2s、deepseek 说 5s，但 LLM 生成中途真会停 5s 以上
            # （思考模式、工具调用、长 Markdown 重排），砍太狠会收获半截答案。
            # 判完之后还有 structural_complete() 兜底校验（已修好围栏误判），
            # 所以放 8s 也不会把截断内容当完成。
            "no_signal_finish_ms": int(rp.get("no_signal_finish_ms", 8000)),
            "done_conf": float(thr.get("done", 0.90)),
            "observe_conf": float(thr.get("observe", 0.70)),
            # E0（新增 · 根治 chatgpt 厚重/长回复对话增长 300s 超时）：
            # 完成判据锁定到"发送后新出现的唯一 message-id 块"，稳定窗口用短值而非 15s。
            # msg_settle_ms=新块文本稳定达此值且结构完整即完成；
            # msg_force_ms=即便结构校验不过，稳定达此长值也兜底放行（防对话增长挂死 300s）。
            "msg_settle_ms": int(rp.get("msg_settle_ms", 2500)),
            "msg_force_ms": int(rp.get("msg_force_ms", 8000)),
        }

    def _stability_limit(self, chars: int, pol: dict) -> int:
        """按已生成长度选稳定阈值：<2k → short / <8k → normal / 否则 long。"""
        if chars < pol["short_chars"]:
            return pol["short_ms"]
        if chars < pol["normal_chars"]:
            return pol["normal_ms"]
        return pol["long_ms"]

    async def _streaming(self, page: Page) -> bool:
        """是否处于流式生成中（YAML streaming_hints 任一命中即真）。未配则恒 False。"""
        for sel in self._stream_cfg()["generating"]:
            try:
                if await page.locator(sel).count():
                    return True
            except Exception:
                continue
        return False

    async def _any_visible(self, page: Page, selectors: list) -> bool:
        """任一 selector 命中且可见即真。单个 selector 抛异常不影响其余（kimi 旧 bug 教训）。"""
        for sel in selectors:
            try:
                loc = page.locator(sel).last
                if await loc.count() and await loc.is_visible():
                    return True
            except Exception:
                continue
        return False

    @staticmethod
    def _stop_send_eval(stop_visible: bool, send_visible: bool, has_send: bool,
                        settle_ms: float, stop_gone_since: float | None, now: float):
        """Stop→Send 状态机一步（纯函数，便于单测）—— 优先级 a。

        返回 (stop_gone, stop_send_done, stop_gone_since_next)：
          - stop_visible=True  → 仍在生成，**复位计时**（迟滞：Stop 重现即取消候选）。
          - 否则启动/保持计时；elapsed>=settle 且 (send_visible 或 本站点无 send 选择器)
            → 确认 transition 完成（stop_gone=stop_send_done=True）。
          - 间隙保护：有 send 选择器但 send 尚未出现（rerender 间隙）→ 不确认，
            等 send 出现且 elapsed 仍>=settle 才确认 —— 彻底避开「Stop 消失即误判完成」。
        """
        if stop_visible:
            return False, False, None
        if stop_gone_since is None:
            stop_gone_since = now
        elapsed = (now - stop_gone_since) * 1000
        send_present = send_visible or (not has_send)
        done = elapsed >= settle_ms and send_present
        return done, done, stop_gone_since

    @staticmethod
    def _norm_hash(text: str) -> str:
        """归一化文本 hash —— 用于 grace 后的二次校验。
        注意 hash 的对象是 **normalized_text** 而不是 outerHTML：很多站点在生成结束
        后还会补 citation / footer / 操作按钮，outerHTML 会变，纯文本不会。"""
        import hashlib
        norm = re.sub(r"\s+", " ", (text or "").strip())
        return hashlib.md5(norm.encode("utf-8", "ignore")).hexdigest()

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

    async def _last_nonempty_text(self, page: Page, min_index: int = 0) -> str:
        blocks = page.locator(self.adapter.assistant_selectors[0])
        count = await blocks.count()
        # Q3 ②：只扫 index >= min_index 的块（发送后新容器 index = 发送前 count）。
        # 杜绝倒序扫到上一轮末块被误当成"新回复"开始计分（qwen 300s 超时的根因）。
        # jumped 场景 min_index=0，退化为原行为。
        lo = max(min_index, count - 15)
        for i in range(count - 1, lo - 1, -1):
            el = blocks.nth(i)
            try:
                if not await el.is_visible():
                    continue
                # 【重大修复 2026-08-31】原来是 `self._clean(await el.inner_text())`。
                # innerText 是**渲染后**文本，Markdown 语法标记不在渲染结果里：
                # 表格的 | 变 tab 且分隔行消失，代码块的 ``` 只剩语言标签和"Run"按钮。
                # 后果是 structural_complete() 的围栏配对/表格闭合两条判据恒为通过（死代码），
                # 且黑板要求的 ```json 包裹结构化数据根本解析不出来。
                # 改成 DOM → Markdown 保真抽取，innerText 降级为兜底。
                text = self._clean(await extract_markdown_safe(el, el.inner_text))
                if text:
                    m = self.NOISE_RE.match(text[:60])
                    if m:
                        # 【修复 2026-08-31】前缀命中 ≠ 纯噪声块：Claude 新版每条回复
                        # inner_text 都以 "Claude responded: " 开头（实测 dump 确认），
                        # 旧逻辑整块丢弃 → _last_nonempty_text 恒空 → 指纹判据永不成立
                        # → claude 100% 假超时。改为剥掉噪声前缀看正文：有实质内容返回
                        # 剥前缀文本，正文为空（真操作栏/时间戳行）才跳过。
                        # 噪声前缀最长 26 字符 < 60，m.end() 即前缀长度，切片安全。
                        text = text[m.end():].strip()
                        if not text:
                            continue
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

    # ---------- 读回：textarea=value, contenteditable=优先 textContent（更原始，避开 innerText 渲染层处理） ----------
    async def _read_back(self, page: Page, box: Locator) -> str:
        try:
            raw = await box.evaluate(
                """e => {
                    if (e.tagName === 'TEXTAREA' || e.tagName === 'INPUT') return (e.value ?? '').toString();
                    // contenteditable (tiptap / ProseMirror)：textContent 不被渲染层换行处理，
                    // 保留原文（innerText 会把 <div> 段落拼成无换行，不同编辑器的渲染差异导致 read-back 不匹配）
                    const t = (e.textContent ?? e.innerText ?? '').toString();
                    return t.replace(/\\u200b/g, '').replace(/\\u00a0/g, ' ');
                }"""
            )
            return (raw or "").strip()
        except Exception:
            return ""

    _ZERO_WIDTH = "\u200b\u200c\u200d\ufeff"
    _NBSP = "\u00a0"

    @staticmethod
    def _normalize_input_text(s: str) -> str:
        """contenteditable 空判定前的文本归一化：去零宽字符 + NBSP→空格 + 折叠空白。"""
        if not s:
            return ""
        for ch in WebAgentDriver._ZERO_WIDTH:
            s = s.replace(ch, "")
        s = s.replace(WebAgentDriver._NBSP, " ")
        return " ".join(s.split()).strip()

    async def _box_is_empty(self, box: Locator) -> bool:
        """contenteditable / ProseMirror 输入框是否真的为空。

        R10 #1 根因 (a)：单纯读 innerText 会被 ProseMirror 残留的 `<br>` / 零宽节点骗成非空 →
        send-ack 的 box_clear 信号误判 False → 与 new_assistant 的 AND 永远不成立 → 误拒 SendAckTimeout。
        这里 clone 后**剥掉所有 <br>** 再读 textContent，配合 `_normalize_input_text` 去零宽/折叠空白。
        """
        if box is None:
            return True
        try:
            raw = await box.evaluate(
                """el => {
                    const clone = el.cloneNode(true);
                    clone.querySelectorAll('br').forEach(x => x.remove());
                    return clone.textContent || '';
                }"""
            )
        except Exception:
            return False
        return WebAgentDriver._normalize_input_text(raw or "") == ""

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
        严格相等/包含匹配：空白不敏感（ProseMirror 会把 \\n\\n 渲染为空格/单换行）。
        宽松匹配（qwen 等长 prompt 场景）：前 200 字符一致 + 长度差 ≤ 5%，
        容忍插入时因字数限制/换行渲染造成的尾部差异。匹配即返回 True，**不再清空**——
        否则会把成功写入的内容误删（qwen 实测：用户看到「写了又删又写」就是这个循环）。"""
        ws = lambda s: "".join(str(s).split())
        N = 200
        want = ws(prompt)

        # 写入方法按可靠性排序。**insert_text 打头**是为了不给已验证站点引入变化
        # （ChatGPT / qwen / yuanbao / deepseek 一直走这条路且稳定）；
        # fill 排第二，是因为 doubao 实测在 ProseMirror 上：
        #   insert_text → 读回 0 字符    type → 只读回 22/132 字符    fill → 132 字符全等
        # 缺了 fill 这一档，doubao 就只能一路失败到"发送链路坏了"的假象。
        methods = ("insert_text", "fill", "type")

        for round_idx in range(2):
            for m in methods:
                await self._focus_input(page, box)
                await asyncio.sleep(0.2)
                if not await self._write_once(page, box, prompt, m):
                    continue
                await asyncio.sleep(0.35)
                got = ws(await self._read_back(page, box))
                if self._write_matches(want, got, N):
                    if m != "insert_text" or round_idx:
                        print(f"[driver] {self.adapter.name} write 通过"
                              f"（方法={m}，第{round_idx + 1}轮）")
                    return True
                # 不匹配 → 清掉，换下一种方法重试
                await self._clear_box(page, box)
                await asyncio.sleep(0.25)
            await asyncio.sleep(0.3)
        return False

    @staticmethod
    def _write_matches(want: str, got: str, N: int = 200) -> bool:
        """读回内容是否算"写对了"。严格相等/包含，或前 N 字符一致 + 长度差 ≤5%。"""
        if not want or not got:
            return False
        if got == want or want in got:
            return True
        if want[:N] == got[:N]:
            tol = max(20, int(len(want) * 0.05))
            if abs(len(want) - len(got)) <= tol:
                return True
        return False

    async def _write_once(self, page: Page, box: Locator, prompt: str,
                          method: str) -> bool:
        """用指定方法写一次。只管写，不做校验；失败返回 False 由调用方换方法。"""
        try:
            if method == "fill":
                await box.fill(prompt)
            elif method == "insert_text":
                # 文本式写入，剪贴板通道，中文/换行/多段文本可靠
                await box.click(timeout=5000)
                await page.keyboard.insert_text(prompt)
            else:
                await box.click(timeout=5000)
                await page.keyboard.type(prompt, delay=10)
            return True
        except Exception:
            return False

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

            # Q3 ① send-ack：发送后确认"消息已提交"再返回（R10 #1：任一可信信号 OR 即放行）。
            # 优先级：新 message-id 差集(恰好1个) > 新 assistant 容器数增加 > 输入框清空(弱) > jumped 直接放行。
            # 15s 内任一信号亮 → 确认；全无 → 抛 SendAckTimeout（消息可能已提交但不确认，上层勿自动重发）。
            jumped = bool(anchor.get("jumped")) if anchor else False
            acked = await self._wait_send_ack(
                page, anchor_count, jumped=jumped,
                anchor_ids=anchor.get("message_ids"), timeout_ms=15000,
            )
            if not acked:
                raise SendAckTimeout(
                    f"[{self.adapter.name}] send-ack 未确认（15s 内输入框未清空或新容器未出现，"
                    f"可能已提交但不确认，勿自动重发）"
                )
            return
        raise RuntimeError(f"[{self.adapter.name}] 消息发送失败（write-read-back + 发送确认 3 次重试全未通过）")

    # ---------- Q3 ①② send-ack + 新容器 gate（ChatGPT 第7轮建议） ----------
    async def _wait_send_ack(self, page: Page, anchor_count: int,
                             jumped: bool = False, timeout_ms: int = 15000,
                             anchor_ids: set[str] | None = None) -> bool:
        """Q3 ①：发送后确认消息已提交（R10 #1 裁决：任一可信信号 OR 即放行，不再双信号 AND）。

        优先级（任一成立即 ACK，不再要求同时成立）：
          ① 新 message-id 差集**恰好 1 个**（发送前集合没出现过的 id = 本次发送已落库，最强、抗 DOM 重排）
          ② 新 assistant 容器数增加（无 message-id 站点 / 差集歧义时的兜底）
          ③ 输入框真正清空（contenteditable ghost 已修，见 `_box_is_empty`；弱信号，只证"发送动作发生"）
          + jumped（回跳新会话页）直接放行。
        每 poll 重新定位输入框（不持有跨重渲染的 handle）。
        超时（默认 15s）返回 False，由调用方抛 SendAckTimeout（仍语义：可能已提交但不确认，勿自动重发）。

        【根因与修复 · R10 #1】
        旧实现要求 `new_assistant AND saw_empty`（双信号 AND）。但 contenteditable 残留 `<br>`/零宽节点
        会让 box_empty 误判 False（根因 a），且 assistant count 在 React reconcile 下不稳（根因 b）→
        任一不成立即误拒绝 SendAckTimeout，而消息其实已提交。现改为**任一可信信号 OR**：message-id 差集
        出现恰好 1 个新 id 即最强确认；count 涨 / box 清空为次弱确认；三者全无才超时。
        """
        # 能力观测（2026-09-02 ChatGPT 裁决）：只观测不改逻辑——统计各站走哪条 ACK 路径，
        # 若某站在 message_id/fallback 之间来回跳（能力不稳定）再处理。
        print(f"[driver] {self.adapter.name} send-ack mode="
              f"{'message_id' if anchor_ids else 'fallback'} ids={len(anchor_ids or ())}")
        deadline = time.monotonic() + timeout_ms / 1000.0
        while time.monotonic() < deadline:
            # ① 最强：message-id 差集出现恰好 1 个新 id = 本次发送已落库（抗 DOM 重排）
            # 【2026-09-02 修复】判定从 `is not None` 改为真值：ask() 恒传 anchor["message_ids"]，
            # 无 id 能力站点（qwen/deepseek，_message_ids 恒空）拿到的是**空集**——空集不是
            # "该站有 id 能力"，若走①分支差集恒空、count 兜底被 else 禁用、box 又被占位符
            # 顶住 → 三信号全灭，qwen 100% SendAckTimeout（消息其实已提交）。空集回退 count 路径。
            if anchor_ids:
                try:
                    new_ids = (await self._message_ids(page)) - anchor_ids
                    if len(new_ids) == 1:
                        print(f"[driver] {self.adapter.name} send-ack: 新 message-id 确认（{min(new_ids)}）")
                        return True
                    # len != 1（0=还没来 / >1=歧义）→ 不猜；ids 存在时 count 不可靠（React 重排会虚高），不靠 count 兜底
                except Exception:
                    pass
            else:
                # ② 无 message-id 站点：assistant 容器数增加为兜底（中确认）
                try:
                    if (await self._count_assistant_blocks(page)) > anchor_count:
                        print(f"[driver] {self.adapter.name} send-ack: 新容器确认（count>{anchor_count}）")
                        return True
                except Exception:
                    pass
            # ③ 弱但可用：输入框真正清空（contenteditable ghost 已修，见 _box_is_empty）
            try:
                box = await self._locate(
                    page, self.adapter.input_selectors, timeout=500, editable=True
                )
                if await self._box_is_empty(box):
                    print(f"[driver] {self.adapter.name} send-ack: 输入框清空确认")
                    return True
            except Exception:
                pass
            if jumped:
                return True
            await asyncio.sleep(0.5)
        return False

    async def _wait_new_assistant_gate(self, page: Page, anchor: dict,
                                       timeout_ms: int = 30000) -> None:
        """Q3 ②：进入评分前先确认"这一轮的新 assistant 容器已出现"（count 从 baseline 涨到 +1）。

        放在 _wait_reply 之前，职责边界最干净（_send 只管提交确认，_wait_reply 只管生成等待）。
        jumped 场景 anchor 被重置为 count:0，"N→N+1" 语义失效，直接放行（旧基线已无意义）。
        超时 → 抛 NewContainerTimeout（消息很可能已提交，勿自动重发）。
        """
        if anchor.get("jumped"):
            return
        baseline = int(anchor.get("count", 0))
        anchor_ids = anchor.get("message_ids")
        deadline = time.monotonic() + timeout_ms / 1000.0
        while time.monotonic() < deadline:
            grew = False
            try:
                current = await self._count_assistant_blocks(page)
                if current > baseline:
                    grew = True
            except Exception:
                current = 0
            # message-id 差集优先：发送后出现了新 id（我们的消息已落库）即放行
            if not grew and anchor_ids is not None:
                try:
                    if (await self._message_ids(page)) - anchor_ids:
                        grew = True
                except Exception:
                    pass
            if grew:
                return
            await asyncio.sleep(0.5)
        raise NewContainerTimeout(
            f"[{self.adapter.name}] assistant_new_container_timeout: baseline={baseline}"
        )

    # ---------- 等待回复 ----------
    async def _wait_reply(self, page: Page, anchor: dict, wait_profile: str | None = None):
        """等待新回复 —— **多信号加权评分模型**（chatgpt 2026-08-31「判定」咨询落地）。

        为什么改：旧判据只有一条"末块文本连续 stability_ms 没变"。流式 LLM 输出不是连续
        字符流——思考模式会停顿、工具调用阶段会停 DOM 更新、长 Markdown 渲染时"文本没变但
        正在重排"。实测 GPT 长推理 / Claude 长文档 / DeepSeek 思考模式经常中途停 >3s，
        2.5s 的固定阈值会把半截答案当完成。

        新的判据（权重按站点配置自适应，且**归一化**）：
          Layer1 文本稳定      —— 阈值按已生成长度分级（<2k 2.5s / <8k 4s / 否则 7s）
          Layer2 Stop→Send     —— 停止按钮消失 + 发送按钮出现（最有价值的判据）
          Layer3 文本长度 > 20 —— 佐证，防止空块/噪声被当成回复
        置信度 = 已命中核心信号权重 / 本站点可用的核心信号权重（只加分不进分母的佐证项另算）
        → >= done(0.90)：grace 1.5s + 归一化文本 hash 二次校验，相同才结束
        → 0.70~0.90：观察带，hash 持续不变达 8s 也结束（防某信号在该站点永不出现）
        → < 0.70：继续等
        另有强制兜底：文本稳定达 3 倍阈值（≥15s）直接结束，防 selector 全失效时挂死 300s。
        **E0（新增，message-id 站点首要路径）**：若发送前采集过 message-id 集合，则锁定发送后
        新出现的唯一 message-id 块，只盯该块"文本稳定(默认 2.5s) + 生成指示消失"完成——对话增长 /
        其他块 DOM 抖动不再污染本块判定，根治 chatgpt 厚重/长回复 300s 超时真 bug。
        **E1（进度感知 settle · 无信号站点）**：无可靠生成态信号（stop/stream 选择器空或失效）时，
        2.5s 停顿不算完成，必须等到 no_signal_finish_ms(默认 8s) 无增长窗口，否则长文中途停顿被截断
        （qwen/deepseek/yuanbao 等 streaming_hints 为空的站点）。有信号站点仍走 E0 快路径(0.36s 级)。

        坑（chatgpt 明确指出）：
          - Stop→Send 不能做成 `if not stop and send` 的绝对条件：Stop 消失到 Send 出现
            中间有 300~800ms toolbar rerender 两者都不可见，会漏判。要看三者的**加权组合**。
            → 优先级 a 已用 `_stop_send_eval` 状态机（迟滞 + settle 去抖）落实：Stop 重现即复位，
              需「Stop 持续消失 + Send 出现」稳定 settle_ms 才确认，间隙不再误触发。
          - hash 的对象必须是 normalized_text，不是 outerHTML —— 生成结束后页面还会补
            citation / footer / 操作按钮，outerHTML 必然变。

        count 基线已废弃：SPA hydration 会重挂载 DOM，count 可能先虚高后回落，
        导致新块永远追不上 baseline（ChatGPT 假超时的根因）。
        """
        timeout = getattr(self, "_reply_timeout_eff", None) or self.reply_timeout
        start = time.time()
        pol = self._reply_policy()
        # R10 #1③：wait_profile 让调用方选完成策略。normal=短无增长窗(2500ms，省 ~5.5s 延迟，
        # 适合短提问/烟测)；long/None=保守窗(策略默认 no_signal_finish_ms，防截断，适合长回复/consult 通道)。
        wp = wait_profile or anchor.get("wait_profile") or None
        _WP = {"normal": 2500, "long": int(pol["no_signal_finish_ms"])}
        ns_ms = _WP.get(wp or "", pol["no_signal_finish_ms"])
        scfg = self._stream_cfg()
        has_stream = bool(scfg["generating"])
        has_stop_send = bool(scfg["stop"] or scfg["send"])
        # 权重自适应：没有任何流式信号时，文本稳定就是唯一判据，必须给到能单独过线的权重
        if has_stop_send:
            w_stable, w_stop, w_send = 0.35, 0.25, 0.25
        elif has_stream:
            w_stable, w_stop, w_send = 0.35, 0.50, 0.00   # hint 从有变无本身是强信号
        else:
            w_stable, w_stop, w_send = 0.90, 0.00, 0.00
        w_text = 0.05        # len(text)>20 的佐证加分（不进分母，见下方 D 段说明）

        anchor_text = (anchor.get("text") or "").strip()
        # Q3 ②：发送前 assistant 容器数；新回复容器 index = baseline。
        # 评分只扫 index >= baseline 的块，杜绝倒序扫到上一轮末块被当"新回复"（qwen 根因）。
        baseline = int(anchor.get("count", 0))
        # E0（新增）：发送前 message-id 集合；命中后锁定"发送后新出现的唯一新块"做完成判定
        # （对话增长 / 其他块 DOM 抖动不再干扰本块稳定判定）。
        anchor_ids = anchor.get("message_ids")
        target_id = None           # 当前轮锁定的新回复块 id（E0）
        target_last = ""           # 该块上一轮文本（E0 稳定计时用）
        target_stable_since = None # E0 该块稳定起始时刻
        saw_stream = False          # 是否真的观察到过"生成中"状态
        last_text, stable_since = "", None
        observe_since = None    # 观察带（0.70~0.90）进入时刻
        stop_gone_since = None  # 优先级 a：Stop→Send 状态机计时（迟滞用）
        polls = 0
        incomplete_noticed: set[str] = set()   # 同一原因只提示一次，避免刷屏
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

            # A. 流式判据：hint 命中 = 正在生成，绝不做"完成"判定（kimi 旧 bug：
            # 检测到流式的瞬间就把 anchor_text 置空，导致生成中途任一段稳定 2.5s 就误判完成）。
            # 正确做法：只在 hint 从「有」变「无」时才放开锚点。
            if has_stream:
                on = await self._streaming(page)
                if on:
                    saw_stream = True
                    last_text, stable_since = "", None
                    await asyncio.sleep(self.poll_ms / 1000)
                    continue
                if saw_stream:
                    # 生成结束：放开锚点进入文本稳定判定
                    anchor_text = ""

            # E0（新增 · 根治 chatgpt 厚重/长回复对话增长 300s 超时）
            # 旧完成判据强依赖"全局末块文本连续 15s 不变"(force 兜底)。长回复流式期间
            # DOM 持续变化、或对话增长后 React 反复 reconcile 其他块，使末块文本永远凑不出
            # 15s 稳定窗 → 一路干等到 300s。修复：用发送前 message-id 集合的差集**锁定唯一
            # 新回复块**，只盯这个块的"文本稳定 + 生成指示消失"完成，稳定窗用短值(默认 2.5s)。
            if anchor_ids is not None:
                try:
                    new_ids = (await self._message_ids(page)) - anchor_ids
                except Exception:
                    new_ids = set()
                if not target_id:
                    if len(new_ids) == 1:
                        target_id = min(new_ids)   # 恰好 1 个新 id = 无歧义，锁定该块（R10 #1 硬 invariant）
                    # len != 1（0=还没来 / >1=歧义，可能重排/批量落库）→ 不猜，留待指纹路径兜底
                if target_id:
                    ttext = await self._message_text_by_id(page, target_id)
                    if ttext and ttext != anchor_text:
                        # 生成中指示仍亮 → 不算完成（chatgpt 的 stop/send 选择器若命中则更准，
                        # 未命中也不影响：流式期间目标块文本每轮都变，tstable 永远归零）。
                        generating = False
                        if scfg["stop"]:
                            generating = await self._any_visible(page, scfg["stop"])
                        elif has_stream:
                            generating = await self._streaming(page)
                        if ttext == target_last:
                            tstable = (time.time() - target_stable_since) * 1000 if target_stable_since else 0.0
                        else:
                            target_last, target_stable_since = ttext, time.time()
                            tstable = 0.0
                        if not generating:
                            sc_ok, sc_why = structural_complete(ttext)
                            # 是否拥有「可靠生成态信号」：stop 选择器或 generating 选择器命中，
                            # 才能确信「生成指示消失 == 写完」。否则（qwen/deepseek/yuanbao 等
                            # streaming_hints 为空、stop 选择器失效）generating 恒 False，
                            # 不能把 2.5s 停顿当完成。
                            signal_reliable = bool(scfg["stop"]) or has_stream
                            if signal_reliable:
                                # 快路径（chatgpt 等站点）：短稳定即判完成（0.36s 级）。
                                if tstable >= pol["msg_settle_ms"] and sc_ok:
                                    self.last_reply_state = ReplyState(
                                        confidence=1.0,
                                        reason=[f"新 message-id 完成({target_id[:16]}…, 稳定 {tstable:.0f}ms)"],
                                        finished=True,
                                    )
                                    print(f"[driver] {self.adapter.name} reply done: {self.last_reply_state}")
                                    return
                                if tstable >= pol["msg_force_ms"]:
                                    # 长窗口稳定但结构校验不过（极少）：仍放行，避免对话增长挂死 300s
                                    self.last_reply_state = ReplyState(
                                        confidence=0.85,
                                        reason=[f"新 message-id 长稳定完成({target_id[:16]}…, "
                                                f"{tstable:.0f}ms, 结构警告:{sc_why})"],
                                        finished=True,
                                    )
                                    print(f"[driver] {self.adapter.name} reply done: {self.last_reply_state}")
                                    return
                            else:
                                # E1（chatgpt 20260901 建议 · 进度感知 settle）：无可靠生成态信号时，
                                # 2.5s 停顿 ≠ 完成，必须等到更长的「无增长窗口」(no_signal_finish_ms)
                                # 才判完成，否则长文中途停顿（思考/工具调用/Markdown 重排）会被截断
                                # （实测 qwen 1394 字符截断在表格中间）。口径与下方指纹路径 E1.5 一致。
                                if tstable >= ns_ms and sc_ok:
                                    # R10 #1②：即便无增长窗已过且结构校验过，文本仍「明显截断」
                                    # （以 :/：/-/• 结尾或代码围栏未闭合）→ 不收尾，继续等，
                                    # 避免把半截列表/表格/代码当完成（qwen 1394 字符截断复现防御）。
                                    if looks_complete(ttext):
                                        if "looks_incomplete" not in incomplete_noticed:
                                            incomplete_noticed.add("looks_incomplete")
                                            print(f"[driver] {self.adapter.name} 新id块疑似截断(结尾标记)，继续等")
                                    else:
                                        self.last_reply_state = ReplyState(
                                            confidence=0.90,
                                            reason=[f"新 message-id 进度感知完成({target_id[:16]}…, "
                                                    f"无增长 {tstable:.0f}ms)"],
                                            finished=True,
                                        )
                                        print(f"[driver] {self.adapter.name} reply done: {self.last_reply_state}")
                                        return
                                if tstable >= pol["msg_force_ms"]:
                                    # 长窗口稳定但结构校验不过（极少）：仍放行，避免对话增长挂死 300s
                                    self.last_reply_state = ReplyState(
                                        confidence=0.85,
                                        reason=[f"新 message-id 强制兜底完成({target_id[:16]}…, "
                                                f"{tstable:.0f}ms, 结构警告:{sc_why})"],
                                        finished=True,
                                    )
                                    print(f"[driver] {self.adapter.name} reply done: {self.last_reply_state}")
                                    return
                                if tstable >= pol["msg_settle_ms"] and not sc_ok:
                                    if sc_why not in incomplete_noticed:
                                        incomplete_noticed.add(sc_why)
                                        print(f"[driver] {self.adapter.name} 新id块疑似截断({sc_why})，继续等")
                            # 其余（含 no-signal 的 2.5s 可疑停顿）：不完成，继续等（E1 核心）

            # B. 指纹判据 —— 没有新文本就啥也不评
            # 【修复 2026-08-31】单靠 text != anchor_text 会漏检"同内容新回复"：
            # 连续 probe 都发"只回复两个字：收到"，每次回复都是"收到" == anchor_text
            # → 恒判无新回复 → 120s/300s 假超时（live 实测 count 4→5、文本恒等）。
            # 补 count 维度：块数涨(> baseline)即接受该文本（hydration 虚高场景
            # count 可能不涨，则由 text != anchor_text 兜底——两判据互补）。
            text = await self._last_nonempty_text(page, baseline)
            new_by_count = False
            if text is not None:
                try:
                    new_by_count = await page.locator(
                        self.adapter.assistant_selectors[0]).count() > baseline
                except Exception:
                    new_by_count = False
            if not (text and (text != anchor_text or new_by_count)):
                await asyncio.sleep(self.poll_ms / 1000)
                continue

            # C. 维护稳定计时
            if text == last_text:
                stable_ms = (time.time() - stable_since) * 1000 if stable_since else 0.0
            else:
                stable_since = time.time()
                last_text = text
                stable_ms = 0.0

            # D. 三层评分 → **归一化置信度**（我在 chatgpt 原方案上打的补丁）
            # chatgpt 给的是绝对权重（0.35+0.25+0.25+0.10=0.95 vs 阈值 0.90），
            # 但"与"逻辑下任一信号缺失就够不着阈值。实测两个真实缺口：
            #   ① 短回复（<20 字符）拿不到 text>20 的 0.10 → 满分只有 0.85 < 0.90
            #   ② ChatGPT 输入框为空时**根本不渲染 send-button** → 满分只有 0.70
            # 实测 prompt「只回答两个字：收到」因此卡到 15s 强制兜底才返回（conf=0.60）。
            # 解法：**分母只算本站点真实存在的信号**，不存在的信号不稀释置信度；
            # send / 文本长度改成**只加分不进分母**的佐证项。
            reasons = []
            limit = self._stability_limit(len(text), pol)
            stable_ok = bool(stable_since and stable_ms >= limit)
            # —— 优先级 a：Stop→Send 状态机（迟滞 + settle 去抖）——
            # 旧逻辑 stop_gone = not stop_visible 是瞬时布尔：Stop 消失到 Send 出现之间有
            # 300~800ms 工具栏 rerender 间隙（两者都不可见），会漏判/误判。状态机要求
            # 「Stop 持续消失 + (Send 出现 或 无 send 选择器)」稳定 settle_ms 才确认，
            # Stop 重现立即复位（迟滞），彻底避开间隙（见 _stop_send_eval）。
            stop_send_done = False
            if scfg["stop"]:
                stop_visible = await self._any_visible(page, scfg["stop"])
                send_visible = bool(scfg["send"]) and (await self._any_visible(page, scfg["send"]))
                stop_gone, stop_send_done, stop_gone_since = self._stop_send_eval(
                    stop_visible, send_visible, bool(scfg["send"]),
                    pol["stop_send_settle_ms"], stop_gone_since, time.time(),
                )
            else:
                # 只有 streaming hint 的站点：hint 从「有」变「无」即生成结束（沿用旧语义）
                stop_gone = saw_stream

            core_max = w_stable + w_stop
            core = (w_stable if stable_ok else 0.0) + (w_stop if stop_gone else 0.0)
            # Stop→Send 状态机确认 = 最强「完成」证据：即便短回复(len<=20)也直接给满核心分，
            # 走下方 grace+hash+结构校验（解决「短回复卡 15s force」问题，待问③）。
            if stop_send_done and text:
                core = core_max
            conf = core / core_max if core_max else 0.0
            if stable_ok:
                reasons.append(f"text stable {stable_ms:.0f}ms>={limit}ms")
            if w_stop and stop_gone:
                reasons.append("stop disappeared" if scfg["stop"] else "streaming hint gone")
            if stop_send_done:
                reasons.append(f"Stop→Send 状态机确认(settle {pol['stop_send_settle_ms']}ms)")
            if w_send and await self._any_visible(page, scfg["send"]):
                conf = min(1.0, conf + 0.10)
                reasons.append("send visible")
            if len(text) > 20:
                conf = min(1.0, conf + w_text)
                reasons.append("assistant text exists")

            # E1.5 无信号站点的专用收尾（第 3 轮咨询 · qwen/deepseek/yuanbao 一致建议）
            # 只给**完全没有 DOM 信号**的站点用。有 stop/send 的站点判据更准，
            # 让它们继续走 E2 的评分路径，别在这里被 8s 提前截断。
            if (not has_stop_send) and not saw_stream:
                ns_ms = pol["no_signal_finish_ms"]
                if stable_since and stable_ms >= ns_ms and len(text) >= 80:
                    reasons.append(
                        f"no-signal finish (stable {stable_ms:.0f}ms>={ns_ms}ms, "
                        f"{len(text)}字符, 无任何 DOM 信号)"
                    )
                    self.last_reply_state = ReplyState(
                        confidence=max(conf, 0.70), reason=reasons, finished=True,
                    )
                    print(f"[driver] {self.adapter.name} reply done: {self.last_reply_state}")
                    return

            # E1. 强制兜底：文本稳定达到 3 倍阈值（且至少 15s）就判完成，不再看评分。
            # 归一化之后基本用不上，留着当最后一道保险（防 selector 全失效时挂死 300s）。
            force_ms = max(limit * 3, 15000)
            if stable_since and stable_ms >= force_ms:
                reasons.append(f"force finish (stable {stable_ms:.0f}ms>={force_ms}ms)")
                self.last_reply_state = ReplyState(
                    confidence=conf, reason=reasons, finished=True,
                )
                # 打出来是为了现场可观测：误判（半截答案/假超时）时能一眼看出是哪条判据在起作用
                print(f"[driver] {self.adapter.name} reply done: {self.last_reply_state}")
                return

            # E2. 达标 → grace + hash 二次校验
            if conf >= pol["done_conf"]:
                await asyncio.sleep(pol["grace_ms"] / 1000)
                verify = await self._last_nonempty_text(page, baseline)
                if self._norm_hash(verify) == self._norm_hash(text):
                    # 【第 2 轮全员咨询 · qwen / deepseek 一致指出】
                    # "文本 N 秒不变" 只说明**没在写了**，不说明**写完了**。
                    # 真实事故：第 1 轮 qwen 的回复截断在 "| qwen | 应"、
                    # 代码块没闭合，但 DOM 确实稳定了 —— 纯靠 stability 判据必然放行。
                    # 所以 hash 相同之后还要再过一道结构完整性：
                    # 代码块配对 / 括号平衡 / 表格行闭合 / 结尾是否半句。
                    # 不完整就继续等（直到 force 兜底接管），而不是当成完成返回。
                    sc_ok, sc_why = structural_complete(verify)
                    if not sc_ok and stable_ms < force_ms:
                        # 只提示一次，别每个 poll 刷一行
                        if sc_why not in incomplete_noticed:
                            incomplete_noticed.add(sc_why)
                            print(f"[driver] {self.adapter.name} 疑似截断({sc_why})，"
                                  f"stable {stable_ms:.0f}ms < force {force_ms}ms，继续等")
                        # 【踩坑 2026-08-31】这里**绝不能重置 stable_since**。
                        # 一重置，stable_ms 归零重算，`stable_ms < force_ms` 就永远成立，
                        # E1 的强制兜底再也触发不了 —— 页面其实早就稳定了，
                        # 却要一路干等到 timeout（300s）才抛超时。
                        # 不重置，让 stable_ms 继续累积，到点由 E1 兜底放行。
                        await asyncio.sleep(self.poll_ms / 1000)
                        continue
                    reasons.append(f"grace {pol['grace_ms']}ms hash unchanged")
                    self.last_reply_state = ReplyState(
                        confidence=conf, reason=reasons, finished=True,
                    )
                    # 打出来是为了现场可观测：误判（半截答案/假超时）时能一眼看出是哪条判据在起作用
                    print(f"[driver] {self.adapter.name} reply done: {self.last_reply_state}")
                    return
                # grace 期间又变了（补 citation / 仍在生成）→ 重置计时继续等
                last_text, stable_since = verify, time.time()
                observe_since = None

            # E3. 观察带（chatgpt 明确给的 0.70~0.90 区间）：
            # 停在这里且 hash 一直不变达到 observe_grace_ms 也判完成——
            # 防止"某个佐证信号在该站点上永远不出现"导致白等到 300s。
            elif conf >= pol["observe_conf"]:
                if observe_since is None:
                    observe_since = time.time()
                elif (time.time() - observe_since) * 1000 >= pol["observe_grace_ms"]:
                    await asyncio.sleep(pol["grace_ms"] / 1000)
                    verify = await self._last_nonempty_text(page, baseline)
                    if self._norm_hash(verify) == self._norm_hash(text):
                        # 同 E2：观察带放行前也要过结构完整性这一关
                        sc_ok, sc_why = structural_complete(verify)
                        if not sc_ok and stable_ms < force_ms:
                            # 同 E2：**不重置 stable_since**，否则 force 兜底永远等不到。
                            if sc_why not in incomplete_noticed:
                                incomplete_noticed.add(sc_why)
                                print(f"[driver] {self.adapter.name} 观察带疑似截断"
                                      f"({sc_why})，继续等到 force {force_ms}ms")
                            await asyncio.sleep(self.poll_ms / 1000)
                            continue
                        reasons.append(
                            f"observe band {pol['observe_grace_ms']}ms hash unchanged"
                        )
                        self.last_reply_state = ReplyState(
                            confidence=conf, reason=reasons, finished=True,
                        )
                        print(f"[driver] {self.adapter.name} reply done: {self.last_reply_state}")
                        return
                    last_text, stable_since = verify, time.time()
                    observe_since = None
            else:
                observe_since = None

            await asyncio.sleep(self.poll_ms / 1000)
        diag = await self._wait_diag(page, anchor_text)
        # 可观测性契约（ChatGPT 第5轮 Q4）：超时是 300s 级高代价事件，结构化留痕便于归因
        obs_emit(self.adapter.name, "WAIT_REPLY", "TIMEOUT",
                 reason=(diag or "")[:300], elapsed_ms=self.reply_timeout * 1000)
        raise TimeoutError(
            f"[{self.adapter.name}] 等待回复超时({timeout}s)"
            f"，末次评分={getattr(self, 'last_reply_state', None)}\n"
            f"    现场：{diag}"
        )

    async def _wait_diag(self, page: Page, anchor_text: str = "") -> str:
        """超时瞬间的现场快照。

        【为什么需要 2026-08-31】qwen 出现过「第 0 次尝试 300s 超时、末次评分=None，
        重试后 4.3s 就拿到 3920 字符」。旧报错只有一句"末次评分=None"，
        既说不清是**选择器没命中**，还是**页面根本没生成**，只能靠重试碰运气。

        超时是罕见的、代价极高（300s）的事件，多花 1 秒 dump 现场完全值得。
        每一段都单独兜异常：诊断代码本身绝不能把真正的超时异常顶掉。
        """
        parts: list[str] = []
        try:
            parts.append(f"url={page.url[:90]}")
        except Exception:
            pass
        try:
            parts.append(f"title={(await page.title())[:40]}")
        except Exception:
            pass

        # 每个 assistant 选择器各报一次命中数和末块预览 —— 这是定位"选择器失效"的关键
        for sel in (self.adapter.assistant_selectors or [])[:3]:
            try:
                n = await page.locator(sel).count()
                preview = ""
                if n:
                    raw = (await page.locator(sel).nth(n - 1).inner_text()) or ""
                    preview = raw.strip()[:80].replace("\n", "\\n")
                parts.append(f"[{sel}] n={n} last={preview!r}")
            except Exception as e:
                parts.append(f"[{sel}] 查询失败 {type(e).__name__}")

        try:
            parts.append(f"streaming={await self._streaming(page)}")
        except Exception:
            pass

        if anchor_text:
            parts.append(f"anchor={anchor_text.strip()[:60]!r}")

        # body 开头：用来判断是否卡在登录页 / 错误页 / 空白页
        try:
            body = (await page.locator("body").inner_text(timeout=2000)) or ""
            parts.append(f"body={body.strip()[:160].replace(chr(10), '|')!r}")
        except Exception:
            pass
        return " ;; ".join(parts)

    # ---------- 抽取 ----------
    async def _extract(self, page: Page) -> str:
        text = await self._last_nonempty_text(page)
        if not text:
            raise RuntimeError(f"[{self.adapter.name}] 页面上没有可抽取的回复")
        return text
