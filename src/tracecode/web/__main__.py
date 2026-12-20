"""Web UI for the TraceCode HTTP service (NiceGUI, pure Python).

    tracecode-web [--url URL] [--host 127.0.0.1] [--port 8080] [--api-key KEY]

It is a client of `tracecode.server` like `tracecode-client`: it talks to the server
only through `TraceCodeClient`. Without --api-key / TRACECODE_API_KEY every browser
logs in with its own key (kept in this process's memory, never sent back to the
browser); with it, the page skips the login and everyone acts as that key's user
(single-user mode, for a local setup).
"""

from __future__ import annotations

import argparse
import os
import secrets
from collections.abc import Mapping, Sequence

from ..client import DEFAULT_URL


def parse_args(argv: Sequence[str] | None, env: Mapping[str, str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="tracecode-web", description="TraceCode web UI (talks to tracecode.server)")
    p.add_argument("--url", default=env.get("TRACECODE_URL", DEFAULT_URL), help="server URL (env TRACECODE_URL)")
    p.add_argument("--api-key", default=env.get("TRACECODE_API_KEY"),
                   help="single-user mode: use this key, no login page (env TRACECODE_API_KEY)")
    p.add_argument("--host", default=env.get("TRACECODE_WEB_HOST", "127.0.0.1"), help="env TRACECODE_WEB_HOST")
    p.add_argument("--port", type=int, default=int(env.get("TRACECODE_WEB_PORT", "8080")),
                   help="env TRACECODE_WEB_PORT")
    p.add_argument("--show", action="store_true", help="open a browser tab")
    return p.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> None:
    try:
        from nicegui import app, ui
    except ImportError:
        raise SystemExit("the web UI needs NiceGUI: uv sync --extra web") from None

    from .app import register_pages
    from .state import Registry

    args = parse_args(argv, os.environ)
    registry = Registry(args.url, default_key=args.api_key or None)
    register_pages(registry)
    app.on_shutdown(registry.close)
    print(f"TraceCode web UI - server {args.url} - "
          f"{'single-user (key from --api-key)' if registry.default_key else 'login per browser'} - "
          f"http://{args.host}:{args.port}")
    # logins live in memory, so a fresh cookie secret per process is enough (restart = log in again)
    ui.run(host=args.host, port=args.port, title="TraceCode", reload=False, show=args.show,
           storage_secret=secrets.token_urlsafe(32), favicon="🤖", show_welcome_message=False)


if __name__ in {"__main__", "__mp_main__"}:
    main()
