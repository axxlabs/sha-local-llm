# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""The end-to-end channel between this computer and the people's devices.

- Pairing: answers a device that joined with a rendezvous code, checks its proof of the QR secret, adds it to
  the account and gets it a binding certificate (routing only).
- Messages: decrypts what devices send (dropping anything that doesn't decrypt), hands people's messages to the
  agent, and sends the agent's output to every device of the account, numbered, written to the transcript.
- Devices that aren't connected get a push whose content is sealed with the device's push key.

Only devices on this computer's own list are ever trusted; certificates from the gateway never are.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import json
import logging
import re
import secrets
import time
import unicodedata
import wave
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from .. import (
    RELEASE_NUMBER,
    __version__,
    actions,
    blacklist,
    diagnostics,
    injection,
    lan,
    live,
    logs,
    messages,
    remote,
    reports,
    search,
    speech,
    titles,
    topics,
)
from ..accounts import TASK, TEXTS, Account, Accounts, Device, clean_rules
from ..approvals import ALWAYS, APPROVE, DECLINE
from ..certs import needs_renewal
from ..items import Image
from ..markers import neutralise
from ..models import HEARD_LANGUAGES, READER, VOICES
from ..protocol import (
    E2E,
    REPORTS_ON,
    Cert,
    CertIssued,
    CertRequest,
    DeviceStatus,
    Pair,
    Push,
    Report,
    ReportResult,
    Revoke,
    b64,
)
from ..speech import Speech, Utterance, locked_language, silence_of
from ..tools import background, browser_screen, google, google_connect, knowledge, trust
from . import crypto, webpush

log = logging.getLogger("sha.channel")

PAIR_LIFETIME = 600
PAIRED_ALREADY = "that device is already paired with this computer"
NO_CERT = "the gateway gave no certificate for the device"
MAX_TEXT = 20_000
MAX_ALERTS = 20
MAX_ALERT_CHANGES = 10
MAX_ALERT_TEXT = 200
SYNC_LIMIT = 500
SYNC_PAGE = 100
SYNC_PAGE_BYTES = 200_000
HISTORY_LIMIT = 50
REPLY_BYTES = 1_500_000  # items in one sync or history reply, as JSON: well inside a 2 MB ratchet message
TOPICS_BYTES = REPLY_BYTES // 2
FULL_RESULT_PART_CHARS = REPLY_BYTES // 6
FULL_RESULT_ID = re.compile(r"^[0-9a-f]{16}$")


TRACE_KINDS = ("user", "prompt", "model", "reader", "tool", "check", "item", "stopped", "answer")
STEP_CHARS = 8_000  # of each text in a live step: the whole record stays in the transcript


def trace(records: list[dict], seq: int, budget: int = REPLY_BYTES) -> list[dict]:
    """The records of the task that sent item `seq`, oldest first, shortened to fit one reply. Empty when the
    item isn't from a task, or from before tasks were tagged."""
    task = next(
        (r.get("task") for r in records if r.get("kind") == "item" and (r.get("item") or {}).get("seq") == seq),
        None,
    )
    if not task:
        return []
    events = []
    for r in records:
        if r.get("task") != task or r.get("kind") not in TRACE_KINDS:
            continue
        e = {k: v for k, v in r.items() if k != "task"}
        if e["kind"] == "item":
            it = e.pop("item") or {}
            e.update({"t": it.get("t"), "seq": it.get("seq"), "text": it.get("text") or it.get("title") or ""})
        events.append(e)
    cap = 20_000
    while len(json.dumps(events, ensure_ascii=False)) > budget and cap > 200:
        cap //= 2
        events = [{k: _cut(v, cap) for k, v in e.items()} for e in events]
    return events


def texts_frame(account: Account) -> dict:
    """The person's texts as the Prompt pane shows them."""
    return {"t": "rules", **{k: account.texts.get(k, "") for k in TEXTS}}


def knowledge_list(account: Account) -> dict:
    """The Memory pane's entries."""
    return {"t": "knowledge", "entries": knowledge.entries(account)}


def security_list(account: Account) -> dict:
    """Security's list and its switches."""
    return {
        "t": "security",
        "items": trust.listing(account),
        "blacklist": blacklist.entries(account),
        "lan": lan.entries(account),
        **trust.switches(account),
    }


def _cut(value, cap: int):
    if isinstance(value, str) and len(value) > cap:
        return value[:cap] + "…"
    if isinstance(value, list):
        return [_cut(v, cap) for v in value]
    if isinstance(value, dict):
        return {k: _cut(v, cap) for k, v in value.items()}
    return value


def sent_bytes(value) -> int:
    return len(json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode())


def fit(items: list[dict], budget: int = REPLY_BYTES) -> list[dict]:
    """Items that fit one reply: leave out the oldest items' pictures first (a few hundred KB each),
    then, only if still too large, the oldest items themselves."""
    sizes = [sent_bytes(it) for it in items]
    total = sum(sizes)
    out = list(items)
    for i, it in enumerate(out):
        if total <= budget:
            return out
        if "image" in it:
            slim = {k: v for k, v in it.items() if k != "image"}
            total -= sizes[i] - sent_bytes(slim)
            out[i] = slim
    while out and total > budget:
        total -= sent_bytes(out.pop(0))
    return out


def oldest_that_fit(items: list[dict], budget: int) -> list[dict]:
    total, out = 0, []
    for it in items:
        total += sent_bytes(it)
        if out and total > budget:
            break
        out.append(it)
    return out


def without_history(topic: dict) -> dict:
    prompt = topic.get("prompt") or {}
    return {**topic, "prompt": {k: v for k, v in prompt.items() if k != "history"}} if "history" in prompt else topic


def without_prompt(topic: dict) -> dict:
    return {k: v for k, v in topic.items() if k != "prompt"}


def fit_topics(known: list[dict], budget: int = TOPICS_BYTES) -> list[dict]:
    out = list(known)
    total = sum(sent_bytes(t) for t in out)
    oldest_first = sorted(range(len(out)), key=lambda i: out[i].get("last", 0))
    for slim in (without_history, without_prompt):
        for i in oldest_first:
            if total <= budget:
                return out
            total -= sent_bytes(out[i])
            out[i] = slim(out[i])
            total += sent_bytes(out[i])
    return out


HISTORY_DAYS = (None, 365, 90, 30, 7, 1)  # how long the computer may keep a person's history
CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

SendFrame = Callable[[Any], Awaitable[None]]


MAX_PHOTO_BYTES = 1_000_000  # the app sends ≤1600 px JPEGs, a few hundred kB
PHOTO_MAGIC = {"image/jpeg": (b"\xff\xd8\xff",), "image/png": (b"\x89PNG\r\n\x1a\n",), "image/webp": (b"RIFF",)}


def photo(value: object) -> Image | None:
    """A photo from the person: a known type whose bytes start like that type, within the size limit."""
    if not isinstance(value, dict) or value.get("mime") not in PHOTO_MAGIC or not isinstance(value.get("b64"), str):
        return None
    b64 = value["b64"]
    if len(b64) > MAX_PHOTO_BYTES * 4 // 3 + 4:
        return None
    try:
        raw = base64.b64decode(b64, validate=True)
    except (binascii.Error, ValueError):
        return None
    if not raw.startswith(PHOTO_MAGIC[value["mime"]]) or (value["mime"] == "image/webp" and raw[8:12] != b"WEBP"):
        return None
    return Image(mime=value["mime"], b64=b64)


def compress_failed(topic: int, text: str, why: str) -> dict:
    return {"t": "compress_failed", "topic": topic, "text": text, **({"why": why} if why else {})}


def clean_text(value: object, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    return CONTROL.sub("", unicodedata.normalize("NFC", value))[:limit]


def _failed(failed: bool, why: str) -> dict:
    """An action line's outcome as its item has it: `failed`, and `why` for its tip."""
    return {"failed": True, **({"why": why} if why else {})} if failed else {}


def _running(running: bool) -> dict:
    return {"running": True} if running else {}


def load_or_create_identity(vault, path: Path) -> crypto.ComputerIdentity:
    """The computer's end-to-end identity, encrypted at rest."""
    raw = vault.read(path)
    if raw is not None:
        return crypto.ComputerIdentity.from_dict(json.loads(raw))
    identity = crypto.ComputerIdentity.generate()
    vault.create(path, json.dumps(identity.to_dict()).encode())
    return identity


@dataclass
class Request:
    """A message from one of the person's devices, and how to answer that device."""

    account: Account
    device: Device
    msg: dict
    reply: Callable[[dict], Awaitable[bool]]


class PairingRefused(Exception):
    pass


class CertRefused(Exception):
    pass


@dataclass
class PairingState:
    account_id: str
    offer: crypto.PairingOffer
    expires: float
    done: asyncio.Future


class Channel:
    def __init__(
        self,
        accounts: Accounts,
        keys_dir: Path,
        send_frame: SendFrame,
        app_url: str,
        device_url: str,
        household: str,
        history_days: int = 30,
        push_preview: bool = False,
        models=None,
        browser=None,
    ) -> None:
        self.accounts = accounts
        self.identity = load_or_create_identity(accounts.vault, keys_dir / "e2e.json")
        self.send_frame = send_frame
        self.app_url = app_url.rstrip("/")
        self.device_url = device_url
        self.household = household
        self.history_days = history_days
        self.push_preview = push_preview
        self.agent = None  # set by the service once the agent exists (it needs this channel as its output)
        self.background = None  # the topics' wakeup runner (tools.background.Runner), set by the service
        self.online: set[str] = set()
        self.pairings: dict[str, PairingState] = {}
        self._cert_waiters: dict[str, asyncio.Future] = {}
        self._tasks: set[asyncio.Task] = set()
        self._lanes: dict[str, asyncio.Task] = {}  # per account: the latest device message's handling
        self.catching_up: set[str] = set()
        self.watching: set[str] = set()  # devices showing the app now: they get live diagnostics
        self._last_stats: dict[str, dict[str, dict]] = {}
        self.thermal = diagnostics.Thermal(accounts.vault, accounts.vault.root / "thermal.json")
        self.ram_pressure = diagnostics.RamPressure(accounts.vault, accounts.vault.root / "ram-pressure.json")
        self.reader: diagnostics.Reader | None = None
        self.gateway_pin = ""
        self.gateway_features: frozenset[str] = frozenset()  # from the gateway's hello
        self.models = models  # the household's model choice (models.ModelChoice), for Settings
        self.screens = browser_screen.Screens(browser, self)  # the Browser panels' view
        self.drafts: dict[str, reports.Draft] = {}  # by account id: the report the person is looking at
        self._report_waiters: dict[str, asyncio.Future] = {}
        self.signins = google_connect.Pending()  # Connect in the app, waiting for the pasted address
        self.speech: Speech | None = None  # set by the service
        self.hearing: dict[str, Utterance] = {}  # by account: what the person says now
        self.saying: dict[str, asyncio.Task] = {}  # by device: the answer read to it now
        self.live = live.Live(self.to_devices)  # each topic's latest model call, for the context bar
        # Wrong-version mode: the two releases and how the update stands while this computer and its
        # gateway are on different numbered releases, else None. Set by the service (`update.Follower`).
        self.wrong_version: Callable[[], dict | None] = lambda: None
        self._wrong: tuple | None = None  # the releases of the mode last entered

    # ---- output for the agent (agent.AgentOut, approvals.Out)

    async def message(
        self,
        account: Account,
        text: str,
        image: Image | None = None,
    ) -> int:
        item: dict = {"t": "msg", "role": "sha", "text": text}
        if topics.is_voice(account, topics.TOPIC.get()):
            item.update(speech.stored(text))
            if self.agent is not None and (asker := self.agent.asker(account)):
                item["for"] = asker
        if image is not None:
            item["image"] = image.to_dict()
        return (await self.publish(account, item, notify=True))["seq"]

    async def act(
        self,
        account: Account,
        text: str,
        line: str = "",
        under: str = "",
        failed: bool = False,
        why: str = "",
        running: bool = False,
    ) -> None:
        """One thing a request does: a chat item of its own, where it started among the messages
        and cards, written by the code from the tool call, never by the model. `line`: its id, for `act_state` to
        update it; `under`: the line it's nested under (a sub-task's step); `running`: started, not ended (an
        `act_state` without it ends it); `failed`: the call didn't work. `why`: why it didn't work, in a few words,
        for the line's tip."""
        item = {"t": "act", "text": text, **({"id": line} if line else {}), **({"under": under} if under else {})}
        await self.publish(account, {**item, **_failed(failed, why), **_running(running)})

    async def act_state(
        self, account: Account, line: str, text: str, failed: bool = False, why: str = "", running: bool = False
    ) -> None:
        """A line's text and state, updated where it is (a `for_each`'s progress, then how it ended;
        `act_state`): an item of its own, as a card's `approval_state`."""
        topic = topics.TOPIC.get()
        item = {"t": "act_state", "id": line, "text": text, **({"topic": topic} if topic else {})}
        await self.publish(account, {**item, **_failed(failed, why), **_running(running)})

    async def note(self, account: Account, text: str) -> None:
        """The harness telling the person something about the topic, in the topic it's
        about, where it happened."""
        await self.publish(account, {"t": "note", "text": text})

    async def uncompressed(self, account: Account, topic: int, text: str, why: str = "") -> None:
        """A compress request that didn't compress: its text, for the message box of its topic."""
        await self.to_devices(account, compress_failed(topic, text, why))

    def security_changed(self, account: Account) -> None:
        """Security changed (trust.WATCHERS: a card counted, a trust set, a link): every device of the person gets the
        list, so an open pane follows."""
        self._spawn(self.to_devices(account, security_list(account)))

    def knowledge_changed(self, account: Account) -> None:
        """An entry added or deleted (knowledge.WATCHERS): every device of the person gets the entries, so an open
        Memory pane follows."""
        self._spawn(self.to_devices(account, knowledge_list(account)))

    def topic_changed(self, account: Account, entry: dict) -> None:
        """A topic's title, state or schedule changed (topics.WATCHERS): every device gets its `topic` item, which
        replaces the one before it. A run that started or ended changes the Browser panel's input."""
        self._spawn(self.publish(account, {"t": "topic", **topics.for_app(account, entry)}))
        self.screens.changed(account)

    async def steps(
        self,
        account: Account,
        counts: tuple[int, int] | None = None,
        usage: dict | None = None,
        reads: list[int] | None = None,
    ) -> None:
        """A run's record: a chat item, no push, where its work starts, with the user messages it reads (`reads`),
        so a message that came before this item and waits for the next run is told apart; again at its end with its
        steps and calls (`counts`), so a device that wasn't there live shows them, and what the run used
        (`usage`). Its records come live (`step`); opened later, the app asks for them (`trace_request`)."""
        item: dict = {"t": "steps", "task": TASK.get() or ""}
        if counts is not None:
            item.update(steps=counts[0], calls=counts[1])
        if usage:
            item["usage"] = usage
        if reads is not None:
            item["reads"] = reads
        await self.publish(account, item)

    async def step(self, account: Account, event: dict) -> None:
        """One record of the task as it happens, for its run's full record: outside the chat items, since
        the transcript keeps it already."""
        event = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **{k: _cut(v, STEP_CHARS) for k, v in event.items()}}
        await self.to_devices(account, {"t": "step", "task": TASK.get() or "", "event": event})

    async def context(self, account: Account, value: dict) -> None:
        """A model call in a topic, for its context bar: kept as the topic's latest and
        sent to the account's connected devices, at most once a second per topic (`live.Live`)."""
        await self.live.put(account, value)

    async def diagnostics(self, reader=None, every: float = diagnostics.EVERY) -> None:
        """Live diagnostics in the app's header: a reading every few seconds, only to the devices
        showing the app now (`stats_watch`), and only when it changed. Each message to a device moves its
        encryption on and is saved, so a reading every 3 s to every online device was ~29,000 writes a day each,
        app open or not."""
        self.reader = reader or diagnostics.Reader(
            model=self.models.load_info if self.models is not None else None,
            busy=lambda: self.agent is not None and self.agent.busy(),
            backends=getattr(self.models, "backends", None),
        )
        while True:
            await asyncio.sleep(every)
            await self.diagnostics_once(self.reader)

    async def computer(self) -> tuple[dict, dict, dict]:
        return await self.reader.read(), self.thermal.frame(), await self.models.listing(fresh=False)

    async def diagnostics_once(self, reader) -> None:
        try:
            self.thermal.add(reader.cpu_temp(), reader.gpu_temp())
        except Exception:
            logs.failed(log, "recording temperatures failed")
        try:
            self.ram_pressure.add(reader.ram_stalled())
        except Exception:
            logs.failed(log, "recording RAM pressure failed")
        watching = [d for d in self.watching if d in self.online]
        if not watching:
            reader.cpu_load()
            return
        try:
            frames = [await reader.read(), self.thermal.frame()]
            for dev in watching:
                found = self.accounts.by_device(dev)
                if found is None:
                    continue
                sent = self._last_stats.setdefault(dev, {})
                for frame in frames:
                    if sent.get(frame["t"]) != frame and await self._send(*found, frame):
                        sent[frame["t"]] = frame
        except Exception:
            logs.failed(log, "live diagnostics failed")

    async def card(self, account: Account, card: dict) -> None:
        await self.publish(account, card, notify=True)
        self.screens.changed(account)  # a hand-over turns the Browser panel's input on

    async def state(self, account: Account, approval_id: str, state: str, topic: int = 0) -> None:
        """A card's state, in the card's own topic: drawn on the card; the topic's `open_card` says
        whether one is open."""
        item = {"t": "approval_state", "id": approval_id, "state": state, **({"topic": topic} if topic else {})}
        await self.publish(account, item)
        self.screens.changed(account)

    async def waiting(self, account: Account, queued: list[int]) -> None:
        await self.to_devices(account, {"t": "waiting", "queued": queued})

    async def unsent(self, account: Account, seq: int, topic: int) -> None:
        await self.publish(account, {"t": "msg_state", "msg": seq, "state": "not_sent", "topic": topic})

    async def publish(self, account: Account, item: dict, notify: bool = False) -> dict:
        """Number the item, keep it in the transcript, send it to every device of the account."""
        if item.get("t") in titles.SHOWN and "topic" not in item and (topic := topics.TOPIC.get()):
            item["topic"] = topic  # every chat item belongs to the topic it happened in
        item = {**item, "seq": account.next_seq(), "ts": int(time.time())}
        account.keep_item(item)
        topics.item_shown(account, item)
        live = {
            **item,
            "item": True,
        }  # a chat item, whatever its type: the app keeps and draws it
        for device in list(account.devices.values()):
            if self.is_online(device) and device.dev not in self.catching_up:
                await self._send(account, device, live)
            if notify and device.dev not in self.watching:
                await self._push(account, device, item)
        return item

    def is_online(self, device: Device) -> bool:
        return device.dev in self.online

    async def to_devices(self, account: Account, message: dict) -> None:
        """To every connected device of the account, outside the transcript (settings, not chat)."""
        for device in list(account.devices.values()):
            if self.is_online(device):
                await self._send(account, device, message)

    async def history_changed(self, account: Account) -> None:
        """History before `start` is gone (its length, or Clear history): connected devices delete it too."""
        if self.agent is not None:
            self.agent.spent.pop(account.id, None)
        await self.to_devices(account, {"t": "history_start", "start": account.history_start()})

    async def _send(self, account: Account, device: Device, message: dict) -> bool:
        try:
            ratchet = crypto.Ratchet.from_dict(device.ratchet)
            box = crypto.encrypt_json(ratchet, message)
        except (crypto.CryptoError, KeyError, TypeError, ValueError):
            return False  # the device hasn't spoken yet, so there's no sending chain; it will sync
        device.ratchet = ratchet.to_dict()
        if not account.save_device(device):  # saved before sending
            return False
        try:
            await self.send_frame(E2E(dev=device.dev, box=box))
        except ConnectionError:
            self.online.discard(device.dev)
            return False
        return True

    async def _push(self, account: Account, device: Device, item: dict) -> None:
        if not account.holds(device) or not device.push or not webpush.valid_subscription(device.push):
            return
        payload: dict = {"seq": item["seq"]}
        if self.push_preview and item.get("t") == "msg":
            first = (item.get("text") or "").splitlines()[0] if item.get("text") else ""
            task = item.get("task")
            if isinstance(task, dict):  # a task's note: its title says what it's about
                first = f"{task.get('title', '')}: {first}" if first else str(task.get("title", ""))
            payload["preview"] = first[:120]
        sealed = crypto.push_seal(crypto.b64d(device.push_key, 32), payload)
        body = webpush.encrypt(device.push, json.dumps(sealed).encode())
        urgency = "high" if item.get("t") == "approval" else "normal"
        with contextlib.suppress(ConnectionError, ValueError):
            await self.send_frame(Push(endpoint=device.push["endpoint"], body=b64(body), ttl=86_400, urgency=urgency))

    # ---- frames from the gateway

    async def on_e2e(self, frame: E2E) -> None:
        found = self.accounts.by_device(frame.dev)
        if found is None:
            log.info("dropped a message from a device not on this computer's list")
            return
        account, device = found
        try:
            ratchet = crypto.Ratchet.from_dict(device.ratchet)
            message = crypto.decrypt_json(ratchet, frame.box)
        except (crypto.CryptoError, KeyError, TypeError, ValueError):
            log.info("dropped a message that didn't decrypt")
            return
        device.ratchet = ratchet.to_dict()
        device.last_seen = int(time.time())
        account.save_device(device)  # saved after accepting it
        self.online.add(device.dev)
        self._in_order(account, self._handle(account, device, message))

    def _in_order(self, account: Account, work) -> None:
        """Handle a device's message without holding up the gateway's frames: decrypted in order above,
        then handled in its own task, after the account's earlier messages, so each person's stay in order and one
        slow handler (a card answered while a background check stops) never stalls anyone else's."""
        before = self._lanes.get(account.id)

        async def run() -> None:
            if before is not None:
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    await before
            await work

        lane = self._lanes[account.id] = asyncio.create_task(run())
        self._tasks.add(lane)
        lane.add_done_callback(self._tasks.discard)

    async def _handle(self, account: Account, device: Device, message: dict) -> None:
        try:
            await self._dispatch(account, device, message)
        except Exception:
            logs.failed(log, "handling a device message failed")

    async def on_device_status(self, frame: DeviceStatus) -> None:
        if frame.online:
            self.online.add(frame.dev)
            found = self.accounts.by_device(frame.dev)
            if found and found[1].certificate and needs_renewal(found[1].certificate):
                task = asyncio.create_task(self._renew(*found))  # waits for a frame from this same connection
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
        else:
            self.online.discard(frame.dev)
            self.watching.discard(frame.dev)
            self._last_stats.pop(frame.dev, None)
            self.screens.drop(frame.dev)

    def on_cert(self, frame: CertIssued) -> None:
        waiter = self._cert_waiters.pop(frame.id, None)
        if waiter and not waiter.done():
            waiter.set_result(frame.cert)

    def on_cert_refused(self, request_id: str) -> None:
        waiter = self._cert_waiters.pop(request_id, None)
        if waiter and not waiter.done():
            waiter.set_exception(CertRefused())

    def on_disconnect(self) -> None:
        self.online.clear()
        self.watching.clear()
        self._last_stats.clear()
        self.screens.drop_all()

    # ---- what devices ask for

    async def version_changed(self) -> None:
        """The gateway said its version. Entering wrong-version mode stops what runs and tells the
        devices connected now; leaving it needs nothing: the next message is served, and the app asks again."""
        mode = self.wrong_version()
        now = (mode["computer"], mode["gateway"]) if mode else None
        before, self._wrong = self._wrong, now
        if now == before:
            return
        if mode is None:
            log.info("this computer and its gateway are on the same release again: serving")
            return
        log.warning(
            "wrong-version mode: computer on release %d, gateway on release %d; serving nothing until they match",
            *now,
        )
        self.watching.clear()
        self._last_stats.clear()
        self.screens.drop_all()
        if self.agent is not None:
            await self.agent.halt_all(messages.WRONG_VERSION)
        for account in self.accounts.all():
            await self.to_devices(account, {"t": "error", "code": "wrong_version", **mode})

    async def _dispatch(self, account: Account, device: Device, msg: dict) -> None:
        handler = HANDLERS.get(msg.get("t"))  # type: ignore[arg-type]
        req = Request(account, device, msg, lambda m: self._send(account, device, m))
        if msg.get("t") not in SERVED_IN_WRONG_VERSION and (mode := self.wrong_version()) is not None:
            await req.reply({"t": "error", "code": "wrong_version", **mode})
            return
        if handler is None:
            await req.reply({"t": "error", "code": "unknown_type"})
            return
        await handler(self, req)

    async def _hello(self, r: Request) -> None:
        # No welcome message: the app says what sha is while there are no topics.
        name = clean_text(r.msg.get("name"), 60)
        if name:
            r.device.name = name.strip() or r.device.name
        if "push" in r.msg:
            r.device.push = r.msg["push"] if webpush.valid_subscription(r.msg["push"]) else None
        r.account.save_device(r.device)

    async def _say(self, r: Request) -> None:
        text = clean_text(r.msg.get("text"), MAX_TEXT) or ""
        cid = clean_text(r.msg.get("cid"), 64) or ""
        image = photo(r.msg.get("image"))
        if r.msg.get("image") is not None and image is None:
            await r.reply({"t": "error", "code": "bad_image"})
            return
        if not text.strip() and image is None:
            return
        if cid and (sent := r.account.echo(cid)) is not None:
            await r.reply({**sent, "item": True})
            return
        reply = r.msg.get("reply") is True
        voice_page = reply or r.msg.get("typed") is True
        if topics.is_voice(r.account, r.msg.get("topic")) and (image is not None or not voice_page):
            await r.reply({"t": "error", "code": "voice_topic"})
            return
        # The topic open in the app, or a new one when every topic was collapsed.
        topic = topics.route(r.account, r.msg.get("topic"), first=r.account.seq + 1)
        echo = {"t": "msg", "role": "me", "text": text, "cid": cid, "topic": topic}
        if image is not None:
            echo["image"] = image.to_dict()
        echo = await self.publish(r.account, echo)
        if self.agent is not None:
            await self.agent.inbound(r.account, text, image, topic, echo["seq"], reply, r.device.dev if reply else "")

    async def _audio_ready(self, r: Request) -> bool:
        ready = self.speech is not None and self.models is not None and await self.models.extra_ready("audio")
        if not ready:
            await r.reply({"t": "error", "code": "audio_off"})
        return ready

    async def _voice_ready(self) -> dict:
        ready = self.speech is not None and self.models is not None and await self.models.extra_ready("audio")
        return {"t": "voice", "ready": ready, "languages": list(VOICES), "hears": list(HEARD_LANGUAGES)}

    async def voice_changed(self) -> None:
        """The Audio Model became ready, or stopped being: each device shows or hides the way into the voice page."""
        await self.to_household(await self._voice_ready())

    async def _voice(self, r: Request) -> None:
        """The voice page opened: whether sha can hear and speak, and the person's voice topic."""
        await r.reply({**await self._voice_ready(), "topic": topics.voice(r.account)})

    async def _listen(self, r: Request) -> None:
        """The person tapped to talk: what they say comes in `audio` messages, and each new text goes back."""
        given = clean_text(r.msg.get("id"), 64)
        if not given:
            await r.reply({"t": "error", "code": "bad_audio"})
        elif (held := self.hearing.get(r.account.id)) is not None and held.device != r.device.dev:
            await r.reply({"t": "error", "code": "audio_busy"})
        elif await self._audio_ready(r):
            self._quiet(r.device)
            if held is not None:
                held.end(dropped=True)
            said = Utterance(
                given, r.device.dev, silence_of(r.msg.get("silence")), locked_language(r.msg.get("language"))
            )
            self.hearing[r.account.id] = said
            self._spawn(self._hear(r, said))

    async def _hear(self, r: Request, said: Utterance) -> None:
        async def partial(text: str) -> None:
            await r.reply({"t": "heard", "id": said.id, "text": text})

        try:
            heard = await said.heard(self.speech, partial)
        except (httpx.HTTPError, ValueError):
            await r.reply({"t": "heard", "id": said.id, "text": "", "final": True, "why": "failed"})
            return
        finally:
            if self.hearing.get(r.account.id) is said:
                del self.hearing[r.account.id]
        if said.dropped and not said.stalled:
            return
        text = neutralise(heard.text)[:MAX_TEXT]
        if not text:
            why = "failed" if said.stalled else "empty"
            await r.reply({"t": "heard", "id": said.id, "text": "", "final": True, "why": why})
            return
        topic = topics.voice(r.account)
        echo = await self.publish(
            r.account, {"t": "msg", "role": "me", "text": text, "cid": said.id, "topic": topic, "voice": True}
        )
        await r.reply({"t": "heard", "id": said.id, "text": text, "final": True, "seq": echo["seq"], "topic": topic})
        if self.agent is not None:
            await self.agent.inbound(r.account, text, None, topic, echo["seq"], device=r.device.dev)

    async def _audio(self, r: Request) -> None:
        said = self.hearing.get(r.account.id)
        if said is None or said.id != r.msg.get("id") or said.ended:
            return
        try:
            pcm = base64.b64decode(r.msg.get("pcm") or "", validate=True)
        except (binascii.Error, ValueError, TypeError):
            pcm = b""
        if not said.add(r.msg.get("n"), pcm):
            said.end(dropped=True)
            await r.reply({"t": "error", "code": "bad_audio"})

    async def _listen_end(self, r: Request) -> None:
        said = self.hearing.get(r.account.id)
        if said is not None and said.id == r.msg.get("id"):
            said.end(dropped=r.msg["t"] == "listen_cancel")

    def _quiet(self, device: Device) -> None:
        if (task := self.saying.pop(device.dev, None)) is not None:
            task.cancel()

    async def _speak(self, r: Request) -> None:
        """Read one of sha's messages aloud to this device: its own account's, by its number. An answer of a voice
        topic has its voice part (`say`), and only that is read."""
        seq = r.msg.get("seq")
        whole = isinstance(seq, int) and not isinstance(seq, bool)
        found = r.account.items(r.account.item_numbers(after=seq - 1, before=seq + 1)) if whole else []
        if not found or found[0].get("t") != "msg" or found[0].get("role") != "sha":
            await r.reply({"t": "error", "code": "bad_value"})
        elif await self._audio_ready(r):
            self._quiet(r.device)
            task = self.saying[r.device.dev] = asyncio.create_task(
                self._read_aloud(
                    r, seq, str(found[0].get("say", found[0].get("text")) or ""), locked_language(r.msg.get("language"))
                )
            )
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def _read_aloud(self, r: Request, seq: int, text: str, locked: str | None) -> None:
        language, voice = self.speech.voice_of(r.account.id, text, locked)
        n, end, began, first = 0, {}, time.monotonic(), 0.0
        try:
            if voice is None:
                end = {"why": "no_voice", "lang": language}
            else:
                async for rate, pcm in self.speech.say(text, voice):
                    first = first or time.monotonic() - began
                    await r.reply({"t": "speech", "seq": seq, "n": n, "rate": rate, "pcm": b64(pcm)})
                    n += 1
        except (httpx.HTTPError, ValueError, EOFError, wave.Error):
            end = {"why": "failed"}
        log.info(
            "read an answer in %s with %s: %d pieces, the first after %.2f s, all after %.2f s",
            language,
            voice,
            n,
            first,
            time.monotonic() - began,
        )
        await r.reply({"t": "speech", "seq": seq, "n": n, "last": True, **end})

    async def _speak_stop(self, r: Request) -> None:
        self._quiet(r.device)

    async def _approval_reply(self, r: Request) -> None:
        decision = r.msg.get("decision")
        approval_id = clean_text(r.msg.get("id"), 32)
        if decision not in (APPROVE, ALWAYS, DECLINE, *injection.CHOICES) or not approval_id or self.agent is None:
            return
        await self.agent.approval_reply(r.account, approval_id, decision)

    async def _stats_watch(self, r: Request) -> None:
        """The app is on screen (`on`) or not: live diagnostics go only to a device showing it."""
        if r.msg.get("on") is True:
            self.watching.add(r.device.dev)
            self._last_stats.pop(r.device.dev, None)  # the next reading goes, changed or not
        else:
            self.watching.discard(r.device.dev)

    async def _browser_view(self, r: Request) -> None:
        """The Browser panel opened (`on`) or closed on this device: the account's own browser only."""
        tab = r.msg.get("tab")
        if tab is not None and (isinstance(tab, bool) or not isinstance(tab, int)):
            await r.reply({"t": "error", "code": "bad_tab"})
        elif isinstance(on := r.msg.get("on"), bool):
            await self.screens.view(r.account, r.device, on, tab)

    async def _browser_input(self, r: Request) -> None:
        """The panel drew image `ack`, and the person's input `ev` for tab `tab`."""
        self.screens.ack(r.account, r.device, r.msg.get("ack"))
        tab = r.msg.get("tab")
        if tab is not None and (isinstance(tab, bool) or not isinstance(tab, int)):
            await r.reply({"t": "error", "code": "bad_tab"})
        elif "ev" in r.msg:
            self.screens.input(r.account, r.device, r.msg.get("ev"), tab)

    async def _stop(self, r: Request) -> None:
        """Stop, in the message box or the strip: the run of that topic only, never another's."""
        if self.agent is None:
            return
        topic = r.msg.get("topic")  # the topic Stop was pressed in
        if isinstance(topic, int) and not isinstance(topic, bool) and topic > 0:
            await self.agent.stop_topic(r.account, topic)
            return
        for n in list(self.agent.session(r.account).runs):
            await self.agent.stop_topic(r.account, n)

    async def _compress(self, r: Request) -> None:
        """Compress, in the message box of a full topic: the box's text says what to keep."""
        topic, text = r.msg.get("topic"), (clean_text(r.msg.get("text"), MAX_TEXT) or "").strip()
        if self.agent is None or isinstance(topic, bool) or not isinstance(topic, int):
            return
        if topics.get(r.account, topic) is None:
            await r.reply({"t": "error", "code": "bad_value"})
        elif why := await self.agent.compress(r.account, topic, text):
            await r.reply(compress_failed(topic, text, why))

    async def _sync(self, r: Request) -> None:
        after = r.msg.get("after")
        after = after if isinstance(after, int) and after >= 0 else 0
        since = time.time() - self.history_days * 86400 if after == 0 else 0
        days = r.msg.get("days")
        if after == 0 and isinstance(days, int) and 0 <= days < self.history_days:
            since = time.time() - days * 86400
        before = r.msg.get("before") if after == 0 else None
        before = before if isinstance(before, int) and before > 0 else None
        window = r.account.item_numbers(after=after, before=before, since=since)
        start = r.account.history_start()
        # Every topic's title and state, whatever the device keeps: a topic scheduled long ago still shows its strip
        # and its state icon.
        known = fit_topics([topics.for_app(r.account, e) for e in topics.all_topics(r.account)])
        page = {
            "t": "sync",
            "last": r.account.seq,
            "start": start,
            "queued": self.agent.waiting_seqs(r.account) if self.agent is not None else [],
            **({"release": RELEASE_NUMBER} if RELEASE_NUMBER is not None else {}),
            # The gateway takes problem reports: the app shows Feedback. Absent: it hides it.
            **({"reports": True} if REPORTS_ON in self.gateway_features else {}),
        }
        reply = {
            **page,
            "topics": known,
            # Each topic's latest model call: the context bar of a task running now
            "context": self.live.of(r.account, {t["topic"] for t in known}),
            **({"usage": await self.agent.usage(r.account, {t["topic"] for t in known})} if self.agent else {}),
        }
        if after == 0:
            items = fit(r.account.items(window[-SYNC_LIMIT:]), REPLY_BYTES - sent_bytes(reply))
            # The first sync fills the window in pages: `more` while older items of it were left out.
            more = bool(items) and len(items) < len(window)
            await r.reply({**reply, "items": items, **({"more": True} if more else {})})
        else:
            await self._catch_up(r, window, reply, page)
        for alert in list(r.device.alerts):  # again on every connect until closed
            await r.reply({"t": "alert", **alert})
        if before is None:
            await r.reply(await self._voice_ready())

    async def _catch_up(self, r: Request, window: list[int], reply: dict, page: dict) -> None:
        self.catching_up.add(r.device.dev)
        try:
            while True:
                items = oldest_that_fit(r.account.items(window[:SYNC_PAGE]), SYNC_PAGE_BYTES)
                await r.reply({**reply, "items": fit(items, REPLY_BYTES - sent_bytes(reply))})
                window = r.account.item_numbers(after=items[-1]["seq"]) if items else []
                if not window:
                    return
                reply = page
        finally:
            self.catching_up.discard(r.device.dev)

    async def _history(self, r: Request) -> None:
        before, limit = r.msg.get("before"), r.msg.get("limit")
        if not isinstance(before, int) or before < 1:
            return
        limit = limit if isinstance(limit, int) and 1 <= limit <= HISTORY_LIMIT else HISTORY_LIMIT
        topic = r.msg.get("topic")
        if topic is not None and (type(topic) is not int or topic < 1):
            return
        window = r.account.item_numbers(before=before, topic=topic)
        items = fit(r.account.items(window[-limit:]))
        more = topic is not None and bool(items) and len(items) < len(window)
        await r.reply(
            {"t": "history", "items": items, **({"topic": topic} if topic else {}), **({"more": True} if more else {})}
        )

    async def _history_settings(self, r: Request) -> None:
        await r.reply({"t": "history_settings", "days": r.account.history_days})

    async def _history_settings_set(self, r: Request) -> None:
        days = r.msg.get("days")
        if days not in HISTORY_DAYS:
            await r.reply({"t": "error", "code": "bad_value"})
            return
        r.account.history_days = days
        r.account.save()
        await self.to_devices(r.account, {"t": "history_settings", "days": days})
        if r.account.prune_history():
            await self.history_changed(r.account)

    async def _history_clear(self, r: Request) -> None:
        if self.agent is not None:
            await self.agent.clear(r.account)
        r.account.clear_history()
        self.live.forget(r.account)
        log.info("history cleared for an account")
        await self.history_changed(r.account)

    async def _model(self, r: Request) -> None:
        if self.models is None:
            await r.reply({"t": "error", "code": "unknown_type"})
            return
        await r.reply(await self.models.listing())

    async def _model_option(self, r: Request) -> None:
        if self.models is None:
            await r.reply({"t": "error", "code": "unknown_type"})
            return
        key = r.msg["t"].removeprefix("model_")
        if not self.models.choose(key, clean_text(r.msg.get(key), 8) or ""):
            await r.reply({"t": "error", "code": f"bad_{key}"})
            return
        if self.models.want:
            self._spawn(self.change_options(r.account))
            await asyncio.sleep(0)
        await self.to_household(await self.models.listing())

    async def _model_extra(self, r: Request) -> None:
        if self.models is None:
            await r.reply({"t": "error", "code": "unknown_type"})
            return
        if not self.models.choose_extra(r.msg.get("id"), r.msg.get("on")):
            await r.reply({"t": "error", "code": "bad_extra"})
            return
        if self.models.extra_want:
            self._spawn(self.change_extras(r.account))
            await asyncio.sleep(0)
        await self.to_household(await self.models.listing())

    async def change_extras(self, account) -> None:
        changed = await self.models.change_extras()
        for key, on in changed:
            account.audit({"model_extra": key, "on": on, "via": "settings"})
        await self.voice_changed()
        if changed:
            self._spawn(self.settle())
        await self.to_household(await self.models.listing())

    async def change_options(self, account) -> None:
        if changed := await self.models.change_options():
            if account is not None:
                for key in changed:
                    account.audit({f"{key}_set": self.models.options[key], "via": "settings"})
            self._spawn(self.settle())
        await self.to_household(await self.models.listing())

    async def _model_cache(self, r: Request) -> None:
        if self.models is None:
            await r.reply({"t": "error", "code": "unknown_type"})
            return
        if not self.models.choose_cache(r.msg.get("cache")):
            await r.reply({"t": "error", "code": "bad_cache"})
            return
        if self.models.cache_want is not None:
            self._spawn(self.change_cache(r.account))
            await asyncio.sleep(0)
        await self.to_household(await self.models.listing())

    async def change_cache(self, account) -> None:
        if (mib := await self.models.change_cache()) is not None:
            if account is not None:
                account.audit({"cache_set": mib, "via": "settings"})
            self._spawn(self.settle())
        await self.to_household(await self.models.listing())

    async def settle(self, load: bool = False) -> None:
        if load or not self.models.needed():
            await self.models.follow()
        if self.agent is not None:
            await self.agent.warm()

    async def _model_remote(self, r: Request) -> None:
        backends = getattr(self.models, "backends", None)
        if backends is None:
            await r.reply({"t": "error", "code": "unknown_type"})
            return
        provider, key = clean_text(r.msg.get("provider"), 32) or "", r.msg.get("key")
        if provider not in remote.PROVIDERS or not isinstance(key, str) or len(key) > remote.KEY_CHARS:
            await r.reply({"t": "error", "code": "bad_key"})
            return
        await backends.set_key(provider, key.strip())
        r.account.audit({"provider_key": provider, "set": bool(key.strip()), "via": "settings"})
        await self.to_household(await self.models.listing(fresh=False))

    async def _model_spend_cap(self, r: Request) -> None:
        backends = getattr(self.models, "backends", None)
        if backends is None:
            await r.reply({"t": "error", "code": "unknown_type"})
            return
        period, cap = r.msg.get("period"), r.msg.get("cap")
        if not backends.spend.set_cap(period, cap):
            await r.reply({"t": "error", "code": "bad_cap"})
            return
        r.account.audit({"spend_cap": period, "cap": cap, "via": "settings"})
        await self.to_household(await self.models.listing(fresh=False))

    async def _model_download(self, r: Request) -> None:
        """Settings → Model → Download: anyone in the household may start one; one at a time. Its
        progress goes to every connected device with the `model` listing; the model in use never changes."""
        downloads = self.models.downloads if self.models is not None else None
        if downloads is None:
            await r.reply({"t": "error", "code": "unknown_type"})
            return
        if r.msg.get("t") == "model_download":
            model = clean_text(r.msg.get("model"), 64) or ""
            if code := "bad_model" if model != READER else await downloads.start(model):
                await r.reply({"t": "error", "code": code})
                return
            r.account.audit({"model_download": model, "via": "settings"})
        elif model := await downloads.cancel():
            r.account.audit({"model_download_cancel": model, "via": "settings"})
            return  # cancel sent the listing
        await self.to_household(await self.models.listing(fresh=False))

    async def download_progress(self) -> None:
        """The download moved on, finished or failed (downloads.Downloads): every connected device hears."""
        if self.models is not None:
            await self.to_household(await self.models.listing(fresh=False))

    async def to_household(self, message: dict) -> None:
        """To every connected device of everyone in the household (the model is the household's)."""
        for account in self.accounts.all():
            await self.to_devices(account, message)

    async def _trace(self, r: Request) -> None:
        """A run's full record: what the model wrote, thought and called, with times."""
        seq = r.msg.get("seq")
        if isinstance(seq, int) and seq > 0:
            records = await r.account.read_transcript(r.account.shown_topics(seq))
            await r.reply({"t": "trace", "seq": seq, "events": await asyncio.to_thread(trace, records, seq)})

    async def _full_result(self, r: Request) -> None:
        topic, result_id, at = r.msg.get("topic"), r.msg.get("id"), r.msg.get("at", 0)
        valid = (
            isinstance(topic, int)
            and not isinstance(topic, bool)
            and topic > 0
            and isinstance(result_id, str)
            and FULL_RESULT_ID.match(result_id)
            and isinstance(at, int)
            and not isinstance(at, bool)
            and at >= 0
        )
        if not valid:
            await r.reply({"t": "error", "code": "bad_value"})
            return
        reply = {"t": "full_result", "topic": topic, "id": result_id, "at": at}
        text = r.account.full_result(topic, result_id)
        if text is None:
            await r.reply({**reply, "missing": True})
            return
        part = text[at : at + FULL_RESULT_PART_CHARS]
        end = at + len(part)
        await r.reply({**reply, "text": part, "chars": len(text), **({"next": end} if end < len(text) else {})})

    async def _rules(self, r: Request) -> None:
        """The Prompt pane, opened: the person's texts."""
        await r.reply(texts_frame(r.account))

    async def _prompt(self, r: Request) -> None:
        """The Prompt pane's view of what the model receives: each agent's parts in order, each labelled."""
        if self.agent is not None:
            await r.reply({"t": "prompt", "agents": self.agent.preview(r.account)})

    async def _knowledge(self, r: Request) -> None:
        """The Memory pane, opened: the knowledge database's entries."""
        await r.reply(knowledge_list(r.account))

    async def _knowledge_clear(self, r: Request) -> None:
        """The Memory pane's Clear: every entry goes; each device gets the empty list (knowledge.WATCHERS)."""
        knowledge.clear(r.account)

    async def _rules_set(self, r: Request) -> None:
        """The person's texts, each optional, so one sent leaves the others as they are; null is back to its
        default. Kept on this computer, for their next run. Over the limit is refused, never cut, and then none
        changes. Each of their devices gets all."""
        sent = {k: r.msg[k] for k in TEXTS if k in r.msg}
        clean = {k: v if v is None else clean_rules(v) for k, v in sent.items()}
        if any(clean[k] is None for k, v in sent.items() if v is not None):
            await r.reply({"t": "error", "code": "bad_value"})
            return
        r.account.set_texts(clean)
        await self.to_devices(r.account, texts_frame(r.account))

    async def _topic(self, r: Request) -> None:
        """A topic's strip: Run now, Edit its schedule, Stop; and Delete topic. The
        person's own actions, so no card; the topic's new `topic` item goes to every device."""
        n, t = r.msg.get("topic"), r.msg.get("t")
        if not isinstance(n, int) or isinstance(n, bool) or n <= 0:
            await r.reply({"t": "error", "code": "bad_value"})
            return
        if t == "topic_stop" and actions.stop_topic(r.account, n, via="topic"):
            return
        if t == "topic_delete":
            # A run in that topic stops first; then it goes, and every device drops it (a `topic` item "deleted").
            if self.agent is not None:
                await self.agent.drop_waiting(r.account, n)
                await self.agent.stop(r.account, n, quiet=True)
            if actions.delete_topic(r.account, n, via="topic"):
                self.live.forget(r.account, n)
                await self.publish(r.account, {"t": "topic", "topic": n, "title": "", "state": "deleted", "last": 0})
                return
        if t == "topic_edit":
            changes = {k: r.msg[k] for k in background.EDITABLE if k in r.msg}
            for k in ("title", "prompt", "done_when", "when"):
                if k in changes:
                    changes[k] = clean_text(changes[k], crypto.MAX_BOX) or ""
            if not actions.edit_topic(r.account, n, changes, via="topic"):
                return
            await r.reply({"t": "error", "code": "bad_value"})
            return
        if t == "topic_run" and actions.run_topic_now(r.account, n, via="topic"):
            if self.background is not None:
                self._spawn(self.background.tick())  # now, not at the next 30-second look
            return
        await r.reply({"t": "error", "code": "bad_value"})

    async def _topic_mark(self, r: Request) -> None:
        n, marked = r.msg.get("topic"), r.msg.get("marked")
        valid = isinstance(n, int) and not isinstance(n, bool) and n > 0 and isinstance(marked, bool)
        if not (valid and actions.mark_topic(r.account, n, marked, via="topic")):
            await r.reply({"t": "error", "code": "bad_value"})

    async def _browser(self, r: Request) -> None:
        """Security → Browser: what it remembers."""
        t, site = r.msg.get("t"), clean_text(r.msg.get("site"), 255) or ""
        browser = self.agent.browser_actions if self.agent is not None else None
        if t == "browser_forget" and site and browser is not None:
            await browser.forget_site(r.account, site, via="settings")
        elif t == "browser_clear" and browser is not None:
            await browser.clear(r.account, via="settings")
        await r.reply({"t": "browser", "sites": await browser.listing(r.account) if browser is not None else []})

    async def _search(self, r: Request) -> None:
        """The topic filter: the topics whose whole history has the phrase, with how many
        items match in each. `id` comes back so the app keeps only the answer to what's typed now."""
        q = clean_text(r.msg.get("q"), search.MAX_QUERY) or ""
        rid = r.msg.get("id") if isinstance(r.msg.get("id"), int) else 0
        await r.reply({"t": "search", "id": rid, "q": q, "topics": search.matches(r.account, q)})

    async def _security(self, r: Request) -> None:
        """Security: where sha's cards went, the most asked first, each with its trust. The person's
        own choice, so no card."""
        if r.msg.get("t") == "security_set":
            dest, level = r.msg.get("dest"), r.msg.get("level")
            ok = isinstance(dest, str) and isinstance(level, str)
            if ok and actions.set_trust(r.account, dest, level, via="security"):
                return await self._security_changed(r, dest, level)  # every device gets the list too
            return await r.reply({"t": "error", "code": "bad_value"})
        switch = str(r.msg.get("t")).removeprefix("security_")
        if switch in trust.SWITCHES:
            on = r.msg.get("on")
            if isinstance(on, bool):
                if trust.switches(r.account)[switch] != on:
                    actions.set_switch(r.account, switch, on, via="security")
                    await self._security_changed(r, switch, "on" if on else "off")
                return  # every device gets the list (security_changed)
            return await r.reply({"t": "error", "code": "bad_value"})
        if r.msg.get("t") == "security_link":  # "Same person as…"; `to` "" undoes it
            dest, to = r.msg.get("dest"), r.msg.get("to")
            ok = isinstance(dest, str) and isinstance(to, str)
            if ok and actions.link_person(r.account, dest, to, via="security"):
                return await self._security_changed(r, dest, f"same as {to}" if to else "no longer the same")
            return await r.reply({"t": "error", "code": "bad_value"})
        if r.msg.get("t") == "security_blacklist":
            address, on = r.msg.get("address"), r.msg.get("on")
            ok = isinstance(address, str) and isinstance(on, bool)
            entry = (blacklist.typed(address) if on else address) if ok else ""
            if why := actions.set_blacklisted(r.account, entry, on, via="security") if entry else blacklist.BAD:
                return await r.reply({"t": "error", "code": why})
            await self._security_changed(r, "blacklist", f"{entry} {'added' if on else 'removed'}")
        if r.msg.get("t") == "security_lan":
            address, on = r.msg.get("address"), r.msg.get("on")
            ok = isinstance(address, str) and isinstance(on, bool) and len(address) <= lan.MAX_ENTRY
            if why := await actions.set_lan(r.account, address, on, via="security") if ok else lan.BAD:
                return await r.reply({"t": "error", "code": why})
            await self._security_changed(r, "lan", f"{address} {'added' if on else 'removed'}")
        await r.reply(security_list(r.account))

    async def _seen(self, r: Request) -> None:
        """The person saw a topic up to an item on this device: kept with the topic, and every
        device of theirs gets it, so a topic read on the phone has no dot on the desktop."""
        n, seq = r.msg.get("topic"), r.msg.get("seq")
        if not all(isinstance(v, int) and not isinstance(v, bool) and v > 0 for v in (n, seq)):
            return
        seen = topics.see(r.account, n, min(seq, r.account.seq))
        if seen is not None:
            await self.to_devices(r.account, {"t": "seen", "topic": n, "seq": seen})

    async def _connections(self, r: Request) -> None:
        """Settings → Accounts: what this person connected sha to. Addresses only, never a token."""
        if r.msg.get("t") == "email_disconnect":
            await actions.disconnect_email(r.account, clean_text(r.msg.get("email"), 320) or "", via="settings")
        given = [{"email": c["email"], "services": google.services(c)} for c in google.connections(r.account)]
        await r.reply({"t": "connections", "accounts": given})  # what each was given

    async def _connect(self, r: Request) -> None:
        """Settings → Accounts → Add: a Google sign-in for this person's own
        account. The app gets the sign-in link, then the address; never a token. Errors: `{"t": "connect",
        "error": code}` (tools/google_connect.py)."""
        try:
            if r.msg.get("t") == "connect_start":
                services = r.msg.get("services")
                if not isinstance(services, list) or not all(isinstance(s, str) for s in services):
                    raise google_connect.SignInError("bad_services")
                client = r.account.vault.read_json(google.client_file(r.account.vault), None)
                flow = google_connect.begin(client, services)
                self.signins.put(r.account.id, flow)
                await r.reply({"t": "connect", "url": flow.url})
                return
            redirect = clean_text(r.msg.get("redirect"), 4000) or ""
            signed = await self.signins.finish(r.account.id, redirect)
        except google_connect.SignInError as e:
            await r.reply({"t": "connect", "error": e.code})
            return
        actions.connect_email(r.account, signed.email, signed.refresh_token, signed.scopes, via="settings")
        await r.reply({"t": "connect", "email": signed.email})
        await self._connections(r)

    async def _devices(self, r: Request) -> None:
        await r.reply({"t": "devices", "items": self._device_list(r.account, r.device)})

    async def _revoke_device(self, r: Request) -> None:
        dev = r.msg.get("device")
        if not isinstance(dev, str) or dev not in r.account.devices:
            return
        name = r.account.devices[dev].name
        await self.revoke(r.account, dev)
        await self._alert(r.account, "device_revoked", but=r.device.dev, by=r.device.name, name=name)
        if dev != r.device.dev:  # a device that revoked itself gets no answer
            await self._devices(r)

    async def _report_preview(self, r: Request) -> None:
        note = clean_text(r.msg.get("note"), reports.MAX_NOTE) or ""
        app = clean_text(r.msg.get("app"), 20) or ""
        versions = reports.versions(app, __version__, self.models.current if self.models else "")
        count = reports.parse_count(r.msg.get("count"))
        records = await r.account.read_transcript(
            r.account.shown_topics(kinds=reports.SHOWN, last=max(1, min(reports.MAX_COUNT, count)))
        )
        draft = reports.build(records, count, note, r.msg.get("details") is True, versions)
        self.drafts[r.account.id] = draft
        await r.reply({"t": "report_draft", "id": draft.id, "text": draft.text})

    async def _report_send(self, r: Request) -> None:
        draft = self.drafts.get(r.account.id)
        if draft is None or draft.id != r.msg.get("id") or draft.expires < time.time():
            sent_id = clean_text(r.msg.get("id"), 32) or ""
            await r.reply({"t": "report_sent", "id": sent_id, "ok": False, "code": "expired"})
            return
        del self.drafts[r.account.id]
        if "report" not in self.gateway_features:  # an older or self-hosted gateway without reports
            await r.reply({"t": "report_sent", "id": draft.id, "ok": False, "code": "reports_off"})
            return
        self._spawn(self._send_report(r.account, r.device, draft))

    async def _send_report(self, account: Account, device: Device, draft: reports.Draft) -> None:
        """To the gateway, which opens a private issue and keeps nothing."""
        fut = asyncio.get_running_loop().create_future()
        self._report_waiters[draft.id] = fut
        try:
            await self.send_frame(Report(id=draft.id, title=draft.title, body=draft.text))
            result: ReportResult = await asyncio.wait_for(fut, 30)
            ok, code = result.ok, result.code
        except (ConnectionError, TimeoutError):
            ok, code = False, "gateway_unreachable"
        finally:
            self._report_waiters.pop(draft.id, None)
        log.info("problem report %s", "sent" if ok else f"not sent ({code})")
        out = {"t": "report_sent", "id": draft.id, "ok": ok}
        await self._send(account, device, out if ok else {**out, "code": code})

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def on_report_result(self, frame: ReportResult) -> None:
        fut = self._report_waiters.get(frame.id)
        if fut is not None and not fut.done():
            fut.set_result(frame)

    def _device_list(self, account: Account, current: Device) -> list[dict]:
        return [
            {"id": d.dev, "name": d.name, "created": d.created, "last_seen": d.last_seen, "this": d.dev == current.dev}
            for d in account.devices.values()
        ]

    async def revoke(self, account: Account, dev: str) -> None:
        device = account.devices.get(dev)
        if device is not None and self.is_online(device):
            await self._send(account, device, {"t": "revoked"})
        self.accounts.remove_device(account, dev)
        self.online.discard(dev)
        self.screens.drop(dev)
        with contextlib.suppress(ConnectionError):
            await self.send_frame(Revoke(dev=dev))

    # ---- pairing

    def pairing_link(self, code: str, state: PairingState, account: Account, pin: str) -> str:
        data = {
            "v": 1,
            "gw": self.device_url,
            "pin": pin,
            "fp": crypto.b64url(self.identity.fingerprint()),
            "code": code,
            "psk": crypto.b64url(state.offer.psk),
            "name": account.name,
            "home": self.household,
        }
        return f"{self.app_url}/#pair=" + crypto.b64url(json.dumps(data, separators=(",", ":")).encode())

    def new_pairing(self, code: str, account: Account) -> PairingState:
        now = time.monotonic()
        self.pairings = {c: s for c, s in self.pairings.items() if s.expires > now}
        state = PairingState(
            account.id, crypto.PairingOffer.new(), now + PAIR_LIFETIME, asyncio.get_running_loop().create_future()
        )
        self.pairings[code] = state
        return state

    async def on_pair(self, frame: Pair) -> None:
        state = self.pairings.get(frame.code)
        if state is None or state.expires <= time.monotonic():
            return
        account = self.accounts.get(state.account_id)
        if account is None:
            return
        kind = frame.body.get("t")
        if kind == "hello":
            body = {"t": "bundle", **crypto.computer_bundle(self.identity, state.offer)}
            await self.send_frame(Pair(code=frame.code, body=body))
        elif kind == "finish":
            try:
                paired = crypto.computer_finish(self.identity, state.offer, frame.body)
            except crypto.CryptoError:
                log.warning("a pairing attempt failed its proof; ignored, the code stays open")
                return
            self.pairings.pop(frame.code, None)  # one device per code
            if "sig" not in frame.body:
                log.warning("a device finished pairing without signing it (an older app)")
            dev = crypto.b64e(paired.sigd)
            if self.accounts.by_device(dev) is not None:
                log.warning("a pairing named a device that is already paired; refused")
                await self._refuse_pairing(frame.code, state, "taken", PAIRED_ALREADY)
                return
            ad = crypto.session_ad(paired.ikd, self.identity.ik_pub)
            ratchet = crypto.Ratchet.init_computer(
                paired.keys.sk, ad, state.offer.ek_priv, state.offer.ek_pub, self.identity.kem_seed, paired.kemd
            )
            try:
                cert = await self.request_cert(dev, account.tag, code=frame.code)
            except (TimeoutError, ConnectionError, CertRefused):
                log.warning("the gateway gave no certificate for a new device; pairing refused")
                await self._refuse_pairing(frame.code, state, "cert", NO_CERT)
                return
            device = Device(
                dev=dev,
                name="New device",
                ikd=crypto.b64e(paired.ikd),
                kemd=crypto.b64e(paired.kemd),
                push_key=crypto.b64e(paired.keys.push_key),
                ratchet=ratchet.to_dict(),
                cert=cert.model_dump(),
            )
            if self.accounts.by_device(dev) is not None:
                await self._refuse_pairing(frame.code, state, "taken", PAIRED_ALREADY)
                return
            had_devices = bool(account.devices)
            self.accounts.add_device(account, device)
            body = {"t": "ok", "cert": cert.model_dump_json(), "mac": crypto.b64e(paired.keys.computer_mac())}
            await self.send_frame(Pair(code=frame.code, body=body))
            if had_devices:  # the person's other devices hear of it: whoever scanned the QR code first got in
                await self._alert(account, "device_paired", but=dev)
            if not state.done.done():
                state.done.set_result(account.label)
            log.info("a device was paired")

    async def _refuse_pairing(self, code: str, state: PairingState, reason: str, why: str) -> None:
        self.pairings.pop(code, None)
        with contextlib.suppress(ConnectionError):
            await self.send_frame(Pair(code=code, body={"t": "error", "code": reason}))
        if not state.done.done():
            state.done.set_exception(PairingRefused(why))

    async def _alert(self, account: Account, kind: str, but: str, **more) -> None:
        """A pop-up on every device of the account except `but`, kept until that device closes it.
        Not a chat item: outside the transcript, no sequence number. With `what` (changes), a pop-up of this
        kind from the same device that is still open takes them, and no second one is made."""
        for device in list(account.devices.values()):
            if device.dev == but:
                continue
            alert = {"id": secrets.token_hex(8), "kind": kind, "ts": int(time.time()), **more}
            same = lambda a: "what" in more and a.get("kind") == kind and a.get("dev") == more.get("dev")  # noqa: E731
            if (open_one := next(filter(same, device.alerts), None)) is not None:
                alert |= {"id": open_one["id"], "what": [*open_one["what"], *more["what"]][-MAX_ALERT_CHANGES:]}
            device.alerts = [*(a for a in device.alerts if a is not open_one), alert][-MAX_ALERTS:]
            if not account.save_device(device):
                continue
            if self.is_online(device):
                await self._send(account, device, {"t": "alert", **alert})
            if open_one is None and device.dev not in self.watching:
                await self._push(account, device, {"seq": account.seq})

    async def _security_changed(self, r: Request, name: str, value: str) -> None:
        change = [name[:MAX_ALERT_TEXT], value[:MAX_ALERT_TEXT]]
        await self._alert(
            r.account, "security_changed", but=r.device.dev, dev=r.device.dev, by=r.device.name, what=[change]
        )

    async def _alert_seen(self, r: Request) -> None:
        alert_id = r.msg.get("id")
        kept = [a for a in r.device.alerts if a.get("id") != alert_id]
        if len(kept) != len(r.device.alerts):
            r.device.alerts = kept
            r.account.save_device(r.device)

    async def request_cert(self, dev: str, tag: str, timeout: float = 15, code: str | None = None) -> Cert:
        request_id = secrets.token_hex(8)
        waiter = asyncio.get_running_loop().create_future()
        self._cert_waiters[request_id] = waiter
        try:
            await self.send_frame(CertRequest(id=request_id, device=dev, tag=tag, code=code))
            return await asyncio.wait_for(waiter, timeout)
        finally:
            self._cert_waiters.pop(request_id, None)

    async def _renew(self, account: Account, device: Device) -> None:
        try:
            cert = await self.request_cert(device.dev, account.tag)
        except (TimeoutError, ConnectionError, CertRefused):
            return
        device.cert = cert.model_dump()
        if account.save_device(device):
            await self._send(account, device, {"t": "cert", "cert": cert.model_dump()})


# All a device is served in wrong-version mode: its name and push address, and its account's devices,
# so one can still be revoked. Anything else, a sync too, is answered `error` `wrong_version`. Pairing and
# certificates aren't device messages: they go on.
SERVED_IN_WRONG_VERSION = frozenset({"hello", "devices_request", "revoke_device"})

# What each device message does: one handler per type, the only place the types are listed here.
HANDLERS: dict[str, Callable[[Channel, Request], Awaitable[None]]] = {
    "hello": Channel._hello,
    "say": Channel._say,
    "approval_reply": Channel._approval_reply,
    "voice_request": Channel._voice,
    "listen": Channel._listen,
    "audio": Channel._audio,
    "listen_end": Channel._listen_end,
    "listen_cancel": Channel._listen_end,
    "speak": Channel._speak,
    "speak_stop": Channel._speak_stop,
    "stop": Channel._stop,
    "sync_request": Channel._sync,
    "history_request": Channel._history,
    "history_settings_request": Channel._history_settings,
    "history_settings_set": Channel._history_settings_set,
    "history_clear": Channel._history_clear,
    "model_request": Channel._model,
    "model_slots": Channel._model_option,
    "model_cache": Channel._model_cache,
    "model_extra": Channel._model_extra,
    "model_download": Channel._model_download,
    "model_key": Channel._model_remote,
    "model_spend_cap": Channel._model_spend_cap,
    "model_download_cancel": Channel._model_download,
    "trace_request": Channel._trace,
    "full_result_request": Channel._full_result,
    "search": Channel._search,
    "rules_request": Channel._rules,
    "rules_set": Channel._rules_set,
    "knowledge_request": Channel._knowledge,
    "knowledge_clear": Channel._knowledge_clear,
    "prompt_request": Channel._prompt,
    "stats_watch": Channel._stats_watch,
    "browser_view": Channel._browser_view,
    "browser_input": Channel._browser_input,
    "topic_stop": Channel._topic,
    "topic_run": Channel._topic,
    "topic_edit": Channel._topic,
    "topic_delete": Channel._topic,
    "topic_compress": Channel._compress,
    "topic_mark": Channel._topic_mark,
    "seen": Channel._seen,
    "browser_request": Channel._browser,
    "browser_forget": Channel._browser,
    "browser_clear": Channel._browser,
    "security_request": Channel._security,
    "security_set": Channel._security,
    "security_link": Channel._security,
    "security_blacklist": Channel._security,
    "security_lan": Channel._security,
    "security_open_any": Channel._security,
    "security_message_on_approval": Channel._security,
    "security_schedule_without_card": Channel._security,
    "connections_request": Channel._connections,
    "email_disconnect": Channel._connections,
    "connect_start": Channel._connect,
    "connect_finish": Channel._connect,
    "devices_request": Channel._devices,
    "revoke_device": Channel._revoke_device,
    "report_preview": Channel._report_preview,
    "report_send": Channel._report_send,
    "alert_seen": Channel._alert_seen,
}
