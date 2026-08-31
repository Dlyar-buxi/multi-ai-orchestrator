# -*- coding: utf-8 -*-
"""重启后恢复 prompt 构造（ChatGPT 2026-08-31 第 5 轮咨询 Q1-③）。

恢复的是"项目状态"不是聊天历史。固定四段 + 末尾"继续执行不重新规划"，
让模型"接上"而不是"重来"。纯函数，无浏览器依赖，可单测。

接线点（尚未实现，待黑板数据接入 ask_one）：
  orchestrator.ask_one / pipeline 在判定"该页面刚被 revive"后，把本函数产物
  prepend 到发给模型的 prompt 之前。黑板数据由 pipeline 持有，driver.ask 只收字符串。
"""
from __future__ import annotations

import json


def recovery_prompt(board, framework: str, last_summary: str, task: str) -> str:
    """构造恢复 prompt。

    board       —— 完整当前黑板（dict / list / 已序列化字符串均可）
    framework   —— 当前框架说明（各站点约定、输出格式）
    last_summary—— 最近 1 轮摘要
    task        —— 当前要执行的任务上下文
    """
    if isinstance(board, str):
        board_text = board
    else:
        try:
            board_text = json.dumps(board, ensure_ascii=False, indent=2)
        except (TypeError, ValueError):
            board_text = str(board)
    return f"""[PROJECT_STATE]
{board_text}

[CURRENT_FRAMEWORK]
{framework}

[LAST_ROUND_SUMMARY]
{last_summary}

[CURRENT_ACTION]
{task}

你正在从浏览器会话故障中恢复。
不要重新开始项目，不要重新分解已有任务；不重新规划。
仅基于上述状态继续执行 CURRENT_ACTION。
输出必须遵守当前任务的结构化格式。""".strip()
