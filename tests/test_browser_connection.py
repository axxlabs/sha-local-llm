# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""A browser connection lasts as long as the browser it reaches (SPEC §3.4.107-111). Real MCP servers in throwaway
processes stand in for Playwright MCP, so the real MCP client sees a replaced browser as it does in use."""

from __future__ import annotations

import asyncio
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from sha_local.tools.browser_pool import LOST, BrowserLost, BrowserPool

# A browser's MCP: each call it receives is written to its log before it runs; `hang` never answers.
SERVER = """
import asyncio, sys
from mcp.server.fastmcp import FastMCP
port, log = int(sys.argv[1]), sys.argv[2]
m = FastMCP("browser", host="127.0.0.1", port=port, log_level="WARNING")
def got(name):
    with open(log, "a") as f:
        f.write(name + "\\n")
@m.tool()
async def browser_snapshot() -> str:
    got("browser_snapshot")
    return "- document [ref=e1]"
@m.tool()
async def browser_click(target: str) -> str:
    got("browser_click")
    return "clicked " + target
@m.tool()
async def browser_fail() -> str:
    got("browser_fail")
    raise RuntimeError("Ref e9 not found in the current page snapshot")
@m.tool()
async def browser_hang() -> str:
    got("browser_hang")
    await asyncio.sleep(3600)
    return ""
m.run("streamable-http")
"""


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Browsers:
    """Stands in for sha-browser's supervisor: one browser process at a time, which a test can kill or replace."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.proc: subprocess.Popen | None = None
        self.port = 0
        self.logs: list[Path] = []

    def launch(self, port: int | None = None) -> None:
        self.port = port or free_port()
        self.logs.append(self.folder / f"browser{len(self.logs)}.log")
        self.logs[-1].touch()
        self.proc = subprocess.Popen([sys.executable, "-c", SERVER, str(self.port), str(self.logs[-1])])
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            with socket.socket() as s:
                if s.connect_ex(("127.0.0.1", self.port)) == 0:
                    return
            time.sleep(0.05)
        raise RuntimeError("the test browser didn't start")

    def kill(self) -> None:
        if self.proc is not None:
            self.proc.kill()
            self.proc.wait()
            self.proc = None

    def replace(self, same_port: bool = True) -> None:
        """The browser crashes and the supervisor starts a new one."""
        port = self.port
        self.kill()
        self.launch(port if same_port else None)

    def reached(self, n: int) -> list[str]:
        """The calls browser `n` (0: the first started) received."""
        return self.logs[n].read_text().split()

    async def supervise(self, path: str, account_id: str) -> dict:
        if path == "/start" and self.proc is None:
            self.launch()
        return {"port": self.port}


@pytest.fixture
async def browsers(tmp_path):
    b = Browsers(tmp_path)
    b.launch()
    yield b
    b.kill()


@pytest.fixture
async def pool(browsers):
    p = BrowserPool("http://127.0.0.1:8930", supervise=browsers.supervise)
    yield p
    await p.stop()


def text(result) -> str:
    return result.content[0].text


async def test_the_call_after_a_replaced_browser_works(pool, browsers):
    one = pool.for_account("a")
    assert text(await one.call("browser_snapshot", {}, timeout=10)) == "- document [ref=e1]"
    one.page.page_url, one.page.ref_lines = "https://a.example/", {"e1": "- document [ref=e1]"}
    browsers.replace()  # same port: the new browser doesn't know the old connection's session

    # The call that finds the connection dead fails with the true state, and isn't sent again
    with pytest.raises(BrowserLost, match=LOST):
        await one.call("browser_click", {"target": "e1"}, timeout=10)
    assert not pool.is_open("a")
    assert one.page.page_url == "" and one.page.ref_lines == {}  # the old page's elements aren't clicked
    result = await asyncio.wait_for(one.call("browser_snapshot", {}, timeout=10), 15)

    assert not result.isError and text(result) == "- document [ref=e1]"
    assert browsers.reached(1) == ["browser_snapshot"]  # the click that found the old connection dead never ran
    assert pool.is_open("a")


async def test_a_page_error_or_a_slow_call_keeps_the_connection(pool, browsers):
    one = pool.for_account("a")
    await one.call("browser_snapshot", {}, timeout=10)
    session = pool.session("a")
    one.page.page_url = "https://a.example/"

    failed = await one.call("browser_fail", {}, timeout=10)
    assert failed.isError and "Ref e9 not found" in text(failed)
    with pytest.raises(TimeoutError):
        await one.call("browser_hang", {}, timeout=1)
    await asyncio.sleep(0.2)

    assert pool.session("a") is session and one.page.page_url == "https://a.example/"
    assert text(await one.call("browser_click", {"target": "e1"}, timeout=10)) == "clicked e1"
    assert browsers.reached(0) == ["browser_snapshot", "browser_fail", "browser_hang", "browser_click"]


async def test_a_call_that_may_have_reached_the_browser_is_never_sent_again(pool, browsers):
    one = pool.for_account("a")
    await one.call("browser_snapshot", {}, timeout=10)
    hang = asyncio.create_task(one.call("browser_hang", {}, timeout=3))
    await asyncio.sleep(0.5)
    assert browsers.reached(0)[-1] == "browser_hang"  # it reached the browser...
    browsers.kill()  # ...which then crashed

    with pytest.raises(TimeoutError):  # no answer: it may have run, so it's only reported
        await hang
    started = time.monotonic()
    with pytest.raises(BrowserLost):  # the next call finds the browser gone, at once
        await one.call("browser_snapshot", {}, timeout=10)
    assert time.monotonic() - started < 5
    assert text(await one.call("browser_snapshot", {}, timeout=10)) == "- document [ref=e1]"  # a new browser

    assert browsers.reached(0) == ["browser_snapshot", "browser_hang"]
    assert browsers.reached(1) == ["browser_snapshot"]
