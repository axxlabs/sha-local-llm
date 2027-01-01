# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""The browser connections: one Playwright MCP per person, in the person's own browser container, started by that
container's supervisor and reached only through that person's own `AccountBrowser`."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import dataclasses
import json
import logging
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import httpx
import mcp.types as mt
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamablehttp_client
from mcp.shared.exceptions import McpError

from .. import lan
from ..policy.urls import Lan
from ..pool import EXTRA, Claim, Pool
from .browser_page import code_result
from .scopes import Page

if TYPE_CHECKING:
    from ..accounts import Account

log = logging.getLogger("sha.browser")

BOX_WAIT = 2  # s
READY_WAIT = 30  # s for a connection that is not made yet
URL = "http://sha-browser"  # what each person's supervisor answers to, on that person's own socket


LOST = "The browser restarted; no page is open."
TAB_CLOSED = "Target page, context or browser has been closed"
TAB_ID = (
    "async (page) => { const cdp = await page.context().newCDPSession(page); "
    "const { targetInfo } = await cdp.send('Target.getTargetInfo'); await cdp.detach(); return targetInfo.targetId; }"
)
ONLY_TAB = (
    "async (page) => { for (const other of page.context().pages()) if (other !== page) await other.close(); "
    "for (const context of page.context().browser()?.contexts() ?? []) "
    "if (context !== page.context()) await context.close(); "
    "return await (" + TAB_ID + ")(page); }"
)
CLOSE_CONTEXT_OF = (
    "async (page) => { const target = %s; const id = " + TAB_ID + "; "
    "for (const context of page.context().browser().contexts()) { if (context === page.context()) continue; "
    "for (const other of context.pages()) if ((await id(other)) === target) { await context.close(); break; } } "
    "return await id(page); }"
)
STORED = (
    "async (page) => { const cdp = await page.context().newCDPSession(page); try { "
    "const { cookies } = await cdp.send('Network.getAllCookies'); "
    "const seen = await page.evaluate(() => [location.href, Object.entries(localStorage), "
    "performance.getEntriesByType('resource').map((e) => e.name)]).catch(() => null); "
    "return JSON.stringify({ cookies, seen }); } finally { await cdp.detach(); } }"
)
PUT_BACK = (
    "async (page) => { const [cookies, storage] = %s; const cdp = await page.context().newCDPSession(page); "
    "try { if (cookies.length) await cdp.send('Network.setCookies', { cookies }); } finally { await cdp.detach(); } "
    "await page.addInitScript((saved) => { try { const mine = saved[location.origin]; "
    "if (!mine || sessionStorage.getItem('sha-put-back')) return; sessionStorage.setItem('sha-put-back', '1'); "
    "for (const [key, value] of mine) localStorage.setItem(key, value); } catch {} }, storage); return true; }"
)
COOKIE_FIELDS = (
    "name",
    "value",
    "domain",
    "path",
    "secure",
    "httpOnly",
    "sameSite",
    "priority",
    "sourceScheme",
    "sourcePort",
)
MAX_COOKIES = 300
KEEP_AFTER_INPUT = 5
MARK = "about:blank#sha-"
SWITCH_STEP = 30
SWITCH_TIMEOUT = 150
LISTED = re.compile(r"^- (\d+): .*\((about:blank#sha-[0-9a-f]+)\)$", re.M)
LIST_TRIES = 15
UNKNOWN = -1


TAB_FIELDS = ("last_snapshot", "page_url", "ref_lines", "banners_tried", "whole_page")


def blank(page: Page) -> None:
    empty = Page()
    for f in dataclasses.fields(Page):
        setattr(page, f.name, getattr(empty, f.name))


def settle(page: Page, kept: Page | None = None) -> None:
    source = kept or Page()
    for name in TAB_FIELDS:
        setattr(page, name, copy.copy(getattr(source, name)))


def text_of(result: mt.CallToolResult) -> str:
    return "\n".join(c.text for c in result.content if isinstance(c, mt.TextContent))


class BrowserLost(RuntimeError):
    """The connection's browser is gone (replaced or stopped): the call ends with it and is never sent again."""

    def __init__(self) -> None:
        super().__init__(LOST)


def gone(e: BaseException) -> bool:
    """The connection is dead, not the call: the browser no longer knows its session (a new browser answers HTTP 404,
    which the MCP client reports as "Session terminated"), or the connection closed. A page's own error is a tool
    result, not this."""
    return isinstance(e, McpError) and (
        e.error.code == mt.CONNECTION_CLOSED or (e.error.code == 32600 and e.error.message == "Session terminated")
    )


def unanswered(e: BaseException) -> bool:
    return isinstance(e, TimeoutError) or (isinstance(e, McpError) and e.error.code == httpx.codes.REQUEST_TIMEOUT)


def no_answer(account_id: str, call: str, started: float, state: str) -> None:
    """The one place that says a browser gave no answer in the time of a call: an error in the log, and nothing
    else. Nothing restarts, drops or reconnects a browser for it."""
    waited = time.monotonic() - started
    log.error("browser gave no answer: account=%s call=%s waited=%.1fs %s", account_id, call, waited, state)


class Supervisor(httpx.AsyncHTTPTransport):
    """The way to one person's supervisor, which says when a request got no answer in its time."""

    def __init__(self, account_id: str, socket: Path) -> None:
        super().__init__(uds=str(socket))
        self.account_id = account_id

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        started = time.monotonic()
        try:
            return await super().handle_async_request(request)
        except httpx.TimeoutException:
            no_answer(self.account_id, request.url.path, started, "state=supervisor")
            raise


def closed(result: mt.CallToolResult) -> bool:
    text = next((c.text for c in result.content if isinstance(c, mt.TextContent)), "")
    lines = [line for line in text.splitlines() if line.strip() and not line.startswith("### ")]
    return bool(result.isError) and bool(lines) and TAB_CLOSED in lines[0]


class BrowserSession:
    """One MCP connection, owned by a background task so its page survives between calls. It lasts as long as the
    connection: when its browser goes, it ends, fails what waits on it and calls `on_lost`."""

    def __init__(self, url: str | Callable[[], Awaitable[str]]) -> None:
        self.url = url  # the browser's address, or how to get it (started on demand by the supervisor)
        self.queue: asyncio.Queue = asyncio.Queue()
        self.ready = asyncio.Event()
        self.tools: list[mt.Tool] = []
        self.on_lost: Callable[[], None] | None = None  # set by its pool
        self._task: asyncio.Task | None = None
        self._closing = False
        self._current: asyncio.Future | None = None
        self.target = ""
        self.home = ""
        self.mark = ""
        self.entry = ""
        self.home_port = 0
        self.kept = False
        self.walled = False
        self.keeping: asyncio.Task | None = None
        self.account_id = ""
        self.http: Callable[..., httpx.AsyncClient] = httpx.AsyncClient  # set by its pool
        self.supervise: Callable[..., Awaitable[dict]] | None = None  # set by its pool
        self.owner: Callable[[], Account | None] = lambda: None  # set by its pool
        self.tab: int | None = None  # set by its pool
        self._doing = ""

    def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    async def stop(self, timeout: float = 5) -> None:
        """Close the connection. The person's browser and its profile stay."""
        self._closing = True
        if not self._task or self._task.done():
            return
        if self.ready.is_set():
            await self.queue.put(None)  # leave the session cleanly, so the browser closes the context now
            done, _ = await asyncio.wait([self._task], timeout=timeout)
            if done:
                return
        self._task.cancel()
        await asyncio.wait([self._task])  # without re-raising the task's own cancellation

    async def _run(self) -> None:
        try:
            while not await self._connection():
                await asyncio.sleep(3)
        finally:
            self._end()

    async def _connection(self) -> bool:
        """One connection, serving calls in turn: True when it ended (closed, or lost once made), False when it
        couldn't be made (the browser is still starting: tried again)."""
        try:
            url = self.url if isinstance(self.url, str) else await self.url()
            connection = streamablehttp_client(url, httpx_client_factory=self.http)
            async with connection as (r, w, _), ClientSession(r, w) as s:
                await s.initialize()
                self.tools = (await s.list_tools()).tools
                self.ready.set()
                while (item := await self.queue.get()) is not None:
                    self._doing, fn, self._current = item
                    if self._current.done():
                        self._current = None
                        continue
                    try:
                        result = await fn(s)
                    except Exception as e:
                        if gone(e):
                            # `_end` fails the call, never sent again: it names the old page's elements, which
                            # a new browser doesn't have
                            return True
                        if not self._current.done():
                            self._current.set_exception(e)
                    else:
                        if closed(result) and await self._tab_gone(s):
                            return True
                        if not self._current.done():
                            self._current.set_result(result)
                    self._doing, self._current = "", None
                return True
        except asyncio.CancelledError:
            raise
        except Exception as e:  # the transport failed (refused, reset): a made connection is lost with it
            if self.ready.is_set():
                return True
            log.warning("browser not reachable (%s); retrying in 3 s", type(e).__name__)
            return False

    async def _tab_gone(self, s: ClientSession) -> bool:
        started = time.monotonic()
        try:
            probe = await s.call_tool("browser_run_code_unsafe", {"code": TAB_ID}, timedelta(seconds=30))
            return code_result(probe) != self.target
        except Exception as e:
            self._absorbed(e, "tab_probe", started)
            return not unanswered(e)

    def _state(self, state: str) -> str:
        return f"tab={self.tab} state={state} in_flight={self._doing or '-'} queued={self.queue.qsize()}"

    def _absorbed(self, e: BaseException, call: str, started: float) -> None:
        """A step that the connection itself leaves unanswered, while the caller of its call still waits: the
        caller's own end is said by `run`."""
        if unanswered(e) and self._current is not None and not self._current.done():
            no_answer(self.account_id, call, started, self._state("sent"))

    def _end(self) -> None:
        """The connection is over: nothing waits on it, and a lost one tells its pool."""
        self.ready.clear()
        self._leave_home()
        waiting = [self._current] if self._current is not None else []
        while not self.queue.empty():
            if (item := self.queue.get_nowait()) is not None:
                waiting.append(item[2])
        for fut in waiting:
            if not fut.done():
                fut.set_exception(BrowserLost())
        if not self._closing:
            log.warning("browser connection lost")
            if self.on_lost is not None:
                self.on_lost()

    async def run(self, call: str, fn: Callable[[ClientSession], Awaitable], timeout: float) -> mt.CallToolResult:
        if self._task is None or self._task.done():
            raise BrowserLost()
        started, fut = time.monotonic(), None
        try:
            await asyncio.wait_for(self.ready.wait(), timeout=READY_WAIT)
            fut = asyncio.get_running_loop().create_future()
            await self.queue.put((call, fn, fut))
            return await asyncio.wait_for(fut, timeout)
        except Exception as e:
            if unanswered(e):
                sent = fut is not None and (fut is self._current or not isinstance(e, TimeoutError))
                state = "sent" if sent else "not_connected" if fut is None else "queued"
                no_answer(self.account_id, call, started, self._state(state))
            raise

    async def call(self, name: str, args: dict, timeout: float = 90) -> mt.CallToolResult:
        # A call that gets no answer ends at its timeout, so one lost mid-call doesn't hold the calls after it
        wait = timedelta(seconds=timeout)

        async def step(s: ClientSession) -> mt.CallToolResult:
            result = await s.call_tool(name, args, read_timeout_seconds=wait)
            if self.kept and name != "browser_run_code_unsafe":
                await self._keep(s)
            return result

        return await self.run(name, step, timeout)

    def _leave_home(self) -> None:
        if self.home_port:
            lan.give_home(self.home_port)
        self.entry, self.home_port, self.kept, self.walled = "", 0, False, False

    async def keep(self) -> None:
        async def step(s: ClientSession) -> mt.CallToolResult:
            await self._keep(s)
            return mt.CallToolResult(content=[])

        if self.entry:
            await self.run("keep_signin", step, SWITCH_STEP)

    async def keep_later(self) -> None:
        await asyncio.sleep(KEEP_AFTER_INPUT)
        with contextlib.suppress(Exception):
            await self.keep()

    async def _keep(self, s: ClientSession) -> None:
        """Reads what the device's page stored and loaded, by fixed code. `walled`: the page asked for an address
        that is not the device's, which its context never opens. On a kept context, the cookies and the local
        storage of the page's origin go to the person's account."""
        started = time.monotonic()
        try:
            wait = timedelta(seconds=SWITCH_STEP)
            got = json.loads(code_result(await s.call_tool("browser_run_code_unsafe", {"code": STORED}, wait)))
            cookies, seen = got["cookies"][:MAX_COOKIES], got["seen"]
        except Exception as e:
            self._absorbed(e, "keep_signin", started)
            return
        home = Lan(frozenset({self.entry}))
        href, stored, loaded = seen if isinstance(seen, list) and len(seen) == 3 else ("", None, [])
        asked = [u for u in (href, *loaded) if isinstance(u, str) and u.startswith(("http://", "https://"))]
        self.walled = any(not home.entry_of(u) for u in asked)
        if not self.kept or (account := self.owner()) is None:
            return
        state = lan.signin(account, self.entry)
        storage = dict(state["storage"])
        if isinstance(href, str) and home.entry_of(href) and isinstance(stored, list):
            parts = urlsplit(href)
            pairs = [p for p in stored if isinstance(p, list) and len(p) == 2 and all(isinstance(v, str) for v in p)]
            storage[f"{parts.scheme}://{parts.netloc}"] = pairs if len(json.dumps(pairs)) <= lan.MAX_STORED else []
        lasting = [
            {k: c[k] for k in COOKIE_FIELDS if k in c} | ({} if c.get("session") else {"expires": c.get("expires")})
            for c in cookies
            if isinstance(c, dict)
        ]
        lan.keep_signin(account, self.entry, {"cookies": lasting, "storage": {o: p for o, p in storage.items() if p}})

    async def incognito(self, on: bool, entry: str = "") -> bool:
        """The tab's page for its next load: a new context with nothing of the profile (`on`), the context of a
        home-network entry, whose only way out is a home port of the proxy that opens that host alone, or the
        profile's own page. The context it leaves is closed. Nothing of it stays, but what a home-network device
        stored, kept with the person's account and put back into the entry's next context, unless `on`. A tab
        already on the entry keeps its context. False: the tab stays as it is."""
        if entry == self.entry and ((self.kept is not on) if entry else not (on or self.home)):
            return False
        await self.run("switch_context", lambda s: self._switch(s, on, entry), SWITCH_TIMEOUT)
        return True

    async def _switch(self, s: ClientSession, on: bool, entry: str) -> mt.CallToolResult:
        """One queued step, so no other call sees the tab between two pages. The profile's page waits on a marked
        blank address while the tab shows the other context, and is found again by that mark."""

        async def tool(name: str, **args) -> mt.CallToolResult:
            result = await s.call_tool(name, args, read_timeout_seconds=timedelta(seconds=SWITCH_STEP))
            if result.isError:
                raise RuntimeError(f"{name} failed while the tab changed its context")
            return result

        async def shown() -> str:
            return code_result(await tool("browser_run_code_unsafe", code=TAB_ID))

        if self.home:
            if self.kept:
                await self._keep(s)
            for _ in range(LIST_TRIES):
                listed = LISTED.findall(text_of(await tool("browser_tabs", action="list")))
                index = next((int(n) for n, page in listed if page == self.mark), None)
                if index is None:
                    raise RuntimeError("the profile's page isn't in the browser's list")
                await tool("browser_tabs", action="select", index=index)
                if await shown() == self.home:
                    break
            else:
                raise RuntimeError("the profile's page couldn't be selected")
            left, self.target, self.home, self.mark = self.target, self.home, "", ""
            if self.home_port:
                await self.supervise("/window/close", self.account_id, target=left)
                self._leave_home()
            else:
                await tool("browser_run_code_unsafe", code=CLOSE_CONTEXT_OF % json.dumps(left))
        if entry:
            mark, door = MARK + secrets.token_hex(8), MARK + secrets.token_hex(8)
            await tool("browser_navigate", url=mark)
            self.entry, self.home_port = entry, lan.take_home(self.account_id, entry)
            made = (await self.supervise("/window", self.account_id, url=door, proxy=self.home_port))["target"]
            try:
                for _ in range(LIST_TRIES):
                    listed = LISTED.findall(text_of(await tool("browser_tabs", action="list")))
                    if (index := next((int(n) for n, page in listed if page == door), None)) is not None:
                        await tool("browser_tabs", action="select", index=index)
                        if await shown() == made:
                            break
                    await asyncio.sleep(0.2)
                else:
                    raise RuntimeError("the home page couldn't be selected")
            except BaseException:
                with contextlib.suppress(Exception):
                    await self.supervise("/window/close", self.account_id, target=made)
                raise
            self.home, self.mark, self.target = self.target, mark, made
            if not on and (account := self.owner()) is not None:
                state = lan.signin(account, entry)
                if state["cookies"] or state["storage"]:
                    put = json.dumps([state["cookies"], state["storage"]])
                    await tool("browser_run_code_unsafe", code=PUT_BACK % put)
                self.kept = True
        elif on:
            mark = MARK + secrets.token_hex(8)
            await tool("browser_navigate", url=mark)
            await tool("browser_tabs", action="new", isolatedContext=mark.removeprefix(MARK))
            if (opened := await shown()) == self.target:
                raise RuntimeError("the new context has no page")
            self.home, self.mark, self.target = self.target, mark, opened
        return await tool("browser_run_code_unsafe", code=TAB_ID)


class BrowserPool:
    """One browser per person, each with a real profile of its own, in a container of its own, started by that
    container's supervisor; one MCP connection to each of its tabs. A person's container is reached by its socket
    in `sockets`, and starts at the first connection. The profile is the browser's own folder, in
    the encrypted mount: nothing is exported or put back, so a site keeps everything it stores (seen: WhatsApp Web's
    keys lost by an exported copy, and its link with them)."""

    def __init__(self, sockets: Path, session=BrowserSession, supervise=None) -> None:
        self.sockets = sockets
        self._session = session
        self._supervise = supervise or self._post
        self.account_of: Callable[[str], Account | None] = lambda _: None
        self.tabs: Callable[[], int] = lambda: 1
        self.whatsapp_tab = 1  # the number after the last browsing tab that this computer can have
        self._sessions: dict[str, dict[int, BrowserSession]] = {}
        self._pages: dict[str, dict[int, Page]] = {}
        self._kept: dict[str, dict[int, tuple[int, Page]]] = {}
        self._topic_tabs: dict[str, dict[int, int]] = {}
        self._shows: dict[str, dict[int, int | None]] = {}
        self._leases: dict[str, Pool] = {}
        self._whatsapp: dict[str, Pool] = {}
        self._opening: dict[str, asyncio.Lock] = {}
        self._stopping: dict[str, set[asyncio.Task]] = {}

    def http(self, account_id: str, **options) -> httpx.AsyncClient:
        """A client of one person's browser container, by that person's socket."""
        return httpx.AsyncClient(transport=Supervisor(account_id, self._socket(account_id)), base_url=URL, **options)

    def _socket(self, account_id: str) -> Path:
        return self.sockets / f"{account_id}.sock"

    def _mcp(self, account_id: str, **options) -> httpx.AsyncClient:
        """The client of a connection: its stream stays open without data, and `BrowserSession.run` says a call
        without an answer."""
        transport = httpx.AsyncHTTPTransport(uds=str(self._socket(account_id)))
        return httpx.AsyncClient(transport=transport, base_url=URL, **options)

    async def _post(self, path: str, account_id: str, **more) -> dict:
        async with self.http(account_id, timeout=60) as http:
            r = await http.post(path, json={"id": account_id, **more})
        r.raise_for_status()
        return r.json()

    def _address(self, account_id: str):
        async def address() -> str:
            await self._supervise("/start", account_id)
            return f"{URL}/mcp"

        return address

    def _connect(self, account_id: str) -> BrowserSession:
        s = self._session(self._address(account_id))
        s.http = lambda **options: self._mcp(account_id, **options)
        s.account_id = account_id
        return s

    async def tools(self, wait: float = 60) -> list[mt.Tool]:
        """The browser's tool definitions, from a browser of no one's."""
        probe = self._connect("probe")
        probe.start()
        try:
            await asyncio.wait_for(probe.ready.wait(), timeout=wait)
            return probe.tools
        finally:
            await probe.stop()
            with contextlib.suppress(Exception):
                await self._supervise("/stop", "probe")

    async def tab(self, account_id: str, n: int) -> BrowserSession:
        if (s := self._sessions.get(account_id, {}).get(n)) is not None:
            return s
        async with self._opening.setdefault(account_id, asyncio.Lock()):
            if (s := self._sessions.get(account_id, {}).get(n)) is not None:
                return s
            sessions = self._sessions.get(account_id)
            if not sessions:
                await asyncio.gather(*self._stopping.get(account_id, ()), return_exceptions=True)
            s = self._connect(account_id)
            s.on_lost = lambda: self._lost(account_id, s)
            s.tab, s.supervise = n, self._supervise
            s.owner = lambda: self.account_of(account_id)
            if not sessions:
                await self._supervise("/homes/close", account_id)
            s.start()
            try:
                if not sessions:
                    s.target = code_result(await s.call("browser_run_code_unsafe", {"code": ONLY_TAB}))
                else:
                    s.target = await self._window(account_id, s, sessions)
            except BaseException:
                await s.stop()
                raise
            self._sessions.setdefault(account_id, {})[n] = s
            log.info("browser tab %d connected for an account (%d open)", n, len(self._sessions[account_id]))
            return s

    async def _window(self, account_id: str, s: BrowserSession, sessions: dict) -> str:
        mark, made = MARK + secrets.token_hex(8), None
        try:
            made = (await self._supervise("/window", account_id, url=mark))["target"]
            for _ in range(LIST_TRIES):
                listed = text_of(await s.call("browser_tabs", {"action": "list"}))
                if (index := next((int(n) for n, page in LISTED.findall(listed) if page == mark), None)) is not None:
                    break
                await asyncio.sleep(0.2)
            if index is None or (await s.call("browser_tabs", {"action": "select", "index": index})).isError:
                raise RuntimeError("the new window isn't in the browser's list")
            if code_result(await s.call("browser_run_code_unsafe", {"code": TAB_ID})) != made:
                raise RuntimeError("the new connection is on another page")
            if self._sessions.get(account_id) is not sessions:
                raise BrowserLost()
        except BaseException:
            if made is not None:
                with contextlib.suppress(Exception):
                    await self._supervise("/window/close", account_id, target=made)
            raise
        return made

    async def close_box(self, account_id: str, session: BrowserSession, closed: list[str]) -> None:
        """A box of the browser itself over a tab (a sign-in, a permission, "Open …?", print) is closed unanswered,
        as Escape does, and its name kept. Only for sha's own calls: nobody is there to answer it."""
        try:
            box = (await self._supervise("/box/close", account_id, target=session.target)).get("box")
        except Exception:
            return
        if box:
            log.info("a box of the browser was closed over a tab sha works in")
            closed.append(str(box))

    async def unattended(self, account_id: str, session: BrowserSession, call: Awaitable, closed: list[str]):
        """A call of sha's own. One that waits BOX_WAIT seconds may wait on a box of the browser itself, which the
        page's tools neither see nor answer: it is closed, and the call goes on."""
        task = asyncio.ensure_future(call)
        try:
            while not (await asyncio.wait({task}, timeout=BOX_WAIT))[0]:
                await self.close_box(account_id, session, closed)
            return task.result()
        finally:
            task.cancel()

    def targets(self, account_id: str) -> dict[int, str]:
        return {n: s.target for n, s in sorted(self._sessions.get(account_id, {}).items())}

    async def live(self, account_id: str, n: int) -> str:
        s = await self.tab(account_id, n)
        try:
            probe = await s.call("browser_run_code_unsafe", {"code": TAB_ID}, timeout=30)
        except BrowserLost:
            return (await self.tab(account_id, n)).target
        except Exception:
            return s.target
        if probe.isError or code_result(probe) == s.target:
            return s.target
        log.warning("browser tab %d shows another page for an account", n)
        self._lost(account_id, s)
        self._stop(account_id, s)
        return (await self.tab(account_id, n)).target

    def _stop(self, account_id: str, s: BrowserSession, close_tab: bool = False) -> None:
        async def stop() -> None:
            with contextlib.suppress(Exception):
                if close_tab:
                    await s.incognito(False)
                own = (
                    close_tab and code_result(await s.call("browser_run_code_unsafe", {"code": TAB_ID}, 10)) == s.target
                )
                if own:
                    await s.call("browser_tabs", {"action": "close"}, timeout=10)
            await s.stop()

        stopping = self._stopping.setdefault(account_id, set())
        task = asyncio.create_task(stop())
        stopping.add(task)
        task.add_done_callback(stopping.discard)

    def _lost(self, account_id: str, s: BrowserSession) -> None:
        """A connection died with its browser: every tab's connection goes, and what was known of
        each page goes with it, in place, so a run that holds a tab sees it; the next call connects afresh."""
        if s not in self._sessions.get(account_id, {}).values():
            return
        for other in self._sessions.pop(account_id).values():
            if other is not s:
                self._stop(account_id, other)
        self._forget_pages(account_id)

    def _forget_pages(self, account_id: str) -> None:
        for page in self._pages.get(account_id, {}).values():
            blank(page)
        self._kept.pop(account_id, None)
        self._shows.pop(account_id, None)

    def forget_tab(self, account_id: str, n: int) -> None:
        if (page := self.page(account_id, n)) is not None:
            settle(page)
        self._kept.get(account_id, {}).pop(n, None)
        if self.lease(account_id).holder(n) is None:
            self._shows.setdefault(account_id, {})[n] = None

    async def own_page(self, account_id: str, claim: Claim) -> None:
        shows = self._shows.setdefault(account_id, {})
        if shows.get(claim.unit, UNKNOWN) not in (None, claim.topic):
            await self.incognito(account_id, claim.unit, False)
            await (await self.tab(account_id, claim.unit)).call("browser_navigate", {"url": "about:blank"})
        shows[claim.unit] = claim.topic

    async def incognito(self, account_id: str, n: int, on: bool, entry: str = "") -> None:
        s = await self.tab(account_id, n)
        try:
            changed = await s.incognito(on, entry)
        except BrowserLost:
            raise
        except Exception:
            log.warning("browser tab %d didn't change its context for an account", n)
            if self._sessions.get(account_id, {}).get(n) is s:
                del self._sessions[account_id][n]
                self._stop(account_id, s, close_tab=True)
            self.forget_tab(account_id, n)
            raise BrowserLost() from None
        if changed:
            self.forget_tab(account_id, n)

    def incognito_tabs(self, account_id: str) -> set[int]:
        return {n for n, s in self._sessions.get(account_id, {}).items() if s.home and not s.kept}

    def keep_soon(self, account_id: str, n: int) -> None:
        s = self._sessions.get(account_id, {}).get(n)
        if s is not None and s.kept and (s.keeping is None or s.keeping.done()):
            s.keeping = asyncio.create_task(s.keep_later())

    async def walled(self, account_id: str, n: int) -> bool:
        s = self._sessions.get(account_id, {}).get(n)
        if s is None or not s.entry:
            return False
        await s.keep()
        return s.walled

    def parked_pages(self, account_id: str) -> int:
        return sum(1 for s in self._sessions.get(account_id, {}).values() if s.home)

    def entry(self, account_id: str, n: int) -> str:
        s = self._sessions.get(account_id, {}).get(n)
        return s.entry if s is not None else ""

    def taken(self, account_id: str, claim: Claim, page: Page) -> None:
        n, primary = claim.unit, claim.rank != EXTRA
        kept = self._kept.get(account_id, {}).pop(n, None)
        if kept is None or not primary or kept[0] != claim.topic:
            settle(page)
        elif kept[1] is not page:
            settle(page, kept[1])
        self.bind(account_id, n, page)
        if primary:
            self._topic_tabs.setdefault(account_id, {})[claim.topic] = n

    def given(self, account_id: str, claim: Claim, page: Page) -> None:
        n = claim.unit
        self.unbind(account_id, n, page)
        if n is not None and claim.rank != EXTRA:
            self._kept.setdefault(account_id, {})[n] = (claim.topic, copy.deepcopy(page))
        self.lease(account_id).give(claim)
        self._trim(account_id)

    def _trim(self, account_id: str) -> None:
        lease, sessions = self.lease(account_id), self._sessions.get(account_id, {})
        for n in [n for n in sessions if self.tabs() <= n != self.whatsapp_tab and lease.holder(n) is None]:
            s = sessions.pop(n)
            self._kept.get(account_id, {}).pop(n, None)
            self._pages.get(account_id, {}).pop(n, None)
            self._shows.get(account_id, {}).pop(n, None)
            self._stop(account_id, s, close_tab=True)

    def topic_tab(self, account_id: str, topic: int) -> int | None:
        return self._topic_tabs.get(account_id, {}).get(topic)

    def whatsapp_page(self, account_id: str) -> Page:
        return self._pages.setdefault(account_id, {}).setdefault(self.whatsapp_tab, Page())

    def page(self, account_id: str, n: int) -> Page | None:
        return self._pages.get(account_id, {}).get(n)

    def bind(self, account_id: str, n: int, page: Page) -> None:
        self._pages.setdefault(account_id, {})[n] = page

    def unbind(self, account_id: str, n: int | None, page: Page) -> None:
        if self.page(account_id, n) is page:
            del self._pages[account_id][n]

    def lease(self, account_id: str) -> Pool:
        return self._leases.setdefault(account_id, Pool("browser", lambda: self.tabs()))

    def whatsapp(self, account_id: str) -> Pool:
        return self._whatsapp.setdefault(account_id, Pool("browser"))

    def for_account(self, account_id: str, claim: Claim | None = None) -> AccountBrowser:
        return AccountBrowser(self, account_id, claim)

    def is_open(self, account_id: str, n: int) -> bool:
        return n in self._sessions.get(account_id, {})

    async def close(self, account_id: str, browser_too: bool = False) -> None:
        """Close every tab's connection; `browser_too`: the person's browser as well (its profile stays on disk)."""
        sessions = self._sessions.pop(account_id, {})
        self._forget_pages(account_id)
        for s in sessions.values():
            with contextlib.suppress(Exception):
                await s.keep()
            await s.stop()
        if sessions:
            log.info("browser disconnected for an account (%d accounts open)", len(self._sessions))
        if browser_too:
            with contextlib.suppress(Exception):
                await self._supervise("/stop", account_id)

    async def forget(self, account_id: str) -> None:
        """Clear browser: the person's browser stops and their whole profile folder is deleted."""
        await self.close(account_id)
        await self._supervise("/forget", account_id)

    async def stop(self) -> None:
        for account_id in list(self._sessions):
            await self.close(account_id)


class AccountBrowser:
    """An account's way into the browser, as tools see it (`ctx.browser`): a tree's own tab, taken at its first
    browser call."""

    def __init__(self, pool: BrowserPool, account_id: str, claim: Claim | None = None) -> None:
        self._pool = pool
        self._account_id = account_id
        self.claim = claim
        self.page = Page()
        self.closed: list[str] = []

    @property
    def tab(self) -> int:
        return self.claim.unit if self.claim is not None and self.claim.unit is not None else 0

    @property
    def unit(self) -> int | None:
        return self.claim.unit if self.claim is not None else None

    async def hold(self) -> None:
        if self.claim is None or self.claim.unit is not None:
            return
        if self.claim.rank != EXTRA and self.claim.last is None:
            self.claim.last = self._pool.topic_tab(self._account_id, self.claim.topic)
        await self._pool.lease(self._account_id).take(self.claim)
        self._pool.taken(self._account_id, self.claim, self.page)
        try:
            await self._pool.own_page(self._account_id, self.claim)
        except BaseException:
            self.release()
            raise

    def release(self) -> None:
        if self.claim is not None:
            self._pool.given(self._account_id, self.claim, self.page)

    async def call(self, name: str, args: dict, timeout: float = 90) -> mt.CallToolResult:
        await self.hold()
        session = await self._pool.tab(self._account_id, self.tab)
        return await self._pool.unattended(self._account_id, session, session.call(name, args, timeout), self.closed)

    async def boxes_closed(self) -> list[str]:
        """The browser's own boxes closed over this tab since the last time asked, after one more look."""
        if self.is_open():
            session = await self._pool.tab(self._account_id, self.tab)
            await self._pool.close_box(self._account_id, session, self.closed)
        closed, self.closed = self.closed, []
        return closed

    async def incognito(self, on: bool, entry: str = "") -> None:
        await self.hold()
        await self._pool.incognito(self._account_id, self.tab, on, entry)

    async def walled(self) -> bool:
        return await self._pool.walled(self._account_id, self.tab)

    def is_open(self) -> bool:
        return self._pool.is_open(self._account_id, self.tab)

    @contextlib.asynccontextmanager
    async def whatsapp(self):
        lease = self._pool.whatsapp(self._account_id)
        claim = dataclasses.replace(self.claim, unit=None, last=None) if self.claim is not None else None
        if claim is not None:
            await lease.take(claim)
        try:
            yield WhatsAppTab(self._pool, self._account_id, claim)
        finally:
            if claim is not None:
                lease.give(claim)


class WhatsAppTab:
    def __init__(self, pool: BrowserPool, account_id: str, claim: Claim | None) -> None:
        self._pool = pool
        self._account_id = account_id
        self.claim = claim
        self.unit = pool.whatsapp_tab
        self.page = pool.whatsapp_page(account_id)

    async def call(self, name: str, args: dict, timeout: float = 90) -> mt.CallToolResult:
        session = await self._pool.tab(self._account_id, self.unit)
        return await self._pool.unattended(self._account_id, session, session.call(name, args, timeout), [])

    def is_open(self) -> bool:
        return self._pool.is_open(self._account_id, self.unit)
