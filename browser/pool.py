"""BrowserPool —— 按 ChatGPT P0/P1/P2 建议重构版
核心改进：
  1. profile_mgr 启动前三检（active → backup → 新建），防 SQLite 库损坏（P0）
  2. 记录 group PID + psutil 进程级健康（P0）
  3. revive_group 四步状态机（reload_page → restart_context → profile_rollback → force_clean）（P0）
  4. 窗口尺寸默认 1280×720 稳定优先，结合 devicePixelRatio 保守缩放（P2）
  5. start() 之后自动挂 HealthMonitor 后台 30s 心跳探针（P0）
  6. ensure_page 跳转后调用 detect_cloudflare，命中自动暂停等你手动（P1）
  7. 正常 stop() 自动 snapshot() 备份（异常不覆盖 backup.zip，ChatGPT P0 明确要求）
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path

from playwright.async_api import async_playwright, BrowserContext, Page

from agents.registry import Adapter
from .profile_mgr import ProfileManager, default_manager
from .guard import HealthMonitor, detect_cloudflare
# 统一异常：CloudflareChallenge 只保留 core.errors 版（guard.py 的重复类已删除，见优先级 c）
from core.errors import CloudflareChallenge
# 统一结构化事件日志（ChatGPT 第5轮 Q4 插队项）：revive 各步升级状态机 emit
from core.observability import emit as obs_emit
# 代理双级健康检查（ChatGPT 第9轮优先级 d）：TCP 探活 + HTTP 真连通，根治「端口可连但转发死」假活
from core.proxy_health import wait_proxy_healthy, ProxyHealthResult, DEFAULT_HTTP_TARGET
# 会话复用/轮换（ChatGPT 第9轮优先级 b）：按 max_turns/max_chars 自动 rotate，逻辑见 browser/session.py
from .session import SessionManager

CF_COOLDOWN_SEC = 900  # ChatGPT 建议：CF 挑战出现后整组下线 15 分钟，避免反复撞 CF 评分

# 关掉 Firefox 的崩溃/会话恢复（2026-09-03 实测定位）：
# profile 涨到 1.1GB 且残留 recovery.jsonlz4 时，Firefox 每次启动都去恢复崩溃前的
# 全部标签页——其中含卡在 CF 验证页的 chatglm——握手 180s 都完不成，表现为
# launch_persistent_context 超时；而同一个 Playwright firefox 用临时 profile 冷启动只要 0.8s。
# 登录态存在 cookies.sqlite，与"恢复上次标签页"无关，关掉它不影响任何站点的登录态。
NO_SESSION_RESTORE_PREFS = {
    "browser.sessionstore.resume_from_crash": False,
    "browser.sessionstore.max_resumed_crashes": 0,
    "browser.startup.page": 0,              # 0=启动打开空白页，不恢复上次会话
    "browser.startup.homepage": "about:blank",
}


class GroupBlocked(RuntimeError):
    """组处于 CF 冷却期等不可用状态。driver 收到后不做无谓重试，直接上抛。"""


class BrowserPool:
    def __init__(self, settings: dict):
        b = settings["browser"]
        self.engine = b.get("engine", "firefox")
        self.headless = b.get("headless", False)
        self.nav_timeout = int(b.get("nav_timeout", 45)) * 1000
        self.session_reuse = b.get("session_reuse", True)
        # 优先级 b：会话轮换阈值（替代原 session_reuse_limit=10000 的纯次数计数）
        sess_cfg = b.get("session", {}) or {}
        self._sm = SessionManager(
            enabled=self.session_reuse,
            max_turns=int(sess_cfg.get("max_turns", 80)),
            max_chars=int(sess_cfg.get("max_chars", 200000)),
            on_rotate=lambda agent, reason: obs_emit(
                agent, "SESSION", "ROTATE", attempt=0, reason=reason
            ),
        )

        # groups 原始配置（profile 相对路径可能是用户老配置写的 ./ff_profile_private_v2 等）
        raw_groups: dict = b.get("groups", {"normal": {"profile": "./ff_profile_normal", "proxy": None}})

        # profile 生命周期：优先用 profiles/<group>/active（三目录结构），
        # 但若 raw_groups.profile 指向的目录已经有可用 profile（含旧 profile 且通过完整性检查）
        # 则**沿用旧目录**，避免 cookie 重新注入；否则切到新三目录。
        self.profiles = default_manager()
        self.groups: dict[str, dict] = {}
        for name, cfg in raw_groups.items():
            raw_profile = cfg.get("profile")
            resolved_profile: str | None = None
            if raw_profile:
                ap = Path(raw_profile)
                if not ap.is_absolute():
                    ap = Path(__file__).resolve().parent.parent / ap
                if ap.exists() and self.profiles.integrity_ok(str(ap)):
                    resolved_profile = str(ap)
            if resolved_profile is None:
                resolved_profile, action = self.profiles.ensure(name)
                print(f"[pool] group={name} profile={resolved_profile} ({action})")
            self.groups[name] = {
                "profile": resolved_profile,
                "proxy": cfg.get("proxy"),
                "user_agent": cfg.get("user_agent"),
                "engine": cfg.get("engine") or b.get("engine", "firefox"),
                "executable_path": cfg.get("executable_path"),
            }

        self._pw = None
        self.contexts: dict[str, BrowserContext] = {}
        # group → 浏览器主进程 PID（psutil 探活用）
        self.group_pids: dict[str, int | None] = {}
        # group → driver 最近活动时间（HealthMonitor 活动期禁 revive，防误杀在途请求）
        self._last_activity: dict[str, float] = {}
        # group → 正在等待回复的 agent 集合（**连坐保护**用，见 revive_group）
        # 【事故 2026-08-31】doubao 一家发送失败 → revive_group(normal) → 第②步
        # close context，把同组 qwen / yuanbao / chatglm 的页面全部关掉，
        # 三家在 70.2s 同时 TargetClosedError。一个站点失败拖垮三个。
        # 这正是模型们反复警告的「共享 Profile = 共享故障域」。
        self._busy: dict[str, set[str]] = {}
        # group → agent → Page。reload 时要靠它认出"这一页是谁的"
        self._busy_pages: dict[str, dict[str, Page]] = {}
        # ChatGPT 建议：CF 挑战后整组冷却（GROUP_CF_BLOCKED），不再无限等待撞评分
        self._cf_blocked_until: dict[str, float] = {}
        # 会话状态（session_urls.json）现由 SessionManager 持有，见 browser/session.py
        # Q1-③ 恢复 prompt：记录"哪个 agent 的页面刚被 revive 过"。
        # pipeline 在下次向该 agent 发问前 consume 一次，决定要不要 prepend 恢复 prompt。
        self._revived: dict[str, bool] = {}
        self._monitor = HealthMonitor(self, interval_sec=30)
        # stop 时是否允许覆盖 backup（异常 revive 路径 → False）
        self._clean_stop = True
        # #223（R10 问题 3）：proxy 出口身份跟踪。配置 proxy_identity_provider(group)->str
        # （如经代理探活取出口 IP）后，check_proxy_identity 在出口 IP 变化时返回 True，
        # 触发 orchestrator 把该组 agent 标 SESSION_SUSPECT 并 revalidate（不修旧 cf_clearance）。
        # 默认未配置 → check_proxy_identity 恒 False（不误触发）。
        self.proxy_identity_provider = None
        self._proxy_identity: dict[str, str] = {}

    # ---------- 会话记忆（委托 SessionManager；轮换/阈值逻辑见 browser/session.py） ----------
    def remembered_session(self, adapter: Adapter) -> str | None:
        return self._sm.remembered_session(adapter)

    def remember_session(self, adapter: Adapter, url: str, *, reply_chars: int = 0):
        self._sm.remember_session(adapter, url, reply_chars=reply_chars)

    def forget_sessions(self):
        self._sm.forget()

    # ---------- 视口尺寸（P2：1280×720 稳定优先 + DPR 保守缩） ----------
    def _viewport(self, w: int, h: int, dpr: float = 1.0) -> dict:
        # 以 CSS 像素为准：若 DPR>1 把尺寸再乘个安全系数
        safe_dpr = 1.0 if not dpr or dpr <= 1.0 else (1.0 / float(dpr))
        bw = int(1280 * safe_dpr) if dpr and dpr > 1 else 1280
        bh = int(720 * safe_dpr) if dpr and dpr > 1 else 720
        vw = max(960, min(bw, int(w) if w else bw))
        vh = max(600, min(bh, int(h) if h else bh))
        return {"width": vw, "height": vh}

    # ---------- 生命周期 ----------
    def _wait_profile_unlocked(self, profile_path: str, timeout: float = 20.0):
        """taskkill /F 后 Firefox 子进程可能几秒才释放 profile 锁；
        直接重启会命中 delayedStartupPromise/window null（主窗口起不来）。
        这里用 psutil 等所有引用本 profile 的 firefox 进程退出 + 删锁文件。"""
        norm = os.path.normpath(profile_path).lower()
        try:
            import psutil  # type: ignore
        except Exception:
            psutil = None
        deadline = time.time() + timeout
        while time.time() < deadline:
            busy = False
            if psutil:
                try:
                    for p in psutil.process_iter(["name", "cmdline"]):
                        info = p.info or {}
                        if "firefox" not in str(info.get("name", "")).lower():
                            continue
                        try:
                            cmd = " ".join(info.get("cmdline") or []).lower().replace("/", "\\")
                        except Exception:
                            cmd = ""
                        if norm and norm in cmd:
                            busy = True
                            break
                except Exception:
                    pass
            if not busy:
                break
            time.sleep(1.0)
        # 删锁
        for lockn in (".parent.lock", "lock"):
            try:
                f = Path(profile_path) / lockn
                if f.exists():
                    f.unlink()
            except Exception:
                pass

    async def _launch_group(self, name: str):
        g = self.groups[name]
        profile_path = g["profile"]
        os.makedirs(profile_path, exist_ok=True)

        # ChatGPT 建议：socks5 断开时【不要 fallback 直连】（IP 变化会触发 CF 重挑战+登录异常），
        # 而是 pause 组并每 60s 探测代理，恢复后再启动（最长等 30 分钟）。
        # 优先级 d 升级为双级健康检查：TCP 探活 + 经代理真实请求目标，连「端口在但转发死」
        # 的假活也能在启动前暴露，避免启动后才在「模型无响应」处踩坑浪费整轮。
        if g["proxy"]:
            http_targets = g.get("http_targets")
            if not http_targets:
                http_targets = [g.get("http_target") or DEFAULT_HTTP_TARGET]

            def _on_unhealthy(h: ProxyHealthResult):
                print(f"[pool] group={name} 代理尚未健康（{h.level}）："
                      f"{h.tcp_error or h.http_error}；60s 后重试…")

            try:
                h = await wait_proxy_healthy(
                    g["proxy"], http_targets=http_targets, on_status=_on_unhealthy,
                )
            except Exception as e:  # 探活自身异常不能连累启动流程
                h = ProxyHealthResult(proxy=g["proxy"], tcp_error=f"check error: {e}")
            if not h.healthy:
                raise RuntimeError(
                    f"代理 {g['proxy']} 30 分钟未恢复（{h.level}："
                    f"{h.tcp_error or h.http_error}），放弃启动组 {name}"
                )
            print(f"[pool] group={name} 代理双级健康，继续启动（{h.detail()}）")

        # 等旧进程释放 profile 锁（防 delayedStartupPromise 竞态）
        await asyncio.to_thread(self._wait_profile_unlocked, profile_path)

        launcher = getattr(self._pw, g["engine"])
        kwargs = {
            "headless": self.headless,
            # 先用保守 1280×720 启动，后面根据真实屏幕再 set_viewport_size 调一次
            "viewport": {"width": 1280, "height": 720},
        }
        if g["proxy"]:
            kwargs["proxy"] = {"server": g["proxy"]}
        if g.get("user_agent"):
            kwargs["user_agent"] = g["user_agent"]
        if g.get("executable_path"):
            kwargs["executable_path"] = g["executable_path"]
        if g["engine"] == "firefox":
            # 见 NO_SESSION_RESTORE_PREFS 注释：崩溃恢复会让启动慢到超时，登录态不受影响
            kwargs["firefox_user_prefs"] = dict(NO_SESSION_RESTORE_PREFS)

        # 启动 + 窗口可用性验证（最多 3 次）：new_page 失败 = 主窗口没起来 → 关掉重来
        last_err: Exception | None = None
        for attempt in range(3):
            try:
                ctx = await launcher.launch_persistent_context(profile_path, **kwargs)
            except Exception as e:
                last_err = e
                print(f"[pool] group={name} launch 失败({attempt+1}/3): {type(e).__name__}")
                await asyncio.sleep(5)
                await asyncio.to_thread(self._wait_profile_unlocked, profile_path)
                continue
            try:
                # 窗口验证复用启动自带的初始页（绝不 new_page —— 那是空白 New Tab 越积越多的根源，
                # 且 Firefox 刚启动时 new_page 可能抛 delayedStartupPromise 假阴性）
                probe = ctx.pages[0] if ctx.pages else await ctx.new_page()
                await probe.goto("about:blank", timeout=10000)
                await probe.evaluate("() => document.title")
                # 真实屏幕 + DPR 自适应（ChatGPT P2 建议）
                try:
                    info = await probe.evaluate(
                        "() => ({w: screen.availWidth, h: screen.availHeight, dpr: window.devicePixelRatio})"
                    ) or {}
                    vp = self._viewport(int(info.get("w", 1280)), int(info.get("h", 720)), float(info.get("dpr", 1)))
                    await probe.set_viewport_size(vp)
                except Exception:
                    pass
                # 探测页不关闭（留给 ensure_page 复用），只关掉多余的空白页
                blanks = [p for p in ctx.pages if (p.url or "").startswith("about:")]
                for extra in blanks[1:]:
                    try:
                        await extra.close()
                    except Exception:
                        pass
                self.contexts[name] = ctx
                await ctx.add_init_script(
                    "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
                )
                self.group_pids[name] = self._guess_main_pid(name)
                print(f"[pool] group={name} {g['engine']} launched ✓ (pid={self.group_pids.get(name)})")
                return
            except Exception as e:
                last_err = e
                print(f"[pool] group={name} 窗口验证失败({attempt+1}/3): {type(e).__name__} → 重启实例")
                try:
                    await ctx.close()
                except Exception:
                    pass
                await asyncio.sleep(5)
                await asyncio.to_thread(self._wait_profile_unlocked, profile_path)
        raise last_err or RuntimeError(f"group {name} 启动失败")

    def _guess_main_pid(self, group: str) -> int | None:
        """按【本组 profile 路径出现在命令行】精确匹配该组的 firefox 主进程；
        匹配不到才退化为最老的 firefox 进程。"""
        try:
            import psutil  # type: ignore
        except Exception:
            return None
        profile = self.groups.get(group, {}).get("profile") or ""
        norm = os.path.normpath(profile).lower()
        best_pid: int | None = None
        best_ct: float | None = None
        try:
            for p in psutil.process_iter(["pid", "name", "create_time", "cmdline"]):
                info = p.info or {}
                if "firefox" not in str(info.get("name", "")).lower():
                    continue
                if not profile:
                    continue
                try:
                    cmd = " ".join(info.get("cmdline") or []).lower().replace("/", "\\")
                except Exception:
                    cmd = ""
                if norm in cmd:
                    pid_i = int(info["pid"])
                    ct = float(info.get("create_time") or 0)
                    if best_pid is None or ct < best_ct:
                        best_pid, best_ct = pid_i, ct
        except Exception:
            return None
        # 匹配不到本组 profile 就返回 None（绝不 fallback 到"最老 firefox"——
        # 那会把另一组的进程记到本组头上，pid 全串）
        return best_pid

    def note_activity(self, group: str):
        """driver ask 期间调用：HealthMonitor 看到近期活动就不复活本组（防误杀在途请求）"""
        self._last_activity[group] = time.time()

    def group_busy(self, group: str, window: float = 150.0) -> bool:
        return time.time() - self._last_activity.get(group, 0) < window

    # ---------- 连坐保护：记录"谁正在等回复" ----------

    def mark_busy(self, group: str, agent: str, page: Page | None = None) -> None:
        """driver 开始等回复时登记。revive 靠它判断会不会连坐别的站点。"""
        self._busy.setdefault(group, set()).add(agent)
        if page is not None:
            self._busy_pages.setdefault(group, {})[agent] = page
        self.note_activity(group)

    def mark_idle(self, group: str, agent: str) -> None:
        """driver 结束（成功/失败/异常都走这里）时注销。"""
        self._busy.get(group, set()).discard(agent)
        self._busy_pages.get(group, {}).pop(agent, None)

    def busy_others(self, group: str, agent: str) -> list[str]:
        """除 agent 自己以外，本组还有谁在等回复。"""
        return sorted(self._busy.get(group, set()) - {agent})

    # ---------- Q1-③ 恢复 prompt：revive 标记 ----------
    def mark_revived(self, group: str, culprit: str | None = None) -> None:
        """标记本组有 agent 的页面刚被「真正重启」（context 重建 / profile rollback / force clean）。

        culprit 给定 → 只标它自己（driver 触发，知道是谁）；
        culprit 为 None（HealthMonitor force revive，整组确实无响应）→ 标整组在途 agent。
        step① 轻量 reload 不标：SPA 会重新拉回会话历史，模型没丢上下文，无需恢复 prompt。
        """
        if culprit:
            self._revived[culprit] = True
        else:
            for a in self._busy.get(group, set()):
                self._revived[a] = True

    def consume_revived(self, agent: str) -> bool:
        """消费一次"刚 revive"标记：返回 True 并清零（一次性、仅触发一次恢复 prompt）。"""
        if self._revived.get(agent):
            self._revived[agent] = False
            return True
        return False

    def _page_busy(self, page: Page, group: str, culprit: str) -> bool:
        """这一页是不是「除 culprit 之外某个正在等回复的 agent」的？"""
        for agent, p in self._busy_pages.get(group, {}).items():
            if agent != culprit and p is page:
                return True
        return False

    def _take_blank_page(self, ctx: BrowserContext) -> Page | None:
        """取一个现成的 about:blank 页复用。
        之前每次 new_page 都会让窗口多一个空白 New Tab（初始页永远留着没人用），
        复用后空白 tab 不再越积越多。"""
        for p in ctx.pages:
            u = p.url or ""
            if u == "about:blank" or u.startswith("about:newtab") or u.startswith("about:home"):
                return p
        return None

    async def revive_group(self, name: str, escalate: bool = False,
                           culprit: str | None = None, only_page=None,
                           force: bool = False) -> bool:
        """ChatGPT P0 建议：重启不是 retry，而是升级状态机
        步骤（每步失败进入下一步）：
          ① try reload 每个已打开 page（轻量）
          ② close context 重开（中量）
          ③ profile_rollback：把当前 active 归档，从 backup.zip 恢复或新建（重量，需要 cookie 重新注入由调用方处理）
          ④ force_clean：taskkill 残留进程（Win 下用 os.kill/taskkill 兜底）
        escalate=True 直接从 ② 开始（被 HealthMonitor 触发）。

        参数：
          culprit   —— 谁触发了这次 revive。用于连坐判断。
          only_page —— 只 reload 这一页（其他人的页面碰都别碰）。
          force     —— **无视连坐保护**强制执行。只有 HealthMonitor 该用它。

        返回：是否真的执行了重启（False = 因连坐保护主动放弃）。

        关于 force 与 escalate 的区别（2026-08-31 第二次事故后才想清楚）：
          escalate 只是"从第几步开始"的状态机档位，driver 重试到 attempt>=3 就会置 True，
          它**不代表整组坏了**，只代表这一家自己没救回来。
          拿 escalate 当"可以连坐"的通行证是错的——实测 doubao 重试到第三次就把
          qwen/yuanbao/chatglm 三家一起干掉了（86s 同时 TargetClosedError）。
          只有 HealthMonitor 连续探针失败（整组确实无响应）才配 force=True。
        """
        print(f"[pool] revive_group({name}) escalate={escalate}"
              + (f" culprit={culprit}" if culprit else ""))
        self._clean_stop = False  # 异常路径禁止覆盖 backup.zip

        ctx = self.contexts.get(name)
        if ctx is not None and not escalate:
            # ① 轻量：reload 已开 tab。
            # 【踩坑 2026-08-31】原来无差别 reload **所有**页面，等于把同组其他站点
            # 正在生成的回复一起刷掉。改为：给了 only_page 就只刷那一页；
            # 没给就跳过所有「正在等回复」的页面。
            try:
                pages = [only_page] if only_page is not None else list(ctx.pages)
                reloaded = 0
                for p in pages:
                    if p is None or p.is_closed():
                        continue
                    if culprit is not None and only_page is None and self._page_busy(p, name, culprit):
                        continue
                    try:
                        await p.reload(timeout=15000)
                        reloaded += 1
                    except Exception:
                        pass
                # reload 后做一次健康探针：evaluate title
                probe_target = only_page if only_page is not None else (
                    ctx.pages[0] if ctx.pages else None)
                if probe_target is not None and not probe_target.is_closed():
                    try:
                        await probe_target.evaluate("() => document.title", timeout=5000)
                        print(f"[pool] revive({name}) step① reload OK（{reloaded} 页）")
                        obs_emit(name, "REVIVE", "STEP1_RELOAD_OK", reason=f"{reloaded} 页")
                        return True
                    except Exception:
                        pass
            except Exception:
                pass

        # ② 中量：关掉 context 再启动新的。**这一步会连坐全组**，必须先查。
        others = self.busy_others(name, culprit) if culprit else []
        if others and not force:
            print(f"[pool] revive({name}) **放弃整组重启**：{', '.join(others)} 正在等回复，"
                  f"关 context 会把他们一起干掉（2026-08-31 事故：doubao 一家失败"
                  f"拖垮 qwen/yuanbao/chatglm 三家）。本次只做单页自救。")
            obs_emit(name, "REVIVE", "GAVE_UP_BUSY_OTHERS",
                     reason=f"放弃整组重启: {others}")
            # 单页自救：把 culprit 自己的页面 reload 一次就收工。
            # 整组真坏了的话，HealthMonitor 会在所有人都空闲后（note_activity 窗口过期）
            # 用 force=True 重来，不会漏掉。
            if only_page is not None and not only_page.is_closed():
                try:
                    await only_page.reload(timeout=15000)
                except Exception:
                    pass
            return False

        # ② 中量：关掉 context 再启动新的（profile 目录仍用当前 active）
        old = self.contexts.pop(name, None)
        if old:
            try:
                await old.close()
            except Exception:
                pass
        try:
            if self._pw is None:
                await self.start()
                if name in self.contexts:
                    return
            else:
                await self._launch_group(name)
                obs_emit(name, "REVIVE", "STEP2_CONTEXT_RESTART")
                self.mark_revived(name, culprit)
                return
        except Exception as e:
            print(f"[pool] revive({name}) step② context restart fail: {type(e).__name__}: {e}")

        # ③ 重量：profile rollback（把当前 active 归档 quarantine，恢复 backup 或新建）
        print(f"[pool] revive({name}) step③ profile rollback…")
        self.group_pids.pop(name, None)
        self.profiles.ensure(name)  # quarantine 坏 active + 从 backup 恢复/新建
        # 重写 self.groups[name].profile 指向新 active（下次 _launch_group 用）
        self.groups[name]["profile"] = self.profiles.active_path(name)
        try:
            if self._pw is None:
                await self.start()
            else:
                await self._launch_group(name)
            print(f"[pool] revive({name}) step③ rollback OK（cookie 需要调用方重新注入）")
            obs_emit(name, "REVIVE", "STEP3_ROLLBACK_OK")
            self.mark_revived(name, culprit)
            return
        except Exception as e:
            print(f"[pool] revive({name}) step③ rollback fail: {e}")

        # ④ 兜底：杀进程清锁
        print(f"[pool] revive({name}) step④ force clean…")
        obs_emit(name, "REVIVE", "STEP4_FORCE_CLEAN")
        self.mark_revived(name, culprit)
        try:
            import psutil  # type: ignore
            for p in psutil.process_iter(["pid", "name"]):
                try:
                    nm = str((p.info or {}).get("name", "")).lower()
                    if "firefox" in nm:
                        try:
                            p.terminate()
                        except Exception:
                            try:
                                p.kill()
                            except Exception:
                                pass
                except Exception:
                    continue
        except Exception:
            pass
        time.sleep(3)
        # 最后再兜底起一次；再失败就抛
        if self._pw is None:
            await self.start()
        else:
            await self._launch_group(name)

    async def start(self):
        if self._pw:
            self._monitor.start()
            return
        self._pw = await async_playwright().start()
        for name in list(self.groups.keys()):
            try:
                await self._launch_group(name)
            except Exception as e:
                self.contexts.pop(name, None)
                self.group_pids.pop(name, None)
                print(f"[pool] group={name} 启动失败（跳过）: {type(e).__name__}: {e}")
        # 起好之后开启 30s 健康探针后台
        self._monitor.start()

    def context_for(self, adapter: Adapter) -> BrowserContext:
        if not self.contexts:
            raise RuntimeError("浏览器实例未启动，请先调用 pool.start()")
        ctx = self.contexts.get(adapter.group)
        if ctx is None:
            ctx = next(iter(self.contexts.values()))
        return ctx

    def find_page(self, adapter: Adapter) -> Page | None:
        try:
            for page in self.context_for(adapter).pages:
                if any(m in (page.url or "") for m in adapter.url_match):
                    return page
        except Exception:
            return None
        return None

    async def _check_cf(self, page: Page, adapter=None, grace_sec: float = 30.0):
        """任何 goto 之后统一检测 CF（ChatGPT P1 建议）。

        优先级 c 行为（不再静默轮询 10 分钟）：
        - 命中后先给 ≤30s「秒过」宽限：CF 有时加载瞬间就放行的，宽限内自动通过则直接返回；
        - 宽限内仍未通过 → 标记**整组冷却**（CF_COOLDOWN_SEC，避免同组其它 agent 反复撞 CF 评分）
          并立即 raise core.errors.CloudflareChallenge（带 agent/group，action="manual_required"），
          交给 orchestrator.ask_one 做人工暂停（打开浏览器等你过验证）。
        - 用户手动过完验证后，orchestrator 调 clear_cf_cooldown 解除整组冷却并重试；
          ensure_page 入口的 GroupBlocked 检查在此期间让同组其它 agent 快速失败，不重复弹暂停。
        - 页面死亡立即返回（交给 driver 的升级恢复流程处理）。
        """
        try:
            await asyncio.sleep(1.5)  # 等 CF 重定向/iframe 插入
            hit = await detect_cloudflare(page)
        except Exception:
            hit = None
        if hit is None:
            return
        # ≤30s 自动通过宽限：CF 有时 1~2s 内秒过（站点刚加载的瞬时校验）。
        # 要求「连续两次」探测均消失才放行（ChatGPT 20260831-2037）：避免单次巧合
        # （CF DOM 暂时消失但页面仍在跳转/验证中）误判为已通过。
        grace = float(grace_sec)
        g_deadline = time.time() + grace
        consecutive_clear = 0
        while time.time() < g_deadline:
            await asyncio.sleep(3)
            try:
                if page.is_closed():
                    return  # 页面死了，交给上层升级恢复
                if await detect_cloudflare(page) is None:
                    consecutive_clear += 1
                    if consecutive_clear >= 2:
                        return  # 连续两次探测均消失 → 真秒过
                else:
                    consecutive_clear = 0
            except Exception:
                return
        # 宽限内未自动通过 → 标记整组冷却 + 抛人工暂停信号（orchestrator 接）
        group = adapter.group if adapter is not None else (
            next((n for n, ctx in self.contexts.items() if ctx is page.context), None) or "?"
        )
        self._cf_blocked_until[group] = time.time() + CF_COOLDOWN_SEC
        raise CloudflareChallenge(
            message=hit,
            agent=getattr(adapter, "name", None),
            group=group,
            retryable=False,
            action="manual_required",
        )

    def clear_cf_cooldown(self, group: str) -> None:
        """人工过完 CF 验证后，由 orchestrator.ask_one 调用来解除整组冷却，允许重试。
        无该 group 记录时静默 no-op。"""
        self._cf_blocked_until.pop(group, None)

    # ---------- #223：proxy 出口身份变化检测（触发 SESSION_SUSPECT → revalidate） ----------
    def check_proxy_identity(self, group: str) -> bool:
        """若配置了 proxy_identity_provider，比较本次与上次出口身份；变化返回 True 并刷新记录。

        出口 IP 一变（SOCKS5 代理轮换节点），旧 cf_clearance 必然失效，必须 revalidate
        会话而非保留旧 clearance（见 core/session_state 不变量）。未配置 provider 则恒 False，
        绝不误触发。探测自身异常也当 False（不影响正常 ask）。
        """
        if self.proxy_identity_provider is None:
            return False
        try:
            cur = self.proxy_identity_provider(group)
        except Exception:
            return False
        if not cur:
            return False
        prev = self._proxy_identity.get(group)
        self._proxy_identity[group] = cur
        return prev is not None and prev != cur

    # 没有 ready_function 的站点用这个兜底：页面得真的渲染出东西（有输入框，或有实质正文）
    _GENERIC_READY_JS = """() => {
      if (!document.body) return false;
      const hasInput = !!document.querySelector(
        "textarea, input[type='text'], div[contenteditable='true'], .ql-editor, div[role='textbox']"
      );
      const txt = (document.body.innerText || '').trim();
      return hasInput || txt.length > 50;
    }"""

    async def _page_ready(self, page: Page, adapter: Adapter, timeout: float = 6.0) -> bool:
        """页面是否**真的可用**，而不只是 URL 对得上。"""
        rf = adapter.__dict__.get("ready_function")
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                if page.is_closed():
                    return False
                if rf:
                    if await page.evaluate(rf):
                        return True
                elif await page.evaluate(self._GENERIC_READY_JS):
                    return True
            except Exception:
                pass
            await asyncio.sleep(0.8)
        return False

    async def ensure_page(self, adapter: Adapter) -> Page:
        # CF 冷却检查：冷却期内快速失败（GroupBlocked），driver 不做无谓重试
        until = self._cf_blocked_until.get(adapter.group, 0)
        if time.time() < until:
            raise GroupBlocked(
                f"组 {adapter.group} CF 冷却中，还剩 {int(until - time.time())}s"
            )
        page = self.find_page(adapter)
        if page is not None and "about:blank" not in (page.url or ""):
            # 【2026-08-31 修】Firefox 会话恢复的标签页是**懒加载**的：URL 与适配器匹配，
            # 但 DOM 可能还是空的（要点开才真正加载）。直接返回会让 driver._locate 白等 20s
            # 然后报"未找到元素"——全员咨询第 1/2 轮 6~7 个站点在第 0 次尝试集体失败、
            # revive 后又集体恢复，就是这个原因（revive 会强制 goto，页面才真正加载）。
            if await self._page_ready(page, adapter):
                return page
            try:
                await page.goto(page.url or adapter.url, timeout=self.nav_timeout)
                await asyncio.sleep(2.0)
                await self._check_cf(page, adapter)
            except CloudflareChallenge:
                raise
            except Exception:
                pass
            if await self._page_ready(page, adapter):
                return page
        ctx = self.context_for(adapter)
        resume = self.remembered_session(adapter)
        new_page = False
        if resume:
            if page is None:
                # 复用现成空白页（没有才 new_page），窗口里不再无限堆 New Tab
                page = self._take_blank_page(ctx) or await ctx.new_page()
                new_page = True
            try:
                await page.goto(resume, timeout=self.nav_timeout)
                # 优先等页面真就绪（ready_function / 通用 ready），避免盲目 sleep(2.5) 返回还没加载完的会话
                await self._page_ready(page, adapter, timeout=8.0)
                await self._check_cf(page, adapter)
                return page
            except CloudflareChallenge:
                raise
            except Exception:
                pass  # 会话失效降级新会话
        if page is None:
            page = self._take_blank_page(ctx) or await ctx.new_page()
            new_page = True
        try:
            await page.goto(adapter.url, timeout=self.nav_timeout)
        except CloudflareChallenge:
            raise
        except Exception:
            # 首次 goto 超时也让 CF 先跑一轮看是不是被拦
            await self._check_cf(page, adapter)
        if new_page:
            await self._check_cf(page, adapter)
        return page

    async def stop(self):
        try:
            await self._monitor.stop()
        except Exception:
            pass
        # 正常关闭 → 做一次 profile snapshot backup（异常路径不覆盖 backup.zip，ChatGPT 明确要求）
        if self._clean_stop:
            for name in self.groups:
                # snapshot 有 1h 节流冷却，正常关闭不会超频繁
                self.profiles.snapshot(name, force=False)
        for name, ctx in list(self.contexts.items()):
            try:
                await ctx.close()
            except Exception:
                pass
        self.contexts.clear()
        self.group_pids.clear()
        if self._pw:
            try:
                await self._pw.stop()
            except Exception:
                pass
            self._pw = None
