# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""A website driven through named fields of its page.

An application gives a field table (`Field`: how to find a part and how to read its value, as fixed page code), a
dialog table (`dismiss`) and step tables (`go`, `expect`, `act`, `read`, `repeat`). `Site.run` does one table and
gives a `Report`. The library knows no site: it does no retry, no cleanup and makes no wording. A page that
does not answer is a report too (`LOST`): any step can end so, and `acted` says whether an action may have begun.
`Site.check` rejects a table that cannot run before anything runs, and `check_wording` rejects a wording table that
leaves a failure of a table without words.

Steps in a row run as one piece of fixed code for the browser, up to and with the next act: a call to the browser
costs half a second whatever it does. Only JSON goes into the code besides the application's field code: the steps,
and the values of the call as a JSON string parsed there, never as code.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from . import human

POLL_MS = 80
DIALOGS_A_STEP = 3
CLICK_MS = 5000
CALL_MARGIN = 30
TIMED_OUT, WRONG, RAISED, UNCHANGED = "timed out", "judged wrong", "action raised", "did not change"
LOST = "page did not answer"
SCROLLS = {"up": -1, "down": 1}


class Absent:
    def __repr__(self) -> str:
        return "ABSENT"


ABSENT = Absent()


@dataclass(frozen=True)
class Field:
    find: str = ""
    read: str = ""
    settle: float = 0.0
    same: str = ""
    takes: bool = False


@dataclass(frozen=True)
class Given:
    name: str


@dataclass(frozen=True)
class FieldRef:
    name: str
    arg: Any = None


@dataclass(frozen=True)
class Condition:
    op: str
    field: FieldRef
    value: Any = None


@dataclass(frozen=True)
class Action:
    op: str
    field: FieldRef
    value: Any = None


@dataclass(frozen=True)
class Dismiss:
    when: Condition
    click: FieldRef


@dataclass(frozen=True, eq=False)
class Go:
    url: str
    refresh: bool


@dataclass(frozen=True, eq=False)
class Expect:
    condition: Condition


@dataclass(frozen=True, eq=False)
class Act:
    action: Action
    changes: FieldRef | None = None


@dataclass(frozen=True, eq=False)
class Read:
    fields: tuple[FieldRef, ...]


@dataclass(frozen=True, eq=False)
class Repeat:
    steps: tuple[Step, ...]
    until: Condition | Callable[[dict, dict], bool]
    most: int


Step = Go | Expect | Act | Read | Repeat


@dataclass(frozen=True)
class Report:
    ok: bool
    values: dict[str, list]
    index: tuple[int, ...] = ()
    step: Step | None = None
    field: str = ""
    kind: str = ""
    condition: Condition | None = None
    was: Any = ABSENT
    timed_out: bool = False
    acted: bool = False
    dialog_dismissed: bool = False
    seen: dict[str, Any] = dataclasses.field(default_factory=dict)
    raised: BaseException | None = None


def _ref(of: str | FieldRef) -> FieldRef:
    return of if isinstance(of, FieldRef) else FieldRef(of)


def part(name: str, arg) -> FieldRef:
    return FieldRef(name, arg)


def given(name: str) -> Given:
    return Given(name)


def exists(of: str | FieldRef) -> Condition:
    return Condition("exists", _ref(of))


def absent(of: str | FieldRef) -> Condition:
    return Condition("absent", _ref(of))


def equals(of: str | FieldRef, value) -> Condition:
    return Condition("equals", _ref(of), value)


def empty(of: str | FieldRef) -> Condition:
    return Condition("empty", _ref(of))


def filled(of: str | FieldRef) -> Condition:
    return Condition("filled", _ref(of))


def click(of: str | FieldRef) -> Action:
    return Action("click", _ref(of))


def fill(of: str | FieldRef, text) -> Action:
    return Action("fill", _ref(of), text)


def paste(of: str | FieldRef, text) -> Action:
    return Action("paste", _ref(of), text)


def clear(of: str | FieldRef) -> Action:
    return Action("clear", _ref(of))


def scroll(of: str | FieldRef, direction: str) -> Action:
    return Action("scroll", _ref(of), direction)


def dismiss(when: Condition, click: str | FieldRef) -> Dismiss:
    return Dismiss(when, _ref(click))


def go(url: str, refresh: bool) -> Go:
    return Go(url, refresh)


def expect(condition: Condition) -> Expect:
    return Expect(condition)


def act(action: Action, changes: str | FieldRef | None = None) -> Act:
    return Act(action, _ref(changes) if changes is not None else None)


def read(*fields: str | FieldRef) -> Read:
    return Read(tuple(_ref(f) for f in fields))


def repeat(*steps: Step, until: Condition | Callable[[dict, dict], bool], most: int) -> Repeat:
    return Repeat(steps, until, most)


def failures(table: list[Step] | tuple[Step, ...]) -> list[tuple[Step, str, str]]:
    """Each failure the table can report: (step, field, kind)."""
    out: list[tuple[Step, str, str]] = []
    for step in table:
        if isinstance(step, Go):
            out.append((step, "", RAISED))
        elif isinstance(step, Expect):
            c = step.condition
            out += [(step, c.field.name, k) for k in (TIMED_OUT, WRONG) if k == TIMED_OUT or c.op in JUDGED]
        elif isinstance(step, Act):
            out += [(step, step.action.field.name, TIMED_OUT), (step, step.action.field.name, RAISED)]
            out += [(step, step.changes.name, UNCHANGED)] if step.changes else []
        elif isinstance(step, Repeat):
            out += failures(step.steps)
    return out


def worded(wording: dict, step: Step | None, field: str, kind: str):
    """The entry of a wording table for a failure: by its step when the table names the step, else by its field."""
    return wording[(step, kind)] if (step, kind) in wording else wording[(field, kind)]


def check_wording(tables: list[list[Step]], wording: dict) -> None:
    """Fails unless every failure of the tables has an entry and every entry is a failure of one of them."""
    can = [f for table in tables for f in failures(table)]
    missing = sorted({(f, k) for s, f, k in can if (s, k) not in wording and (f, k) not in wording})
    used = {(s, k) for s, _, k in can} | {(f, k) for _, f, k in can}
    stale = [key for key in wording if key not in used]
    if missing or stale:
        raise ValueError(f"wording table: no entry for {missing}; no table fails with {stale}")


JUDGED = ("equals", "empty", "filled")
CONDITIONS = ("exists", "absent", *JUDGED)
ACTIONS = ("click", "fill", "paste", "clear", "scroll")

PAGE = """([probes, find]) => {
__PRELUDE__
const FIELDS = { __FIELDS__ };
const element = ([name, arg]) => (FIELDS[name].find ? FIELDS[name].find(arg) : document.documentElement);
if (find) return element(find) || null;
const none = (v) => v === 0 || v === '' || (Array.isArray(v) && !v.length);
return probes.map(([name, arg, op, want]) => {
  const f = FIELDS[name]; const el = element([name, arg]);
  let v = !el ? null : f.read ? f.read(el, arg) : el.innerText ?? el.textContent; if (v === undefined) v = null;
  const fold = (x) => JSON.stringify(f.same && typeof x === 'string' ? f.same(x) : x);
  const holds = op === 'absent' ? v === null : v !== null && (op === 'exists'
    || (op === 'equals' && fold(v) === fold(want)) || (op === 'empty' && none(v)) || (op === 'filled' && !none(v)));
  return [v, holds]; }); }"""

ENGINE = """async (page) => {
const B = JSON.parse(__BATCH__);
__MOVE__
const inPage = __PAGE__;
const held = new Map(); let dismissed = 0, deadline = 0;
const wait = () => { deadline = Date.now() + B.wait; };
const late = () => Date.now() >= deadline;
const tick = () => page.waitForTimeout(B.poll);
const look = async (probes) => { const all = probes.concat(B.dialogs.map((d) => d.when));
  const got = await page.evaluate(inPage, [all, null]); const now = Date.now();
  return got.map(([v, holds], i) => { const key = JSON.stringify(all[i].slice(0, 2)); const json = JSON.stringify(v);
    if (!held.has(key) || held.get(key).json !== json) held.set(key, { json, since: now });
    return { v, json, holds, settled: now - held.get(key).since >= all[i][4] }; }); };
const handle = async (ref) => (await page.evaluateHandle(inPage, [[], ref])).asElement();
const observe = async (probes) => { for (;;) { const out = await look(probes);
  const at = B.dialogs.findIndex((d, i) => out[probes.length + i].holds && out[probes.length + i].settled);
  if (at < 0 || dismissed >= B.most_dialogs) return out.slice(0, probes.length);
  const button = await handle(B.dialogs[at].click); dismissed++;
  if (button) { await move(button); await button.click({ timeout: B.click }).catch(() => {}); }
  while (!late() && (await look([]))[at].holds) await tick(); } };
const passed = (more) => ({ ok: true, ...more });
const failed = async (kind, more) => { wait(); const seen = await observe(B.witnesses);
  return { ok: false, kind, shown: false, acted: false, ...more, dismissed: dismissed > 0,
    seen: seen.map((s) => s.v) }; };
const ACTIONS = {
  click: async (el) => { await move(el); await el.click({ timeout: B.click }); },
  fill: async (el, S) => { await move(el); await el.focus(); await el.fill(S.text, { timeout: B.click }); },
  paste: async (el, S) => { await el.evaluate((e, t) => { e.focus(); const data = new DataTransfer();
    data.setData('text/plain', t); e.dispatchEvent(new ClipboardEvent('paste',
      { clipboardData: data, bubbles: true, cancelable: true })); }, S.text); await pause(40, 120); },
  clear: async (el) => { await move(el); await el.click({ timeout: B.click }); await pause(40, 120);
    await page.keyboard.press('ControlOrMeta+A'); await page.keyboard.press('Backspace'); },
  scroll: async (el, S) => { await move(el); const height = await el.evaluate((e) => e.clientHeight);
    await page.mouse.wheel(0, S.by * Math.floor(height * (0.6 + Math.random() * 0.3))); await pause(700, 1300); },
};
const STEPS = {
  expect: async (S) => { const gone = S.probe[2] === 'absent';
    for (wait(); ; await tick()) { const [o] = await observe([S.probe]);
      if (gone ? o.holds : o.v !== null && o.settled)
        return o.holds ? passed() : failed(B.kinds.wrong, { shown: true, was: o.v });
      if (late()) return failed(B.kinds.timed_out, { shown: gone, was: gone ? o.v : null }); } },
  act: async (S) => { let el = null, before = null;
    for (wait(); ; await tick()) {
      const o = await observe([S.target].concat(S.changes ? [S.changes] : []));
      if (o[0].v !== null && o[0].settled && (el = await handle(S.target))) { before = o[1]; break; }
      if (late()) return failed(B.kinds.timed_out, {}); }
    try { await ACTIONS[S.action](el, S); } catch (e) { return failed(B.kinds.raised, { acted: true }); }
    if (!S.changes) return passed();
    for (wait(); ; await tick()) { const [o] = await observe([S.changes]);
      if (o.settled && o.json !== before.json) return passed();
      if (late())
        return failed(B.kinds.unchanged, { acted: true, shown: before.v !== null, was: before.v }); } },
  read: async (S) => { for (wait(); ; await tick()) { const o = await observe(S.probes);
    if (o.every((p) => p.settled) || late())
      return passed({ values: o.map((p) => (p.settled ? p.v : null)), holds: o.map((p) => p.settled && p.holds) }); } },
};
const done = [];
for (const S of B.steps) { dismissed = 0; const r = await STEPS[S.kind](S);
  if (!r.ok) return JSON.stringify({ ...r, done }); done.push(r); }
return JSON.stringify({ ok: true, done });
}"""


class Site:
    def __init__(
        self,
        fields: dict[str, Field],
        dialogs: list[Dismiss],
        witnesses: tuple[str, ...] = (),
        wait: float = 10.0,
        prelude: str = "",
    ) -> None:
        self.fields, self.dialogs, self.witnesses, self.wait, self.prelude = fields, dialogs, witnesses, wait, prelude
        for name, f in fields.items():
            if not name.isidentifier() or not (f.find or f.read):
                raise ValueError(f"field {name}: needs a name that is an identifier, and find or read")
        for d in dialogs:
            self._known(d.when.field, set())
            self._known(d.click, set())
            if not fields[d.click.name].find:
                raise ValueError(f"dialog table: {d.click.name} has no find")
        for name in witnesses:
            self._known(FieldRef(name), set())

    def _known(self, ref: FieldRef, supplied: set[str]) -> None:
        if ref.name not in self.fields:
            raise ValueError(f"no field {ref.name}")
        if self.fields[ref.name].takes != (ref.arg is not None):
            raise ValueError(f"field {ref.name}: {'takes' if ref.arg is None else 'takes no'} value")
        self._supplied(ref.arg, supplied)

    @staticmethod
    def _supplied(value, supplied: set[str]) -> None:
        if isinstance(value, Given) and value.name not in supplied:
            raise ValueError(f"given({value.name}) is not a value of the call")

    def _condition(self, c: Condition, supplied: set[str]) -> None:
        if not isinstance(c, Condition) or c.op not in CONDITIONS:
            raise ValueError(f"not a condition: {c!r}")
        self._known(c.field, supplied)
        self._supplied(c.value, supplied)

    def _steps(self, steps, supplied: set[str]) -> None:
        for step in steps:
            if isinstance(step, Expect):
                self._condition(step.condition, supplied)
            elif isinstance(step, Act):
                a = step.action
                if not isinstance(a, Action) or a.op not in ACTIONS or (a.op == "scroll" and a.value not in SCROLLS):
                    raise ValueError(f"not an action: {a!r}")
                self._known(a.field, supplied)
                self._supplied(a.value, supplied)
                if not self.fields[a.field.name].find:
                    raise ValueError(f"act on {a.field.name}: the field has no find")
                if step.changes is not None:
                    self._known(step.changes, supplied)
                    if not self.fields[step.changes.name].read:
                        raise ValueError(f"changes {step.changes.name}: the field has no value")
            elif isinstance(step, Read):
                for ref in step.fields:
                    self._known(ref, supplied)
            elif isinstance(step, Repeat):
                if not isinstance(step.most, int) or isinstance(step.most, bool) or step.most < 1:
                    raise ValueError("repeat: most is a whole number from 1")
                if not step.steps:
                    raise ValueError("repeat: no steps")
                if isinstance(step.until, Condition):
                    self._condition(step.until, supplied)
                elif not callable(step.until):
                    raise ValueError("repeat: until is a condition or a function")
                self._steps(step.steps, supplied)
            elif not isinstance(step, Go):
                raise ValueError(f"not a step: {step!r}")

    def check(self, table: list[Step], given: set[str]) -> None:
        """Fails on a table that cannot run: its first step is not `go`, a name that is not a field, `part` on a
        field that takes no value or none on one that does, a `given` the call does not supply, an action on a field
        with no element, `changes` on a field with no value, a `repeat` with no bound."""
        if not table or not isinstance(table[0], Go):
            raise ValueError("a table starts with go")
        self._steps(table, set(given))

    def _probe(self, ref: FieldRef, given: dict, op: str = "exists", value=None) -> list:
        return [ref.name, _value(ref.arg, given), op, _value(value, given), int(self.fields[ref.name].settle * 1000)]

    def _judged(self, c: Condition, given: dict) -> list:
        return self._probe(c.field, given, c.op, c.value)

    def _code(self, steps: list[dict], given: dict) -> str:
        batch = {
            "steps": steps,
            "wait": int(self.wait * 1000),
            "poll": POLL_MS,
            "click": CLICK_MS,
            "most_dialogs": DIALOGS_A_STEP,
            "kinds": {"timed_out": TIMED_OUT, "wrong": WRONG, "raised": RAISED, "unchanged": UNCHANGED},
            "dialogs": [{"when": self._judged(d.when, given), "click": [d.click.name, None]} for d in self.dialogs],
            "witnesses": [self._probe(FieldRef(w), given) for w in self.witnesses],
        }
        table = ", ".join(
            f"{name}: {{ find: {f.find or 'null'}, read: {f.read or 'null'}, same: {f.same or 'null'} }}"
            for name, f in self.fields.items()
        )
        page = PAGE.replace("__PRELUDE__", self.prelude).replace("__FIELDS__", table)
        return (
            ENGINE.replace("__BATCH__", json.dumps(json.dumps(batch)))
            .replace("__MOVE__", human.MOVE)
            .replace("__PAGE__", page)
        )

    def _spec(self, step: Step, given: dict) -> dict:
        if isinstance(step, Read):
            return {"kind": "read", "probes": [self._probe(r, given) for r in step.fields]}
        if isinstance(step, Expect):
            return {"kind": "expect", "probe": self._judged(step.condition, given)}
        a = step.action
        return {
            "kind": "act",
            "action": a.op,
            "target": self._probe(a.field, given),
            "changes": self._probe(step.changes, given) if step.changes else None,
            "text": _value(a.value, given) if a.op in ("fill", "paste") else None,
            "by": SCROLLS.get(a.value, 0) if a.op == "scroll" else 0,
        }

    async def _do(self, page, specs: list[dict], given: dict) -> dict:
        seconds = sum(self.wait * (4 if spec["kind"] == "act" else 2) for spec in specs) + CALL_MARGIN
        return json.loads(await page.run(self._code(specs, given), seconds))

    async def _batch(self, page, batch: list[tuple[tuple[int, ...], Step]], given: dict, values: dict) -> Report | None:
        """One piece of code for steps in a row: reads and expects, ended by an act at most. A page that does not
        answer is reported on the act, which may have begun, or on the first step when the batch has no act."""
        try:
            got = await self._do(page, [self._spec(step, given) for _, step in batch], given)
        except Exception as e:
            acted = isinstance(batch[-1][1], Act)
            index, step = batch[-1] if acted else batch[0]
            return Report(False, values, index, step, kind=LOST, acted=acted, raised=e)
        for (_, step), result in zip(batch, got["done"], strict=False):
            if isinstance(step, Read):
                for ref, value in zip(step.fields, result["values"], strict=True):
                    values.setdefault(ref.name, []).append(value)
        if got["ok"]:
            return None
        index, step = batch[len(got["done"])]
        if isinstance(step, Expect):
            name, condition = step.condition.field.name, step.condition
        elif got["kind"] == UNCHANGED:
            name, condition = step.changes.name, Condition("changes", step.changes)
        else:
            name, condition = step.action.field.name, None if got["kind"] == RAISED else exists(step.action.field)
        return Report(
            False,
            values,
            index,
            step,
            field=name,
            kind=got["kind"],
            condition=condition,
            was=got.get("was") if got["shown"] else ABSENT,
            timed_out=got["kind"] in (TIMED_OUT, UNCHANGED),
            acted=got["acted"],
            dialog_dismissed=got["dismissed"],
            seen={w: v for w, v in zip(self.witnesses, got["seen"], strict=True) if v is not None},
        )

    async def _until(self, page, step: Repeat, index: tuple[int, ...], given: dict, values: dict) -> bool | Report:
        if not isinstance(step.until, Condition):
            return bool(step.until(values, given))
        try:
            looked = await self._do(page, [{"kind": "read", "probes": [self._judged(step.until, given)]}], given)
        except Exception as e:
            return Report(False, values, index, step, kind=LOST, raised=e)
        return looked["done"][0]["holds"][0]

    async def _run(self, page, steps, given: dict, values: dict, above: tuple[int, ...]) -> Report | None:
        batch: list[tuple[tuple[int, ...], Step]] = []
        for i, step in enumerate(steps):
            index = (*above, i)
            if isinstance(step, Expect | Read | Act):
                batch.append((index, step))
                if not isinstance(step, Act):
                    continue
            if batch and (failed := await self._batch(page, batch, given, values)):
                return failed
            batch = []
            if isinstance(step, Go):
                try:
                    await page.go(step.url, step.refresh)
                except Exception as e:
                    return Report(False, values, index, step, kind=RAISED, raised=e)
            elif isinstance(step, Repeat):
                for _ in range(step.most):
                    stop = await self._until(page, step, index, given, values)
                    if isinstance(stop, Report):
                        return stop
                    if stop:
                        break
                    if failed := await self._run(page, step.steps, given, values, index):
                        return failed
        return await self._batch(page, batch, given, values) if batch else None

    async def run(self, page, table: list[Step], given: dict) -> Report:
        """Does the table on `page` (`go(url, refresh)` and `run(code, seconds) -> str`, the application's own) and
        gives what happened. A failed step ends the table; the values read up to it stay in the report."""
        values: dict[str, list] = {}
        return await self._run(page, table, given, values, ()) or Report(True, values)


def _value(value, given: dict):
    return given[value.name] if isinstance(value, Given) else value
