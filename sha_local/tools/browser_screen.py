# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""The Browser panel's view (SPEC §3.4 "Browser view", §5.8, §6.5 "Browser frames"): a person's page as images,
pulled from the browser container's streamer while a device of theirs shows the panel, and sent to those devices
only. Nothing is kept but the newest image, in memory, while someone watches."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import httpx

from .. import logs
from ..accounts import Account, Device
from ..policy.urls import check_url, resolves_privately
from .browser_pool import BrowserPool

log = logging.getLogger("sha.screen")

SLOW = 1.0  # s between images to a device that only watches (SPEC §5.8)
FAST = 0.15  # s between images while the person works the page: a hand-over, or their input in the last LIVELY s
LIVELY = 10  # s
ACK_WAIT = 30  # s without an acknowledgement: the device stopped watching
RETRY = 3  # s before a stream that ended starts again


@dataclass
class Viewer:
    device: Device
    sent: int = 0  # the last image sent
    acked: int = 0  # the last image it drew
    at: float = 0.0  # when the last image went


@dataclass
class Screen:
    """One account's stream, while a device of theirs shows the panel."""

    account: Account
    viewers: dict[str, Viewer] = field(default_factory=dict)  # by device
    status: str = "starting"  # starting | live | off | blocked
    page: dict = field(default_factory=dict)  # the streamer's state: url, back, forward, dialog, tabs
    frame: dict | None = None  # the newest image, as its `browser_frame`
    sent: dict = field(default_factory=dict)  # the `browser_state` last sent
    private: dict[str, bool] = field(default_factory=dict)  # by host: it resolves to a private address
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task | None = None
    runs: set = field(default_factory=set)
    events: asyncio.Queue = field(default_factory=asyncio.Queue)  # the person's input batches, in order
    input_at: float = 0.0  # when the person last gave input
    tab: int = 0
    posted: str = ""
    handovers: set[str] = field(default_factory=set)


class Screens:
    def __init__(self, pool: BrowserPool, channel) -> None:
        self.pool = pool
        self.channel = channel  # e2e.channel.Channel: its devices, and its agent's runs
        self._screens: dict[str, Screen] = {}  # by account id
        self._viewed: dict[str, int] = {}

    # ---- what the devices say

    async def view(self, account: Account, device: Device, on: bool, tab: int | None = None) -> None:
        """The panel opened (`on`) or closed on a device (`browser_view`), on tab `tab` or the one the computer
        picks."""
        screen = self._screens.get(account.id)
        if not on:
            if screen is not None:
                self._leave(screen, device.dev)
            return
        if screen is None:
            screen = self._screens[account.id] = Screen(account)
        screen.viewers[device.dev] = Viewer(device)
        wanted = tab if tab in self.pool.targets(account.id) else self._pick(screen)
        if screen.task is None or screen.task.done():
            screen.tab = self._viewed[account.id] = wanted
            screen.task = asyncio.create_task(self._run(screen))
        elif wanted != screen.tab:
            await self._switch(screen, wanted)
        await self.channel._send(account, device, self._state(screen))
        screen.changed.set()

    def ack(self, account: Account, device: Device, n: object) -> None:
        """The device drew image `n`: it may get the next."""
        screen = self._screens.get(account.id)
        viewer = screen.viewers.get(device.dev) if screen is not None else None
        if viewer is not None and isinstance(n, int) and not isinstance(n, bool):
            viewer.acked = max(viewer.acked, min(n, viewer.sent))
            screen.changed.set()

    def input(self, account: Account, device: Device, ev: object, tab: int | None = None) -> None:
        """The person's pointer, keys and typed addresses (`browser_input` `ev`) for tab `tab`: for the page only
        while their input is on (SPEC §5.8), and only while that tab is in view. Checked whole by the streamer; an
        address the model couldn't open is dropped here."""
        screen = self._screens.get(account.id)
        if screen is None or device.dev not in screen.viewers or not isinstance(ev, list):
            return
        if tab is None and len(self.pool.targets(account.id)) < 2:
            tab = screen.tab
        ev = [e for e in ev if not (isinstance(e, list) and e[:1] == ["n"]) or _opens(e)]
        if ev and tab == screen.tab and self._control(screen):
            screen.events.put_nowait((tab, ev))

    def drop(self, dev: str) -> None:
        """The device went offline or was removed."""
        for screen in list(self._screens.values()):
            self._leave(screen, dev)

    def drop_all(self) -> None:
        for screen in list(self._screens.values()):
            for dev in list(screen.viewers):
                self._leave(screen, dev)

    def changed(self, account: Account) -> None:
        """A run of the account started or ended (topics.WATCHERS): the panels hear whether input is on."""
        if (screen := self._screens.get(account.id)) is not None:
            task = asyncio.create_task(self._tell(screen))
            self.channel._tasks.add(task)
            task.add_done_callback(self.channel._tasks.discard)

    # ---- the stream

    def _leave(self, screen: Screen, dev: str) -> None:
        screen.viewers.pop(dev, None)
        if screen.viewers:
            return
        if self._screens.get(screen.account.id) is screen:
            del self._screens[screen.account.id]
        if screen.task is not None:
            screen.task.cancel()

    async def _run(self, screen: Screen) -> None:
        aid = screen.account.id
        async with httpx.AsyncClient(base_url=self.pool.url, timeout=40) as http:
            push = asyncio.create_task(self._push(screen))
            inputs = asyncio.create_task(self._inputs(screen, http))
            try:
                while screen.viewers:
                    try:
                        await self._stream(screen, http)
                        screen.status = "starting"
                    except Exception:
                        logs.failed(log, "the browser view isn't available for an account")
                        screen.status = "off"
                    screen.frame, screen.page = None, {}
                    await self._tell(screen)
                    await asyncio.sleep(RETRY)
            finally:
                push.cancel()
                inputs.cancel()
                screen.frame = None
                if aid not in self._screens:  # not opened again meanwhile
                    with contextlib.suppress(Exception):
                        await http.post("/screen/stop", json={"id": aid})
                log.info("screen stopped for an account")

    async def _stream(self, screen: Screen, http: httpx.AsyncClient) -> None:
        """Images and states until the stream ends (the browser closed or restarted)."""
        aid = screen.account.id
        await self._attach(screen, http)
        log.info("screen started for an account (%d viewers)", len(screen.viewers))
        for viewer in screen.viewers.values():  # a new stream numbers its images afresh (the browser restarted)
            viewer.sent = viewer.acked = 0
        frame = state = 0
        while True:
            if screen.posted != self.pool.targets(aid).get(screen.tab):
                await self._attach(screen, http)
            r = await http.get("/screen/next", params={"id": aid, "frame": frame, "state": state})
            if r.status_code == 410:
                return
            if r.status_code == 204:
                continue
            r.raise_for_status()
            page = json.loads(base64.b64decode(r.headers["X-State"]))
            state, frame = int(page["m"]), int(r.headers["X-Frame"])
            if not page.get("target"):
                await self.pool.live(aid, screen.tab)
                screen.posted = ""
            if page.get("target") != screen.posted:
                continue
            if page.get("url") != screen.page.get("url"):
                url = str(page.get("url") or "")
                shown = await self._shown(screen, url)
                screen.status = "live" if shown else "blocked"
                if not shown:
                    screen.frame = None
                if not shown and url.lower().startswith(("http://", "https://")):
                    self.pool.forget_tab(aid, screen.tab)
                    with contextlib.suppress(Exception):
                        await (await self.pool.tab(aid, screen.tab)).call("browser_navigate", {"url": "about:blank"})
            screen.page = page
            if r.content and screen.status == "live":
                w, h = (int(v) for v in r.headers["X-Size"].split(","))
                jpeg = base64.b64encode(r.content).decode()
                screen.frame = {"t": "browser_frame", "n": frame, "w": w, "h": h, "jpeg": jpeg, "tab": screen.tab}
            await self._tell(screen)
            screen.changed.set()

    async def _inputs(self, screen: Screen, http: httpx.AsyncClient) -> None:
        """Each batch to the streamer, in order, while input is still on; never through a tool, a result or the
        transcript. Then the harness forgets the page (SPEC §5.8): the model reads it again, and no click is
        labelled from a page the person changed."""
        aid = screen.account.id
        while True:
            tab, ev = await screen.events.get()
            if tab != screen.tab or not self._control(screen):
                continue
            screen.input_at = time.monotonic()
            try:
                body = {"id": aid, "target": screen.posted, "ev": ev}
                (await http.post("/screen/input", json=body)).raise_for_status()
            except Exception:
                logs.failed(log, "the person's input didn't reach the browser")
            self.pool.forget_tab(aid, tab)

    async def _shown(self, screen: Screen, url: str) -> bool:
        """A page the panel may show: none, an error page, or a public web address, as its name resolves now (SPEC
        §5.2.35-36). Each host is looked up once per stream."""
        if url in ("", "about:blank") or url.startswith("chrome-error://"):
            return True
        if check_url(url)[1] is not None:
            return False
        host = urlsplit(url).hostname or ""
        if host not in screen.private:
            screen.private[host] = await resolves_privately(host)
        return not screen.private[host]

    async def _push(self, screen: Screen) -> None:
        """To each viewer the newest image, once it drew the one before: at most one a second, or one each 150 ms
        while the person works the page. One that hasn't drawn its image for 30 s stops being a viewer."""
        while True:
            screen.changed.clear()
            wake: float | None = None
            for dev, viewer in list(screen.viewers.items()):
                now = time.monotonic()
                if viewer.sent > viewer.acked:
                    if now - viewer.at > ACK_WAIT:
                        self._leave(screen, dev)
                        continue
                    due = viewer.at + ACK_WAIT
                elif screen.frame is not None and screen.frame["n"] > viewer.sent:
                    lively = self._handover(screen) or (now - screen.input_at < LIVELY and self._control(screen))
                    due = viewer.at + (FAST if lively else SLOW)
                    if due <= now:
                        viewer.sent, viewer.at = screen.frame["n"], now
                        await self.channel._send(screen.account, viewer.device, screen.frame)
                        continue
                else:
                    continue
                wake = due if wake is None else min(wake, due)
            timeout = None if wake is None else max(0.0, wake - time.monotonic())
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(screen.changed.wait(), timeout)

    # ---- the state

    def _handovers(self, screen: Screen) -> dict[int, str]:
        agent = self.channel.agent
        if agent is None:
            return {}
        tabs = self.pool.targets(screen.account.id)
        held = agent.approvals.pending(screen.account.address)
        return {p.tab.unit: p.id for p in held if p.kind == "handover" and p.tab.unit in tabs}

    def _handover(self, screen: Screen) -> str:
        return self._handovers(screen).get(screen.tab, "")

    def _pick(self, screen: Screen) -> int:
        tabs = self.pool.targets(screen.account.id)
        if cards := self._handovers(screen):
            return min(cards)
        if (last := self._viewed.get(screen.account.id)) in tabs:
            return last
        return min(tabs, default=0)

    async def _switch(self, screen: Screen, n: int) -> None:
        screen.tab = self._viewed[screen.account.id] = n
        screen.frame, screen.page = None, {}
        while not screen.events.empty():
            screen.events.get_nowait()
        try:
            async with httpx.AsyncClient(base_url=self.pool.url, timeout=40) as http:
                await self._attach(screen, http)
        except Exception:
            logs.failed(log, "the browser view didn't switch tabs for an account")

    async def _attach(self, screen: Screen, http: httpx.AsyncClient) -> None:
        aid = screen.account.id
        if screen.tab not in self.pool.targets(aid):
            screen.tab = self._viewed[aid] = self._pick(screen)
        target = self.pool.targets(aid).get(screen.tab) or (await self.pool.tab(aid, screen.tab)).target
        r = await http.post("/screen/start", json={"id": aid, "target": target})
        if r.status_code == 409:
            target = await self.pool.live(aid, screen.tab)
            r = await http.post("/screen/start", json={"id": aid, "target": target})
        r.raise_for_status()
        screen.posted = target

    def _control(self, screen: Screen) -> bool:
        """The person's input goes to the tab in view: a hand-over of the run that holds it is open, or the account
        has no run (SPEC §5.8). The panels hear again when each run ends."""
        if self._handover(screen):
            return True
        agent = self.channel.agent
        if agent is None:
            return False
        runs = set(agent.tasks(screen.account))
        for run in runs - screen.runs:
            run.add_done_callback(lambda _: self.changed(screen.account))
        screen.runs = runs
        return not runs

    def _state(self, screen: Screen) -> dict:
        url = str(screen.page.get("url") or "") if screen.status == "live" else ""
        state = {
            "t": "browser_state",
            "status": screen.status,
            "site": (urlsplit(url).hostname or "") if url.startswith(("http://", "https://")) else "",
            "url": url[:4096] if url.startswith(("http://", "https://")) else "",
            "secure": url.startswith("https://"),
            "back": screen.page.get("back") is True,
            "forward": screen.page.get("forward") is True,
            "control": self._control(screen),
            "handover": self._handover(screen),
            "tabs": screen.page.get("tabs") if isinstance(screen.page.get("tabs"), int) else 0,
        }
        if targets := self.pool.targets(screen.account.id):
            lease, urls = self.pool.lease(screen.account.id), dict(screen.page.get("pages") or [])
            state["tab"], state["list"] = screen.tab, []
            for n, target in targets.items():
                entry = {"tab": n, "site": self._site(screen, str(urls.get(target) or ""))}
                if (holder := lease.holder(n)) is not None:
                    entry["topic"] = holder.topic
                state["list"].append(entry)
        if screen.status == "live" and isinstance(dialog := screen.page.get("dialog"), dict):
            state["dialog"] = {"kind": dialog.get("kind"), "text": str(dialog.get("text") or "")[:500]}
        return state

    def _site(self, screen: Screen, url: str) -> str:
        host = urlsplit(url).hostname or ""
        shown = url.startswith(("http://", "https://")) and check_url(url)[1] is None
        return host if shown and not screen.private.get(host) else ""

    async def _tell(self, screen: Screen) -> None:
        """Every viewer gets the state when it changed; a hand-over that opened brings its tab into view."""
        cards = self._handovers(screen)
        opened = [n for n, card in cards.items() if card not in screen.handovers]
        screen.handovers = set(cards.values())
        if opened and screen.tab not in opened:
            await self._switch(screen, min(opened))
        state = self._state(screen)
        if state == screen.sent:
            return
        screen.sent = state
        for viewer in list(screen.viewers.values()):
            await self.channel._send(screen.account, viewer.device, state)


def _opens(e: list) -> bool:
    """A typed address (`["n", url]`) passes the address rules of the model's `browser_navigate` (SPEC §5.2): http
    or https, no password in it, no local or private address. Not the gate: the person's input shows no card."""
    return len(e) == 2 and isinstance(e[1], str) and check_url(e[1])[1] is None
