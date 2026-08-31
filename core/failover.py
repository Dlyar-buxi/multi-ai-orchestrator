"""降级链（Failover Chain）——动态探活 + 按恢复成本排序（2026-08-31 全员两轮咨询落地）

为什么需要它：
  第 1、2 轮全员咨询里 claude 连续两次 LoginExpired，但流程每次都要**先失败一次
  才知道他不可用**，白白浪费一整轮等待（502s 那次最惨）。doubao 和 yuanbao 在
  第 2 轮都点名了这个问题：
    doubao: 「Claude 临时不可用：运行时动态探测可用性，自动跳过该降级节点，
             不硬编码降级序列」
    yuanbao:「启动前健康探测，claude cookie 已失效，降级链必须先探活、失败即从链中
             剔除，否则会连续降级到不可用节点」

核心设计：
  1. **按恢复成本排序，不按能力强弱**（第 1 轮共识）。第 2 轮 5/5 投票确认
     第三位是 DeepSeek（直连无代理，重启即活，比需要代理的 Qwen 恢复更快）。
  2. **先探活再使用**，且探活结果带 TTL 缓存 —— 不缓存的话每轮都探，成本高；
     缓存太久又会用到刚失效的节点。
  3. **连续失败进冷却期**，冷却期内直接跳过，不浪费时间重试。冷却结束自动恢复探活
     （claude 重新导出 cookie 后不需要改代码就能自动回到链上）。
  4. 探活函数**依赖注入**（`probe_fn`），本模块不碰浏览器 —— 既能单测，
     也能在网页协调员 / 本地 Ollama 之间复用同一套逻辑。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field


@dataclass
class NodeHealth:
    """单个降级节点的健康状态。"""
    name: str
    ok: bool = True                  # 最近一次探测结果
    last_probe: float = 0.0          # 上次实际探测的时间戳（0 = 从未探过）
    last_used: float = 0.0
    fail_streak: int = 0             # 连续失败次数
    last_error: str = ""
    cooldown_until: float = 0.0      # 冷却期截止（此前跳过，不重试）
    total_ok: int = 0
    total_fail: int = 0

    @property
    def cooling(self) -> bool:
        return time.time() < self.cooldown_until

    # Q1-① availability_cache 视图：checked_at / reason / status 三件套
    @property
    def checked_at(self) -> float:
        return self.last_probe

    @property
    def reason(self) -> str:
        return self.last_error

    @property
    def status(self) -> str:
        """availability_cache 状态：healthy / unhealthy / unknown / cooling。"""
        if self.cooling:
            return "cooling"
        if not self.last_probe:
            return "unknown"
        return "healthy" if self.ok else "unhealthy"

    def status_line(self) -> str:
        if self.cooling:
            left = int(self.cooldown_until - time.time())
            return f"{self.name}: 冷却中({left}s后重试) 连续失败{self.fail_streak}次 {self.last_error}"
        flag = "可用" if self.ok else "不可用"
        return (f"{self.name}: {flag} ok={self.total_ok} fail={self.total_fail} "
                f"{self.last_error}")


class FailoverChain:
    """按恢复成本排序的降级链，带动态探活。

    用法：
        chain = FailoverChain(
            order=["ollama", "chatgpt", "deepseek", "qwen"],
            probe_fn=my_async_probe,          # async (name) -> (bool, str)
        )
        node = await chain.pick()             # 第一个可用节点，全挂返回 None
        try:
            result = await do_something(node)
            chain.report_success(node)
        except Exception as e:
            chain.report_failure(node, str(e))
            node = await chain.pick(exclude={node})   # 换下一个
    """

    def __init__(self, order: list[str], probe_fn=None,
                 probe_ttl_s: float = 300.0,
                 cooldown_s: float = 300.0,
                 login_expired_cooldown_s: float = 900.0,
                 max_fail: int = 2,
                 enabled: bool = True):
        self.order = list(order)
        self.probe_fn = probe_fn
        self.probe_ttl_s = float(probe_ttl_s)       # Q1-①：availability_cache TTL=5min
        self.cooldown_s = float(cooldown_s)
        self.login_expired_cooldown_s = float(login_expired_cooldown_s)  # Q1-①：登录过期冷却15min
        self.max_fail = int(max_fail)          # 连续失败这么多次就进冷却
        self.enabled = bool(enabled)
        self.health: dict[str, NodeHealth] = {n: NodeHealth(n) for n in self.order}
        self.last_picked: str | None = None

    # ---------- 探活 ----------

    async def _probe(self, name: str) -> bool:
        h = self.health.setdefault(name, NodeHealth(name))
        if self.probe_fn is None:
            # 没有探活手段（例如本地 Ollama 由 available() 自己管）就当作可用
            h.ok, h.last_probe = True, time.time()
            return True
        now = time.time()
        # TTL 缓存：探活本身也是成本（要开页面 / 发请求），没必要每次都真探
        if h.last_probe and now - h.last_probe < self.probe_ttl_s and not h.cooling:
            return h.ok
        try:
            ok, err = await self.probe_fn(name)
        except Exception as e:                 # 探活自己炸了不能连累整条链
            ok, err = False, f"probe error: {type(e).__name__}: {e}"
        h.ok = bool(ok)
        h.last_error = "" if ok else str(err)
        h.last_probe = now
        return h.ok

    async def available(self, name: str, force: bool = False) -> bool:
        """这个节点现在能用吗？（带缓存；force=True 强制真探一次）"""
        h = self.health.setdefault(name, NodeHealth(name))
        if force:
            h.last_probe = 0.0
            h.cooldown_until = 0.0
        if h.cooling:
            return False
        return await self._probe(name)

    # ---------- 选节点 ----------

    async def pick(self, exclude: set[str] | None = None) -> str | None:
        """返回第一个可用节点；全不可用返回 None。

        exclude 用于"这个节点刚刚失败过，换下一个"的场景。
        """
        if not self.enabled:
            return None
        skip = set(exclude or ())
        for name in self.order:
            if name in skip:
                continue
            if await self.available(name):
                self.last_picked = name
                self.health[name].last_used = time.time()
                return name
        return None

    async def order_by_health(self, exclude: set[str] | None = None) -> list[str]:
        """按当前健康状况返回可用节点列表（供日志/展示用）。"""
        out = []
        for name in self.order:
            if exclude and name in exclude:
                continue
            if await self.available(name):
                out.append(name)
        return out

    # ---------- 结果上报 ----------

    def report_success(self, name: str) -> None:
        h = self.health.setdefault(name, NodeHealth(name))
        h.ok, h.fail_streak, h.last_error = True, 0, ""
        h.last_probe = time.time()
        h.total_ok += 1

    def report_failure(self, name: str, error: str = "") -> None:
        h = self.health.setdefault(name, NodeHealth(name))
        h.ok = False
        h.fail_streak += 1
        h.total_fail += 1
        h.last_error = str(error)[:200]
        h.last_probe = time.time()
        # Q1-①：登录过期是确定性故障（cookie/sessionKey 失效），重试只会浪费整轮，
        # 直接冷却 15min 防降级环；跳过冷却等用户重导 cookie 后自动重新探活。
        if _is_login_expired(error):
            h.cooldown_until = time.time() + self.login_expired_cooldown_s
            print(f"[failover] {name} 登录过期，冷却 {self.login_expired_cooldown_s:.0f}s"
                  f"（15min，防降级环）：{h.last_error}")
            return
        if h.fail_streak >= self.max_fail:
            # 连续失败够了就进冷却：别在已知坏掉的节点上一次次撞墙
            h.cooldown_until = time.time() + self.cooldown_s
            print(f"[failover] {name} 连续失败 {h.fail_streak} 次，"
                  f"冷却 {self.cooldown_s:.0f}s：{h.last_error}")

    async def warmup(self) -> None:
        """Q1-① 启动预热：一次性探活所有节点，建立 availability_cache 基线。
        之后每轮 pick 会按 5min TTL 自动刷新过期节点；降级触发时 available(force=True)
        会强制即时复核。无需在热路径上每次都探。"""
        for name in self.order:
            try:
                await self._probe(name)
            except Exception:
                pass

    def reset(self, name: str) -> None:
        """手动把节点放回链上（例如用户重新导出了 cookie）。"""
        h = self.health.setdefault(name, NodeHealth(name))
        h.ok, h.fail_streak, h.cooldown_until = True, 0, 0.0
        h.last_probe, h.last_error = 0.0, ""
        print(f"[failover] {name} 已手动重置为可用")

    # ---------- 观测 ----------

    def snapshot(self) -> str:
        return "\n".join("  " + self.health[n].status_line() for n in self.order)


# Q1-①：登录过期是确定性故障（cookie / sessionKey 失效），重试无意义，
# 直接长冷却（默认 15min）防降级环；用户重导 cookie 后冷却到期自动重新探活。
_LOGIN_EXPIRED_HINTS = (
    "loginexpired", "login_expired", "登录过期", "请登录", "重新登录", "sessionkey",
)


def _is_login_expired(error: str) -> bool:
    e = (error or "").lower()
    return any(h in e for h in _LOGIN_EXPIRED_HINTS)

    def as_dict(self) -> dict:
        return {n: {
            "ok": h.ok, "cooling": h.cooling, "fail_streak": h.fail_streak,
            "last_error": h.last_error, "total_ok": h.total_ok,
            "total_fail": h.total_fail,
        } for n, h in self.health.items()}


class FailoverCoordinator:
    """把多个协调员包成一个"会自动降级"的协调员。

    对外暴露与 OllamaClient / CloudClient 相同的 `available()` / `chat()` 接口，
    所以可以**直接替换** pipeline 里的 self.coord，不动其他代码。

    降级顺序按第 2 轮全员咨询的投票结论：
        Ollama（本地，零成本永不下线）
          → ChatGPT（能力最强，走代理）
          → DeepSeek（直连无代理，恢复成本最低，5/5 票选的第三位）
          → Qwen（需代理，恢复成本最高）
    """
    #: 默认降级序。恢复成本从低到高，不按能力强弱 —— 降级的目标是先活下来。
    DEFAULT_ORDER = ["ollama", "chatgpt", "deepseek", "qwen"]

    def __init__(self, clients: dict[str, object], order: list[str] | None = None,
                 probe_fn=None, **kw):
        self.clients = dict(clients)
        self.chain = FailoverChain(order or self.DEFAULT_ORDER, probe_fn=probe_fn, **kw)
        self.last_used: str | None = None

    def available(self) -> bool:
        # 同步接口：只看有没有任何节点不在冷却中（不真探，真探留给 async chat）
        return any(not h.cooling for h in self.chain.health.values())

    async def chat(self, prompt: str, system: str | None = None) -> str:
        exclude: set[str] = set()
        errors: list[str] = []
        while True:
            name = await self.chain.pick(exclude=exclude)
            if name is None:
                raise RuntimeError("所有协调员节点均不可用：" + "; ".join(errors))
            cli = self.clients.get(name)
            if cli is None:
                exclude.add(name)          # 配了但没实例化（多半是没填 key）
                continue
            try:
                if hasattr(cli, "available") and not cli.available():
                    raise RuntimeError("client.available() 返回 False")
                out = await cli.chat(prompt, system=system)
                if not out or not str(out).strip():
                    raise RuntimeError("返回空内容")
                # 用校验器兜住"太短/明显没写完"的产出（第 2 轮 deepseek 建议）。
                # 【踩坑】JSON 类输出不能走长度判据：协调员合并 issue 时返回的
                # `{"issues": []}` 完全合法但很短，按 too_short 判掉就会白白降级一轮。
                # 结构化输出由调用方自己 json.loads 校验，这里只看自然语言产出。
                out_str = str(out).strip()
                looks_json = out_str.startswith("{") or out_str.startswith("```json")
                if not looks_json:
                    from core.reply_validator import validate_summary
                    ok, why = validate_summary(out_str)
                    if not ok:
                        raise RuntimeError(f"产出未通过有效性校验（{why}）")
                self.chain.report_success(name)
                self.last_used = name
                return out
            except Exception as e:
                errors.append(f"{name}: {type(e).__name__}: {e}")
                print(f"[failover] 协调员 {name} 失败，换下一个：{e}")
                self.chain.report_failure(name, str(e))
                exclude.add(name)

    def status(self) -> str:
        used = f"，本次使用 {self.last_used}" if self.last_used else ""
        return f"协调员降级链（使用{used}）：\n{self.chain.snapshot()}"
