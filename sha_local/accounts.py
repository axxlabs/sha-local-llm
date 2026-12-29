# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Accounts (people), their devices and their files. Nothing here is ever uploaded.

Every file is encrypted at rest through the data folder's vault.

An account is a person on this computer: a random id, a display name, a random routing tag (the gateway counts
tags for billing and learns nothing else), the transcript and the logs. Each device of the account
has its own file under `devices/` (mode 0600) with its public keys, push subscription, binding certificate and
ratchet state.
"""

from __future__ import annotations

import asyncio
import base64
import datetime as dt
import hashlib
import heapq
import json
import os
import re
import secrets
import shutil
import time
import unicodedata
import zipfile
from collections.abc import Iterable, Iterator
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import NamedTuple

from .protocol import Cert
from .search import fold, item_text
from .vault import DAMAGED, Vault

# The task running in this asyncio context: the records written while it runs carry its id, and its
# full record is named by it. A context variable, not a field on the account: only what runs inside the task
# (its tools, its messages) is tagged, never something written for the same account from elsewhere meanwhile.
TASK: ContextVar[str | None] = ContextVar("sha_task", default=None)

VERSION = 2
FULL_RESULTS = "full-results"
ITEMS = "items.jsonl"
TRANSCRIPT = "transcript"
LOGS = "logs"
# The person's texts, by the key each is kept and sent under: Personality and Writing style, in
# every topic and wakeup; Topics only (`text`); Wakeups only (`wakeups`).
TEXTS = ("personality", "style", "text", "wakeups")
# What a text is until the person saves their own; a key that isn't here starts empty.
DEFAULT_TEXTS = {
    "personality": "Be cheeky and funny.",
    "style": "Present ideas in lists.\nKeep text and paragraphs small.\nUse tables.",
}
# 2,000 characters (~600 tokens) is room for a dozen rules while every request still reads it, and a small model
# still follows a list that short.
RULES_CHARS = 2_000
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def clean_rules(value: object) -> str | None:
    """The rules as they're kept: NFC, line ends as \\n, no control characters, trimmed. None: not text, or over
    `RULES_CHARS` (refused, never cut: a cut rule could say the opposite of what was written)."""
    if not isinstance(value, str):
        return None
    text = _CONTROL.sub("", unicodedata.normalize("NFC", value).replace("\r\n", "\n").replace("\r", "\n")).strip()
    return text if len(text) <= RULES_CHARS else None


def _log_line(entry: dict) -> bytes:
    entry = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **entry}
    return json.dumps(entry, ensure_ascii=False).encode()


def epoch(stamp) -> float | None:
    """A time as written in the logs: epoch seconds, or ISO local time with or without an offset."""
    if isinstance(stamp, (int, float)):
        return float(stamp)
    try:
        return dt.datetime.fromisoformat(str(stamp)).timestamp()
    except ValueError:
        return None


def _before(stamp, cutoff: float) -> bool:
    t = epoch(stamp)
    return t is not None and t < cutoff


def _older(record: bytes, cutoff: float) -> bool:
    try:
        entry = json.loads(record)
    except json.JSONDecodeError:
        return False
    item = entry.get("item") if isinstance(entry.get("item"), dict) else {}
    return _before(item.get("ts", entry.get("ts")), cutoff)


def parsed(records: Iterable[bytes]) -> Iterator[dict]:
    for record in records:
        try:
            entry = json.loads(record)
        except json.JSONDecodeError:
            continue
        if isinstance(entry, dict):
            yield entry


def topic_of(entry: dict) -> int:
    """The topic a transcript record belongs to: a chat item's own, else the record's; 0 for none."""
    item = entry.get("item") if entry.get("kind") == "item" else None
    topic = item.get("topic") if isinstance(item, dict) and "topic" in item else entry.get("topic")
    return topic if isinstance(topic, int) and not isinstance(topic, bool) and topic > 0 else 0


def in_time_order(streams: list[Iterator[dict]]) -> list[dict]:
    if len(streams) == 1:
        return list(streams[0])
    return list(heapq.merge(*streams, key=lambda e: epoch(e.get("ts")) or 0.0))


def _starts_a_prompt(record: dict) -> bool:
    return "gist" in record or record["message"].get("role") == "user"


EXPORTED = frozenset(
    {
        "account.json",
        "rules.json",
        ITEMS,
        "audit.jsonl",
        "topics.json",
        "cards.json",
        "knowledge.json",
        "security.json",
        "blacklist.json",
        "lan.json",
    }
)
EXPORT_KEPT = 86400


def prune_exports(folder: Path, now: float | None = None) -> None:
    cutoff = (time.time() if now is None else now) - EXPORT_KEPT
    for export in folder.glob("*.zip") if folder.is_dir() else []:
        if export.stat().st_mtime < cutoff:
            export.unlink(missing_ok=True)


NAME_TAKEN = "another account has that name (see `sha accounts`)"


def account_name(name: str) -> str:
    return name.strip()[:60]


def device_file_id(dev: str) -> str:
    return hashlib.sha256(dev.encode()).hexdigest()[:20]


@dataclass
class Device:
    dev: str  # the device's Ed25519 auth key (SIGd), base64: its id everywhere
    name: str
    ikd: str
    kemd: str
    push_key: str
    ratchet: dict
    cert: dict | None = None
    push: dict | None = None  # Web Push subscription {endpoint, keys: {p256dh, auth}}
    created: int = field(default_factory=lambda: int(time.time()))
    last_seen: int = 0
    alerts: list[dict] = field(default_factory=list)  # pop-ups this device hasn't closed yet

    @property
    def certificate(self) -> Cert | None:
        return Cert.model_validate(self.cert) if self.cert else None


class Kept(NamedTuple):
    number: int
    seq: int
    ts: float
    topic: int | None
    text: str
    cid: str
    kind: str


def kept(number: int, item: dict) -> Kept:
    ts = item.get("ts")
    at = ts if isinstance(ts, int | float) else 0
    topic, cid = item.get("topic"), item.get("cid") or ""
    return Kept(number, item["seq"], at, topic, fold(item_text(item)), cid, str(item.get("t") or ""))


def shown_item(entry: dict) -> dict | None:
    item = entry.get("item") if entry.get("kind") == "item" else None
    return item if isinstance(item, dict) and isinstance(item.get("seq"), int) else None


@dataclass
class Account:
    id: str
    dir: Path
    name: str
    tag: str
    vault: Vault = field(repr=False)
    created: int = field(default_factory=lambda: int(time.time()))
    seq: int = 0
    devices: dict[str, Device] = field(default_factory=dict)
    history_days: int | None = None  # how long the computer keeps this person's history; None: forever
    saved_texts: dict[str, str] = field(default_factory=dict)  # the texts they saved, one saved empty too; rules.json
    cids: dict[str, int] = field(default_factory=dict, repr=False)
    kept_items: list[Kept] | None = field(default=None, repr=False)

    @property
    def address(self) -> str:
        """The key the agent uses for per-person state (running tasks, approvals)."""
        return self.id

    @property
    def label(self) -> str:
        return self.name or self.id[:8]

    @property
    def texts(self) -> dict[str, str]:
        """Their texts that aren't empty, by `TEXTS` key: the saved one, else its default."""
        return {k: v for k in TEXTS if (v := self.saved_texts.get(k, DEFAULT_TEXTS.get(k, "")))}

    # ---- files

    def save(self) -> None:
        self.dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.vault.write_json(
            self.dir / "account.json",
            {
                "v": VERSION,
                "id": self.id,
                "name": self.name,
                "tag": self.tag,
                "created": self.created,
                "seq": self.seq,
                **({"history_days": self.history_days} if self.history_days else {}),
            },
        )

    def set_texts(self, changed: dict[str, str | None]) -> None:
        """Keep the person's texts (already `clean_rules`), encrypted like every file here; one that isn't in
        `changed` stays as it is, None is back to its default. None saved: the file goes."""
        kept = {**self.saved_texts, **changed}
        self.saved_texts = {k: kept[k] for k in TEXTS if kept.get(k) is not None}
        path = self.dir / "rules.json"
        if self.saved_texts:
            self.vault.write_json(path, self.saved_texts)
        elif path.exists():
            path.unlink()

    def next_seq(self) -> int:
        self.seq += 1
        self.save()
        return self.seq

    def holds(self, device: Device) -> bool:
        return self.devices.get(device.dev) is device

    def add_device(self, device: Device) -> None:
        self.devices[device.dev] = device
        self.save_device(device)

    def save_device(self, device: Device) -> bool:
        if not self.holds(device):
            return False
        d = self.dir / "devices"
        d.mkdir(parents=True, exist_ok=True)
        os.chmod(d, 0o700)
        self.vault.write_json(d / f"{device_file_id(device.dev)}.json", asdict(device))
        return True

    def remove_device(self, dev: str) -> Device | None:
        device = self.devices.pop(dev, None)
        if device is not None:
            (self.dir / "devices" / f"{device_file_id(dev)}.json").unlink(missing_ok=True)
        return device

    def transcript(self, entry: dict) -> None:
        """A record, with the task and the topic it happened in (topic_search finds it by its topic)."""
        from .topics import TOPIC

        entry = {**entry, "task": task} if (task := TASK.get()) else entry
        entry = {**entry, "topic": topic} if (topic := TOPIC.get()) and "topic" not in entry else entry
        self.vault.append(self.transcript_file(topic_of(entry)), _log_line(entry))

    def transcript_file(self, topic: int) -> Path:
        return self.dir / TRANSCRIPT / f"{topic}.jsonl"

    def transcript_files(self) -> list[Path]:
        folder = self.dir / TRANSCRIPT
        return sorted(folder.glob("*.jsonl")) if folder.exists() else []

    def shown_topics(self, seq: int = 0, kinds: tuple[str, ...] = (), last: int = 0) -> set[int]:
        """The topics (0: none) of chat item `seq`, or of the `last` chat items of these kinds."""
        index = self.item_index()
        chosen = [e for e in index if e.seq == seq] if seq else [e for e in index if e.kind in kinds][-last:]
        return {e.topic if isinstance(e.topic, int) and e.topic > 0 else 0 for e in chosen}

    def transcript_records(self, topics: set[int] | None = None) -> list[dict]:
        """The records of these topics (None: all, with those of no topic), oldest first."""
        paths = self.transcript_files() if topics is None else [self.transcript_file(n) for n in sorted(topics)]
        return in_time_order([parsed(self.vault.stream(p)) for p in paths])

    async def read_transcript(self, topics: set[int] | None = None) -> list[dict]:
        """`transcript_records`, read in another thread: a long transcript holds up no other work."""
        return await asyncio.to_thread(self.transcript_records, topics)

    def echo(self, cid: str) -> dict | None:
        self.item_index()
        number = self.cids.get(cid)
        return None if number is None else next(iter(self.items([number])), None)

    def full_results_file(self, topic: int) -> Path:
        return self.dir / FULL_RESULTS / f"{topic}.jsonl"

    def full_results_files(self) -> list[Path]:
        folder = self.dir / FULL_RESULTS
        return sorted(folder.glob("*.jsonl")) if folder.exists() else []

    def keep_full_result(self, text: str, shown_chars: int) -> dict:
        from .topics import TOPIC

        topic = TOPIC.get()
        if len(text) <= shown_chars or not isinstance(topic, int) or topic <= 0:
            return {}
        result_id = secrets.token_hex(8)
        self.vault.append(self.full_results_file(topic), _log_line({"id": result_id, "text": text}))
        return {"full": {"topic": topic, "id": result_id, "chars": len(text)}}

    def full_result(self, topic: int, result_id: str) -> str | None:
        path = self.full_results_file(topic)
        for record in self.vault.records(path):
            entry = json.loads(record)
            if entry.get("id") == result_id:
                return str(entry.get("text", ""))
        return None

    def log_file(self, topic: int, name: str = "") -> Path:
        return self.dir / LOGS / str(topic) / f"{name or 'topic'}.jsonl"

    def log_folders(self) -> list[Path]:
        folder = self.dir / LOGS
        return sorted(p for p in folder.iterdir() if p.is_dir()) if folder.exists() else []

    def log_files(self) -> list[Path]:
        return [f for d in self.log_folders() for f in sorted(d.glob("*.jsonl"))]

    def audit(self, entry: dict) -> None:
        self.vault.append(self.dir / "audit.jsonl", _log_line(entry))

    def keep_item(self, item: dict) -> None:
        index, path = self.item_index(), self.dir / ITEMS
        self.vault.append(path, json.dumps(item, ensure_ascii=False).encode())
        index.append(entry := kept(self.vault.count(path) - 1, item))
        if entry.cid:
            self.cids[entry.cid] = entry.number
        self.transcript({"kind": "item", "item": item})

    def item_index(self) -> list[Kept]:
        if self.kept_items is None:
            path = self.dir / ITEMS
            index = [kept(i, json.loads(r)) for i, r in self.vault.numbered(path)]
            last = index[-1].seq if index else 0
            behind = self.transcript_records() if last < self.seq else []
            missing = sorted((i for e in behind if (i := shown_item(e)) and i["seq"] > last), key=lambda i: i["seq"])
            lines = [json.dumps(i, ensure_ascii=False).encode() for i in missing]
            if lines and not index:
                self.vault.rewrite(path, lines)
            for line in lines if index else []:
                self.vault.append(path, line)
            first = self.vault.count(path) - len(missing)
            self.kept_items = index + [kept(first + k, i) for k, i in enumerate(missing)]
            self.cids = {e.cid: e.number for e in self.kept_items if e.cid}
        return self.kept_items

    def item_numbers(
        self, after: int = 0, before: int | None = None, since: float = 0, topic: int | None = None
    ) -> list[int]:
        return [
            e.number
            for e in self.item_index()
            if e.seq > after
            and (before is None or e.seq < before)
            and (not since or e.ts >= since)
            and (topic is None or e.topic == topic)
        ]

    def items(self, numbers: list[int]) -> list[dict]:
        return [json.loads(r) for _, r in self.vault.numbered(self.dir / ITEMS, numbers)]

    # ---- history length and clearing

    def history_start(self) -> int:
        """The first sequence number still held: anything before it was deleted."""
        index = self.item_index()
        return index[0].seq if index else self.seq + 1

    def _keep_log(self, path: Path, cutoff: float) -> bool:
        if not _older(self.vault.first(path) or b"{}", cutoff):
            return False
        records = self.vault.records(path)
        kept = [r for r in records if not _older(r, cutoff)]
        if len(kept) == len(records):
            return False
        self.vault.rewrite(path, kept)
        return True

    def prune_history(self, now: float | None = None) -> bool:
        """Delete history older than the person's chosen length. True if anything was deleted."""
        if not self.history_days:
            return False
        cutoff = (time.time() if now is None else now) - self.history_days * 86400
        changed = False
        from . import topics

        for path in (self.dir / ITEMS, self.dir / "audit.jsonl"):
            changed = self._keep_log(path, cutoff) or changed
        for path in self.transcript_files():
            if self._keep_log(path, cutoff):
                changed = True
                topics.forget_spent(self, int(path.stem))
        for path in self.full_results_files():
            changed = self._keep_log(path, cutoff) or changed
        for path in self.log_files():
            changed = self._keep_messages(path, cutoff) or changed
        if changed:
            self.kept_items = None
        return changed

    def _keep_messages(self, path: Path, cutoff: float) -> bool:
        if not _older(self.vault.first(path) or b"{}", cutoff):
            return False
        records = self.vault.records(path)
        kept = [r for r in records if not _older(r, cutoff)]
        while kept and not _starts_a_prompt(json.loads(kept[0])):
            kept.pop(0)
        if len(kept) == len(records):
            return False
        self.vault.rewrite(path, kept)
        return True

    def clear_history(self) -> None:
        """Delete the transcript, the full results, the audit, the logs and every topic, with
        whatever they were checking on. Sequence and topic numbers carry on."""
        from . import cards, grants, topics

        grants.clear(self)
        self.kept_items = None
        for path in (self.dir / ITEMS, self.dir / "audit.jsonl"):
            self.vault.rewrite(path, [])
        for path in self.full_results_files():
            self.vault.rewrite(path, [])
        for folder in (self.dir / LOGS, self.dir / TRANSCRIPT):
            shutil.rmtree(folder, ignore_errors=True)
            self.vault.forget(folder)
        topics.clear(self)
        cards.clear(self)

    def forget_topic(self, n: int) -> None:
        """Delete topic n's transcript, its chat items, its full results and its logs (Delete topic)."""
        from . import grants

        grants.forget(self, n)
        self.kept_items = None
        self.vault.rewrite(self.full_results_file(n), [])
        shown = self.dir / ITEMS
        self.vault.rewrite(shown, [r for r in self.vault.records(shown) if json.loads(r).get("topic") != n])
        shutil.rmtree(self.log_file(n).parent, ignore_errors=True)
        self.vault.forget(self.log_file(n).parent)
        self.vault.rewrite(self.transcript_file(n), [])


class Accounts:
    def __init__(self, vault: Vault) -> None:
        self.vault = vault
        self.root = vault.root / "accounts"
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._cache: dict[str, Account] = {}
        self._by_device: dict[str, str] = {}
        for d in sorted(self.root.iterdir()):
            f = d / "account.json"
            if not f.exists():
                continue
            raw = vault.read_json(f)
            if raw.get("v") != VERSION:
                continue  # v1 (chat-app address) accounts are not loaded
            acct = Account(
                raw["id"], d, raw.get("name", ""), raw["tag"], vault, raw.get("created", 0), raw.get("seq", 0)
            )
            days = raw.get("history_days")
            acct.history_days = days if isinstance(days, int) and days > 0 else None
            kept = vault.read_json_or_set_aside(d / "rules.json") or {}
            acct.saved_texts = {k: v for k in TEXTS if (v := clean_rules(kept.get(k))) is not None}
            for df in sorted((d / "devices").glob("*.json")) if (d / "devices").exists() else []:
                if (kept_device := vault.read_json_or_set_aside(df)) is None:
                    continue
                device = Device(**kept_device)
                held = self.by_device(device.dev)
                if held is not None and held[1].created <= device.created:
                    continue
                if held is not None:
                    held[0].devices.pop(device.dev)
                acct.devices[device.dev] = device
                self._by_device[device.dev] = acct.id
            self._cache[acct.id] = acct

    def create(self, name: str) -> Account:
        if self.named(name):
            raise ValueError(NAME_TAKEN)
        account_id = secrets.token_hex(16)
        tag = base64.b64encode(secrets.token_bytes(16)).decode()
        acct = Account(account_id, self.root / account_id, account_name(name), tag, self.vault)
        acct.save()
        self._cache[acct.id] = acct
        return acct

    def get(self, account_id: str) -> Account | None:
        return self._cache.get(account_id)

    def named(self, name: str) -> list[Account]:
        wanted = account_name(name).casefold()
        return [a for a in self._cache.values() if wanted and a.name.casefold() == wanted]

    def find(self, key: str) -> Account | None:
        """By id, id prefix (8+ characters) or exact name (case-insensitive)."""
        if key in self._cache:
            return self._cache[key]
        matches = self.named(key)
        if not matches and len(key) >= 8:
            matches = [a for a in self._cache.values() if a.id.startswith(key)]
        return matches[0] if len(matches) == 1 else None

    def by_device(self, dev: str) -> tuple[Account, Device] | None:
        account_id = self._by_device.get(dev)
        acct = self._cache.get(account_id) if account_id else None
        if acct is None or dev not in acct.devices:
            return None
        return acct, acct.devices[dev]

    def add_device(self, acct: Account, device: Device) -> None:
        acct.add_device(device)
        self._by_device[device.dev] = acct.id

    def remove_device(self, acct: Account, dev: str) -> Device | None:
        self._by_device.pop(dev, None)
        return acct.remove_device(dev)

    def all(self) -> list[Account]:
        return list(self._cache.values())

    def certs(self) -> list[Cert]:
        return [d.certificate for a in self._cache.values() for d in a.devices.values() if d.cert]

    def rename(self, acct: Account, name: str) -> bool:
        if any(a is not acct for a in self.named(name)):
            return False
        acct.name = account_name(name)
        acct.save()
        return True

    def delete(self, account_id: str) -> Account | None:
        acct = self._cache.pop(account_id, None)
        if acct is None:
            return None
        for dev in acct.devices:
            self._by_device.pop(dev, None)
        shutil.rmtree(acct.dir, ignore_errors=True)
        self.vault.forget(acct.dir)
        return acct

    def export(self, account_id: str, target: Path) -> Path | None:
        """The person's own data, decrypted (it's their copy); device keys, ratchet states and sign-in tokens are
        left out."""
        acct = self._cache.get(account_id)
        if acct is None:
            return None
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as out, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
            kept = [f for f in sorted(acct.dir.iterdir()) if f.name in EXPORTED]
            for f in [*kept, *acct.transcript_files(), *acct.full_results_files(), *acct.log_files()]:
                if not f.is_file() or f.name.endswith((".tmp", DAMAGED)):
                    continue
                name = f.relative_to(acct.dir).as_posix()
                if f.suffix == ".jsonl":
                    z.writestr(name, b"".join(r + b"\n" for r in self.vault.records(f)))
                else:
                    z.writestr(name, self.vault.read(f) or b"")
        return target
