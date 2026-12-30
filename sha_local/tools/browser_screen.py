# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""The Browser panel's view: a person's page as images,
pulled from the browser container's streamer while a device of theirs shows the panel, and sent to those devices
only. Nothing is kept but the newest image, in memory, while someone watches."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import secrets
import time
from dataclasses import dataclass, field
from types import SimpleNamespace

import httpx

from .. import lan, logs
from ..accounts import Account, Device
from ..policy.urls import Lan, check_url, parse_web_address, resolves_privately
from .browser_pool import WHATSAPP_TAB, BrowserPool

log = logging.getLogger("sha.screen")

SLOW = 1.0  # s between images to a device that only watches
FAST = 0.15  # s between images while the person works the page: a hand-over, or their input in the last LIVELY s
LIVELY = 10  # s
ACK_WAIT = 30  # s without an acknowledgement: the device stopped watching
RETRY = 3  # s before a stream that ended starts again
LOOKUP_FOR = 5  # s a host's lookup is kept
MAX_LOOKUPS = 64  # hosts kept per account, the newest


@dataclass
class Viewer:
    device: Device
    tab: int = 0
    sent: int = 0  # the last image sent
    acked: int = 0  # the last image it drew
    at: float = 0.0  # when the last image went
    told: dict = field(default_factory=dict)


@dataclass
class Stream:
    """One tab's stream, while a device of the account views that tab."""

    account: Account
    tab: int
    viewers: dict[str, Viewer] = field(default_factory=dict)  # by device
    target: str = ""
    status: str = "starting"  # starting | live | off | blocked
    page: dict = field(default_factory=dict)  # the streamer's state: url, back, forward, dialog, box, tabs, pages
    frame: dict | None = None  # the newest image, as its `browser_frame`
    token: str = field(default_factory=lambda: secrets.token_hex(8))
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task | None = None
    events: asyncio.Queue = field(default_factory=asyncio.Queue)  # the person's input batches, in order
    input_at: float = 0.0  # when the person last gave input


class Screens:
    def __init__(self, pool: BrowserPool, channel) -> None:
        self.pool = pool
        self.channel = channel  # e2e.channel.Channel: its devices, and its agent's runs
        self._streams: dict[tuple[str, int], Stream] = {}
        self._views: dict[str, dict[str, Viewer]] = {}
        self._viewed: dict[tuple[str, str], int] = {}
        self._seen: dict[str, set[str]] = {}
        self._runs: dict[str, set] = {}
        self._private: dict[str, dict[str, tuple[float, bool]]] = {}

    # ---- what the devices say

    async def view(self, account: Account, device: Device, on: bool, tab: int | None = None) -> None:
        """The panel opened (`on`) or closed on a device (`browser_view`): the device views tab `tab`, or the one the
        computer picks for it."""
        if not on:
            self._leave(account.id, device.dev)
            return
        if not self._views.get(account.id):
            self._seen[account.id] = set(self._handovers(SimpleNamespace(account=account)).values())
        viewer = self._views.setdefault(account.id, {}).setdefault(device.dev, Viewer(device, tab=-1))
        n = tab if tab in self.pool.targets(account.id) else self._pick(account, device.dev)
        await self._watch(account, viewer, n)

    def ack(self, account: Account, device: Device, n: object) -> None:
        """The device drew image `n`: it may get the next."""
        viewer = self._views.get(account.id, {}).get(device.dev)
        stream = self._streams.get((account.id, viewer.tab)) if viewer is not None else None
        if stream is not None and isinstance(n, int) and not isinstance(n, bool):
            viewer.acked = max(viewer.acked, min(n, viewer.sent))
            stream.changed.set()

    def input(self, account: Account, device: Device, ev: object, tab: int | None = None) -> None:
        """The person's pointer, keys and typed addresses (`browser_input` `ev`), for the tab this device views: for
        the page only while input is on for that tab. Checked whole by the streamer; an address the
        model couldn't open is dropped here."""
        viewer = self._views.get(account.id, {}).get(device.dev)
        if viewer is None or not isinstance(ev, list) or (tab is not None and tab != viewer.tab) or not viewer.sent:
            return
        stream = self._streams.get((account.id, viewer.tab))
        ev = [e for e in ev if not (isinstance(e, list) and e[:1] == ["n"]) or _opens(e, lan.of(account))]
        if stream is not None and ev and self._control(stream):
            stream.events.put_nowait(ev)

    def drop(self, dev: str) -> None:
        """The device went offline or was removed."""
        for aid in list(self._views):
            self._leave(aid, dev)

    def drop_all(self) -> None:
        for aid, views in list(self._views.items()):
            for dev in list(views):
                self._leave(aid, dev)

    def changed(self, account: Account) -> None:
        """A run or a card of the account changed (topics.WATCHERS, cards): a hand-over that opened brings the
        devices that view no hand-over to its tab, and the panels hear whether input is on."""
        if self._views.get(account.id):
            task = asyncio.create_task(self._refresh(account))
            self.channel._tasks.add(task)
            task.add_done_callback(self.channel._tasks.discard)

    # ---- the views

    async def _watch(self, account: Account, viewer: Viewer, n: int) -> None:
        aid, dev = account.id, viewer.device.dev
        if self._views.get(aid, {}).get(dev) is not viewer:
            return
        moved = viewer.tab != n
        if moved and (old := self._streams.get((aid, viewer.tab))) is not None:
            old.viewers.pop(dev, None)
            if not old.viewers:
                self._end(old)
        if moved:
            viewer.tab, viewer.sent, viewer.acked, viewer.at = n, 0, 0, 0.0
            await self._send(account, viewer, {**self._state(Stream(account, n)), "status": "starting"})
        viewer.told = {}
        self._viewed[(aid, dev)] = n
        stream = self._streams.get((aid, n))
        if stream is None:
            stream = self._streams[(aid, n)] = Stream(account, n)
        if stream.task is None or stream.task.done():
            stream.task = asyncio.create_task(self._run(stream))
        if self._views.get(aid, {}).get(dev) is not viewer or viewer.tab != n:
            return
        stream.viewers[dev] = viewer
        await self._tell(stream)
        stream.changed.set()

    def _leave(self, aid: str, dev: str) -> None:
        viewer = self._views.get(aid, {}).pop(dev, None)
        stream = self._streams.get((aid, viewer.tab)) if viewer is not None else None
        if stream is not None:
            stream.viewers.pop(dev, None)
            if not stream.viewers:
                self._end(stream)

    def _end(self, stream: Stream) -> None:
        if self._streams.get((stream.account.id, stream.tab)) is stream:
            del self._streams[(stream.account.id, stream.tab)]
        if stream.task is not None:
            stream.task.cancel()

    def _pick(self, account: Account, dev: str) -> int:
        tabs = self.pool.targets(account.id)
        if cards := self._handovers(SimpleNamespace(account=account)):
            return min(cards)
        if (last := self._viewed.get((account.id, dev))) in tabs:
            return last
        return min(tabs, default=0)

    async def _refresh(self, account: Account) -> None:
        cards = self._handovers(SimpleNamespace(account=account))
        opened = sorted(n for n, card in cards.items() if card not in self._seen.get(account.id, set()))
        self._seen[account.id] = set(cards.values())
        for viewer in list(self._views.get(account.id, {}).values()):
            if opened and viewer.tab not in cards:
                await self._watch(account, viewer, opened[0])
        for stream in [s for (aid, _), s in list(self._streams.items()) if aid == account.id]:
            await self._tell(stream)

    # ---- the stream

    async def _run(self, stream: Stream) -> None:
        aid = stream.account.id
        async with httpx.AsyncClient(base_url=self.pool.url, timeout=40) as http:
            push = asyncio.create_task(self._push(stream))
            inputs = asyncio.create_task(self._inputs(stream, http))
            try:
                while stream.viewers:
                    ended = False
                    try:
                        await self._stream(stream, http)
                        stream.status = "starting"
                        ended = True
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        logs.failed(log, "the browser view isn't available for an account")
                        stream.status = "off"
                    stream.frame, stream.page = None, {}
                    await self._tell(stream)
                    targets = self.pool.targets(aid)
                    moved = ended and stream.tab in targets and targets[stream.tab] != stream.target
                    if not moved and (not targets or stream.tab in targets):
                        await asyncio.sleep(RETRY)
            finally:
                push.cancel()
                inputs.cancel()
                stream.frame = None
                if stream.target:
                    with contextlib.suppress(Exception):
                        await http.post("/screen/stop", json={"id": aid, "target": stream.target, "by": stream.token})
                log.info("screen of a tab stopped for an account")

    async def _attach(self, stream: Stream, http: httpx.AsyncClient) -> bool:
        aid = stream.account.id
        targets = self.pool.targets(aid)
        if stream.tab not in targets and (targets or stream.tab >= self.pool.tabs()):
            for viewer in list(stream.viewers.values()):
                await self._watch(stream.account, viewer, self._pick(stream.account, viewer.device.dev))
            return False
        target = targets.get(stream.tab) or (await self.pool.tab(aid, stream.tab)).target
        r = await http.post("/screen/start", json={"id": aid, "target": target, "by": stream.token})
        if r.status_code == 409:
            target = await self.pool.live(aid, stream.tab)
            r = await http.post("/screen/start", json={"id": aid, "target": target, "by": stream.token})
        r.raise_for_status()
        stream.target = target
        return True

    async def _stream(self, stream: Stream, http: httpx.AsyncClient) -> None:
        """Images and states of one tab until the stream ends (the browser closed or restarted)."""
        aid = stream.account.id
        if not await self._attach(stream, http):
            return
        log.info("screen of a tab started for an account (%d viewers)", len(stream.viewers))
        for viewer in stream.viewers.values():  # a new stream numbers its images afresh (the browser restarted)
            viewer.sent = viewer.acked = 0
        frame = state = 0
        while True:
            moved = stream.target != self.pool.targets(aid).get(stream.tab)
            if moved and not await self._attach(stream, http):
                return
            params = {"id": aid, "target": stream.target, "frame": frame, "state": state}
            r = await http.get("/screen/next", params=params)
            if r.status_code == 410:
                return
            if r.status_code == 204:
                continue
            r.raise_for_status()
            page = json.loads(base64.b64decode(r.headers["X-State"]))
            state, frame = int(page["m"]), int(r.headers["X-Frame"])
            if page.get("url") != stream.page.get("url"):
                url = str(page.get("url") or "")
                shown = await self._shown(stream, url)
                stream.status = "live" if shown else "blocked"
                if not shown:
                    stream.frame = None
                if not shown and url.lower().startswith(("http://", "https://")):
                    self.pool.forget_tab(aid, stream.tab)
                    with contextlib.suppress(Exception):
                        await (await self.pool.tab(aid, stream.tab)).call("browser_navigate", {"url": "about:blank"})
            stream.page = page
            if r.content and stream.status == "live":
                w, h = (int(v) for v in r.headers["X-Size"].split(","))
                jpeg = base64.b64encode(r.content).decode()
                stream.frame = {"t": "browser_frame", "n": frame, "w": w, "h": h, "jpeg": jpeg, "tab": stream.tab}
            await self._tell(stream)
            stream.changed.set()

    async def _inputs(self, stream: Stream, http: httpx.AsyncClient) -> None:
        """Each batch to the streamer, in order, while input is still on; never through a tool, a result or the
        transcript. Then the harness forgets the page: the model reads it again, and no click is
        labelled from a page the person changed."""
        aid = stream.account.id
        while True:
            ev = await stream.events.get()
            if not self._control(stream):
                continue
            stream.input_at = time.monotonic()
            try:
                if ev := await self._entered(stream, ev):
                    body = {"id": aid, "target": stream.target, "ev": ev}
                    (await http.post("/screen/input", json=body)).raise_for_status()
            except Exception:
                logs.failed(log, "the person's input didn't reach the browser")
                continue
            self.pool.forget_tab(aid, stream.tab)
            self.pool.keep_soon(aid, stream.tab)

    async def _entered(self, stream: Stream, ev: list) -> list:
        """The events left for the streamer. A typed address on the other side of the home-network list than the
        tab's context opens here: the tab changes its context first, as for the model's `browser_navigate`."""
        aid, home, rest = stream.account.id, lan.of(stream.account), []
        for e in ev:
            if e[:1] == ["n"] and (entry := home.entry_of(e[1])) != self.pool.entry(aid, stream.tab):
                await self.pool.incognito(aid, stream.tab, stream.tab in self.pool.incognito_tabs(aid), entry)
                await (await self.pool.tab(aid, stream.tab)).call("browser_navigate", {"url": e[1]})
            else:
                rest.append(e)
        return rest

    async def _shown(self, stream: Stream, url: str) -> bool:
        """A page the panel may show: none, an error page, or a web address that is public or of the person's
        home-network list, as its name resolves now. A lookup is kept LOOKUP_FOR seconds."""
        if url in ("", "about:blank") or url.startswith("chrome-error://"):
            return True
        home = lan.of(stream.account)
        if check_url(url, home)[1] is not None:
            return False
        address, private = parse_web_address(url), self._private.setdefault(stream.account.id, {})
        at, _ = private.get(address.origin, (0.0, True))
        if time.monotonic() - at > LOOKUP_FOR:
            private.pop(address.origin, None)
            private[address.origin] = (time.monotonic(), await resolves_privately(address.host, address.port, home))
            while len(private) > MAX_LOOKUPS:
                del private[next(iter(private))]
        return not private[address.origin][1]

    async def _push(self, stream: Stream) -> None:
        """To each viewer the newest image, once it drew the one before: at most one a second, or one each 150 ms
        while the person works the page. One that hasn't drawn its image for 30 s stops being a viewer."""
        while True:
            stream.changed.clear()
            wake: float | None = None
            for dev, viewer in list(stream.viewers.items()):
                now = time.monotonic()
                if viewer.sent > viewer.acked:
                    if now - viewer.at > ACK_WAIT:
                        self._leave(stream.account.id, dev)
                        continue
                    due = viewer.at + ACK_WAIT
                elif stream.frame is not None and stream.frame["n"] > viewer.sent:
                    lively = self._handover(stream) or (now - stream.input_at < LIVELY and self._control(stream))
                    due = viewer.at + (FAST if lively else SLOW)
                    if due <= now:
                        viewer.sent, viewer.at = stream.frame["n"], now
                        await self._send(stream.account, viewer, stream.frame)
                        continue
                else:
                    continue
                wake = due if wake is None else min(wake, due)
            timeout = None if wake is None else max(0.0, wake - time.monotonic())
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stream.changed.wait(), timeout)

    # ---- the state

    def _handovers(self, stream) -> dict[int, str]:
        agent = self.channel.agent
        if agent is None:
            return {}
        tabs = self.pool.targets(stream.account.id)
        held = agent.approvals.pending(stream.account.address)
        return {p.tab.unit: p.id for p in held if p.kind == "handover" and p.tab.unit in tabs}

    def _handover(self, stream: Stream) -> str:
        return self._handovers(stream).get(stream.tab, "")

    def _control(self, stream: Stream) -> bool:
        """The person's input goes to a tab: a hand-over of the run that holds it is open, or the account has no run.
        The panels hear again when each run ends."""
        if self._handover(stream):
            return True
        agent = self.channel.agent
        if agent is None:
            return False
        runs, known = set(agent.tasks(stream.account)), self._runs.setdefault(stream.account.id, set())
        for run in runs - known:
            run.add_done_callback(lambda _: self.changed(stream.account))
        self._runs[stream.account.id] = runs
        return not runs

    def _state(self, stream: Stream) -> dict:
        url = str(stream.page.get("url") or "") if stream.status == "live" else ""
        incognito = self.pool.incognito_tabs(stream.account.id)
        pages = stream.page.get("tabs")
        state = {
            "t": "browser_state",
            "status": stream.status,
            "site": _host(url),
            "url": url[:4096] if url.startswith(("http://", "https://")) else "",
            "secure": url.startswith("https://"),
            "back": stream.page.get("back") is True,
            "forward": stream.page.get("forward") is True,
            "control": self._control(stream),
            "handover": self._handover(stream),
            "tabs": max(0, pages - self.pool.parked_pages(stream.account.id)) if isinstance(pages, int) else 0,
            "incognito": stream.tab in incognito,
        }
        if targets := self.pool.targets(stream.account.id):
            aid, urls = stream.account.id, dict(stream.page.get("pages") or [])
            state["tab"], state["list"] = stream.tab, []
            for n, target in targets.items():
                entry = {"tab": n, "site": self._site(stream, str(urls.get(target) or ""))}
                lease = self.pool.whatsapp(aid) if n == WHATSAPP_TAB else self.pool.lease(aid)
                if (holder := lease.holder(0 if n == WHATSAPP_TAB else n)) is not None:
                    entry["topic"] = holder.topic
                if n == WHATSAPP_TAB:
                    entry["whatsapp"] = True
                state["list"].append(entry)
        if stream.status == "live" and stream.page.get("box"):
            state["box"] = True
        if stream.status == "live" and isinstance(dialog := stream.page.get("dialog"), dict):
            state["dialog"] = {"kind": dialog.get("kind"), "text": str(dialog.get("text") or "")[:500]}
        return state

    def _site(self, stream: Stream, url: str) -> str:
        address = parse_web_address(url)
        if address is None or check_url(url, lan.of(stream.account))[1] is not None:
            return ""
        return "" if self._private.get(stream.account.id, {}).get(address.origin, (0.0, False))[1] else address.host

    async def _tell(self, stream: Stream) -> None:
        """Each device that views the tab gets the state when it changed."""
        state = self._state(stream)
        for viewer in list(stream.viewers.values()):
            if state != viewer.told:
                viewer.told = state
                await self._send(stream.account, viewer, state)

    async def _send(self, account: Account, viewer: Viewer, message: dict) -> None:
        try:
            await self.channel._send(account, viewer.device, message)
        except Exception:
            logs.failed(log, "a browser view message didn't reach a device")


def _host(url: str) -> str:
    address = parse_web_address(url)
    return address.host if address else ""


def _opens(e: list, home: Lan) -> bool:
    """A typed address (`["n", url]`) passes the address rules of the model's `browser_navigate`: http
    or https, no password in it, no local or private address off the person's home-network list. Not the gate:
    the person's input shows no card."""
    return len(e) == 2 and isinstance(e[1], str) and check_url(e[1], home)[1] is None
