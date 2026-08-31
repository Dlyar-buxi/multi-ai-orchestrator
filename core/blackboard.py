"""共享黑板（Shared Blackboard）——多模型互连的结构化中枢（2026-08-31 全员两轮咨询落地）

为什么需要它：
  原实现里 P4 评审把**所有人的完整交付物**塞给每一个评审者（`d_block`），是 O(n²) 全量广播：
  模型一多就 token 爆炸，而且模型看到他人全文后产生锚定效应、结论趋同，丧失独立判断。
  黑板改成：所有人读同一份**结构化状态**，只把自己的产出摘要写回黑板。

第 1 轮咨询达成的三条硬约束（chatgpt / deepseek / qwen 一致）：
  1. **必须是结构化 JSON**，不能是 Markdown——纯文本黑板最后会变成另一份聊天记录。
     给模型看时再渲染成「Markdown 代码块包裹的 JSON」，防止某个模型输出非法逗号导致全局解析失败。
  2. **每条 issue 必须绑定 owner**，否则必然出现「所有人都发现问题，但没人负责解决」的悬空问题。
  3. **框架升级权不是独裁**：manager 提案 → review 有否决权 → manager 合并 v++。
"""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
from dataclasses import asdict, dataclass, field


@dataclass
class TaskEntry:
    id: str
    owner: str
    subtask: str
    brief: str = ""                 # 交付物摘要（给其他模型看，限长）
    status: str = "pending"         # pending | done | failed
    chars: int = 0
    round_updated: int = 0


@dataclass
class IssueEntry:
    id: str
    description: str
    owner: str                      # 硬约束 2：必须有人，不允许空
    severity: str = "mid"           # high | mid | low
    status: str = "open"            # open | resolved | rejected
    round_opened: int = 0
    round_touched: int = 0          # 最后一次被 owner 处理的轮次（判定悬空用）
    resolution: str = ""            # chatgpt 建议：解决结论留痕，别只改 status


@dataclass
class DecisionEntry:
    id: str
    proposal: str
    approved_by: str = "manager"
    confidence: float = 0.0
    round: int = 0


@dataclass
class BlackboardData:
    framework_version: int = 1
    updated_at: float = field(default_factory=time.time)
    tasks: list[TaskEntry] = field(default_factory=list)
    issues: list[IssueEntry] = field(default_factory=list)
    decisions: list[DecisionEntry] = field(default_factory=list)
    summaries: dict[str, str] = field(default_factory=dict)   # agent -> 交付物摘要
    # 并发控制（deepseek 建议 _lock_owner + _version）：P3 多模型并发完成后会同时写回，
    # 没有锁会互相覆盖字段，没有版本号就没法发现"我读到的是旧版"。
    revision: int = 0
    lock_owner: str = ""
    lock_until: float = 0.0


# ---------------------------------------------------------------------------
# JSON Schema（qwen / deepseek / doubao 第 2 轮一致要求）
#
#   qwen:    "光限长度防不住某个模型往黑板里塞非法结构（比如把 open_questions
#            写成字符串而非数组）。必须加 JSON Schema validate：写入前校验字段
#            类型和必填项，不合法则拒绝写入并记入 error log，由 manager 下一轮修正。"
#   deepseek:"Ollama 不应做 LLM 校验，应改用 Pydantic/jsonschema 硬校验"
#
# 这里不引入 jsonschema 依赖（零依赖更稳，且我们只需要 6 个字段），
# 手写最小校验器：声明"每个字段该是什么类型 + 是否必填"，逐条检查。
# ---------------------------------------------------------------------------
SCHEMA: dict[str, dict[str, tuple[type, bool]]] = {
    "TaskEntry": {
        "id": (str, True), "owner": (str, True), "subtask": (str, True),
        "brief": (str, False), "status": (str, True),
        "chars": (int, False), "round_updated": (int, False),
    },
    "IssueEntry": {
        "id": (str, True), "description": (str, True), "owner": (str, True),
        "severity": (str, False), "status": (str, True),
        "round_opened": (int, False), "round_touched": (int, False),
        "resolution": (str, False),
    },
    "DecisionEntry": {
        "id": (str, True), "proposal": (str, True), "approved_by": (str, False),
        "confidence": (float, False), "round": (int, False),
    },
}

# owner 为空是第 1 轮咨询定下的**硬约束**，这里再拦一道
_ALLOWED_STATUS = {"pending", "done", "failed"}
_ALLOWED_ISSUE_STATUS = {"open", "resolved", "rejected"}
_ALLOWED_SEVERITY = {"high", "mid", "low"}


class SchemaError(ValueError):
    """黑板 Schema 校验失败。写入前抛，绝不写出半坏的 JSON。"""


def validate_entry(kind: str, obj) -> list[str]:
    """校验单条记录，返回错误列表（空列表 = 通过）。

    刻意不做"自动修正"：qwen 说得对，非法结构应该**拒绝写入并记 log**，
    让 manager 下一轮自己修正。悄悄补默认值只会把坏数据藏得更深。
    """
    spec = SCHEMA.get(kind)
    if spec is None:
        return [f"unknown kind: {kind}"]
    if not isinstance(obj, dict):
        return [f"{kind} must be dict, got {type(obj).__name__}"]

    errs: list[str] = []
    for key, (typ, required) in spec.items():
        if key not in obj or obj[key] is None:
            if required:
                errs.append(f"{kind}.{key} 缺失（必填）")
            continue
        val = obj[key]
        # bool 是 int 的子类，得单独挡掉，否则 status=True 也能过
        if typ is int and isinstance(val, bool):
            errs.append(f"{kind}.{key} 类型错误: 期望 int，得到 bool")
        elif typ is float and isinstance(val, bool):
            errs.append(f"{kind}.{key} 类型错误: 期望 float，得到 bool")
        elif typ is float and isinstance(val, int) and not isinstance(val, bool):
            continue                      # int 可以当 float 用
        elif not isinstance(val, typ):
            errs.append(f"{kind}.{key} 类型错误: 期望 {typ.__name__}，得到 {type(val).__name__}")

    if kind == "TaskEntry" and str(obj.get("status", "")) not in _ALLOWED_STATUS:
        errs.append(f"TaskEntry.status 非法: {obj.get('status')!r}，应为 {sorted(_ALLOWED_STATUS)}")
    if kind == "TaskEntry" and not str(obj.get("owner", "")).strip():
        errs.append("TaskEntry.owner 不可为空（每条任务必须有人负责）")
    if kind == "IssueEntry":
        if str(obj.get("status", "")) not in _ALLOWED_ISSUE_STATUS:
            errs.append(f"IssueEntry.status 非法: {obj.get('status')!r}")
        if not str(obj.get("owner", "")).strip():
            errs.append("IssueEntry.owner 不可为空（硬约束 2：悬空问题就是这么来的）")
        sev = str(obj.get("severity", "mid"))
        if sev not in _ALLOWED_SEVERITY:
            errs.append(f"IssueEntry.severity 非法: {sev!r}")
    return errs


def validate_payload(raw: dict) -> list[str]:
    """校验整份黑板 JSON。用于落盘前与读盘后两道关。"""
    errs: list[str] = []
    if not isinstance(raw, dict):
        return [f"blackboard root must be dict, got {type(raw).__name__}"]
    for i, t in enumerate(raw.get("tasks", []) or []):
        errs += [f"tasks[{i}] {e}" for e in validate_entry("TaskEntry", t)]
    for i, x in enumerate(raw.get("issues", []) or []):
        errs += [f"issues[{i}] {e}" for e in validate_entry("IssueEntry", x)]
    for i, d in enumerate(raw.get("decisions", []) or []):
        errs += [f"decisions[{i}] {e}" for e in validate_entry("DecisionEntry", d)]
    if not isinstance(raw.get("summaries", {}), dict):
        errs.append("summaries must be dict")
    return errs


class Blackboard:
    """黑板：落盘 JSON，读时渲染成给模型看的结构化文本。"""

    #: 持锁最长时间。超过就视为死锁自动释放（防止某个 agent 崩在持锁状态里，
    #: 把整块黑板锁死到天亮）。
    LOCK_TTL: float = 180.0

    def __init__(self, path: str):
        self.path = path
        # 进程内并发锁：P3 阶段多个模型的产出几乎同时回来，会并发调用 mark_task。
        # 没有这把锁，两次读-改-写会互相覆盖（deepseek 第 2 轮点名的问题）。
        self._lock = asyncio.Lock()
        self._errors: list[str] = []          # Schema 校验失败记录，供打日志
        self.data = self._load()

    # ---------- 持久化 ----------
    def _load(self) -> BlackboardData:
        if not os.path.exists(self.path):
            return BlackboardData()
        try:
            with open(self.path, encoding="utf-8") as f:
                raw = json.load(f)
        except (ValueError, OSError):
            return BlackboardData()

        errs = validate_payload(raw)
        if errs:
            # 读到坏数据不能崩，也不能假装没事：记下来让调用方看得到。
            self._errors = errs[:20]
            print(f"[blackboard] 警告：{self.path} Schema 校验未通过，"
                  f"已按字段默认值载入（{len(errs)} 处）")
            for e in errs[:5]:
                print(f"  - {e}")

        d = BlackboardData(
            framework_version=raw.get("framework_version", 1),
            updated_at=raw.get("updated_at", time.time()),
            summaries=raw.get("summaries", {}) or {},
            revision=int(raw.get("revision", 0) or 0),
            lock_owner=str(raw.get("lock_owner", "") or ""),
            lock_until=float(raw.get("lock_until", 0.0) or 0.0),
        )
        for t in raw.get("tasks", []) or []:
            d.tasks.append(TaskEntry(**{k: t.get(k, v) for k, v in asdict(TaskEntry()).items()}))
        for i in raw.get("issues", []) or []:
            d.issues.append(IssueEntry(**{k: i.get(k, v) for k, v in asdict(IssueEntry()).items()}))
        for x in raw.get("decisions", []) or []:
            d.decisions.append(
                DecisionEntry(**{k: x.get(k, v) for k, v in asdict(DecisionEntry()).items()}))
        return d

    def _snapshot(self) -> dict:
        return {
            "framework_version": self.data.framework_version,
            "updated_at": self.data.updated_at,
            "revision": self.data.revision,
            "lock_owner": self.data.lock_owner,
            "lock_until": self.data.lock_until,
            "tasks": [asdict(t) for t in self.data.tasks],
            "issues": [asdict(i) for i in self.data.issues],
            "decisions": [asdict(x) for x in self.data.decisions],
            "summaries": self.data.summaries,
        }

    def save(self) -> None:
        """原子写 + 落盘前 Schema 硬校验。

        原子写（tmpfile + os.replace）是 doubao 的要求：
          "state/blackboard.json 缺少文件锁，多 Agent 并发写入会造成 JSON 损坏"
        os.replace 在 Windows / POSIX 上都是原子的，进程中途被杀也只会留下
        完整的旧文件，不会留下写了一半的 JSON。
        """
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        self.data.updated_at = time.time()
        payload = self._snapshot()

        errs = validate_payload(payload)
        if errs:
            # qwen 的要求：不合法就**拒绝写入**并记 error log，由 manager 下一轮修正。
            # 绝不"尽力写一半"——半坏的黑板比没有黑板更糟。
            self._errors = errs[:20]
            raise SchemaError(
                f"黑板 Schema 校验失败，拒绝写入 {self.path}（{len(errs)} 处）：\n  "
                + "\n  ".join(errs[:8])
            )

        self.data.revision += 1
        payload["revision"] = self.data.revision

        fd, tmp = tempfile.mkstemp(
            dir=os.path.dirname(self.path) or ".", prefix=".bb-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            try:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            except OSError:
                pass
            raise

    def safe_save(self) -> bool:
        """落盘但不抛异常 —— 黑板是辅助设施，Schema 校验失败绝不能中断整条流水线。

        返回是否写成功。校验错误留在 self.errors 里，日志看得见。
        """
        try:
            self.save()
            return True
        except SchemaError as e:
            print(f"[blackboard] 写入被拒（不中断流水线）：{str(e).splitlines()[0]}")
            return False

    # ---------- 并发锁 ----------
    def locked(self, owner: str):
        """异步上下文管理器：`async with bb.locked("orchestrator"):`

        进程内用 asyncio.Lock 串行化，同时把 owner 写进 JSON（deepseek 的
        `_lock_owner`）——这样另一个进程/一次崩溃恢复能看到"谁还持着这把锁"。
        TTL 兜底防止死锁。

        注意这里是 **def 不是 async def** —— 返回的是实现了 __aenter__/__aexit__
        的 _BoardLock 对象。写成 `async def` 的话 `async with bb.locked(...)`
        拿到的会是一个协程对象，报
        "coroutine object does not support the asynchronous context manager protocol"
        （2026-08-31 自测踩到）。
        """
        return _BoardLock(self, owner)

    def _try_acquire(self, owner: str) -> bool:
        now = time.time()
        if self.data.lock_owner and self.data.lock_until > now:
            return False
        self.data.lock_owner = owner
        self.data.lock_until = now + self.LOCK_TTL
        return True

    def _release(self, owner: str) -> None:
        if self.data.lock_owner == owner:
            self.data.lock_owner = ""
            self.data.lock_until = 0.0

    @property
    def errors(self) -> list[str]:
        return list(self._errors)

    def force_unlock(self) -> None:
        """人工解锁（TTL 兜底之外的手动逃生口）。"""
        self.data.lock_owner = ""
        self.data.lock_until = 0.0

    # ---------- 写入 ----------
    def set_framework_version(self, v: int) -> None:
        self.data.framework_version = v

    def sync_tasks(self, subtasks: list) -> None:
        """用 P2 的子任务列表重建 tasks（保留已有 status/brief）。"""
        old = {t.id: t for t in self.data.tasks}
        new = []
        for idx, st in enumerate(subtasks, 1):
            tid = f"T{idx:03d}"
            prev = old.get(tid)
            new.append(TaskEntry(
                id=tid, owner=st.assignee, subtask=st.subtask,
                brief=prev.brief if prev else "",
                status=prev.status if prev else "pending",
                chars=prev.chars if prev else 0,
                round_updated=prev.round_updated if prev else 0,
            ))
        self.data.tasks = new

    def mark_task(self, agent: str, text: str, ok: bool, round_idx: int, brief: str = "") -> None:
        for t in self.data.tasks:
            if t.owner == agent:
                t.status = "done" if ok else "failed"
                t.chars = len(text or "")
                t.round_updated = round_idx
                if brief:
                    t.brief = brief
                break

    def set_summary(self, agent: str, summary: str) -> None:
        self.data.summaries[agent] = summary
        for t in self.data.tasks:
            if t.owner == agent:
                t.brief = summary
                break

    #: 系统级 issue 的 id 前缀。这类 issue 由框架（不是模型评审）产生，
    #: 例如 `GUARD-DOUBAO-R1`（交付物未通过有效性校验）。
    #: 【踩坑 2026-08-31 自测发现】sync_issues 原本是"用新清单整份替换"，
    #: 于是 P3 记下的 GUARD issue 在 P4 评审合并时被静默抹掉——
    #: 恰恰是最该被看见的高危问题，活不过一轮。所以整份替换时必须保留它们。
    SYSTEM_ISSUE_PREFIX = "GUARD-"

    def sync_issues(self, issues: list, round_idx: int,
                    keep_system: bool = True) -> None:
        """用 P4 合并出的问题清单更新黑板；已存在的按 id 保留 opened/touched。

        keep_system=True（默认）时，已有的系统级 issue（`GUARD-` 前缀）不会被
        新清单覆盖——它们由框架产生，模型评审没有权限替框架决定"这个问题没了"。
        """
        old = {str(i.id): i for i in self.data.issues}
        new = []
        seen = set()
        for it in issues:
            seen.add(str(it.id))
        if keep_system:
            for i in self.data.issues:
                if str(i.id).startswith(self.SYSTEM_ISSUE_PREFIX) and i.id not in seen:
                    new.append(i)
        for it in issues:
            sid = str(it.id)
            prev = old.get(sid)
            # 两种来源混着传：P4 合并出来的对象用 fix_by/summary，
            # 从黑板自身读回来的 IssueEntry 用 owner/description。
            # 【踩坑】只认 fix_by 的话，回传已有 IssueEntry 时会把 owner 全刷成 "manager"，
            # 第 1 轮定下的「硬约束 2：每条 issue 必须绑 owner」当场失效。
            owner = getattr(it, "fix_by", "") or getattr(it, "owner", "") or "manager"
            status = prev.status if prev else "open"
            new.append(IssueEntry(
                id=sid,
                description=(getattr(it, "summary", "")
                             or getattr(it, "description", "") or ""),
                owner=owner, status=status,
                severity=getattr(it, "severity", "mid") or "mid",
                resolution=prev.resolution if prev else "",
                round_opened=prev.round_opened if prev else round_idx,
                round_touched=round_idx,
            ))
        self.data.issues = new

    def add_decision(self, proposal: str, approved_by: str = "manager",
                     confidence: float = 0.0, round_idx: int = 0) -> None:
        self.data.decisions.append(DecisionEntry(
            id=f"D{len(self.data.decisions) + 1:03d}", proposal=proposal[:300],
            approved_by=approved_by, confidence=confidence, round=round_idx,
        ))

    # ---------- 查询 ----------
    def dangling_issues(self, current_round: int, max_idle: int = 2) -> list[IssueEntry]:
        """悬空问题：open 且超过 max_idle 轮没被 owner 碰过（第 1 轮咨询硬约束 2）。"""
        return [i for i in self.data.issues
                if i.status == "open" and current_round - i.round_touched >= max_idle]

    def open_issues(self) -> list[IssueEntry]:
        return [i for i in self.data.issues if i.status == "open"]

    # ---------- 渲染 ----------
    def as_json_text(self, max_summary: int = 200) -> str:
        """给模型看的结构化文本：**Markdown 代码块包裹的 JSON**。

        用代码块而不是裸 JSON，是因为 deepseek 明确指出：网页模型输出格式不稳定，
        一个非法逗号就会导致全局解析失败；代码块便于用正则整体提取。
        """
        # 【踩坑 2026-08-31 第 2 轮咨询 · yuanbao 点名】
        # 摘要限长**只截自由文本**（subtask / brief / description / proposal），
        # 结构化字段一个都不许截。原来的实现漏了 round_updated / round_touched，
        # 而悬空问题判定完全依赖 round_touched —— 截掉它等于让第 1 轮定下的
        # 「硬约束 2（每条 issue 必须绑 owner + 两轮无进展就重新分配）」直接失效。
        payload = {
            "framework_version": f"v{self.data.framework_version}",
            "revision": self.data.revision,
            "tasks": [
                {"id": t.id, "owner": t.owner, "status": t.status,
                 "chars": t.chars, "round_updated": t.round_updated,
                 "subtask": t.subtask[:80],
                 "brief": (t.brief or "")[:max_summary]}
                for t in self.data.tasks
            ],
            "open_issues": [
                {"id": i.id, "owner": i.owner, "severity": i.severity,
                 "status": i.status,
                 "round_opened": i.round_opened, "round_touched": i.round_touched,
                 "description": i.description[:160]}
                for i in self.open_issues()
            ],
            "recent_decisions": [
                {"id": x.id, "approved_by": x.approved_by, "round": x.round,
                 "proposal": x.proposal[:120]}
                for x in self.data.decisions[-5:]
            ],
        }
        return "```json\n" + json.dumps(payload, ensure_ascii=False, indent=1) + "\n```"

    def briefs_block(self, max_summary: int = 200) -> str:
        """各站交付物摘要（替代原来的全文互塞）。"""
        lines = []
        for t in self.data.tasks:
            brief = (t.brief or self.data.summaries.get(t.owner, "") or "（暂无）")[:max_summary]
            lines.append(f"- **{t.owner}**（{t.status}，{t.chars}字）：{brief}")
        return "\n".join(lines) or "（黑板上还没有交付物）"


class _BoardLock:
    """`async with bb.locked("who")` 的实现体。见 Blackboard.locked()。"""

    def __init__(self, board: "Blackboard", owner: str):
        self.board = board
        self.owner = owner
        self._held = False

    async def __aenter__(self) -> "Blackboard":
        await self.board._lock.acquire()
        self.board._try_acquire(self.owner)
        self._held = True
        return self.board

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        self.board._release(self.owner)
        if self._held:
            self.board._lock.release()
            self._held = False
        return False          # 不吞异常


# ---------- 摘要生成 ----------

SUMMARIZE_PROMPT = """把下面这份交付物压缩成 {n} 字以内的摘要，供其他 AI 快速了解其要点与接口约定。
只输出摘要本身，不要前缀、不要解释。

交付物（作者：{who}）：
{text}"""


async def summarize_deliverable(coordinator, who: str, text: str,
                                max_chars: int = 200) -> str:
    """用本地协调员（Ollama/GLM）做摘要——便宜、快、不走网页模型。
    失败或不可用时退化为截断，绝不因此中断流水线。"""
    head = (text or "").strip()
    if not head:
        return ""
    if len(head) <= max_chars:
        return head
    if coordinator is not None:
        try:
            if not coordinator.available():
                raise RuntimeError("coordinator unavailable")
            out = await coordinator.chat(
                SUMMARIZE_PROMPT.format(n=max_chars, who=who, text=head[:6000]),
                system="只输出摘要。",
            )
            out = (out or "").strip()
            if out:
                return out[:max_chars * 2]
        except Exception:
            pass
    # 退化：截断（比没有强，且不会中断流水线）
    return head[:max_chars] + " …(截断)"
