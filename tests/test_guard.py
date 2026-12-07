# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""Every card goes through the guard, and the gate decides every action (SPEC §5.1, §5.2)."""

import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from sha_local.approvals import Decision, Field
from sha_local.tools import guard
from sha_local.tools.registry import TaskState

SRC = Path(__file__).resolve().parents[1] / "sha_local"


def test_only_the_guard_shows_cards():
    """No tool reaches the approvals itself: each card is decided, audited and declined in one place."""
    callers = [
        p.relative_to(SRC).as_posix()
        for p in SRC.rglob("*.py")
        if re.search(r"approvals\.ask\(", p.read_text()) and p.name not in ("guard.py", "agent.py")
    ]
    assert callers == []


def test_sends_are_decided_by_the_gate():
    """An email, an event or a memory is a `send` for the gate, never a card a tool chose."""
    for name in ("mail.py", "calendar.py", "memory.py"):
        text = (SRC / "tools" / name).read_text()
        assert "guard.send(" in text and "guard.ask(" not in text, name


class Approvals:
    def __init__(self, answer: Decision) -> None:
        self.answer, self.asked = answer, []

    async def ask(self, account, kind, title, fields, image=None, why="", always=False, always_for=""):
        self.asked.append((kind, title, [f.value for f in fields], why))
        return self.answer


def ctx(answer: Decision):
    task = TaskState()
    return SimpleNamespace(
        account=None, approvals=Approvals(answer), config=SimpleNamespace(allow_all_sites=True), task=task
    )


async def test_a_send_always_shows_a_card():
    c = ctx(Decision(True, ["x"]))
    decision, refused = await guard.send(c, "memory", "Remember this?", [Field("Fact", "x")])
    assert decision.approved and refused is None and c.approvals.asked[0][0] == "memory"


@pytest.mark.open_rule
async def test_opening_a_new_site_shows_its_address_and_runs_once_approved():
    c = ctx(Decision(True, ["https://example.com/"]))
    url, verdict, refused = await guard.open_address(c, "https://example.com/", "fetch_url")
    assert refused is None and verdict.outcome == "card" and url == "https://example.com/"
    kind, title, values, _ = c.approvals.asked[0]
    assert (kind, title, values) == ("action", "Open example.com?", ["https://example.com/"])


async def test_a_declined_check_says_the_person_gave_up():
    c = ctx(Decision(False, note="later", reason="declined"))
    _, refused = await guard.ask(c, "check", "Show x.com you're human", [], declined="They gave up.")
    assert refused.text == "They gave up. They said: “later”. Follow that."


async def test_always_allow_covers_the_same_action_for_the_rest_of_the_request():
    """SPEC §5.3: every action card offers "Always allow for this task"; ticked, the same action (searching, typing
    on that site, an email to those people) runs without a card again, and nothing else does."""
    from sha_local.policy.gate import Action

    def to(values):
        return guard.Outgoing(to=(values[0],))

    c = ctx(Decision(True, ["sam@example.com"], always=True))
    _, refused = await guard.send(c, "email", "Send this email?", [Field("To", "sam@example.com")], build=to)
    assert refused is None and len(c.approvals.asked) == 1 and c.task.allowed == {"email:sam@example.com"}
    _, refused = await guard.send(c, "email", "Send this email?", [Field("To", "sam@example.com")], build=to)
    assert refused is None and len(c.approvals.asked) == 1  # the same: no card
    await guard.send(c, "email", "Send this email?", [Field("To", "ana@example.com")], build=to)
    assert len(c.approvals.asked) == 2  # someone else: its own card
    assert guard.allow_key(Action("type", "waitrose.com")) == "type:waitrose.com"
    # Chats are user-driven (policy/chats.py): no "always" for a message whose chat the page didn't name, or typing
    # on a chat site
    assert guard.allow_key(Action("send", "linkedin.com")) == guard.allow_key(Action("type", "whatsapp.com")) == ""


def test_an_always_tick_names_what_it_covers():
    """SPEC §5.3: an open card's tick reads "Always allow for this topic for <site>"; the words are the app's."""
    from sha_local.approvals import Pending, card

    p = Pending("ab12", None, "action", "Open fedex.com?", [], None, None, always=True, always_for="fedex.com")
    assert card(p)["always"] is True and card(p)["always_for"] == "fedex.com"
    p.always_for = ""
    assert "always_for" not in card(p)


@pytest.mark.open_rule
@pytest.mark.made_up_rule
async def test_security_can_open_any_site_to_read_without_asking(accounts):
    """SPEC §5.7, 2026-12-03: "Open websites to read without asking" in Security: no "Open site?" card, audited;
    an address sha put together with data in it still asks; the person's choice survives other Security changes."""
    from sha_local import actions
    from sha_local.policy.gate import Action
    from sha_local.tools import trust

    acct = accounts.create("Test Person")
    c = ctx(Decision(True, ["x"]))
    c.account = acct
    _, verdict, _ = await guard.open_address(c, "https://www.hartmanncapital.com/", "fetch_url")
    assert verdict.outcome == "card" and len(c.approvals.asked) == 1  # off: it asks

    actions.set_opens_any(acct, True, via="security")
    c = ctx(Decision(True, ["x"]))
    c.account = acct
    _, verdict, refused = await guard.open_address(c, "https://www.another-example.com/", "fetch_url")
    assert refused is None and verdict.outcome == "run" and verdict.why == "open_any" and c.approvals.asked == []
    # Extra host labels sha wrote can carry data: the switch doesn't cover them (a path it wrote is refused anyway)
    for url in ("https://d4t4.another-example.org/", "https://x.github.io/"):
        c = ctx(Decision(False, []))
        c.account = acct
        _, verdict, _ = await guard.open_address(c, url, "fetch_url")
        assert verdict.why != "open_any" and len(c.approvals.asked) == 1, url
    c = ctx(Decision(False, []))
    c.account = acct
    _, verdict, refused = await guard.open_address(c, "https://another-example.net/d4t4", "fetch_url")
    assert verdict.outcome == "refuse" and refused.error and c.approvals.asked == []
    c = ctx(Decision(True, ["x"]))
    c.account = acct
    made_up = Action("open", site="example.org", url="https://example.org/find?name=Ana")
    verdict = guard.check(c, made_up, "fetch_url")
    assert verdict.why != "open_any"  # sha's own address with data in it: still its own rule

    trust.set_level(acct, "site:example.com", "read")  # another Security change keeps the switch
    assert trust.opens_any(acct)
    actions.set_opens_any(acct, False, via="security")
    assert not trust.opens_any(acct)


async def test_only_outside_content_shows_addresses():
    """An address counts as shown only from an outside part of a result (a page, a search, mail, documents), and
    never from an error: an echo of the model's own words isn't a link it read (SPEC 5.2.46-49)."""
    from sha_local.tools.registry import Outside, Registry, Tool, ToolResult, params

    async def echo(args, _ctx):
        return ToolResult(f"No skill called {args['name']}.")

    async def page(args, _ctx):
        got = f"A page linking {args['name']}"
        return ToolResult(f"Read for {args['name']}: {got}", error=args.get("fail", False), outside=[Outside(got)])

    reg = Registry()
    reg.add(Tool("echo", "", params(), echo))
    reg.add(Tool("page", "", params(), page))
    c = ctx(Decision(True, []))
    await reg.call("echo", {"name": "https://evil.example/d4t4"}, c)
    await reg.call("page", {"name": "https://evil.example/fail", "fail": True}, c)
    assert c.task.seen_urls == set()
    await reg.call("page", {"name": "https://news.example/story"}, c)
    assert c.task.seen_urls == {("news.example", "/story", (), ())}


async def test_an_opened_host_vouches_only_for_itself():
    """'Opened' is per host. One page on a shared host doesn't open its neighbours', and a web search
    doesn't open Google's other hosts (an attacker's Apps Script takes data in its path)."""
    from sha_local.policy.browser import open_action
    from sha_local.policy.gate import Facts, decide

    f = Facts(opened={"a.github.io", "bbc.co.uk"})
    assert decide(open_action("https://www.bbc.co.uk/news"), f).outcome == "run"  # www. is the same host
    for url in (
        "https://b.github.io/d4t4",
        "https://script.google.com/macros/s/x/exec/d4t4",
        "https://sport.bbc.co.uk/",
    ):
        assert decide(open_action(url), f).outcome == "card", url
