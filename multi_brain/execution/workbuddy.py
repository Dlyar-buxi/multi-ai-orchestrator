"""WorkBuddy 执行端：把大脑的方案落到真实环境。

安全边界（P0-1，ChatGPT 审计「当前最大安全缺口」）：
- 每个子任务独立 workspace（sandbox/<task_id>/），且文件名含 ../ 会被拦（防 cwd 逃逸）
- 子进程只继承「安全白名单」环境变量，不继承完整 os.environ（避免泄漏代理 / 令牌）
- 统一 timeout + 输出大小上限（防日志 / 内存爆）
- 执行元数据（命令、退出码、耗时、产物）落 ExecutionResult 供 telemetry
- 网络隔离：此处只做「默认不主动提供」标记；真正的断网需 OS 级控制（Job Object / 容器 / 防火墙），
  不在 Python 子进程层实现——已在 README 标明为待办
"""
from __future__ import annotations

import asyncio
import os
import time
from dataclasses import dataclass, field

from .guards import Decision, check_command, check_path

# 项目真实 Python（有 playwright 的那个），不要用系统 store 存根
PROJECT_PY = r"C:/Users/2013/AppData/Local/Python/pythoncore-3.14-64/python.exe"
if not os.path.exists(PROJECT_PY):
    PROJECT_PY = "python"

SANDBOX = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "data", "sandbox")

# 只继承这些环境变量给子进程（其余如代理 / 令牌不泄露）。按需增补。
_SAFE_ENV_KEYS = (
    "PATH", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "TEMP", "TMP",
    "USERNAME", "USERPROFILE", "HOME", "LANG", "LC_ALL", "PYTHONIOENCODING",
    "PYTHONUTF8", "PYTHONPATH", "PATHEXT", "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE", "OS", "COMPUTERNAME",
)

MAX_OUTPUT = 500_000  # 单任务输出上限（字符），超出截断尾部


def _safe_env() -> dict:
    env = {k: v for k, v in os.environ.items() if k.upper() in _SAFE_ENV_KEYS}
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    return env


def _within(path: str, base: str) -> bool:
    """path 是否落在 base 目录内（防 ../ 逃逸沙盒）。"""
    try:
        return os.path.commonpath([os.path.abspath(base), os.path.abspath(path)]) \
            == os.path.abspath(base)
    except ValueError:
        return False


@dataclass
class ExecutionResult:
    decision: Decision
    ok: bool
    output: str = ""
    reason: str = ""
    latency_ms: int = 0
    files: list = field(default_factory=list)
    command: str = ""            # 实际执行的命令（供 telemetry / 审计）
    exit_code: int | None = None
    ambiguous: bool = False      # 超时/被杀：副作用是否发生不确定（P0-3 EXECUTED_UNKNOWN）


class WorkBuddy:
    def __init__(self, sandbox: str = SANDBOX):
        self.sandbox = sandbox
        os.makedirs(self.sandbox, exist_ok=True)

    def workspace(self, task_id: str) -> str:
        """为单个子任务开一个独立 workspace 目录（防任务间文件污染）。"""
        ws = os.path.join(self.sandbox, (task_id or "task").replace(os.sep, "_"))
        os.makedirs(ws, exist_ok=True)
        return ws

    async def _run(self, argv: list[str], timeout: int, cwd: str) -> tuple[int, str]:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            cwd=cwd,
            env=_safe_env(),
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            # 副作用是否发生不确定：标记为 ambiguous，调用方不得把它当"干净失败"重试
            return -1, f"[超时 {timeout}s，已杀 · EXECUTED_UNKNOWN 副作用不确定]"
        text = out.decode("utf-8", errors="replace")
        if len(text) > MAX_OUTPUT:
            text = text[-MAX_OUTPUT:] + f"\n...[输出截断，仅保留末 {MAX_OUTPUT} 字符]"
        return proc.returncode, text

    async def run_python(self, code: str, filename: str = "task.py",
                         timeout: int = 120, task_id: str = "task") -> ExecutionResult:
        t0 = time.time()
        ws = self.workspace(task_id)
        path = os.path.join(ws, filename)
        # 双重护栏：① 不在系统受保护目录 ② 不逃离本任务 workspace（防 ../ 逃逸）
        dec, why = check_path(path)
        if dec is not Decision.BLOCK and not _within(path, ws):
            dec, why = Decision.BLOCK, "硬护栏拦截：文件名试图逃出任务 workspace"
        if dec is Decision.BLOCK:
            return ExecutionResult(dec, False, reason=why, command=path)
        with open(path, "w", encoding="utf-8") as f:
            f.write(code)
        rc, out = await self._run([PROJECT_PY, path], timeout, ws)
        ms = int((time.time() - t0) * 1000)
        reason = "" if rc == 0 else (f"超时·EXECUTED_UNKNOWN 副作用不确定" if rc == -1 else f"退出码 {rc}")
        return ExecutionResult(
            Decision.EXECUTE, rc == 0, output=out,
            reason=reason,
            latency_ms=ms, files=[path], command=f"{PROJECT_PY} {path}", exit_code=rc,
            ambiguous=(rc == -1),
        )

    async def run_shell(self, cmd: str, timeout: int = 120, task_id: str = "task") -> ExecutionResult:
        t0 = time.time()
        ws = self.workspace(task_id)
        dec, why = check_command(cmd)
        if dec is Decision.BLOCK:
            return ExecutionResult(dec, False, reason=why, command=cmd)
        rc, out = await self._run(["bash", "-c", cmd], timeout, ws)
        ms = int((time.time() - t0) * 1000)
        reason = "" if rc == 0 else (f"超时·EXECUTED_UNKNOWN 副作用不确定" if rc == -1 else f"退出码 {rc}")
        return ExecutionResult(
            dec, rc == 0, output=out,
            reason=reason,
            latency_ms=ms, command=cmd, exit_code=rc,
            ambiguous=(rc == -1),
        )
