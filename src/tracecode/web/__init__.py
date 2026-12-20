"""Web UI for the TraceCode HTTP service (`tracecode-web`, `python -m tracecode.web`).

A NiceGUI app in its own process that talks to `tracecode.server` only through the
client SDK (`tracecode.client`), so like the client it never imports domain /
application / adapters (tests/test_architecture.py). Turn state lives in
`state.ChatState`, outside the page, so a reload does not cancel a running turn.
NiceGUI is an optional extra: `uv sync --extra web`.
"""
