"""任务与调度计划 schema。

ChatGPT 作为 Task Router 输出 JSON 计划，这里做机器可验证的结构校验，
brain_id 不在注册表内 / 任务超大 → 直接拒，不无条件相信大脑。
"""
from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field, asdict

# 单个子任务的硬上限，防止大脑把任务切得过大
MAX_TASK_SECONDS = 1800


@dataclass
class Task:
    goal: str
    id: str = field(default_factory=lambda: "T" + uuid.uuid4().hex[:6])
    difficulty: int = 1          # 1~5
    urgency: int = 3             # 1~5
    expected_time_s: int = 60
    requires_code: bool = False
    requires_web: bool = False
    requires_reasoning: bool = False
    requires_execution: bool = False
    context: dict = field(default_factory=dict)

    def to_dict(self):
        return asdict(self)


@dataclass
class SubTask:
    """调度计划里的一个子任务（ChatGPT 输出的最小执行单元）。"""
    id: str
    goal: str
    brain_id: str
    priority: int = 1
    expected_seconds: int = 60
    needs_execution: bool = False
    acceptance: str = ""


@dataclass
class DispatchPlan:
    tasks: list[SubTask]
    source: str = "chatgpt"      # chatgpt | rule_fallback
    raw: str = ""                # 大脑原始输出，留档


# ---- ChatGPT Task Router 的输出契约 ----

ROUTER_PROMPT = """你是多大脑系统的总调度器。

你的任务不是亲自解决问题，而是把任务拆成最小可执行子任务，
并从给定 brain registry 中选择最合适的 brain。

只允许选择下列 brain_id（严格白名单，不得发明）：
{brain_list}

目标：
1. 最少调用
2. 优先可靠
3. 复杂任务才使用强模型
4. 需要真实动手（写文件/跑命令/改代码）的子任务 brain_id 必须填 "workbuddy"
5. 不重复调用相同 brain 做无价值确认

只返回严格 JSON（不要 markdown 代码块、不要解释）：
{{
  "tasks": [
    {{
      "id": "T1",
      "goal": "...",
      "brain_id": "...",
      "priority": 1,
      "expected_seconds": 30,
      "needs_execution": false,
      "acceptance": "验收标准一句话"
    }}
  ]
}}

用户任务：
{task}"""


def parse_plan(raw_text: str, valid_brain_ids: set[str]) -> DispatchPlan:
    """把 ChatGPT 的 JSON 输出解析成 DispatchPlan 并校验。

    任何一步不合格都抛 ValueError，由调用方回退到规则派发。
    """
    text = raw_text.strip()
    # 容错：大脑有时会套 ```json ... ```，剥掉
    if text.startswith("```"):
        text = text.strip("`")
        if text[:4].lower() == "json":
            text = text[4:]
    # 截取第一个 { 到最后一个 }，防前后多余废话
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1:
        raise ValueError("调度计划里没有 JSON 对象")
    data = json.loads(text[start:end + 1])

    items = data.get("tasks")
    if not isinstance(items, list) or not items:
        raise ValueError("tasks 为空或不是数组")

    subtasks: list[SubTask] = []
    for i, it in enumerate(items, 1):
        bid = it.get("brain_id", "")
        if bid not in valid_brain_ids:
            raise ValueError(f"子任务 {it.get('id')} 选了未知 brain_id: {bid}")
        secs = int(it.get("expected_seconds", 60))
        if secs > MAX_TASK_SECONDS:
            raise ValueError(f"子任务 {it.get('id')} 超大: {secs}s > {MAX_TASK_SECONDS}s")
        subtasks.append(SubTask(
            id=str(it.get("id", f"T{i}")),
            goal=str(it.get("goal", "")).strip(),
            brain_id=bid,
            priority=int(it.get("priority", i)),
            expected_seconds=secs,
            needs_execution=bool(it.get("needs_execution", False)),
            acceptance=str(it.get("acceptance", "")).strip(),
        ))
    subtasks.sort(key=lambda t: t.priority)
    return DispatchPlan(tasks=subtasks, source="chatgpt", raw=raw_text)


def rule_fallback_plan(task: Task, default_brain: str) -> DispatchPlan:
    """ChatGPT 不可用 / 输出不合格时的兜底：整任务直接给一个脑。"""
    st = SubTask(
        id="T1", goal=task.goal, brain_id=default_brain,
        priority=1, expected_seconds=task.expected_time_s,
        needs_execution=task.requires_execution,
        acceptance="任务目标达成",
    )
    return DispatchPlan(tasks=[st], source="rule_fallback")


def now_ts() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")
