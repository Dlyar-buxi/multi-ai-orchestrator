"""Blackboard —— 跨脑共享的结构化上下文（Q4 · ChatGPT 建议的 MVP）。

背景：之前子任务间只靠「链式上下文」各截断 2000 字符往下传（main.run 里
`ctx = "\n\n".join(a[:2000] for a in answers[-2:])`），随着 9 脑 / 5 阶段 / 29 子任务
放大，纯文本截断会丢信息、且脑之间看不到「已经定下的结论 / 还悬而未决的问题」。

ChatGPT 给的最小 MVP 是四个字段，先不做知识图谱 / 向量库 / 事件总线：
- facts：已确认的事实 / 抽取到的信息
- decisions：已做出的决策 / 结论
- artifacts：产出的产物指针（文件路径、代码块名、生成的文件名）
- open_questions：待解问题 / 需要某脑补充的点

用法（main.run 里）：每轮子任务成功后，把该脑回答里的要点「喂」进黑板，
下一轮把 `blackboard.summary()` 作为结构化上下文带进 prompt。黑板的存在让
Decompose → Produce → Review 共享同一份事实基底，而不是各自从截断文本猜。

设计约束：
- 纯数据结构，不依赖浏览器 / 网络 → 可单测、可离线验证。
- 每条 entry 带 source（哪个子任务/脑）与 ts，便于溯源与去重。
- 可序列化（to_dict / from_dict），未来可落盘做跨轮持久化。
- 本轮只做「共享 + 注入」，不强制各脑输出结构化 JSON（避免破坏现有自由文本流）；
  提取是「尽力而为」的关键词启发式，提取不到就退化为原始摘要条目。
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from typing import Optional


@dataclass
class Entry:
    kind: str               # facts | decisions | artifacts | open_questions
    text: str
    source: str = ""        # 子任务 id 或脑名
    ts: float = field(default_factory=time.time)
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])

    def to_dict(self) -> dict:
        return {"kind": self.kind, "text": self.text, "source": self.source,
                "ts": self.ts, "id": self.id}

    @classmethod
    def from_dict(cls, d: dict) -> "Entry":
        return cls(kind=d.get("kind", "facts"), text=d.get("text", ""),
                   source=d.get("source", ""), ts=d.get("ts", 0.0),
                   id=d.get("id", uuid.uuid4().hex[:8]))


class Blackboard:
    """跨脑共享黑板。四类字段各自一个有序列表。"""

    KINDS = ("facts", "decisions", "artifacts", "open_questions")

    def __init__(self):
        self._entries: list[Entry] = []

    # ---------- 写入 ----------
    def add(self, kind: str, text: str, source: str = "") -> Entry:
        if kind not in self.KINDS:
            raise ValueError(f"未知黑板字段 {kind!r}，应为 {self.KINDS}")
        e = Entry(kind=kind, text=text, source=source)
        self._entries.append(e)
        return e

    def add_fact(self, text: str, source: str = "") -> Entry:
        return self.add("facts", text, source)

    def add_decision(self, text: str, source: str = "") -> Entry:
        return self.add("decisions", text, source)

    def add_artifact(self, text: str, source: str = "") -> Entry:
        return self.add("artifacts", text, source)

    def add_open_question(self, text: str, source: str = "") -> Entry:
        return self.add("open_questions", text, source)

    # ---------- 读取 ----------
    def by_kind(self, kind: str) -> list[Entry]:
        return [e for e in self._entries if e.kind == kind]

    def summary(self, *, max_per_kind: int = 8) -> str:
        """供注入 prompt 的结构化摘要。空字段省略，避免噪声。"""
        parts: list[str] = []
        label = {
            "facts": "已确认事实",
            "decisions": "已定决策",
            "artifacts": "产出产物",
            "open_questions": "待解问题",
        }
        for kind in self.KINDS:
            items = self.by_kind(kind)[-max_per_kind:]
            if not items:
                continue
            lines = "\n".join(f"  - ({e.source}) {e.text}" for e in items)
            parts.append(f"【{label[kind]}】\n{lines}")
        return "\n\n".join(parts)

    def __len__(self) -> int:
        return len(self._entries)

    # ---------- 序列化 ----------
    def to_dict(self) -> dict:
        return {"entries": [e.to_dict() for e in self._entries]}

    @classmethod
    def from_dict(cls, d: dict) -> "Blackboard":
        bb = cls()
        for ed in (d or {}).get("entries", []):
            bb._entries.append(Entry.from_dict(ed))
        return bb

    @staticmethod
    def _heuristic_extract(text: str) -> dict[str, list[str]]:
        """尽力而为的关键词启发式：从自由文本里挑出疑似事实/决策/待问。

        不强制脑输出 JSON（避免破坏现有自由文本流）。命中规则：
        - 以「待确认/待解决/?/？/未知/如何/是否」开头或含这些词 → open_questions
        - 含「决定/选用/采用/结论/因此/所以」→ decisions
        - 其余非空行 → facts（默认）
        返回 {kind: [text,...]}。提取不到就退化为单条 facts=整段摘要。
        """
        out: dict[str, list[str]] = {k: [] for k in Blackboard.KINDS}
        lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
        if not lines:
            return out
        oq_markers = ("待确认", "待解决", "待定", "未知", "如何", "是否", "?", "？",
                      "悬而未决", "todo", "to do")
        dec_markers = ("决定", "选用", "采用", "结论", "因此", "所以", "最终", "方案是")
        for ln in lines:
            low = ln.lower()
            if any(m in low for m in oq_markers):
                out["open_questions"].append(ln)
            elif any(m in ln for m in dec_markers):
                out["decisions"].append(ln)
            else:
                out["facts"].append(ln)
        return out

    def ingest(self, text: str, source: str = "",
               *, heuristic: bool = True) -> list[Entry]:
        """把一段脑回答灌进黑板。heuristic=True 时按关键词分流到四类字段；
        否则整段作为一条 fact。返回新写入的 entry 列表。"""
        added: list[Entry] = []
        if not heuristic:
            if text and text.strip():
                added.append(self.add_fact(text.strip(), source))
            return added
        ex = self._heuristic_extract(text)
        # 若启发式什么都没分到（极短/无换行），退化为单条 fact
        if not any(ex.values()):
            if text and text.strip():
                added.append(self.add_fact(text.strip()[:300], source))
            return added
        for kind in self.KINDS:
            for piece in ex[kind]:
                added.append(self.add(kind, piece, source))
        return added
