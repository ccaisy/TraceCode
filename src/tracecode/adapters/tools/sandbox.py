"""`shell` in a throwaway Docker container (phase 5c.3).

The host-side `ShellTool` runs model-written commands with the server's own
rights; a service must not. Each call here is `docker run --rm` with:

- only the owner's workspace mounted (at /workspace, the working directory);
- no network (`--network none` by default), read-only root filesystem, a small
  tmpfs at /tmp (also HOME), all capabilities dropped, no-new-privileges;
- CPU, memory (swap included) and process-count limits, and the caller's
  uid:gid so files written to the workspace stay owned by the server user;
- a per-call container name: on timeout or cancellation the container is
  removed with `docker rm -f` (killing the docker CLI alone leaves it running).

When the API itself runs in a container and talks to the host's Docker daemon,
mount paths are resolved by the host: `host_root` maps the server's data root
to the same directory as the host sees it.
"""

from __future__ import annotations

import asyncio
import os
import re
from dataclasses import dataclass
from pathlib import Path

from ...application.ports import ToolContext
from ...domain import ToolSpec
from ._workspace import Workspace
from .shell import DEFAULT_TIMEOUT_S, MAX_OUTPUT_CHARS, MAX_TIMEOUT_S, ShellTool

_NAME_SAFE = re.compile(r"[^A-Za-z0-9_.-]")


@dataclass(frozen=True)
class SandboxSettings:
    image: str = "python:3.12-slim"
    network: str = "none"
    cpus: str = "1"
    memory: str = "512m"
    pids_limit: int = 256
    tmpfs_size: str = "64m"
    user: str | None = None  # "uid:gid"; None = the server process's
    docker: str = "docker"
    # (server path, host path): rewrite mount sources when the daemon is the host's.
    host_root: tuple[Path, Path] | None = None


class DockerShellTool(ShellTool):
    spec = ToolSpec(
        name="shell",
        description=(
            "Run a command with /bin/sh in an isolated Linux container whose working directory "
            "/workspace is the workspace root; return combined stdout/stderr and exit code. "
            "There is no network access, and only files under /workspace persist. "
            f"Default timeout {DEFAULT_TIMEOUT_S}s (max {MAX_TIMEOUT_S}s). "
            f"Output over {MAX_OUTPUT_CHARS} characters is truncated."
        ),
        input_schema=ShellTool.spec.input_schema,
        effect=ShellTool.spec.effect,
        permission_key="command",
    )

    def __init__(
        self, workspace: Workspace, settings: SandboxSettings | None = None,
        max_output_chars: int = MAX_OUTPUT_CHARS,
    ) -> None:
        super().__init__(workspace, max_output_chars)
        self.settings = settings or SandboxSettings()

    def mount_source(self) -> Path:
        root = self._ws.root
        if self.settings.host_root is not None:
            inside, host = self.settings.host_root
            if root.is_relative_to(inside):
                return host / root.relative_to(inside)
        return root

    def container_name(self, ctx: ToolContext) -> str:
        return "tracecode-" + _NAME_SAFE.sub("-", f"{ctx.session_id[:12]}-{ctx.call_id}")[:100]

    def argv(self, command: str, ctx: ToolContext) -> list[str]:
        s = self.settings
        user = s.user or (f"{os.getuid()}:{os.getgid()}" if hasattr(os, "getuid") else None)
        args = [
            s.docker, "run", "--rm", "--name", self.container_name(ctx),
            "--network", s.network,
            "--cpus", s.cpus, "--memory", s.memory, "--memory-swap", s.memory, "--pids-limit", str(s.pids_limit),
            "--read-only", "--tmpfs", f"/tmp:rw,nosuid,size={s.tmpfs_size}",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "-e", "HOME=/tmp",
            "-v", f"{self.mount_source()}:/workspace:rw", "-w", "/workspace",
        ]
        if user:
            args += ["--user", user]
        return [*args, s.image, "/bin/sh", "-c", command]

    async def _start(self, command: str, ctx: ToolContext) -> asyncio.subprocess.Process:
        argv = self.argv(command, ctx)
        return await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )

    async def _kill(self, proc: asyncio.subprocess.Process, ctx: ToolContext) -> None:
        remover = await asyncio.create_subprocess_exec(
            self.settings.docker, "rm", "-f", self.container_name(ctx),
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        await remover.wait()
        await super()._kill(proc, ctx)
