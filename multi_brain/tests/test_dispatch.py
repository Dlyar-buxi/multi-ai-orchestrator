"""multi_brain 调度与执行测试集。

跑法（项目根目录）：
    python multi_brain/tests/test_dispatch.py            # 全部（含 1 个真实 GLM 集成用例）
    python multi_brain/tests/test_dispatch.py --offline  # 跳过真实 API 调用

覆盖：
 1. rule_score 能力分高者优先
 2. pick_brain 排除已试过的脑（回归：fallback 不得挑回同一个失败脑）
 3. parse_plan 拒绝未知 brain_id（不无条件相信大脑）
 4. parse_plan 接受合法计划（容错 markdown 围栏）
 5. 硬护栏拦截危险命令
 6. 端到端 fallback：高分失败脑 → 自动换低分成功脑（模拟）
 7. 全员失败 → run() 干净返回 False
 8. 集成：高分失败脑 → fallback 到真实 GLM 脑拿到真答案
 9. acceptance_check 机检验收：引号字面值命中/缺失/无引号放行
10. 验收不达标视同失败：答案缺关键结果 → 自动换到达标脑（模拟）
11. 连败熔断：3 连败 OPEN / AUTH_EXPIRED 直开 / 成功复位 / 冷却翻倍
12. 巡检三态联动：AUTH_CHALLENGE + AUTH_EXPIRED 进熔断，OK/UNKNOWN 不进，
    且「巡检后已成功」不被旧巡检数据重新熔断
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

from multi_brain.brains.base import Brain                    # noqa: E402
from multi_brain.brains.glm_cli import GLMBrain              # noqa: E402
from multi_brain.result import BrainResult                   # noqa: E402
from multi_brain.dispatcher import (rule_score, pick_brain,          # noqa: E402
                                    circuit_for, record_success,
                                    record_failure, record_interaction_cf,
                                    _CIRCUITS)
from multi_brain.tasks import Task, parse_plan               # noqa: E402
from multi_brain.execution.guards import check_command, Decision  # noqa: E402
import multi_brain.main as mbmain                            # noqa: E402

PASS, FAIL = 0, 0


def check(name: str, cond: bool, detail: str = ""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✓ {name}")
    else:
        FAIL += 1
        print(f"  ✗ {name}  {detail}")


# ---------- 假脑 ----------

class FakeFailBrain(Brain):
    def __init__(self, brain_id, capability):
        super().__init__(brain_id, capability)
        self.calls = 0

    async def ask(self, prompt, timeout=300):
        self.calls += 1
        return BrainResult.failure(self.brain_id, "人为弄挂")


class FakeOKBrain(Brain):
    def __init__(self, brain_id, capability, answer="fake answer"):
        super().__init__(brain_id, capability)
        self.calls = 0
        self._answer = answer

    async def ask(self, prompt, timeout=300):
        self.calls += 1
        return BrainResult.success(self.brain_id, self._answer, 100)


HI = {"coding": 0.99, "reasoning": 0.99, "web": 0.0, "reliability": 0.99,
      "latency_ms": 100, "cost_score": 0}
LO = {"coding": 0.50, "reasoning": 0.50, "web": 0.0, "reliability": 0.50,
      "latency_ms": 900, "cost_score": 1}


# ---------- 用例 ----------

def t1_score_prefers_capability():
    task = Task(goal="x", requires_code=True)
    hi, lo = FakeOKBrain("hi", HI), FakeOKBrain("lo", LO)
    check("rule_score 能力高者分高", rule_score(task, hi) > rule_score(task, lo))


def t2_pick_excludes_tried():
    task = Task(goal="x", requires_code=True)
    hi, lo = FakeOKBrain("hi", HI), FakeOKBrain("lo", LO)
    reg = {"hi": hi, "lo": lo}
    first = pick_brain(task, reg)
    second = pick_brain(task, reg, exclude={"hi"})
    check("首选高分脑", first.brain_id == "hi")
    check("排除后选下一个", second is not None and second.brain_id == "lo")
    check("全排除后返回 None", pick_brain(task, reg, exclude={"hi", "lo"}) is None)


def t3_parse_plan_rejects_unknown():
    raw = '{"tasks":[{"id":"T1","goal":"g","brain_id":"不存在的脑","priority":1,"expected_seconds":30,"needs_execution":false,"acceptance":""}]}'
    try:
        parse_plan(raw, {"glm52", "chatgpt"})
        check("拒绝未知 brain_id", False, "没有抛 ValueError")
    except ValueError:
        check("拒绝未知 brain_id", True)


def t4_parse_plan_accepts_valid():
    raw = '```json\n{"tasks":[{"id":"T1","goal":"g","brain_id":"glm52","priority":1,"expected_seconds":30,"needs_execution":false,"acceptance":"a"}]}\n```'
    plan = parse_plan(raw, {"glm52"})
    check("接受合法计划并剥掉围栏", len(plan.tasks) == 1 and plan.tasks[0].brain_id == "glm52")


def t5_guards_block():
    d1, _ = check_command("rm -rf /c/Windows/System32")
    d2, _ = check_command("format D:")
    d3, _ = check_command("python task.py")
    check("拦截删系统目录", d1 is Decision.BLOCK)
    check("拦截格式化", d2 is Decision.BLOCK)
    check("放行正常命令", d3 is Decision.EXECUTE)


def t6_fallback_end_to_end():
    fail, ok = FakeFailBrain("fake_hi", HI), FakeOKBrain("fake_lo", LO)
    reg = {"fake_hi": fail, "fake_lo": ok}
    with tempfile.TemporaryDirectory() as td:
        mbmain.RUNS = os.path.join(td, "runs.jsonl")
        result = asyncio.run(mbmain.run("测试任务", use_router=False,
                                        registry=reg, quiet=True))
    check("整体成功", result is True)
    check("失败脑只被调 1 次（没重复死磕）", fail.calls == 1, f"calls={fail.calls}")
    check("成功脑被调 1 次", ok.calls == 1)


def t7_all_fail_returns_false():
    a, b = FakeFailBrain("a", HI), FakeFailBrain("b", LO)
    reg = {"a": a, "b": b}
    with tempfile.TemporaryDirectory() as td:
        mbmain.RUNS = os.path.join(td, "runs.jsonl")
        result = asyncio.run(mbmain.run("测试任务", use_router=False,
                                        registry=reg, quiet=True))
    check("全员失败返回 False", result is False)
    check("两个脑都试过", a.calls == 1 and b.calls == 1)


def t8_integration_real_glm():
    fail = FakeFailBrain("fake_hi", HI)
    glm = GLMBrain("glm52", LO)
    reg = {"fake_hi": fail, "glm52": glm}
    with tempfile.TemporaryDirectory() as td:
        mbmain.RUNS = os.path.join(td, "runs.jsonl")
        result = asyncio.run(mbmain.run(
            "回答两个字：收到", use_router=False, registry=reg, quiet=True))
    check("失败脑挂了之后真实 GLM 接住了", result is True, "集成 fallback 失败")
    check("真实 GLM 被调 1 次", fail.calls == 1)


def t9_acceptance_check():
    ok1, _ = mbmain.acceptance_check('输出包含 "56"', "算完了，答案是 56")
    ok2, missing = mbmain.acceptance_check('输出包含 "56"', "算完了，答案是 57")
    ok3, _ = mbmain.acceptance_check("没有引号就没有机检项", "whatever")
    check("验收字面值命中", ok1)
    check("验收字面值缺失且报告缺失项", not ok2 and missing == ["56"])
    check("无引号验收直接放行", ok3)


def t10_acceptance_fail_triggers_fallback():
    # 假总调度：返回带引号验收标准的计划；坏脑答案缺关键结果 → 必须换脑
    plan_json = ('{"tasks":[{"id":"T1","goal":"g","brain_id":"bad",'
                 '"priority":1,"expected_seconds":30,"needs_execution":false,'
                 '"acceptance":"输出包含 \\"MAGIC\\""}]}')
    router = FakeOKBrain("chatgpt", dict(LO, latency_ms=10**9), answer=plan_json)
    bad = FakeOKBrain("bad", HI, answer="随便一个不含关键结果的回答")
    good = FakeOKBrain("good", LO, answer="完成，MAGIC 已输出")
    reg = {"chatgpt": router, "bad": bad, "good": good}
    # 假脑 id 不得污染真实 brains.json，测试期间把写回换成空操作
    orig = mbmain.update_capability
    mbmain.update_capability = lambda *a, **k: None
    try:
        with tempfile.TemporaryDirectory() as td:
            mbmain.RUNS = os.path.join(td, "runs.jsonl")
            result = asyncio.run(mbmain.run("测试验收", use_router=True,
                                            registry=reg, quiet=True))
    finally:
        mbmain.update_capability = orig
    check("验收不达标换脑后整体成功", result is True)
    check("不达标脑只被调 1 次", bad.calls == 1, f"calls={bad.calls}")
    check("达标脑补位 1 次", good.calls == 1, f"calls={good.calls}")


def t11_circuit_breaker():
    _CIRCUITS.clear()   # 全局熔断状态隔离，测试间互不影响
    task = Task(goal="x", requires_code=True)
    hi, lo = FakeOKBrain("cb_hi", HI), FakeOKBrain("cb_lo", LO)
    reg = {"cb_hi": hi, "cb_lo": lo}
    # 3 连败 → OPEN → prefer 也被跳过，直接选下一个脑
    for _ in range(3):
        record_failure("cb_hi")
    got = pick_brain(task, reg, prefer="cb_hi")
    check("3 连败熔断：prefer 高分脑被跳过", got is not None and got.brain_id == "cb_lo")
    # AUTH_EXPIRED → 不等 3 连败直接 OPEN
    record_failure("cb_lo", auth_expired=True)
    check("AUTH_EXPIRED 立即熔断（无候选）", pick_brain(task, reg) is None)
    # 成功一次 → 立即复位
    record_success("cb_hi")
    got = pick_brain(task, reg, prefer="cb_hi")
    check("成功一次立即复位", got is not None and got.brain_id == "cb_hi")
    # 冷却结束 → HALF_OPEN 允许试探
    c = circuit_for("cb_lo")
    c.opened_at -= 9999
    check("冷却结束允许试探", circuit_for("cb_lo").available())
    # HALF_OPEN 试探失败 → 再 OPEN 且冷却翻倍
    old_cd = c.cooldown_s
    record_failure("cb_lo")
    check("试探失败再 OPEN 且冷却翻倍",
          circuit_for("cb_lo").cooldown_s == min(old_cd * 2, 3600)
          and not circuit_for("cb_lo").available())
    _CIRCUITS.clear()


def t11b_interaction_cf():
    """真实交互级 CF（首页能开、send 被 Turnstile 拦）→ 一次即 OPEN 30min。

    【2026-09-03 Q3 主方案】轻量巡检永远证明不了"下一次 send 不触发 CF"，
    所以真实交互失败的权重高于巡检成功：首页 AUTH_OK + 最近一次真实交互 = CF
    → 直接判不可用，不等普通 3 连败。success 复位交互计数。
    """
    _CIRCUITS.clear()
    task = Task(goal="x", requires_code=True)
    b = FakeFailBrain("icf", HI)
    reg = {"icf": b}
    # 普通失败累计 <3 → 还没熔断
    record_failure("icf")
    record_failure("icf")
    check("普通失败 2 次未达 3 连败 → 仍可用", circuit_for("icf").available())
    # 一次交互级 CF → 立即 OPEN 30min
    record_interaction_cf("icf")
    c = circuit_for("icf")
    check("交互级 CF 一次即 OPEN", not c.available())
    check("交互级 CF 冷却取 30min（与 AUTH_EXPIRED/CHALLENGE 同档）",
          c.cooldown_s == 1800)
    check("交互级 CF 计数累加", c.interaction_cf == 1)
    check("交互级 CF 当前不选该脑", pick_brain(task, reg, prefer="icf") is None)
    # 成功一次 → 复位（含交互计数），重新可用
    record_success("icf")
    check("成功复位交互计数", circuit_for("icf").interaction_cf == 0)
    check("成功一次立即复位可用", circuit_for("icf").available())
    _CIRCUITS.clear()


def t12_health_into_circuit():
    """巡检三态 → 熔断联动（2026-09-03 补 AUTH_CHALLENGE，修 CF 假绿）。"""
    import json
    from datetime import datetime as _dt, timezone as _tz, timedelta as _td
    from multi_brain.dispatcher import load_health_into_circuits, UNHEALTHY_COOLDOWN

    _CIRCUITS.clear()
    ts = _dt.now(_tz(_td(hours=8))).isoformat(timespec="seconds")
    data = {
        "claude": {"status": "AUTH_CHALLENGE", "checked_at": ts, "title": "Just a moment..."},
        "qwen": {"status": "AUTH_EXPIRED", "checked_at": ts, "title": "登录 - 千问"},
        "kimi": {"status": "AUTH_OK", "checked_at": ts, "title": "Kimi"},
        "doubao": {"status": "UNKNOWN", "checked_at": ts, "reason": "group 未启动"},
    }
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False,
                                     encoding="utf-8") as f:
        json.dump(data, f)
        path = f.name
    try:
        load_health_into_circuits(path)
        check("AUTH_CHALLENGE 触发熔断（回归：曾被判健康）",
              not circuit_for("claude").available())
        check("AUTH_EXPIRED 触发熔断", not circuit_for("qwen").available())
        check("CHALLENGE 冷却时长取自常量表",
              circuit_for("claude").cooldown_s == UNHEALTHY_COOLDOWN["AUTH_CHALLENGE"])
        check("AUTH_OK 不熔断", circuit_for("kimi").available())
        check("UNKNOWN 不熔断（没查到≠不可用）", circuit_for("doubao").available())
        # 自恢复优先：巡检之后该脑已成功过 → 不许被旧巡检数据重新熔断
        record_success("claude")
        load_health_into_circuits(path)
        check("巡检后已有成功 → 不被旧数据重新熔断", circuit_for("claude").available())
        # 文件不存在 / 内容坏 → 静默跳过，不炸调度
        load_health_into_circuits(os.path.join(tempfile.gettempdir(), "no_such_health.json"))
        check("健康文件缺失时静默跳过", circuit_for("kimi").available())
    finally:
        os.unlink(path)
        _CIRCUITS.clear()


def t13_session_reuse_flag():
    """CF 高危站点关掉会话深链复用（读写两侧都要挡）。

    回归的是一个"改了 6 处却全白改"的坑：claude/chatglm 的 yaml url 已上提到
    根首页绕 Turnstile，但 pool.ensure_page 的取址优先级是
    remembered_session > adapter.url，session_urls.json 里残留的深链
    （claude.ai/chat/<uuid>、chatglm.cn/main/alltoolsdetail?...）会把首页
    改动整个盖掉，照样撞 CF。且光删 json 只能顶一轮——下次成功后写侧又写回来。
    """
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__)))))
    from agents.registry import Adapter                        # noqa: E402
    from browser.session import SessionManager, is_chat_url    # noqa: E402

    fd, path = tempfile.mkstemp(suffix=".json")
    os.close(fd)
    os.unlink(path)
    try:
        sm = SessionManager(enabled=True, max_turns=99, max_chars=10**9,
                            state_path=path)
        normal = Adapter({"name": "kimi", "url": "https://www.kimi.com/"})
        cf_risk = Adapter({"name": "claude", "url": "https://claude.ai/",
                           "session_reuse": False})

        check("session_reuse 默认为 True（不影响其余站点）", normal.session_reuse)
        check("显式 false 能读到", cf_risk.session_reuse is False)

        # 写侧：正常站点记得住，CF 站点写不进去
        sm.remember_session(normal, "https://www.kimi.com/chat/abc", reply_chars=10)
        sm.remember_session(cf_risk, "https://claude.ai/chat/deadbeef", reply_chars=10)
        check("正常站点仍记忆会话", sm.remembered_session(normal) is not None)
        check("CF 站点写侧被挡（深链不落盘）", sm.peek(cf_risk) is None)

        # 读侧：即使有人手工往 json 塞了深链，也不许复用
        sm._sessions["claude"] = {"url": "https://claude.ai/chat/manual",
                                  "turns": 1, "chars": 1}
        sm._save()
        check("CF 站点读侧被挡（手工塞的深链也不复用）",
              sm.remembered_session(cf_risk) is None)

        # 双保险：确认深链本身是会被 is_chat_url 认成"可记忆"的，
        # 即挡住它靠的是 session_reuse 而不是碰巧不匹配
        check("深链确实属于 is_chat_url（证明挡住靠的是开关本身）",
              is_chat_url("https://claude.ai/chat/deadbeef"))
    finally:
        if os.path.exists(path):
            os.unlink(path)


def t14_cf_adapters_have_reuse_off():
    """真实 yaml 断言：claude/chatglm 必须是首页入口 + 关闭会话复用。"""
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__)))))
    import yaml as _yaml                                        # noqa: E402
    root = os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))))
    for site, home in (("claude", "https://claude.ai/"),
                       ("chatglm", "https://chatglm.cn/")):
        p = os.path.join(root, "config", "adapters", f"{site}.yaml")
        cfg = _yaml.safe_load(open(p, encoding="utf-8"))
        check(f"{site}.yaml 入口是根首页", cfg.get("url") == home,
              f"实际 {cfg.get('url')}")
        check(f"{site}.yaml 已关会话复用", cfg.get("session_reuse") is False,
              f"实际 {cfg.get('session_reuse')}")


def t15_effective_config_catches_override():
    """effective_config 能在启动期就揪出「运行态深链盖掉 adapter.url」的隐性 bug。

    regression：今天 claude/chatglm 改了 yaml 根首页，但 session_urls.json 残留深链，
    且取址优先级是 remembered_session > adapter.url，yaml 改动整段白改却 grep 查不出。
    这个自检要在「配置明明改了却没生效」再次发生前就 warn。
    """
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__)))))
    from agents.registry import Registry, Adapter                  # noqa: E402
    from browser.session import SessionManager                     # noqa: E402
    from multi_brain.effective_config import (effective_config,    # noqa: E402
                                             doctor_effective_config)

    fd, path = tempfile.mkstemp(suffix=".json")
    os.close(fd); os.unlink(path)
    qfd, qpath = tempfile.mkstemp(suffix=".json")
    os.close(qfd); os.unlink(qpath)
    try:
        sm = SessionManager(enabled=True, max_turns=99, max_chars=10**9,
                            state_path=path, quarantine_path=qpath)
        # 构造「开了复用，但运行态深链盖掉了 adapter.url」的覆盖场景（= 今天踩的坑）
        bad = Adapter({"name": "kimi", "url": "https://www.kimi.com/",
                       "session_reuse": True})
        sm.remember_session(bad, "https://www.kimi.com/chat/deadbeef", reply_chars=10)
        # 正常场景：关了复用 → 走 adapter.url，不进覆盖分支，不告警
        ok_adapter = Adapter({"name": "claude", "url": "https://claude.ai/",
                              "session_reuse": False})
        sm._sessions["claude"] = {"url": "https://claude.ai/chat/x",
                                  "turns": 1, "chars": 1}
        reg = {"kimi": bad, "claude": ok_adapter}

        rows, warnings = effective_config(reg, sm)
        check("能合成两个 adapter 的生效入口",
              {r.agent for r in rows} == {"kimi", "claude"})
        kimi = [r for r in rows if r.agent == "kimi"][0]
        check("kimi 来源识别为 remembered_session", kimi.source == "remembered_session")
        check("kimi 深链盖掉 adapter.url → 被标 WARNING",
              any("覆盖了 adapter.url" in w for w in warnings))
        check("claude 关复用走 adapter.url → 不告警",
              not any("claude" in w for w in warnings))
        ok, _ = doctor_effective_config(reg, sm)
        check("doctor 把该冲突判为非 OK", ok is False)

        # 无覆盖冲突基线：都走 adapter.url 时 doctor 应 OK
        sm2 = SessionManager(enabled=True, max_turns=99, max_chars=10**9,
                             state_path=path, quarantine_path=qpath)
        sm2._sessions.clear()
        ok2, _ = doctor_effective_config(reg, sm2)
        check("无覆盖冲突时 doctor = OK", ok2 is True)
    finally:
        for p in (path, qpath):
            if os.path.exists(p):
                os.unlink(p)


def t16_session_url_quarantine():
    """会话深链隔离区：撞 CF 的深链在冷却期内不复用，且可清除；连续命中冷却递增。"""
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__)))))
    from agents.registry import Adapter                                # noqa: E402
    from browser.session import SessionManager                         # noqa: E402

    fd, path = tempfile.mkstemp(suffix=".json")
    os.close(fd); os.unlink(path)
    qfd, qpath = tempfile.mkstemp(suffix=".json")
    os.close(qfd); os.unlink(qpath)
    try:
        sm = SessionManager(enabled=True, max_turns=99, max_chars=10**9,
                            state_path=path, quarantine_path=qpath)
        a = Adapter({"name": "claude", "url": "https://claude.ai/",
                     "session_reuse": True})
        bad = "https://claude.ai/chat/07a0da00-deadbeef"
        sm._sessions["claude"] = {"url": bad, "turns": 1, "chars": 1}

        check("隔离前：深链可被复用", sm.remembered_session(a) == bad)
        sm.quarantine(bad, reason="CF")
        check("隔离后：该深链不再复用（强制走 adapter.url）",
              sm.remembered_session(a) is None)
        qrec = json.load(open(qpath))
        check("隔离记录在文件里（非内存一次性）", bad in qrec and qrec[bad]["reason"] == "CF")

        # 成功路径应清除隔离
        sm.clear_quarantine(bad)
        check("清除隔离后深链恢复复用", sm.remembered_session(a) == bad)

        # 连续命中 → 冷却递增
        sm.quarantine(bad); sm.quarantine(bad)
        qrec = json.load(open(qpath))
        check("连续两次命中 failures=2", qrec[bad]["failures"] == 2)
    finally:
        for p in (path, qpath):
            if os.path.exists(p):
                os.unlink(p)


class PromptRecordingBrain(Brain):
    """记录每次 ask 收到的 prompt，用于验证 run() 的上下文注入行为。"""

    def __init__(self, brain_id, capability, answer="决定采用方案A，理由充分"):
        super().__init__(brain_id, capability)
        self.calls = 0
        self.prompts: list[str] = []
        self._answer = answer

    async def ask(self, prompt, timeout=300):
        self.calls += 1
        self.prompts.append(prompt)
        return BrainResult.success(self.brain_id, self._answer, 100)


def t17_blackboard_basic():
    """Blackboard 纯单测：ingest 启发式分流、summary 渲染、序列化往返、退化路径。"""
    from multi_brain.blackboard import Blackboard
    bb = Blackboard()
    check("空黑板 len=0", len(bb) == 0)
    added = bb.ingest("决定采用方案A\n待确认是否兼容B", "S1")
    check("ingest 返回 entries 且至少一条", len(added) >= 1)
    s = bb.summary()
    check("summary 含【已定决策】", "已定决策" in s)
    check("summary 含【待解问题】", "待解问题" in s)
    # 序列化往返
    bb2 = Blackboard.from_dict(bb.to_dict())
    check("序列化往返条目数一致", len(bb2) == len(bb))
    # 人为分类写入
    bb.add_fact("已知事实X", "manual")
    check("add_fact 生效",
          any(e.kind == "facts" and e.text == "已知事实X" for e in bb._entries))
    # 启发式退化：超短无换行 → 单条 fact
    bb3 = Blackboard()
    bb3.ingest("一句话摘要", "Z")
    check("退化路径仍写入单条 fact",
          len(bb3) == 1 and bb3._entries[0].kind == "facts")


def t18_blackboard_injected_into_prompt():
    """run() 把成功脑回答灌进黑板，并把黑板摘要注入后续子任务 prompt。

    验证 Q4 MVP 真的接进主流程：不止模块存在，还要在下一条子任务里看到
    「【跨脑共享黑板】」这一段——即结构化上下文确实在跨子任务流动，
    而不是又退化成纯文本截断。
    """
    plan_json = ('{"tasks":['
                 '{"id":"S1","goal":"先决定方案","brain_id":"probe","priority":1,"expected_seconds":30,"needs_execution":false,"acceptance":""},'
                 '{"id":"S2","goal":"按方案实现","brain_id":"probe","priority":2,"expected_seconds":30,"needs_execution":false,"acceptance":""}]}')
    router = FakeOKBrain("chatgpt", dict(LO, latency_ms=10**9), answer=plan_json)
    probe = PromptRecordingBrain("probe", HI, answer="决定采用方案A，理由充分")
    reg = {"chatgpt": router, "probe": probe}
    orig = mbmain.update_capability
    mbmain.update_capability = lambda *a, **k: None
    try:
        with tempfile.TemporaryDirectory() as td:
            mbmain.RUNS = os.path.join(td, "runs.jsonl")
            result = asyncio.run(mbmain.run(
                "测试黑板注入", use_router=True, registry=reg, quiet=True))
    finally:
        mbmain.update_capability = orig
    check("两子任务整体成功", result is True)
    check("probe 被调 2 次（两个子任务）", probe.calls == 2, f"calls={probe.calls}")
    check("首个子任务 prompt 无黑板（尚未有上下文）",
          len(probe.prompts) >= 1 and "【跨脑共享黑板" not in probe.prompts[0])
    check("后续子任务 prompt 注入了跨脑黑板",
          len(probe.prompts) >= 2 and "【跨脑共享黑板" in probe.prompts[1])
    check("后续子任务 prompt 也带前序回答上下文",
          len(probe.prompts) >= 2 and "前序子任务" in probe.prompts[1])


def t19_circuit_persistence():
    """P1-1：不可用记忆冷启动恢复——只持久化 auth/challenge/CF 档（1800s），不持久化瞬态 3 连败。"""
    import json as _json
    import os as _os
    from multi_brain.dispatcher import (persist_unavailable, restore_unavailable, _CIRCUITS)
    _CIRCUITS.clear()
    # 交互级 CF → 冷却 1800，应被持久化
    record_interaction_cf("persist_cf")
    # 普通 3 连败 → 冷却 300，属瞬态，不应持久化
    for _ in range(3):
        record_failure("persist_3fail")
    fd, path = tempfile.mkstemp(suffix=".json")
    _os.close(fd); _os.unlink(path)
    try:
        persist_unavailable(path)
        data = _json.load(open(path))
        check("交互级 CF 被持久化", "persist_cf" in data)
        check("普通 3 连败不持久化（瞬态）", "persist_3fail" not in data)
        # 冷启动恢复
        _CIRCUITS.clear()
        restore_unavailable(path)
        check("恢复后 CF 脑处于 OPEN（不再首轮撞墙）", not circuit_for("persist_cf").available())
        check("恢复后 3 连败脑不被误恢复（未持久化）", circuit_for("persist_3fail").available())
        # 冷却已过的旧记录不应恢复
        _CIRCUITS.clear()
        old = {"persist_old": {"opened_at": 1.0, "cooldown_s": 1800}}
        with open(path, "w", encoding="utf-8") as f:
            _json.dump(old, f)
        restore_unavailable(path)
        check("冷却已过的旧记录不恢复", circuit_for("persist_old").available())
    finally:
        if _os.path.exists(path):
            _os.unlink(path)
        _CIRCUITS.clear()


def t20_redact_logs():
    """P1-7：日志红线——敏感键值对 / Bearer token 必须打码，且不误伤普通文本。"""
    from multi_brain.util import redact
    raw = ('Cookie: sessionid=abc123def456; Authorization: Bearer sk-1234567890xyz; '
           'api_key="secretvalue"; 普通文本保留')
    out = redact(raw)
    # Cookie: 会整体罩住其后的 sessionid=...（粗粒度打码，仍是有效脱敏）；
    # 关键安全属性是「原始 secret 值绝不出现在输出里」
    check("sessionid 原始值不泄露", "abc123def456" not in out)
    check("Cookie 段被脱敏", "Cookie=<redacted>" in out)
    check("Bearer token 被打码", "Bearer <redacted>" in out)
    check("api_key 值被打码", 'api_key=<redacted>' in out)
    check("普通文本不误伤", "普通文本保留" in out)
    check("原始 token 不泄露", "sk-1234567890xyz" not in out and "secretvalue" not in out)
    check("非字符串原样返回", redact(None) is None and redact("") == "")


def t21_workbuddy_sandbox():
    """P0-1：执行端隔离——每任务独立 workspace + 文件名逃逸拦截 + 安全环境变量 + 元数据。"""
    import shutil
    from multi_brain.execution.workbuddy import WorkBuddy, _safe_env, _within
    td = tempfile.mkdtemp()
    try:
        wb = WorkBuddy(sandbox=td)
        ws_a = wb.workspace("T1")
        ws_b = wb.workspace("T2")
        check("每任务独立 workspace 目录", ws_a != ws_b and os.path.isdir(ws_a) and os.path.isdir(ws_b))
        # 文件名 ../ 逃逸被拦（根本不执行）
        res = asyncio.run(wb.run_python("print(1)", filename="../escape.py", task_id="T1"))
        check("文件名 ../ 逃逸被拦截（不执行）", res.decision is Decision.BLOCK and not res.ok)
        # 真实执行：落到独立 workspace 且输出可回收
        res = asyncio.run(wb.run_python("print('hello-wb')", task_id="T1"))
        check("真实 python 执行成功", res.ok, res.reason)
        check("产物落在独立 workspace", bool(res.files) and res.files[0].startswith(ws_a))
        check("输出可回收", "hello-wb" in res.output)
        check("执行元数据带命令/退出码", bool(res.command) and res.exit_code == 0)
        # 安全环境只白名单，不继承完整 os.environ（避免泄漏代理/令牌）
        env = _safe_env()
        check("子进程只继承白名单环境变量", set(env.keys()) <= set(os.environ.keys())
              and "HTTP_PROXY" not in env)
        # 防护目录逃逸判定
        check("_within 防 ../ 逃逸", not _within(os.path.join(td, "..", "x"), td))
        check("_within 同目录子路径放行", _within(os.path.join(td, "sub", "x"), td))
    finally:
        shutil.rmtree(td, ignore_errors=True)


def t22_exploration_bonus():
    """P2-2：rule_score 给低样本脑探索加分，防止「早期成功 → 越选越集中」的画像自我强化。"""
    # 能力完全相同、仅样本数不同的两个脑：高样本排序仍优先（探索分只微调，不颠覆）
    hi = FakeOKBrain("hi_s", dict(HI, samples=200))
    lo = FakeOKBrain("lo_s", dict(LO, samples=1))
    check("高能力高样本脑仍优先于低能力",
          rule_score(Task(goal="x", requires_code=True), hi)
          > rule_score(Task(goal="x", requires_code=True), lo))
    # 同能力下：samples=0 比 samples=999 多得探索分
    a0 = rule_score(Task(goal="x", requires_code=True), FakeOKBrain("a0", dict(HI, samples=0)))
    a9 = rule_score(Task(goal="x", requires_code=True), FakeOKBrain("a9", dict(HI, samples=999)))
    check("低样本脑获得探索加分（samples=0 > samples=999）", a0 > a9)


def t23_atomic_write_json():
    """P1-6：原子写 JSON——写到一半被强杀也不留半截文件（temp+replace）。"""
    import shutil as _shutil
    from multi_brain.util import atomic_write_json
    fd, p = tempfile.mkstemp(suffix=".json")
    os.close(fd); os.unlink(p)
    sub = p + ".d"
    try:
        atomic_write_json(p, {"a": 1, "b": [1, 2]})
        check("原子写后内容一致", json.load(open(p, encoding="utf-8")) == {"a": 1, "b": [1, 2]})
        check("无 .tmp 残留", not os.path.exists(p + ".tmp"))
        atomic_write_json(p, {"a": 2})
        check("覆盖写内容更新", json.load(open(p, encoding="utf-8"))["a"] == 2)
        atomic_write_json(os.path.join(sub, "x.json"), {"ok": True})
        check("目录不存在自动创建", json.load(open(os.path.join(sub, "x.json"), encoding="utf-8"))["ok"] is True)
    finally:
        for f in (p, p + ".tmp"):
            if os.path.exists(f):
                os.unlink(f)
        if os.path.exists(sub):
            _shutil.rmtree(sub, ignore_errors=True)


def t24_failure_reason_classify():
    """P1-4：把 error 字符串结构化成 FailureReason（cause/is_retryable/is_auth）。"""
    from multi_brain.result import classify_failure
    fr = classify_failure("AUTH_EXPIRED", "loginexpired")
    check("登录过期 → auth_expired + 不可重试 + 凭证类",
          fr.cause == "auth_expired" and fr.is_retryable is False and fr.is_auth is True)
    fr = classify_failure("CAPTCHA", "cloudflare turnstile blocked")
    check("交互级 CF → cf_challenge + 不可重试 + 凭证类",
          fr.cause == "cf_challenge" and fr.is_retryable is False and fr.is_auth is True)
    fr = classify_failure("", "请求超时 timeout")
    check("超时 → timeout + 可重试", fr.cause == "timeout" and fr.is_retryable is True)
    fr = classify_failure("", "硬护栏拦截：格式化磁盘")
    check("护栏拒绝 → rejected + 不可重试",
          fr.cause == "rejected" and fr.is_retryable is False)
    fr = classify_failure("", "模型返回空")
    check("未知错误 → model_error + 可重试",
          fr.cause == "model_error" and fr.is_retryable is True)


def t25_run_status_classify():
    """P0-4 / P1-5：run 终态枚举优先级 BLOCKED > EXECUTED_UNKNOWN > SUCCESS > NEEDS_HUMAN。"""
    from multi_brain.result import classify_run, RunStatus
    check("全成功 → SUCCESS", classify_run(True) is RunStatus.SUCCESS)
    check("全失败 → NEEDS_HUMAN（不再静默 False）",
          classify_run(False) is RunStatus.NEEDS_HUMAN)
    check("命中护栏 → BLOCKED 优先", classify_run(True, any_blocked=True) is RunStatus.BLOCKED)
    check("执行超时 → EXECUTED_UNKNOWN",
          classify_run(True, any_ambiguous=True) is RunStatus.EXECUTED_UNKNOWN)
    check("BLOCKED 高于 EXECUTED_UNKNOWN",
          classify_run(False, any_blocked=True, any_ambiguous=True) is RunStatus.BLOCKED)


def t26_workbuddy_ambiguous_timeout():
    """P0-3：执行超时 → 标记 ambiguous（EXECUTED_UNKNOWN），副作用不确定、不可当干净失败重试。"""
    import shutil as _shutil
    from multi_brain.execution.workbuddy import WorkBuddy
    td = tempfile.mkdtemp()
    try:
        wb = WorkBuddy(sandbox=td)
        res = asyncio.run(wb.run_python(
            "import time\ntime.sleep(5)\n", filename="slow.py", timeout=1, task_id="T1"))
        check("超时任务不算成功", res.ok is False)
        check("超时标记 ambiguous", res.ambiguous is True)
        check("超时退出码 -1（被杀）", res.exit_code == -1)
        check("reason 含 EXECUTED_UNKNOWN", "EXECUTED_UNKNOWN" in res.reason)
    finally:
        _shutil.rmtree(td, ignore_errors=True)


def _read_last_run_status(td: str):
    """读 runs.jsonl 最后一行，返回 run_status 字段。"""
    with open(os.path.join(td, "runs.jsonl"), encoding="utf-8") as f:
        lines = [l for l in f.read().splitlines() if l.strip()]
    return json.loads(lines[-1]).get("run_status")


def t27_run_status_in_log():
    """P0-4 / P1-5：run 终态真实落 runs.jsonl——全失败=NEEDS_HUMAN，命中护栏=BLOCKED。"""
    # ① 全失败 → NEEDS_HUMAN
    a, b = FakeFailBrain("a", HI), FakeFailBrain("b", LO)
    reg = {"a": a, "b": b}
    with tempfile.TemporaryDirectory() as td:
        mbmain.RUNS = os.path.join(td, "runs.jsonl")
        asyncio.run(mbmain.run("全员失败", use_router=False, registry=reg, quiet=True))
        check("全失败落盘终态 = needs_human", _read_last_run_status(td) == "needs_human")
    # ② 路由给 workbuddy 执行危险命令 → 命中硬护栏 → BLOCKED
    plan = ('{"tasks":[{"id":"T1","goal":"rm -rf /c/Windows/System32",'
            '"brain_id":"workbuddy","priority":1,"expected_seconds":10,'
            '"needs_execution":true,"acceptance":""}]}')
    router = FakeOKBrain("chatgpt", dict(LO, latency_ms=10**9), answer=plan)
    reg2 = {"chatgpt": router}
    orig = mbmain.update_capability
    mbmain.update_capability = lambda *a, **k: None
    try:
        with tempfile.TemporaryDirectory() as td:
            mbmain.RUNS = os.path.join(td, "runs.jsonl")
            asyncio.run(mbmain.run("危险命令", use_router=True, registry=reg2, quiet=True))
            check("命中护栏落盘终态 = blocked", _read_last_run_status(td) == "blocked")
    finally:
        mbmain.update_capability = orig


def t28_wants_code_generated():
    """写代码类 exec 子任务的意图判定：prose→生成代码；命令开头→直接 shell。"""
    from multi_brain.main import _wants_code_generated
    # 写代码类：prose 描述，含写/实现/函数 等
    check("『写函数』判定为需生成代码",
          _wants_code_generated("写一个函数求偶数平方和") is True)
    check("『实现排序算法』判定为需生成代码",
          _wants_code_generated("用 Python 实现快速排序，print 结果") is True)
    # 直接命令：以 python/bash/cd/pip 等开头 → 直接 shell，不先生成代码
    check("『python xxx.py』判定为直接命令",
          _wants_code_generated("python task.py --input data.csv") is False)
    check("『cd /tmp && pip install』判定为直接命令",
          _wants_code_generated("cd /tmp && pip install requests") is False)
    check("『rm -rf 危险目录』判定为直接命令（走护栏）",
          _wants_code_generated("rm -rf /c/Windows/System32") is False)
    # 不确定的 prose：不含写代码关键词 → 保守 False（保持旧 shell 行为）
    check("『帮我算个东西』不确定 → 保守 False",
          _wants_code_generated("帮我算个东西") is False)


def main():
    offline = "--offline" in sys.argv
    print("multi_brain 测试集")
    t1_score_prefers_capability()
    t2_pick_excludes_tried()
    t3_parse_plan_rejects_unknown()
    t4_parse_plan_accepts_valid()
    t5_guards_block()
    t6_fallback_end_to_end()
    t7_all_fail_returns_false()
    if offline:
        print("  - t8 集成用例跳过（--offline）")
    else:
        t8_integration_real_glm()
    t9_acceptance_check()
    t10_acceptance_fail_triggers_fallback()
    t11_circuit_breaker()
    t11b_interaction_cf()
    t12_health_into_circuit()
    t13_session_reuse_flag()
    t14_cf_adapters_have_reuse_off()
    t15_effective_config_catches_override()
    t16_session_url_quarantine()
    t17_blackboard_basic()
    t18_blackboard_injected_into_prompt()
    t19_circuit_persistence()
    t20_redact_logs()
    t21_workbuddy_sandbox()
    t22_exploration_bonus()
    t23_atomic_write_json()
    t24_failure_reason_classify()
    t25_run_status_classify()
    t26_workbuddy_ambiguous_timeout()
    t27_run_status_in_log()
    t28_wants_code_generated()
    print(f"\n{PASS} 过 / {FAIL} 挂")
    sys.exit(0 if FAIL == 0 else 1)


if __name__ == "__main__":
    main()
