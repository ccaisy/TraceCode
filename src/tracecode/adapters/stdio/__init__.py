"""Local stdio adapter: JSON lines between the agent process and a terminal UI (see server.py)."""

from .server import PROTOCOL, LineWriter, StdioApproval, StdioEventSink, StdioOptions, StdioServer, read_lines

__all__ = ["PROTOCOL", "LineWriter", "StdioApproval", "StdioEventSink", "StdioOptions", "StdioServer", "read_lines"]
