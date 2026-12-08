# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""What a run knows, by who owns it (SPEC §3.3.21-25).

A run is one model loop: a person's request, a topic's scheduled run, or a sub-task (a topic's wakeup under its
scheduled run, one item of a `for_each`, or a `delegate`). Sub-tasks nest to a depth of two. Its tools read and
write one object, `TaskState` (`ctx.task`), which is four owned parts:

- `Page`: what the harness knows of the page the browser shows. The browser's: one per account.
- `Grants`: what a topic may do without asking. The topic's, kept on disk (`grants.py`).
- `Tree`: what a request or scheduled run and everything under it share.
- `Own`: one model loop's own.

`TABLE` says, for every field and every kind of run, what the run gets: the owner's or the parent's own object
(`SHARED`), a value set when it starts and never changed (`COPIED`), or an empty one (`FRESH`). `spawn` builds a
run's state from the table and nothing else, so a new field has to say what children get (a test checks every
field has a row). Share by default: one fact, one object. Copy only what never changes. Fresh only for a loop's
working memory.

A child starts from a `brief` and ends with a `ChildResult`: text from outside the harness is neutralised on the
way in and on the way back, here, once (SPEC §9.3).
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable
from dataclasses import dataclass, field

from ..approvals import MASK
from ..items import Image
from ..markers import neutralise
from ..policy import addresses

MIN_SECRET = 3  # shorter values aren't masked in results: they'd blank out ordinary text


def redact(text: str, secrets: list[str]) -> str:
    """Hide what the person typed on a sign-in card, wherever it shows up again (SPEC §5.8)."""
    for s in sorted({s for s in secrets if len(s) >= MIN_SECRET}, key=len, reverse=True):
        text = text.replace(s, MASK)
    return text


@dataclass
class Page:
    """The page the browser shows, as the harness last read it. One per account, kept with its browser session:
    whoever drives the browser writes it, so a card or a click is always labelled from the page that's open."""

    last_snapshot: str = ""  # the latest page snapshot, to label approvals from the page itself
    page_url: str = ""  # the current page's address, from the browser
    ref_lines: dict[str, str] = field(default_factory=dict)  # elements seen on the current page: ref → its line
    page_parts: list[str] = field(default_factory=list)  # the latest long page or text, part by part
    parts_url: str = ""  # whose parts they are: the page in view, or a page fetch_url read
    parts_fence: str = "yaml"  # a page's snapshot is YAML; fetch_url's text is text
    sign_in_page: str = ""  # the site, when the latest page is a sign-in form (SPEC §3.4.91-92)
    challenge_page: str = ""  # the site, when the latest page shows an "are you human?" check
    banners_tried: set[tuple[str, str]] = field(default_factory=set)  # cookie banners closed: (page, button)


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
    # Addresses an email showed (its text, its links): never shown ones; opening one asks every time, whatever the
    # trust, unless a page or the person showed it too (SPEC §5.2)
    mail_urls: set[tuple] = field(default_factory=addresses.Seen)
    # Addresses the page view shortened, as the model read them → as the page had them (tools/page_view.shorten)
    short_urls: dict[str, str] = field(default_factory=dict)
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


def _no_message() -> bool:
    return False


@dataclass
class Tree:
    """What a request or a scheduled run shares with everything under it."""

    root: str = "request"  # the run at its top: request | scheduled
    # What it changed, one line per action that worked, set by the registry from each result's `did`: kept with
    # the request's answer, so a later request knows, even when this one stopped before saying so (SPEC §4).
    record: list[str] = field(default_factory=list)
    # Values the person typed on a sign-in card: never shown again. The registry hides them in every tool result,
    # and the agent in every transcript record (SPEC §5.8): tools add them, nothing else reads them. In memory only.
    secrets: list[str] = field(default_factory=list)
    photos: list[Image] = field(default_factory=list)  # photos the person sent in it, in order ("photo 1")
    budget: Budget = field(default_factory=Budget)
    # Whether a message from the person waits to be read: asked before every model call, at any depth (SPEC §3.3)
    message: Callable[[], bool] = _no_message
    login_tried: bool = False  # browser_login ran (whatever happened)
    human_check_offered: bool = False  # a check card was shown
    human_check_asked: bool = False  # browser_human_check was refused once with no check found (it asks again)
    checked: set[str] = field(default_factory=set)  # the end-of-run checks that sent a draft back: once each
    browsed: bool = False  # it read the browser's page: only then do the end-of-run checks speak of it
    cuts: int = 0  # cuts of its prompts so far (the context bar)
    unnoted: int = 0  # of them, cuts of results with no notes kept (SPEC §4.2)

    @property
    def attended(self) -> bool:
        """The person started it, so they're there for its cards and may write to it."""
        return self.root == "request"


@dataclass
class Own:
    """One model loop's own."""

    topic: int = 0  # the topic it works in (SPEC §4.1)
    kind: str = "request"  # request | scheduled | item | delegate | wakeup
    item: int = 0  # an item of a `for_each`: its place, from 1
    # A wakeup (SPEC §4.1): where its `report` call puts {"message", "found", "done", "question"}. None: this isn't
    # one, and `report` refuses.
    report: dict | None = None
    skills: set[str] = field(default_factory=set)  # skills read or added in this run (sha_local/skills.py)


SCOPES: dict[str, type] = {"page": Page, "grants": Grants, "tree": Tree, "own": Own}
KINDS = ("request", "scheduled", "item", "delegate", "wakeup")
# Sub-tasks (tools/each.py): a `for_each`'s item, a `delegate`, a scheduled run's wakeup
CHILDREN = ("item", "delegate", "wakeup")
MAX_DEPTH = 2  # sub-tasks nest this deep: a request or scheduled run, a `delegate` or wakeup, a `for_each`'s items
SHARED, COPIED, FRESH = "shared", "copied", "fresh"


def _row(request: str, scheduled: str, child: str) -> dict[str, str]:
    """`child`: what a sub-task gets, an item, a `delegate` and a wakeup alike: one column, so they can't
    differ."""
    return dict(zip(KINDS, (request, scheduled, *[child] * len(CHILDREN)), strict=True))


_ALL = _row(SHARED, SHARED, SHARED)  # the owner's one object, whoever runs
_TREE = _row(FRESH, FRESH, SHARED)  # one per request or scheduled run; its sub-tasks join it
_OWN = _row(FRESH, FRESH, FRESH)

# Field → what each kind of run gets. A request and a scheduled run have no parent: SHARED is the owner's object
# (the browser's page, the topic's grants).
TABLE: dict[str, dict[str, str]] = {
    # Page
    "last_snapshot": _ALL,
    "page_url": _ALL,
    "ref_lines": _ALL,
    "page_parts": _ALL,
    "parts_url": _ALL,
    "parts_fence": _ALL,
    "sign_in_page": _ALL,
    "challenge_page": _ALL,
    "banners_tried": _ALL,
    # Grants
    "allowed": _ALL,
    "seen_urls": _ALL,
    "mail_urls": _ALL,
    "short_urls": _ALL,
    "opened_hosts": _ALL,
    # Tree
    "root": _TREE,
    "record": _TREE,
    "secrets": _TREE,
    "budget": _TREE,
    "photos": _TREE,
    "message": _TREE,
    "login_tried": _TREE,
    "human_check_offered": _TREE,
    "human_check_asked": _TREE,
    "checked": _TREE,
    "browsed": _TREE,
    "cuts": _TREE,
    "unnoted": _TREE,
    # Own
    "topic": _row(FRESH, FRESH, COPIED),
    "kind": _OWN,
    "item": _OWN,
    "report": _OWN,  # only the wakeup itself ends the check
    "skills": _OWN,  # a loop's own reading (the person's call for items)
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
            if cell != FRESH:
                setattr(new, name, getattr(held, name))
        object.__setattr__(state, scope, new)
    for name, value in {**given, "kind": kind}.items():
        assert TABLE[name][kind] == FRESH or parent is None, f"{name} is the parent's: a {kind} can't be given it"
        setattr(state, name, value)
    return state


# ---- a child's way in and out


def brief(template: str, **parts) -> str:
    """A child's first words: the harness's template around what a model or the person wrote (an instruction and
    its item, a schedule, a wakeup's result). Every part is neutralised here, once."""
    return template.format(**{k: neutralise(str(v)) for k, v in parts.items()})


OK, ERROR, STOPPED = "ok", "error", "stopped"


@dataclass(frozen=True)
class ChildResult:
    """What every child gives back to whoever started it. `outcome`: ok; error (it didn't finish: `reason` says
    why); stopped (Stop, or the person wrote: `reason` "message"). `text`: its answer or message, safe to put in a
    prompt. `changed`: its record. `report`: a wakeup's `report` call, its texts as safe as `text`."""

    outcome: str
    text: str = ""
    reason: str = ""
    changed: tuple[str, ...] = ()
    report: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.outcome not in (ERROR, STOPPED)


def result(
    outcome: str, text: str = "", reason: str = "", changed=(), secrets=(), report: dict | None = None
) -> ChildResult:
    """A child's result: its texts neutralised and its sign-in values hidden here, once."""

    def safe(value):
        if isinstance(value, str):
            return redact(neutralise(value), list(secrets))
        if isinstance(value, list):
            return [safe(v) for v in value]
        if isinstance(value, dict):
            return {k: safe(v) for k, v in value.items()}
        return value

    return ChildResult(outcome, safe(text or ""), reason, tuple(changed), safe(dict(report or {})))
