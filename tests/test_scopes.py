# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""The state model (SPEC §3.3 "State and its owners"): every field has an owner and says what each kind of run
gets of it."""

from __future__ import annotations

import dataclasses
import re
import typing
from pathlib import Path

import pytest

from sha_local.tools import scopes
from sha_local.tools.scopes import COPIED, FRESH, KINDS, SCOPES, SHARED, TABLE, TaskState, spawn

SRC = Path(scopes.__file__).parent.parent
PLAIN = (str, int, bool, float)  # a value, not an object: two holders can't share one


def fields():
    return [(scope, f) for scope, cls in SCOPES.items() for f in dataclasses.fields(cls)]


def test_every_field_has_a_row_and_every_row_a_field():
    """A new field of any scope must say what children get of it: no row, no build."""
    names = [f.name for _, f in fields()]
    assert len(names) == len(set(names)), "a field name is in two scopes"
    assert set(names) == set(TABLE), set(names) ^ set(TABLE)
    for name, row in TABLE.items():
        assert tuple(row) == KINDS, name
        assert set(row.values()) <= {SHARED, COPIED, FRESH}, name


def test_a_field_without_a_row_fails(monkeypatch):
    @dataclasses.dataclass
    class Wider(scopes.Tree):
        forgotten: bool = False

    monkeypatch.setitem(SCOPES, "tree", Wider)
    with pytest.raises(AssertionError):
        test_every_field_has_a_row_and_every_row_a_field()


def test_task_state_holds_nothing_outside_the_scopes():
    """`ctx.task.x = …` on a name no scope has is an error, not a loose attribute nothing declared."""
    task = TaskState()
    with pytest.raises(AttributeError):
        task.forgotten = True
    with pytest.raises(AttributeError):
        _ = task.forgotten


def test_a_shared_cell_is_really_shared():
    """Shared means one object. A plain value (a word, a flag, a number) is only shared when the run joins the
    whole scope; elsewhere the cell must say copied or fresh."""
    for kind in KINDS:
        for scope, cls in SCOPES.items():
            hints = typing.get_type_hints(cls)
            cells = {f.name: TABLE[f.name][kind] for f in dataclasses.fields(cls)}
            if all(c == SHARED for c in cells.values()):
                continue
            for name, cell in cells.items():
                assert not (cell == SHARED and hints[name] in PLAIN), f"{scope}.{name} for {kind}"
                assert not (cell == COPIED and hints[name] not in PLAIN), f"{scope}.{name} for {kind}"


@pytest.mark.parametrize("kind", ["item", "after_wake"])
def test_spawn_follows_the_table(kind):
    parent = spawn("wake", topic=7, root="wake")
    child = spawn(kind, parent)
    for scope, f in fields():
        cell, mine, theirs = TABLE[f.name][kind], getattr(child, f.name), getattr(parent, f.name)
        if f.name == "kind":
            assert mine == kind
        elif cell == SHARED:
            assert mine is theirs, f.name
        elif cell == COPIED:
            assert mine == theirs, f.name
        elif not isinstance(mine, PLAIN) and mine is not None and not callable(mine):
            assert mine is not theirs, f.name


def test_a_child_cant_be_given_what_is_its_parents():
    parent = spawn("request", topic=3)
    with pytest.raises(AssertionError):
        spawn("item", parent, topic=4)


def test_one_spawn():
    """A run's state and its tools' context are built in one place each (like "no tool calls approvals.ask")."""
    agent = (SRC / "agent.py").read_text()
    assert len(re.findall(r"\bToolContext\(", agent)) == 1
    assert "dataclasses.replace(" not in agent
    built = [
        p.relative_to(SRC).as_posix()
        for p in SRC.rglob("*.py")
        if re.search(r"\bTaskState\(", p.read_text()) and p.name != "scopes.py"
    ]
    assert built == []
