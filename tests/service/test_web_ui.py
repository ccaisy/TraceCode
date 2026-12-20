"""The web UI pages (NiceGUI user simulation, no browser) against a real uvicorn server."""

from __future__ import annotations

import asyncio

import pytest

pytest.importorskip("nicegui", reason="web UI extra not installed (uv sync --extra web)")

from conftest import serve  # noqa: E402
from test_http_api import Env  # noqa: E402
from test_web import registry_for  # noqa: E402

from tracecode.adapters.llm.fake_llm import call_tools, reply  # noqa: E402


async def test_pages_login_chat_and_approve(tmp_path):
    from nicegui.testing.user_simulation import user_simulation

    from tracecode.web.app import register_pages

    env = Env(tmp_path, [call_tools(("write", {"x": "a.txt"})), reply("all **done**")])
    async with serve(env.app) as c, user_simulation() as user:
        reg = registry_for(c)
        register_pages(reg)
        await user.open("/")
        await user.should_see("TraceCode")
        await user.should_see("登录")
        headers = (await user.http_client.get("/")).headers
        assert "img-src 'self'" in headers["content-security-policy"]  # no remote images from model output
        user.find(marker="api-key").type("wrong")
        user.find(marker="login").click()
        await user.should_see("API key 无效")
        user.find(marker="api-key").clear().type("key-alice")
        user.find(marker="login").click()
        await user.should_see(marker="prompt", retries=20)
        user.find(marker="prompt").type("write a.txt")
        user.find(marker="send").click()
        await user.should_see("需要你的批准", retries=50)
        user.find(marker="allow-once").click()
        await user.should_see(marker="turn-summary", retries=50)
        await user.should_see("审批：已允许一次")
        assert env.tool.calls == ["a.txt"]
        [sid] = [s.id for s in await reg.sessions("key-alice")]
        # a fresh page load of the session shows the stored history
        await user.open(f"/s/{sid}")
        await user.should_see("write a.txt", retries=20)
        await user.should_see(marker="assistant")
        await reg.close()


async def test_header_shows_the_workspace_and_shell_mode(tmp_path):
    from nicegui.testing.user_simulation import user_simulation

    from tracecode.adapters.llm.fake_llm import FakeLLM
    from tracecode.server import ServerConfig, create_server_app
    from tracecode.web.app import register_pages
    from tracecode.web.state import Registry

    project = tmp_path / "proj"
    project.mkdir()
    cfg = ServerConfig(data=tmp_path / "data", api_keys="ka=acme:alice", local_workspace=project)
    app = create_server_app(cfg, llm=FakeLLM([]))
    async with serve(app) as c, user_simulation() as user:
        reg = Registry(str(c.base_url), default_key="ka")
        register_pages(reg)
        await user.open("/")
        await user.should_see(str(project), retries=20)
        await user.should_see("TraceCode")
        await user.should_see("shell：本机")
        info = await reg.info("ka")
        assert (info.mode, info.workspace, info.shell, info.user) == ("local", str(project), "host", "alice")
        await reg.close()


async def test_header_in_multi_user_mode(tmp_path):
    from nicegui.testing.user_simulation import user_simulation

    from tracecode.web.app import register_pages

    env = Env(tmp_path, [])
    async with serve(env.app) as c, user_simulation() as user:
        reg = registry_for(c, default_key="key-alice")
        register_pages(reg)
        await user.open("/")
        await user.should_see("用户隔离工作区", retries=20)
        await user.should_see("shell：关闭")
        await reg.close()


async def test_the_chosen_theme_survives_sending_the_first_message(tmp_path):
    """Regression: the new-chat page moves to the session page on send, and every page used to
    start from "follow the system", so a light theme flipped back to dark (on a dark system)."""
    from nicegui import ui
    from nicegui.testing.user_simulation import user_simulation

    from tracecode.web.app import register_pages

    def theme(user):
        [found] = user.find(kind=ui.dark_mode).elements
        return found.value

    async def theme_becomes(user, expected):  # the toggle handler is async (it may ask the browser)
        for _ in range(150):
            if theme(user) is expected:
                return
            await asyncio.sleep(0.02)
        assert theme(user) is expected

    env = Env(tmp_path, [reply("hi")])
    async with serve(env.app) as c, user_simulation() as user:
        reg = registry_for(c, default_key="key-alice")
        register_pages(reg)
        await user.open("/")
        await user.should_see(marker="prompt", retries=20)
        assert theme(user) is None  # nothing chosen yet: follow the system
        user.find(marker="theme").click()  # the system's mode is unknown here: assumed light -> dark
        await theme_becomes(user, True)
        user.find(marker="theme").click()  # -> light
        await theme_becomes(user, False)
        user.find(marker="prompt").type("hello")
        user.find(marker="send").click()
        await user.should_see(marker="turn-summary", retries=50)
        assert theme(user) is False  # the session page kept the light theme
        await user.open("/")
        assert theme(user) is False  # and so does any later page load
        await reg.close()
