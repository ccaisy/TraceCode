import pytest

from tracecode.adapters.tools import ListDirTool, ReadFileTool, ShellTool, Workspace, WorkspaceError
from tracecode.application import ToolContext

CTX = ToolContext("c", "s")


@pytest.fixture
def ws(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "a.txt").write_text("one\ntwo\nthree\n", encoding="utf-8")
    return Workspace(tmp_path)


def test_workspace_rejects_escape(ws):
    with pytest.raises(WorkspaceError):
        ws.resolve("../outside.txt")
    with pytest.raises(WorkspaceError):
        ws.resolve(str(ws.root.parent / "x"))


async def test_read_file(ws):
    out = await ReadFileTool(ws).run({"path": "a.txt", "offset": 2, "limit": 1}, CTX)
    assert not out.is_error and "two" in out.content and "one" not in out.content
    assert "more lines" in out.content
    assert (await ReadFileTool(ws).run({"path": "../x"}, CTX)).is_error


async def test_list_dir(ws):
    out = await ListDirTool(ws).run({}, CTX)
    assert out.content.splitlines() == ["sub/", "a.txt"]


async def test_shell(ws):
    ok = await ShellTool(ws).run({"command": "echo hello"}, CTX)
    assert "hello" in ok.content and "[exit code 0]" in ok.content and not ok.is_error
    bad = await ShellTool(ws).run({"command": "exit 3"}, CTX)
    assert bad.is_error and "[exit code 3]" in bad.content
