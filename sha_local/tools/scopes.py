# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""What a run knows, by who owns it (SPEC §3.3.21-25).

A run is one model loop: a person's request, a topic's scheduled run, or a sub-task (a topic's wakeup under its
scheduled run, an item of a list, an agent: web, private reader or private writer).
Its tools read and write one object, `TaskState` (`ctx.task`), which is four owned parts:

- `Page`: what the harness knows of the page in a tab. A tree's, or an extra sub-task's, bound to the tab it holds.
- `Grants`: what a topic may do without asking. The topic's, kept on disk (`grants.py`).
- `Tree`: what a request or scheduled run and everything under it share.
- `Own`: one model loop's own.

`TABLE` says, for every field and every kind of run, what the run gets: the owner's or the parent's own object
(`SHARED`), a value set when it starts and never changed (`COPIED`), an empty one (`FRESH`), or an empty one whose
additions also go to the parent's (`NESTED`). `spawn` builds a run's state from the table and nothing else, so a
new field has to say what children get (every field has a row). Share by default: one fact, one object. Copy only
what never changes. Fresh only for a loop's working memory.

A child starts from a `brief` and ends with a `ChildResult`: text from outside the harness is neutralised on the
way in and on the way back, here, once (SPEC §9.3).
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field

from ..items import Image
from ..markers import neutralise
from ..policy import addresses


@dataclass
class Page:
    """The page in a tab, as the harness last read it. One per tree or extra sub-task, bound to its tab while it holds
    one, so a card or a click is always labelled from the page that's open there."""

    last_snapshot: str = ""  # the latest page snapshot, to label approvals from the page itself
    page_url: str = ""  # the current page's address, from the browser
    ref_lines: dict[str, str] = field(default_factory=dict)  # elements seen on the current page: ref → its line
    page_parts: list[str] = field(default_factory=list)  # the latest long page or text, part by part
    parts_url: str = ""  # whose parts they are: the page in view, or a page fetch_url read
    parts_fence: str = "yaml"  # a page's snapshot is YAML; fetch_url's text is text
    banners_tried: set[tuple[str, str]] = field(default_factory=set)
    whole_page: str = ""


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
    """What a topic may do without asking (SPEC §5.2, §5.3): the same in its requests, its scheduled runs and their
    sub-tasks, and kept from one run to the next (`grants.py`)."""

    # What the person ticked "Always allow for this topic" on (tools/guard.allow_key): no card for it again in the
    # topic. It never lapses.
    allowed: set[str] = field(default_factory=set)
    # Addresses shown in the topic (links on pages, search results, the person's messages): opening one of these
    # exactly isn't the model writing an address (SPEC §5.2.24-32).
    seen_urls: set[tuple] = field(default_factory=addresses.Seen)
    # Addresses a private side tool showed, with the service that showed each first: never shown ones; opening one
    # asks until approved, whatever the trust, unless a page or the person showed it too (SPEC §5.2)
    private_urls: set[tuple] = field(default_factory=addresses.Seen)
    # hosts opened in the topic, "www." left off (SPEC §5.2): per host, so one opened page on a shared host
    # (a.github.io) or one of Google's doesn't vouch for every other one there
    opened_hosts: set[str] = field(default_factory=Hosts)


@dataclass
class Budget:
    """The model calls a tree has left (SPEC §3.3.26-31): every call under it takes one."""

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
    """What a request or a scheduled run shares with everything under it."""

    root: str = "request"  # the run at its top: request | scheduled
    photos: list[Image] = field(default_factory=list)  # photos the person sent in it, in order ("photo 1")
    budget: Budget = field(default_factory=Budget)
    browsed: bool = False  # it read the browser's page: only then is the page's site this run's (skills.py)

    @property
    def attended(self) -> bool:
        """The person started it, so they're there for its cards."""
        return self.root == "request"


@dataclass
class Own:
    """One model loop's own."""

    topic: int = 0  # the topic it works in (SPEC §4.1)
    kind: str = "request"  # request | scheduled | wakeup | item | an agent's side
    side: str = "topic"
    item: int = 0  # an item of a `for_each`: its place, from 1
    # A wakeup (SPEC §4.1): where its `report` call puts {"message", "found", "done", "question"}. None: this isn't
    # one, and `report` refuses.
    report: dict | None = None
    skills: set[str] = field(default_factory=set)  # skills read or added in this run (sha_local/skills.py)
    # What it and its sub-tasks changed, one line per action that worked, set by the registry from each result's
    # `did`: the top run's is kept with the request's answer, so a later request knows, even when this one stopped
    # before saying so (SPEC §4).
    record: list[str] = field(default_factory=list)
    texts: tuple[str, ...] = ()


class Lines(list):
    def __init__(self, above: list | None = None) -> None:
        super().__init__()
        self.above = above

    def append(self, line: str) -> None:
        super().append(line)
        if self.above is not None:
            self.above.append(line)


SCOPES: dict[str, type] = {"page": Page, "grants": Grants, "tree": Tree, "own": Own}
SHARED, COPIED, FRESH, NESTED = "shared", "copied", "fresh", "nested"
TOPIC, WEB, PRIVATE_READ, PRIVATE_WRITE = "topic", "web", "private_read", "private_write"
SIDES = (TOPIC, WEB, PRIVATE_READ, PRIVATE_WRITE)
AGENTS = (WEB, PRIVATE_READ, PRIVATE_WRITE)
PRIVATE = (PRIVATE_READ, PRIVATE_WRITE)
APART = ()
NAMES = {TOPIC: "Assistant", WEB: "Web agent", PRIVATE_READ: "Private reader", PRIVATE_WRITE: "Private writer"}
# Sub-tasks (tools/each.py): an item of a list, an agent (its kind is its tool's name), a scheduled run's wakeup
CHILDREN = ("item", *AGENTS, "delegate", "wakeup")
KINDS = ("request", "scheduled", *CHILDREN)


def _row(request: str, scheduled: str, child: str) -> dict[str, str]:
    """`child`: what a sub-task gets, an item, a web agent and a wakeup alike: one column, so they can't
    differ."""
    return dict(zip(KINDS, (request, scheduled, *[child] * len(CHILDREN)), strict=True))


_ALL = _row(SHARED, SHARED, SHARED)  # the owner's one object, whoever runs
_TREE = _row(FRESH, FRESH, SHARED)  # one per request or scheduled run; its sub-tasks join it
_OWN = _row(FRESH, FRESH, FRESH)

# Field → what each kind of run gets. A request and a scheduled run have no parent: SHARED is the owner's object
# (the tree's page, the topic's grants).
TABLE: dict[str, dict[str, str]] = {
    # Page
    "last_snapshot": _ALL,
    "page_url": _ALL,
    "ref_lines": _ALL,
    "page_parts": _ALL,
    "parts_url": _ALL,
    "parts_fence": _ALL,
    "banners_tried": _ALL,
    "whole_page": _ALL,
    # Grants
    "allowed": _ALL,
    "seen_urls": _ALL,
    "private_urls": _ALL,
    "opened_hosts": _ALL,
    # Tree
    "root": _TREE,
    "budget": _TREE,
    "photos": _TREE,
    "browsed": _TREE,
    # Own
    "topic": _row(FRESH, FRESH, COPIED),
    "kind": _OWN,
    "side": _OWN,
    "item": _OWN,
    "report": _OWN,  # only the wakeup itself ends the check
    "skills": _OWN,  # a loop's own reading (the person's call for items)
    "record": _row(FRESH, FRESH, NESTED),
    "texts": _OWN,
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


def spawn(
    kind: str, parent: TaskState | None = None, *, page: Page | None = None, grants: Grants | None = None, **given
) -> TaskState:
    """The state of a new run, by the table. `parent`: the run it's under (a sub-task's). `page`, `grants`: the
    owners' objects, for a run with no parent. `given`: what the caller sets as it starts (its topic, its place,
    its budget)."""
    assert kind in KINDS, kind
    source = parent or TaskState(page, grants)
    state = TaskState.__new__(TaskState)
    for scope, cls in SCOPES.items():
        held = getattr(source, scope)
        cells = {f.name: TABLE[f.name][kind] for f in dataclasses.fields(cls)}
        if all(cell == SHARED for cell in cells.values()):
            object.__setattr__(state, scope, held)  # the same object: every write is seen by both
            continue
        new = cls()
        for name, cell in cells.items():
            if cell == NESTED:
                setattr(new, name, Lines(getattr(held, name)))
            elif cell != FRESH:
                setattr(new, name, getattr(held, name))
        object.__setattr__(state, scope, new)
    for name, value in {**given, "kind": kind}.items():
        assert TABLE[name][kind] == FRESH or parent is None, f"{name} is the parent's: a {kind} can't be given it"
        setattr(state, name, value)
    return state


def on_page(state: TaskState, page: Page) -> TaskState:
    moved = TaskState.__new__(TaskState)
    for scope in SCOPES:
        object.__setattr__(moved, scope, page if scope == "page" else object.__getattribute__(state, scope))
    return moved


# ---- a child's way in and out


def brief(template: str, **parts) -> str:
    """A child's first words: the harness's template around what a model or the person wrote (an instruction and
    its item, a schedule, a wakeup's result). Every part is neutralised here, once."""
    return template.format(**{k: neutralise(str(v)) for k, v in parts.items()})


OK, ERROR = "ok", "error"
FAILED = "failed: {why}."
PARTIAL = " Partial report:\n{text}"
CUT = "cut at the reply limit"


@dataclass(frozen=True)
class ChildResult:
    """What every child gives back to whoever started it. `outcome`: ok; error (it didn't finish). `reason`: why it
    didn't finish, as text (SPEC §3.3.1). `text`: its answer or message (one that didn't finish: its partial
    report), safe to put in a prompt. `changed`: its record. `report`: a wakeup's `report` call, its texts as safe
    as `text`."""

    outcome: str
    text: str = ""
    reason: str = ""
    changed: tuple[str, ...] = ()
    report: dict = field(default_factory=dict)
    cut: bool = False

    @property
    def ok(self) -> bool:
        return self.outcome != ERROR

    @property
    def told(self) -> str:
        partial = PARTIAL.format(text=self.text) if self.text else ""
        told = self.text if self.ok else FAILED.format(why=self.reason) + partial
        return f"{told}\n\n({CUT})" if self.cut else told


def result(
    outcome: str, text: str = "", reason: str = "", changed=(), report: dict | None = None, cut: bool = False
) -> ChildResult:
    """A child's result: its texts neutralised here, once."""

    def safe(value):
        if isinstance(value, str):
            return neutralise(value)
        if isinstance(value, list):
            return [safe(v) for v in value]
        if isinstance(value, dict):
            return {k: safe(v) for k, v in value.items()}
        return value

    return ChildResult(outcome, safe(text or ""), reason, tuple(changed), safe(dict(report or {})), cut)
