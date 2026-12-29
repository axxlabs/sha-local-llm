# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""What a run knows, by who owns it.

A run is one model loop of the assistant: a person's request or a topic's scheduled run.
Its tools read and write one object, `TaskState` (`ctx.task`), which is four owned parts:

- `Page`: what the harness knows of the page in a tab. One for each tab the tree holds.
- `Grants`: what a topic may do without asking. The topic's, kept on disk (`grants.py`).
- `Tree`: what a request or scheduled run shares with its fetch calls and reader calls.
- `Own`: the model loop's own.

`TABLE` says, for every field, what a run gets: the owner's object (`SHARED`) or an empty one (`FRESH`). `spawn`
builds a run's state from the table and nothing else, so a new field has to say who owns it.

Text from outside the harness is neutralised on the way to a reader and on the way back, here, once.
"""

from __future__ import annotations

import asyncio
import dataclasses
from dataclasses import dataclass, field

from ..items import Image
from ..markers import neutralise
from ..policy import addresses


@dataclass
class Page:
    """The page in a tab, as the harness last read it. One per tab a tree holds, so a card or a click is always
    labelled from the page that's open there."""

    last_snapshot: str = ""  # the latest page snapshot, to label approvals from the page itself
    page_url: str = ""  # the current page's address, from the browser
    ref_lines: dict[str, str] = field(default_factory=dict)  # elements seen on the current page: ref → its line
    banners_tried: set[tuple[str, str]] = field(default_factory=set)
    whole_page: str = ""
    dialog: tuple[str, str] | None = None


class Hosts(set):
    """Hosts opened in a topic, and the order they were last opened in, the newest last (`order`: what's kept,
    grants.py)."""

    def __init__(self, *args) -> None:
        super().__init__(*args)
        self.order: dict[str, None] = dict.fromkeys(self)

    def add(self, host: str) -> None:
        super().add(host)
        self.order.pop(host, None)
        self.order[host] = None

    def newest(self, n: int) -> list[str]:
        return [h for h in self.order if h in self][-n:]


@dataclass
class Grants:
    """What a topic may do without asking: the same in its requests and its scheduled runs, and kept from one run
    to the next (`grants.py`)."""

    # What the person ticked "Always allow for this topic" on (tools/guard.allow_key): no card for it again in the
    # topic. It never lapses.
    allowed: set[str] = field(default_factory=set)
    # Addresses shown in the topic (links on pages, search results, the person's messages): opening one of these
    # exactly isn't the model writing an address.
    seen_urls: set[tuple] = field(default_factory=addresses.Seen)
    # Addresses a private read tool showed, with the service that showed each last: never shown ones; opening one
    # asks until approved (then it is a shown one), whatever the trust, unless a page or the person showed it too
    private_urls: set[tuple] = field(default_factory=addresses.Seen)
    # hosts opened in the topic, "www." left off: per host, so one opened page on a shared host
    # (a.github.io) or one of Google's doesn't vouch for every other one there
    opened_hosts: set[str] = field(default_factory=Hosts)


@dataclass
class Budget:
    """The reader calls a tree has left: each takes one."""

    left: int = 0
    spent: int = 0

    def take(self) -> None:
        self.left -= 1
        self.spent += 1

    def give(self) -> None:
        self.left += 1
        self.spent -= 1


@dataclass
class Tree:
    """What a request or a scheduled run shares with its fetch calls."""

    root: str = "request"  # the run at its top: request | scheduled
    photos: list[Image] = field(default_factory=list)  # photos the person sent in it, in order ("photo 1")
    budget: Budget = field(default_factory=Budget)
    steps: Budget = field(default_factory=Budget)  # the steps its web agents have left
    flagged: set[str] = field(default_factory=set)
    read_outside: bool = False  # a web tool or a private read tool gave it a result
    reading: asyncio.Semaphore = field(default_factory=asyncio.Semaphore)

    @property
    def attended(self) -> bool:
        """The person started it, so they're there for its cards."""
        return self.root == "request"


@dataclass
class Own:
    """One model loop's own."""

    topic: int = 0  # the topic it works in
    kind: str = "request"  # request | scheduled
    side: str = "topic"  # the agent of the run: topic | web
    skills: set[str] = field(default_factory=set)  # skills read or added in this run (sha_local/skills.py)
    knowledge_ids: set[int] = field(default_factory=set)
    knowledge_deleted: int = 0  # entries this run deleted from the knowledge
    # What it changed, one line per action that worked, set by the registry from each result's `did`: kept with
    # the request's answer, so a later request knows, even when this one stopped before saying so.
    record: list[str] = field(default_factory=list)


SCOPES: dict[str, type] = {"page": Page, "grants": Grants, "tree": Tree, "own": Own}
SHARED, FRESH = "shared", "fresh"
TOPIC, WEB, PRIVATE_READ, INNER = "topic", "web", "private_read", "inner"
TOOL_KINDS = (TOPIC, WEB, PRIVATE_READ, INNER)
FETCH = (WEB, PRIVATE_READ)
READER = "reader"
AGENTS = (TOPIC, WEB, READER)
NAMES = {TOPIC: "Assistant", WEB: "Web agent", READER: "Reader"}
TOOLS_OF = {TOPIC: (TOPIC, PRIVATE_READ), WEB: (WEB,)}
KINDS = ("request", "scheduled")

TABLE: dict[str, str] = {
    "last_snapshot": SHARED,
    "page_url": SHARED,
    "ref_lines": SHARED,
    "banners_tried": SHARED,
    "whole_page": SHARED,
    "dialog": SHARED,
    "allowed": SHARED,
    "seen_urls": SHARED,
    "private_urls": SHARED,
    "opened_hosts": SHARED,
    "root": FRESH,
    "budget": FRESH,
    "steps": FRESH,
    "flagged": FRESH,
    "read_outside": FRESH,
    "reading": FRESH,
    "photos": FRESH,
    "topic": FRESH,
    "kind": FRESH,
    "side": FRESH,
    "skills": FRESH,
    "knowledge_ids": FRESH,
    "knowledge_deleted": FRESH,
    "record": FRESH,
}

OWNER: dict[str, str] = {f.name: scope for scope, cls in SCOPES.items() for f in dataclasses.fields(cls)}


class TaskState:
    """What tools may remember (`ctx.task`): the page, the topic's grants, the tree and the run's own, read and
    written by field name whoever owns it. "Task" alone, elsewhere, means a request or a scheduled run."""

    __slots__ = tuple(SCOPES)

    def __init__(
        self, page: Page | None = None, grants: Grants | None = None, tree: Tree | None = None, **given
    ) -> None:
        object.__setattr__(self, "page", page or Page())
        object.__setattr__(self, "grants", grants or Grants())
        object.__setattr__(self, "tree", tree or Tree())
        object.__setattr__(self, "own", Own())
        for name, value in given.items():
            setattr(self, name, value)

    def __getattr__(self, name: str):
        scope = OWNER.get(name)
        if scope is None:
            raise AttributeError(name)
        return getattr(object.__getattribute__(self, scope), name)

    def __setattr__(self, name: str, value) -> None:
        scope = OWNER.get(name)
        if scope is None:  # no loose state: a new field goes in a scope, with a row in TABLE
            raise AttributeError(f"{name} isn't a field of any scope")
        setattr(object.__getattribute__(self, scope), name, value)

    @property
    def attended(self) -> bool:
        return self.tree.attended


def spawn(kind: str, *, page: Page | None = None, grants: Grants | None = None, **given) -> TaskState:
    """The state of a new run, by the table. `page`, `grants`: the owners' objects. `given`: what the caller sets
    as it starts (its topic, its budget)."""
    assert kind in KINDS, kind
    state = TaskState(page, grants)
    for name, value in {**given, "kind": kind}.items():
        assert TABLE[name] == FRESH, f"{name} has an owner: a {kind} can't be given it"
        setattr(state, name, value)
    return state


def on_page(state: TaskState, page: Page) -> TaskState:
    moved = TaskState.__new__(TaskState)
    for scope in SCOPES:
        object.__setattr__(moved, scope, page if scope == "page" else object.__getattribute__(state, scope))
    return moved


def brief(template: str, **parts) -> str:
    """The harness's template around what a model, the person or the outside wrote. Every part is neutralised here,
    once."""
    return template.format(**{k: neutralise(str(v)) for k, v in parts.items()})


CUT = "cut at the reply limit"
