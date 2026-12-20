from ._workspace import Workspace, WorkspaceError
from .fs import EditFileTool, ListDirTool, ReadFileTool, WriteFileTool
from .memory_tools import ForgetTool, RecallTool, RememberTool, memory_tools
from .outputs import OUTPUTS_DIR, WorkspaceOutputStore
from .sandbox import DockerShellTool, SandboxSettings
from .search import GlobTool, GrepTool
from .shell import MAX_OUTPUT_CHARS, ShellTool
from .spawn import SpawnAgentTool
from .todo import TodoWriteTool

# With offloading, the shell keeps this much for the saved file; the context gets a preview.
OFFLOAD_SHELL_CHARS = 500_000


def default_tools(
    workspace: Workspace, *, planning: bool = False, offload: bool = False, shell: str = "host",
    sandbox: SandboxSettings | None = None,
) -> list:
    """The standard tool set. `planning` adds todo_write; `offload` lets the shell
    return large outputs whole (an offload hook must then be installed). `shell` is
    "host" (runs on this machine), "docker" (a throwaway container per call) or
    "none" (no shell tool)."""
    cap = OFFLOAD_SHELL_CHARS if offload else MAX_OUTPUT_CHARS
    tools: list = [
        ReadFileTool(workspace),
        ListDirTool(workspace),
        GlobTool(workspace),
        GrepTool(workspace),
        WriteFileTool(workspace),
        EditFileTool(workspace),
    ]
    if shell == "host":
        tools.append(ShellTool(workspace, cap))
    elif shell == "docker":
        tools.append(DockerShellTool(workspace, sandbox, cap))
    elif shell != "none":
        raise ValueError(f"unknown shell mode {shell!r} (expected host / docker / none)")
    if planning:
        tools.append(TodoWriteTool())
    return tools


__all__ = [
    "OFFLOAD_SHELL_CHARS", "OUTPUTS_DIR", "TodoWriteTool", "WorkspaceOutputStore",
    "ForgetTool", "RecallTool", "RememberTool", "memory_tools",
    "EditFileTool", "GlobTool", "GrepTool", "ListDirTool", "ReadFileTool", "ShellTool",
    "Workspace", "WorkspaceError", "WriteFileTool", "default_tools", "DockerShellTool", "SandboxSettings",
    "SpawnAgentTool",
]
