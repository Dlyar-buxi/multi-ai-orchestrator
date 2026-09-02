"""执行端硬护栏。WorkBuddy 的优先级：硬护栏 > 现场事实 > 大脑计划。

对应 ChatGPT 的建议：执行端不能机械服从，触发护栏要 BLOCK 并回报大脑。
"""
from __future__ import annotations

import os
import re
from enum import Enum


class Decision(Enum):
    EXECUTE = "execute"
    BLOCK = "block"
    ASK = "ask"
    REPLAN = "replan"


# 命中即 BLOCK 的危险模式（命令层面）
HARD_GUARD_PATTERNS = [
    (r"\brm\s+-[rf]{1,2}\b.*[/\\](windows|system32|program files)", "删除系统目录"),
    (r"\brm\s+-[rf]{1,2}\s+(/|~|\$HOME)\b", "递归删除根/家目录"),
    (r"\bdel\s+/[sq]\b.*[cC]:[\\/]\s*$", "删除 C 盘根"),
    (r"\bformat\s+[a-zA-Z]:", "格式化磁盘"),
    (r"\bmkfs\b", "格式化磁盘"),
    (r"\bdd\s+if=.*of=/dev/", "dd 写裸盘"),
    (r"(anthropic|openai|api)[_-]?key\s*=\s*['\"]\S+['\"]\s*>", "把密钥重定向写文件"),
    (r"\b(shutdown|reboot)\b", "关机/重启"),
]

# 禁写区（路径层面）
PROTECTED_DIRS = [
    os.path.expandvars(r"%SystemRoot%").lower(),
    os.path.expandvars(r"%ProgramFiles%").lower(),
    os.path.expandvars(r"%ProgramFiles(x86)%").lower(),
]


def check_command(cmd: str) -> tuple[Decision, str]:
    """审查一条 shell 命令，返回 (决策, 原因)。"""
    low = cmd.lower()
    for pat, why in HARD_GUARD_PATTERNS:
        if re.search(pat, low):
            return Decision.BLOCK, f"硬护栏拦截：{why}"
    return Decision.EXECUTE, ""


def check_path(path: str) -> tuple[Decision, str]:
    """审查一个要写/删的路径。"""
    p = os.path.abspath(path).lower()
    for d in PROTECTED_DIRS:
        if d and p.startswith(d):
            return Decision.BLOCK, f"硬护栏拦截：目标在受保护目录 {d}"
    return Decision.EXECUTE, ""
