"""代理双级健康检查（ChatGPT 第9轮优先级 d）。

为什么需要它：
  browser/pool.py 原 `_proxy_reachable` 只做 **TCP 探活**（端口可连 = 代理活）。
  但「端口可连」≠「代理真能转发」：代理进程卡死、上游断链、认证失效时，
  TCP 仍能连上端口，却永远转发不出去。此时 orchestrator 误以为代理健康，
  照常启动浏览器走代理，浪费一整轮才在「模型无响应」处发现代理坏了
  （与 claude LoginExpired 浪费整轮同源 —— 都是「先用一次才知道不可用」）。

双级健康检查：
  L1 TCP 探活：socket.create_connection 到代理 host:port，确认代理进程 / 端口在。
  L2 HTTP 真连通：经代理发真实请求到目标（默认 chatgpt.com），确认代理真能转发。
  两级任一级失败 = 代理不可用。
    - L1 没过（端口都没了）→ level="down"，宜等待代理进程恢复；
    - L1 过、L2 没过（端口在但转发死）→ level="tcp_only"，即「假活」，
      同样宜等待上游恢复，但比原逻辑更早暴露，不会启动后才在模型无响应处踩坑。

设计（与 core/failover.py 一致）：
  - 网络原语 **依赖注入**（tcp_probe / http_probe），本模块不碰浏览器，可独立单测；
  - L2 默认目标走配置 http_targets，缺省 chatgpt.com（被代理组主要访问的站点）；
    多目标取「任一可达」即算转发成功，避免单站点抖动误判代理死；
  - 纯标准库实现：HTTP 代理走 urllib（https 目标自动 CONNECT 隧道），
    socks5 走原生 socket 手撸 SOCKS 握手 —— 不引入 PySocks / httpx[socks] 等第三方依赖。
"""
from __future__ import annotations

import asyncio
import socket
import ssl
import time
from dataclasses import dataclass
from urllib.parse import urlparse

# L2 默认目标：被代理的组主要访问 chatgpt，用它验证「代理真能翻出去」。
DEFAULT_HTTP_TARGET = "https://chatgpt.com"


@dataclass
class ProxyHealthResult:
    """单轮双级检查结果。

    `healthy` = L1 与 L2 都过；`level` 区分失败层级，供 orchestrator 决定
    wait_proxy（tcp_only / down 都先等恢复，按 ChatGPT 共识「不 fallback 直连」）
    还是结合 ProxyDownError 语义处理。
    """

    proxy: str
    tcp_ok: bool = False
    tcp_error: str = ""
    tcp_ms: float = 0.0
    http_ok: bool = False
    http_error: str = ""
    http_ms: float = 0.0
    # L2 实际通过的目标（多目标取任一）；全失败时为空
    http_via: str = ""

    @property
    def healthy(self) -> bool:
        """双级都过才算健康 —— 根治「端口可连但转发死」的假活。"""
        return self.tcp_ok and self.http_ok

    @property
    def level(self) -> str:
        """down / tcp_only / dual —— 供 orchestrator 区分 wait vs ProxyDown。"""
        if not self.tcp_ok:
            return "down"      # 代理进程 / 端口都没了
        if not self.http_ok:
            return "tcp_only"  # 端口在但转发死（假活，宜等待恢复）
        return "dual"         # 真健康

    def detail(self) -> str:
        return (
            f"proxy={self.proxy} level={self.level} "
            f"tcp={'OK' if self.tcp_ok else 'FAIL:' + self.tcp_error}({self.tcp_ms:.0f}ms) "
            f"http={'OK' if self.http_ok else 'FAIL:' + self.http_error}({self.http_ms:.0f}ms)"
            + (f" via={self.http_via}" if self.http_via else "")
        )


# ---------- 真实探活原语（可注入，便于单测 mock）----------


def _tcp_probe(proxy: str, timeout: float = 3.0) -> tuple[bool, str, float]:
    """L1：TCP 连接代理 host:port。对 socks5 / http 代理都只确认「监听在」。

    返回 (ok, error, 耗时ms)。代理连不上端口 = 代理进程 / 端口都没了。
    """
    try:
        u = urlparse(proxy)
        host = u.hostname or "127.0.0.1"
        port = u.port or (1080 if (u.scheme or "").startswith("socks") else 8080)
        t0 = time.time()
        with socket.create_connection((host, port), timeout=timeout):
            return True, "", (time.time() - t0) * 1000.0
    except Exception as e:  # noqa: BLE001 —— 探活要把一切异常归一为「不通」
        return False, f"{type(e).__name__}: {e}", 0.0


def _http_probe(proxy: str, target: str, timeout: float = 8.0) -> tuple[bool, str, float, str]:
    """L2 单目标：经代理发真实请求到 target，确认转发可达。

    返回 (ok, error, 耗时ms, via_target)。
    - http/https 代理：urllib + ProxyHandler（stdlib；https 目标自动走 CONNECT 隧道）。
    - socks5/socks5h/socks4：原生 socket 手撸 SOCKS 握手 → 连 target → 发最小 HTTP 请求读状态。
    拿到任何 HTTP 响应（含 4xx/5xx）都算「代理把请求送到了、目标回了」= 转发可达。
    """
    scheme = (urlparse(proxy).scheme or "").lower()
    t0 = time.time()
    try:
        if scheme in ("http", "https"):
            return _http_probe_http_proxy(proxy, target, timeout, t0)
        if scheme in ("socks5", "socks5h", "socks4", "socks4a"):
            return _http_probe_socks(proxy, target, timeout, t0)
        return False, f"unsupported proxy scheme: {scheme!r}", 0.0, ""
    except Exception as e:  # noqa: BLE001
        return False, f"{type(e).__name__}: {e}", (time.time() - t0) * 1000.0, ""


def _http_probe_http_proxy(proxy, target, timeout, t0) -> tuple[bool, str, float, str]:
    import urllib.error
    import urllib.request

    handlers = {k: proxy for k in ("http", "https")}
    opener = urllib.request.build_opener(urllib.request.ProxyHandler(handlers))
    req = urllib.request.Request(
        target, method="HEAD",
        headers={"User-Agent": "Mozilla/5.0 proxy-health-probe"},
    )
    try:
        with opener.open(req, timeout=timeout) as r:
            _ = r.status
            return True, "", (time.time() - t0) * 1000.0, target
    except urllib.error.HTTPError as e:
        # 4xx/5xx 也算「通了」：代理确实把请求送到、目标回了 —— 转发可达。
        if e.code:
            return True, f"http_status={e.code}", (time.time() - t0) * 1000.0, target
        return False, f"HTTPError {e}", (time.time() - t0) * 1000.0, ""
    except Exception as e:  # noqa: BLE001 —— 连接级失败（代理没把请求送出去）
        return False, f"{type(e).__name__}: {e}", (time.time() - t0) * 1000.0, ""


def _http_probe_socks(proxy, target, timeout, t0) -> tuple[bool, str, float, str]:
    pu = urlparse(proxy)
    phost = pu.hostname or "127.0.0.1"
    pport = pu.port or 1080
    user = pu.username
    pwd = pu.password
    tu = urlparse(target)
    thost = tu.hostname or "127.0.0.1"
    tport = tu.port or (443 if tu.scheme == "https" else 80)
    tls = tu.scheme == "https"

    s = socket.create_connection((phost, pport), timeout=timeout)
    try:
        s.settimeout(timeout)
        # --- SOCKS5 握手（RFC 1928）---
        offered = b"\x00" if not (user or pwd) else b"\x00\x02"
        s.sendall(b"\x05" + bytes([len(offered)]) + offered)
        greeting = s.recv(2)
        if len(greeting) < 2 or greeting[0] != 0x05:
            return False, "bad socks version", (time.time() - t0) * 1000.0, ""
        method = greeting[1]
        if method == 0x02:  # 用户名/密码认证（RFC 1929）
            ub = (user or "").encode()
            pb = (pwd or "").encode()
            s.sendall(b"\x01" + bytes([len(ub)]) + ub + bytes([len(pb)]) + pb)
            auth = s.recv(2)
            if len(auth) < 2 or auth[0] != 0x01 or auth[1] != 0x00:
                return False, "socks auth failed", (time.time() - t0) * 1000.0, ""
        elif method == 0xFF:
            return False, "socks no acceptable method", (time.time() - t0) * 1000.0, ""

        # --- CONNECT 命令（ATYP=3 域名）---
        hb = thost.encode()
        s.sendall(b"\x05\x01\x00\x03" + bytes([len(hb)]) + hb + tport.to_bytes(2, "big"))
        rep = s.recv(10)
        if len(rep) < 2 or rep[1] != 0x00:
            code = rep[1] if len(rep) >= 2 else "?"
            return False, f"socks connect failed rep={code}", (time.time() - t0) * 1000.0, ""

        # --- 隧道已建立：发最小 HTTP 请求，读状态行 ---
        if tls:
            ctx = ssl.create_default_context()
            s = ctx.wrap_socket(s, server_hostname=thost)
        req_line = (
            f"GET / HTTP/1.1\r\nHost: {thost}\r\nConnection: close\r\n"
            f"User-Agent: proxy-health\r\n\r\n"
        ).encode()
        s.sendall(req_line)
        buf = b""
        while b"\r\n" not in buf:
            chunk = s.recv(4096)
            if not chunk:
                break
            buf += chunk
        status_line = buf.split(b"\r\n", 1)[0].decode(errors="replace")
        if not status_line:
            return False, "no http response through proxy", (time.time() - t0) * 1000.0, ""
        return True, f"http_status_line={status_line}", (time.time() - t0) * 1000.0, target
    finally:
        try:
            s.close()
        except Exception:
            pass


# ---------- 对外 API（async，依赖注入便于单测）----------


async def check_proxy_health(
    proxy: str,
    *,
    tcp_timeout: float = 3.0,
    http_timeout: float = 8.0,
    http_targets: list[str] | None = None,
    tcp_probe=None,
    http_probe=None,
) -> ProxyHealthResult:
    """对单个代理做双级健康检查（网络原语可注入）。

    http_targets：L2 目标列表，缺省 [DEFAULT_HTTP_TARGET]；任一目标可达即算 L2 通过。
    """
    tcp_fn = tcp_probe or _tcp_probe
    http_fn = http_probe or _http_probe
    targets = list(http_targets) if http_targets else [DEFAULT_HTTP_TARGET]

    res = ProxyHealthResult(proxy=proxy)

    # L1 TCP（同步原语，丢线程避免阻塞事件循环）
    ok, err, ms = await asyncio.to_thread(tcp_fn, proxy, tcp_timeout)
    res.tcp_ok, res.tcp_error, res.tcp_ms = ok, ("" if ok else err), ms
    if not ok:
        return res  # L1 都没过，不必做 L2

    # L2 HTTP（多目标取任一可达）
    best_ms = 0.0
    for tgt in targets:
        ok, err, ms, via = await asyncio.to_thread(http_fn, proxy, tgt, http_timeout)
        if ok:
            res.http_ok, res.http_error, res.http_ms, res.http_via = True, "", ms, via
            return res
        # 记录首个失败原因，便于 diagnostic
        if not res.http_error:
            res.http_error = err
        best_ms = max(best_ms, ms)
    res.http_ms = best_ms
    return res


async def wait_proxy_healthy(
    proxy: str,
    *,
    tcp_timeout: float = 3.0,
    http_timeout: float = 8.0,
    http_targets: list[str] | None = None,
    poll_interval: float = 60.0,
    deadline_s: float = 1800.0,
    on_status=None,
    tcp_probe=None,
    http_probe=None,
) -> ProxyHealthResult:
    """轮询直到代理双级健康；超时返回最后结果（调用方据 level 决定 raise 还是切直连）。

    与 pool._launch_group 原「每 60s 探、最长 30min」语义一致，但升级为双级判定，
    更早暴露「端口在但转发死」的假活。on_status(h) 在每次未健康时回调，便于打日志。
    """
    deadline = time.time() + deadline_s
    last: ProxyHealthResult | None = None
    while True:
        h = await check_proxy_health(
            proxy, tcp_timeout=tcp_timeout, http_timeout=http_timeout,
            http_targets=http_targets, tcp_probe=tcp_probe, http_probe=http_probe,
        )
        last = h
        if h.healthy:
            return h
        if time.time() >= deadline:
            return h
        if on_status:
            try:
                on_status(h)
            except Exception:
                pass
        await asyncio.sleep(poll_interval)
