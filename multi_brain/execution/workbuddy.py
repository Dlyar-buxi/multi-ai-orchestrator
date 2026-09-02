"""WorkBuddy 执行端：把大脑的方案落到真实环境。

MVP 阶段只做两类执行：
- run_python：把一段 Python 代码写到沙盒目录并运行，回收退出码与输出
- run_shell：跑一条 shell 命令（先过硬护栏）

所有执行都被硬护栏审查，且写死沙盒目录，不碰项目外的地方。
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


@dataclass
class ExecutionResult:
    decision: Decision
    ok: bool
    output: str = ""
    reason: str = ""
    latency_ms: int = 0
    files: list[str] = field(default_factory=list)


class WorkBuddy:
    def __init__(self, sandbox: str = SANDBOX):
        self.sandbox = sandbox
        os.makedirs(self.sandbox, exist_ok=True)

    async def _run(self, argv: list[str], timeout: int) -> tuple[int, str]:
        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            cwd=self.sandbox,
            env=env,
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return -1, f"[超时 {timeout}s，已杀]"
        return proc.returncode, out.decode("utf-8", errors="replace")

    async def run_python(self, code: str, filename: str = "task.py",
                         timeout: int = 120) -> ExecutionResult:
        t0 = time.time()
        path = os.path.join(self.sandbox, filename)
        dec, why = check_path(path)
        if dec is Decision.BLOCK:
            return ExecutionResult(dec, False, reason=why)
        with open(path, "w", encoding="utf-8") as f:
            f.write(code)
        rc, out = await self._run([PROJECT_PY, path], timeout)
        ms = int((time.time() - t0) * 1000)
        return ExecutionResult(
            Decision.EXECUTE, rc == 0, output=out,
            reason="" if rc == 0 else f"退出码 {rc}",
            latency_ms=ms, files=[path],
        )

    async def run_shell(self, cmd: str, timeout: int = 120) -> ExecutionResult:
        t0 = time.time()
        dec, why = check_command(cmd)
        if dec is Decision.BLOCK:
            return ExecutionResult(dec, False, reason=why)
        rc, out = await self._run(["bash", "-c", cmd], timeout)
        ms = int((time.time() - t0) * 1000)
        return ExecutionResult(
            dec, rc == 0, output=out,
            reason="" if rc == 0 else f"退出码 {rc}",
            latency_ms=ms,
        )
