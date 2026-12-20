import os

import pytest

from tracecode.adapters.tools import EditFileTool, GlobTool, GrepTool, Workspace, WriteFileTool, default_tools
from tracecode.adapters.tools.search import GlobMatcher
from tracecode.application import ToolContext
from tracecode.domain import Effect

CTX = ToolContext("c", "s")


@pytest.fixture
def ws(tmp_path):
    (tmp_path / "src" / "pkg").mkdir(parents=True)
    (tmp_path / "src" / "pkg" / "mod.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    (tmp_path / "src" / "main.py").write_text("import pkg\nprint('hi')\n", encoding="utf-8")
    (tmp_path / "README.md").write_text("# Title\nhello world\n", encoding="utf-8")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config.py").write_text("hidden = True\n", encoding="utf-8")
    (tmp_path / "blob.bin").write_bytes(b"\0\1def f")
    return Workspace(tmp_path)


def test_default_tools_have_expected_effects_and_permission_keys(ws):
    specs = {t.spec.name: t.spec for t in default_tools(ws)}
    assert set(specs) == {"read_file", "list_dir", "glob", "grep", "write_file", "edit_file", "shell"}
    assert specs["write_file"].effect is Effect.WRITES and specs["edit_file"].effect is Effect.WRITES
    assert specs["glob"].effect is Effect.READ_ONLY and specs["grep"].effect is Effect.READ_ONLY
    assert specs["shell"].permission_key == "command"
    assert all(s.permission_key == "path" for n, s in specs.items() if n != "shell")


class TestWriteFile:
    async def test_create_and_overwrite(self, ws):
        tool = WriteFileTool(ws)
        out = await tool.run({"path": "new/dir/a.txt", "content": "x\ny\n"}, CTX)
        assert not out.is_error and out.content.startswith("Created new/dir/a.txt (2 lines)")
        out = await tool.run({"path": "new/dir/a.txt", "content": "z"}, CTX)
        assert out.content.startswith("Overwrote")
        assert (ws.root / "new/dir/a.txt").read_bytes() == b"z"

    async def test_content_is_written_without_newline_translation(self, ws):
        await WriteFileTool(ws).run({"path": "a.txt", "content": "a\nb\r\n"}, CTX)
        assert (ws.root / "a.txt").read_bytes() == b"a\nb\r\n"

    @pytest.mark.parametrize("path", ["../x.txt", ".tracecode/settings.json", "src"])
    async def test_rejections(self, ws, path):
        assert (await WriteFileTool(ws).run({"path": path, "content": "x"}, CTX)).is_error


class TestEditFile:
    async def test_unique_replacement_with_snippet(self, ws):
        out = await EditFileTool(ws).run(
            {"path": "src/pkg/mod.py", "old_string": "return 1", "new_string": "return 2"}, CTX
        )
        assert not out.is_error and "replaced 1 occurrence" in out.content
        assert "     2\t    return 2" in out.content
        assert (ws.root / "src/pkg/mod.py").read_text(encoding="utf-8") == "def f():\n    return 2\n"

    async def test_ambiguous_match_requires_replace_all(self, ws):
        (ws.root / "d.txt").write_text("a\na\n", encoding="utf-8")
        tool = EditFileTool(ws)
        out = await tool.run({"path": "d.txt", "old_string": "a", "new_string": "b"}, CTX)
        assert out.is_error and "matches 2 places" in out.content
        out = await tool.run({"path": "d.txt", "old_string": "a", "new_string": "b", "replace_all": True}, CTX)
        assert not out.is_error and (ws.root / "d.txt").read_text(encoding="utf-8") == "b\nb\n"

    async def test_crlf_file_keeps_crlf(self, ws):
        (ws.root / "w.txt").write_bytes(b"one\r\ntwo\r\nthree\r\n")
        out = await EditFileTool(ws).run({"path": "w.txt", "old_string": "one\ntwo", "new_string": "1\n2"}, CTX)
        assert not out.is_error
        assert (ws.root / "w.txt").read_bytes() == b"1\r\n2\r\nthree\r\n"

    @pytest.mark.parametrize(
        "inp, fragment",
        [
            ({"path": "src/pkg/mod.py", "old_string": "nope", "new_string": "x"}, "not found"),
            ({"path": "src/pkg/mod.py", "old_string": "", "new_string": "x"}, "must not be empty"),
            ({"path": "src/pkg/mod.py", "old_string": "f", "new_string": "f"}, "identical"),
            ({"path": "missing.py", "old_string": "a", "new_string": "b"}, "not a file"),
            ({"path": "blob.bin", "old_string": "def", "new_string": "x"}, "not a UTF-8"),
        ],
    )
    async def test_errors(self, ws, inp, fragment):
        (ws.root / "blob.bin").write_bytes(b"\xff\xfedef")
        out = await EditFileTool(ws).run(inp, CTX)
        assert out.is_error and fragment in out.content

    async def test_protected_dir(self, ws):
        (ws.root / ".tracecode").mkdir()
        (ws.root / ".tracecode" / "settings.json").write_text("{}", encoding="utf-8")
        inp = {"path": ".tracecode/settings.json", "old_string": "{}", "new_string": "[]"}
        out = await EditFileTool(ws).run(inp, CTX)
        assert out.is_error and "cannot be modified" in out.content


class TestGlob:
    @pytest.mark.parametrize(
        "pattern, path, ok",
        [
            ("*.py", "a/b/c.py", True),
            ("*.py", "a/b/c.pyc", False),
            ("src/*.py", "src/main.py", True),
            ("src/*.py", "src/pkg/mod.py", False),
            ("src/**/*.py", "src/pkg/mod.py", True),
            ("src/**/*.py", "src/main.py", True),
            ("*.{md,txt}", "docs/x.txt", True),
            ("test_?.py", "test_1.py", True),
            ("[!a]*.py", "b.py", True),
            ("[!a]*.py", "a.py", False),
        ],
    )
    def test_matcher(self, pattern, path, ok):
        assert GlobMatcher(pattern).matches(path) is ok

    async def test_glob_skips_ignored_dirs(self, ws):
        out = await GlobTool(ws).run({"pattern": "*.py"}, CTX)
        assert sorted(out.content.splitlines()) == ["src/main.py", "src/pkg/mod.py"]

    async def test_glob_sorted_by_mtime_and_scoped(self, ws):
        os.utime(ws.root / "src/main.py", (1, 1))
        out = await GlobTool(ws).run({"pattern": "*.py", "path": "src"}, CTX)
        assert out.content.splitlines() == ["src/pkg/mod.py", "src/main.py"]

    @pytest.mark.parametrize("inp", [{"pattern": "../*.py"}, {"pattern": "/etc/*"}, {"pattern": "*", "path": ".."}])
    async def test_glob_rejects_escapes(self, ws, inp):
        assert (await GlobTool(ws).run(inp, CTX)).is_error

    async def test_no_match(self, ws):
        assert (await GlobTool(ws).run({"pattern": "*.rs"}, CTX)).content == "No files matched."


class TestGrep:
    async def test_content_matches_skip_binary_and_ignored(self, ws):
        out = await GrepTool(ws).run({"pattern": r"def \w+"}, CTX)
        assert out.content.splitlines() == ["src/pkg/mod.py:1: def f():"]

    async def test_options(self, ws):
        tool = GrepTool(ws)
        out = await tool.run({"pattern": "HELLO", "ignore_case": True, "files_only": True}, CTX)
        assert out.content == "README.md"
        out = await tool.run({"pattern": "i", "glob": "*.md"}, CTX)
        assert out.content.splitlines() == ["README.md:1: # Title"]
        out = await tool.run({"pattern": "print", "path": "src/main.py"}, CTX)
        assert out.content == "src/main.py:2: print('hi')"

    async def test_errors_and_empty(self, ws):
        tool = GrepTool(ws)
        assert (await tool.run({"pattern": "("}, CTX)).is_error
        assert (await tool.run({"pattern": "x", "path": "../"}, CTX)).is_error
        assert (await tool.run({"pattern": "zzz"}, CTX)).content == "No matches."

    async def test_result_cap(self, ws, monkeypatch):
        import tracecode.adapters.tools.search as search

        monkeypatch.setattr(search, "MAX_GREP_RESULTS", 2)
        (ws.root / "many.txt").write_text("x\nx\nx\n", encoding="utf-8")
        out = await GrepTool(ws).run({"pattern": "^x$"}, CTX)
        assert out.content.splitlines()[-1].startswith("... (stopped after 2")
