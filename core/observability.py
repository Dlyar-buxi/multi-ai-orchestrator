# -*- coding: utf-8 -*-
"""统一结构化事件日志（ChatGPT 2026-08-31 第 5 轮咨询 Q4 插队项）。

不改任何业务行为，只在关键状态迁移处 emit 一条 JSON，便于事后归因
"到底是选择器 / 网络 / 恢复 / 模型" 哪一层失败。

优先覆盖两条路径：
  - qwen 等待回复超时（browser/driver.py _wait_reply / _wait_diag）
  - pool.revive_group 各步升级状态机（reload → 关 context → profile rollback → 杀进程）

事件追加写 state/observability.jsonl（gitignored，纯本地观测），每行一条 JSON。
任何异常都被吞掉——观测日志绝不能影响主流程。
"""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_LOG = os.path.join(ROOT, "state", "observability.jsonl")
_lock = threading.Lock()
_run_id = None


def set_run_id(rid: str | None = None) -> str:
    """一次运行一个 run_id；不传则按启动时刻生成。"""
    global _run_id
    if rid:
        _run_id = rid
    elif _run_id is None:
        _run_id = datetime.now().strftime("%Y%m%d-%H%M%S")
    return _run_id


def emit(agent: str, phase: str, state: str, attempt=None,
         reason: str | None = None, elapsed_ms: float | None = None,
         extra: dict | None = None) -> dict:
    """追加一条结构化事件，返回该记录（便于单测断言）。"""
    rec = {
        "ts": datetime.now().isoformat(timespec="milliseconds"),
        "run_id": _run_id or set_run_id(),
        "agent": agent,
        "phase": phase,
        "attempt": attempt,
        "state": state,
        "reason": reason,
        "elapsed_ms": None if elapsed_ms is None else round(float(elapsed_ms), 1),
    }
    if extra:
        rec.update(extra)
    line = json.dumps(rec, ensure_ascii=False)
    try:
        with _lock:
            with open(_LOG, "a", encoding="utf-8") as f:
                f.write(line + "\n")
    except Exception:
        pass  # 观测日志绝不能影响主流程
    return rec
