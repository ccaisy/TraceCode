"""The real stdio server with a scripted model, for the TUI's end-to-end tests (no network, no tokens).

    python fake_agent.py WORKSPACE

Turn 1 answers in text; turn 2 asks to write `note.txt` (needs approval) and then reports.
"""

import asyncio
import sys
from pathlib import Path

from tracecode.adapters.llm.fake_llm import FakeLLM, call_tools, reply
from tracecode.adapters.stdio import LineWriter, StdioApproval, StdioEventSink, StdioOptions, StdioServer, read_lines
from tracecode.bootstrap import Config, build_agent, build_store
from tracecode.domain import Session


async def main(workspace: Path) -> None:
    cfg = Config(home=workspace / ".home", workspace=workspace, memory=False, trace=False)
    out = LineWriter(sys.stdout.buffer)
    approval = StdioApproval(out)
    llm = FakeLLM([
        reply("你好，**我在**。"),
        call_tools(("write_file", {"path": "note.txt", "content": "hi"}), text="先写文件。"),
        reply("写好了。"),
    ])
    store = build_store(cfg)
    agent = build_agent(cfg, llm=llm, store=store, sink=StdioEventSink(out), approval=approval)
    server = StdioServer(agent, Session(), out, approval,
                         StdioOptions({"workspace": str(workspace), "provider": "fake", "model": "fake-model",
                                       "context_window": 1000}), store=store)
    await server.serve(read_lines(sys.stdin.buffer))


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1])))
