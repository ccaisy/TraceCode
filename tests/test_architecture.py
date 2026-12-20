"""Enforce the layering rule: dependencies only point inward."""

import ast
from pathlib import Path

import pytest

PKG = Path(__file__).resolve().parents[1] / "src" / "tracecode"

# third-party packages, plus stdlib IO modules that only adapters may use
VENDOR = {
    "anthropic", "openai", "opentelemetry", "yaml", "sqlite_vec", "fastembed", "sqlite3",
    # phase 5: service
    "fastapi", "starlette", "pydantic", "uvicorn", "anyio", "redis", "httpx", "httpx_sse", "fakeredis",
    "nicegui",  # web UI
}
CLIENT_LIBS = {"httpx", "httpx_sse"}

FORBIDDEN = {
    "domain": {"tracecode.application", "tracecode.adapters", "tracecode.bootstrap", "tracecode.server",
               "tracecode.trace_cli", "evals", *VENDOR},
    "application": {"tracecode.adapters", "tracecode.bootstrap", "tracecode.server", "tracecode.trace_cli",
                    "evals", *VENDOR},
    # the HTTP client ships on its own: it speaks only the wire protocol, never imports the server side
    "client": {"tracecode.domain", "tracecode.application", "tracecode.adapters", "tracecode.bootstrap",
               "tracecode.server", "tracecode.trace_cli", "tracecode.web", "evals", *(VENDOR - CLIENT_LIBS)},
    # the web UI is another client: the SDK plus NiceGUI, nothing from the server side
    "web": {"tracecode.domain", "tracecode.application", "tracecode.adapters", "tracecode.bootstrap",
            "tracecode.server", "tracecode.trace_cli", "evals", *(VENDOR - CLIENT_LIBS - {"nicegui"})},
}


def _imports(path: Path, layer: str) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:  # resolve relative import against the module's package
                parts = ["tracecode", *path.relative_to(PKG).parent.parts]
                base = parts[: len(parts) - (node.level - 1)]
                found.add(".".join(base + ([node.module] if node.module else [])))
            elif node.module:
                found.add(node.module)
    return found


@pytest.mark.parametrize("layer", sorted(FORBIDDEN))
def test_layer_dependencies(layer: str) -> None:
    violations = []
    for file in (PKG / layer).rglob("*.py"):
        for mod in _imports(file, layer):
            if any(mod == f or mod.startswith(f + ".") for f in FORBIDDEN[layer]):
                violations.append(f"{file.relative_to(PKG)} imports {mod}")
    assert not violations, "\n".join(violations)


def test_nothing_in_the_package_imports_the_eval_framework() -> None:
    # evals/ is composition code on top of tracecode (like bootstrap), never a dependency of it.
    violations = [
        f"{file.relative_to(PKG)} imports {mod}"
        for file in PKG.rglob("*.py")
        for mod in _imports(file, "")
        if mod == "evals" or mod.startswith("evals.")
    ]
    assert not violations, "\n".join(violations)
