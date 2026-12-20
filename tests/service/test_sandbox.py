"""DockerShellTool against a stub `docker` executable (no daemon needed)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from tracecode.adapters.tools import DockerShellTool, SandboxSettings, Workspace, default_tools
from tracecode.application import ToolContext

STUB = r'''#!{python}
import json, sys, time
log = {log!r}
with open(log, "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\n")
if sys.argv[1] == "run":
    cmd = sys.argv[-1]
    if "sleep" in cmd:
        time.sleep(30)
    print("out:" + cmd)
    sys.exit(3 if "fail" in cmd else 0)
'''


def make(tmp_path: Path, **kw) -> tuple[DockerShellTool, Path]:
    log = tmp_path / "docker.log"
    stub = tmp_path / "docker"
    stub.write_text(STUB.format(python=sys.executable, log=str(log)))
    stub.chmod(0o755)
    ws = tmp_path / "data" / "workspaces" / "acme" / "alice"
    ws.mkdir(parents=True)
    tool = DockerShellTool(Workspace(ws), SandboxSettings(docker=str(stub), user="1000:1000", **kw))
    return tool, log


def calls(log: Path) -> list[list[str]]:
    return [json.loads(line) for line in log.read_text().splitlines()]


CTX = ToolContext("call_1", "abcdef0123456789")


async def test_runs_in_a_locked_down_container(tmp_path):
    tool, log = make(tmp_path)
    out = await tool.run({"command": "ls -la"}, CTX)
    assert out.content == "out:ls -la\n\n[exit code 0]" and not out.is_error
    (argv,) = calls(log)
    assert argv[:2] == ["run", "--rm"]
    joined = " ".join(argv)
    for flag in ("--network none", "--read-only", "--cap-drop ALL", "--security-opt no-new-privileges",
                 "--memory 512m", "--memory-swap 512m", "--pids-limit 256", "--cpus 1", "--user 1000:1000",
                 "-w /workspace", "--name tracecode-abcdef012345-call_1"):
        assert flag in joined, flag
    assert f"{tool._ws.root}:/workspace:rw" in argv
    assert argv[-4:] == ["python:3.12-slim", "/bin/sh", "-c", "ls -la"]  # the command is one argv item


async def test_nonzero_exit_is_an_error_result(tmp_path):
    tool, _ = make(tmp_path)
    out = await tool.run({"command": "fail"}, CTX)
    assert out.is_error and out.content.endswith("[exit code 3]")


async def test_timeout_removes_the_container(tmp_path):
    tool, log = make(tmp_path)
    out = await tool.run({"command": "sleep 100", "timeout_s": 1}, CTX)
    assert out.is_error and "timed out after 1s" in out.content
    assert calls(log)[-1] == ["rm", "-f", "tracecode-abcdef012345-call_1"]


async def test_host_root_maps_the_mount_for_a_host_daemon(tmp_path):
    tool, log = make(tmp_path, host_root=(tmp_path / "data", Path("/srv/tracecode")))
    await tool.run({"command": "true"}, CTX)
    assert "/srv/tracecode/workspaces/acme/alice:/workspace:rw" in calls(log)[0]


def test_shell_modes(tmp_path):
    ws = Workspace(tmp_path)
    names = lambda tools: {t.spec.name: type(t).__name__ for t in tools}  # noqa: E731
    assert names(default_tools(ws))["shell"] == "ShellTool"
    assert names(default_tools(ws, shell="docker"))["shell"] == "DockerShellTool"
    assert "shell" not in names(default_tools(ws, shell="none"))
