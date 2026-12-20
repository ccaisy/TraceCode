from __future__ import annotations

import asyncio
import locale
import sys
from collections.abc import Mapping
from typing import Any

from ...application.ports import ToolContext
from ...domain import Effect, ToolOutput, ToolSpec
from ._workspace import Workspace

MAX_OUTPUT_CHARS = 30_000
DEFAULT_TIMEOUT_S = 120
MAX_TIMEOUT_S = 600

_SHELL_NAME = "cmd.exe" if sys.platform == "win32" else "/bin/sh"


def _decode(data: bytes) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode(locale.getpreferredencoding(False), errors="replace")


class ShellTool:
    spec = ToolSpec(
        name="shell",
        description=(
            f"Run a command with {_SHELL_NAME} in the workspace root and return its combined "
            f"stdout/stderr and exit code. Default timeout {DEFAULT_TIMEOUT_S}s "
            f"(max {MAX_TIMEOUT_S}s). Output over {MAX_OUTPUT_CHARS} characters is truncated."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "The command line to run"},
                "timeout_s": {"type": "integer", "description": "Timeout in seconds"},
            },
            "required": ["command"],
            "additionalProperties": False,
        },
        effect=Effect.DESTRUCTIVE,
        permission_key="command",
    )

    def __init__(self, workspace: Workspace, max_output_chars: int = MAX_OUTPUT_CHARS) -> None:
        """`max_output_chars` caps what the tool returns (head and tail kept). With output
        offloading on, bootstrap raises it so the offloaded file holds the whole output."""
        self._ws = workspace
        self.max_output_chars = max_output_chars

    async def run(self, input: Mapping[str, Any], ctx: ToolContext) -> ToolOutput:
        timeout = max(1, min(int(input.get("timeout_s", DEFAULT_TIMEOUT_S)), MAX_TIMEOUT_S))
        proc = await self._start(input["command"], ctx)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except TimeoutError:
            await self._kill(proc, ctx)
            return ToolOutput.error(f"command timed out after {timeout}s")
        except asyncio.CancelledError:
            await asyncio.shield(self._kill(proc, ctx))
            raise
        return format_output(out or b"", proc.returncode, self.max_output_chars)

    async def _start(self, command: str, ctx: ToolContext) -> asyncio.subprocess.Process:
        return await asyncio.create_subprocess_shell(
            command,
            cwd=self._ws.root,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )

    async def _kill(self, proc: asyncio.subprocess.Process, ctx: ToolContext) -> None:
        if proc.returncode is None:
            proc.kill()
        await proc.wait()


def format_output(out: bytes, code: int | None, cap: int) -> ToolOutput:
    text = _decode(out)
    if len(text) > cap:
        half = cap // 2
        text = f"{text[:half]}\n... [{len(text) - cap} chars truncated] ...\n{text[-half:]}"
    return ToolOutput(f"{text}\n[exit code {code}]".lstrip(), is_error=code != 0)
