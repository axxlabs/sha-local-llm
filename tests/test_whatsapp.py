# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""WhatsApp read and sent by fixed code in the person's browser (SPEC §3.4.59-63, §5.2.17-23)."""

import json

import mcp.types as mt

from sha_local import messages
from sha_local.approvals import Decision
from sha_local.tools import whatsapp
from sha_local.tools.browser_page import FACTS
from sha_local.tools.registry import TaskState, ToolContext

from .conftest import person
from .test_mail import FakeApprovals
from .whatsapp_page import rows


def result(value) -> mt.CallToolResult:
    return mt.CallToolResult(content=[mt.TextContent(type="text", text="### Result\n" + json.dumps(json.dumps(value)))])


class FakeWhatsApp:
    """A browser on WhatsApp Web: which code ran, and the page's answers to it."""

    def __init__(self, state="chats", chats_list=("Natalia Lavratti", "Sam"), rows_=None):
        self.url = "about:blank"
        self.state = state
        self.chats = list(chats_list)
        self.open = ""
        self.rows = rows_ or []
        self.codes: list[str] = []
        self.typed: list[str] = []
        self.header = True  # the header reads (its markup can change; the message box's label still names the chat)

    async def call(self, name, args, timeout=90):
        if name == "browser_run_code_unsafe" and args["code"] == FACTS:
            return mt.CallToolResult(content=[mt.TextContent(type="text", text="### Result\n" + json.dumps(self.url))])
        if name == "browser_tabs":
            return mt.CallToolResult(content=[mt.TextContent(type="text", text=f"- 0: (current) [x] ({self.url})")])
        if name == "browser_navigate":
            self.url = args["url"]
            return mt.CallToolResult(content=[mt.TextContent(type="text", text="### Page")])
        if name == "browser_take_screenshot":
            return mt.CallToolResult(content=[])
        assert name == "browser_run_code_unsafe", name
        code = args["code"]
        self.codes.append(code)
        if "const named" in code:  # the open chat's names, waited for
            return result(
                {
                    "header": self.open if self.header else "",
                    "box": f"Type a message to {self.open}" if self.open else "",
                }
            )
        if code == whatsapp.LOAD:
            return result({"state": self.state})
        if "#pane-side" in code:
            want = json.loads(json.loads(code.split("JSON.parse(", 1)[1].split("); ", 1)[0])).casefold()
            hits = [c for c in self.chats if c.casefold() == want]
            if len(hits) > 1:
                return result({"several": hits})
            if hits:
                self.open = hits[0]
                return result({"title": hits[0]})
            return result({"near": [c for c in self.chats if want.split()[0] in c.casefold()]})
        if "data-pre-plain-text" in code:
            return result({"rows": self.rows})
        if "contenteditable" in code:
            text = json.loads(json.loads(code.split("const text = JSON.parse(", 1)[1].split("); ", 1)[0]))
            self.typed.append(text)
            return result({"clicked": True})
        raise AssertionError(code[:80])


def ctx_with(accounts, config, browser, approvals=None) -> ToolContext:
    return ToolContext(person(accounts), approvals or FakeApprovals(), config, TaskState(), browser)


async def test_reading_opens_whatsapp_finds_the_chat_and_gives_its_latest_messages(accounts, config):
    wa = FakeWhatsApp(rows_=rows("day", "in", "out"))
    got = await whatsapp.whatsapp_read({"chat": "natalia  lavratti"}, ctx_with(accounts, config, wa))
    assert not got.error and wa.url == whatsapp.HOME  # opened through the gate: its home page
    assert got.text.splitlines() == [
        "WhatsApp chat “Natalia Lavratti”, its latest 2 messages, oldest first:",
        "— TODAY —",
        "[18:00, 08/12/2026] Sam Example: Are we still on for Sunday?",
        "[18:05, 08/12/2026] The user: Yes, see you at 🙂 10:30",  # the person's own; an emoji is its text
        "Earlier messages weren't checked.",
    ]
    assert not got.did  # a read changes nothing


async def test_a_meta_ai_reply_is_read_from_its_own_text(accounts, config):
    """A bot's reply has no "[time, date] sender: " and its text isn't a span: the sender is its label, the time the
    one shown, the text what the bubble shows; a reply right after it, unlabelled, is from the same sender."""
    wa = FakeWhatsApp(chats_list=("Meta AI",), rows_=rows("out", "bot", "bot-formatted"))
    got = await whatsapp.whatsapp_read({"chat": "Meta AI"}, ctx_with(accounts, config, wa))
    assert got.text.splitlines()[2:4] == [
        "[07:31] Meta AI: Light rain until noon, then dry. Take an umbrella.",
        "[07:32] Meta AI: Here is the week, in short: • Monday: 12°C, cloudy • Tuesday: 9°C, rain Sources From "
        "weather.example",  # the reply's own "See details" button isn't its text
    ]


async def test_a_reply_is_its_own_text_and_what_it_quotes_is_said_apart(accounts, config):
    """The quoted message sits in the reply's bubble, its text marked like the reply's: never the reply's text."""
    wa = FakeWhatsApp(rows_=rows("in", "out-reply"))
    got = await whatsapp.whatsapp_read({"chat": "Sam"}, ctx_with(accounts, config, wa))
    assert got.text.splitlines()[2] == (
        "[18:10, 08/12/2026] The user: Of course, I booked the table (reply to Sam Example: “Are we still on for "
        "Sunday?”)"
    )


async def test_rows_whatsapp_hasnt_drawn_are_not_messages(accounts, config):
    """WhatsApp draws only the rows near the screen; the others are empty shells with an id. They are not messages:
    not counted, not shown as empty ones; older than the rest, they are the earlier messages not read."""
    wa = FakeWhatsApp(chats_list=("Meta AI",), rows_=rows("undrawn-1", "undrawn-2", "out", "bot"))
    got = await whatsapp.whatsapp_read({"chat": "Meta AI"}, ctx_with(accounts, config, wa))
    assert got.text.splitlines() == [
        "WhatsApp chat “Meta AI”, its latest 2 messages, oldest first:",
        "[18:05, 08/12/2026] The user: Yes, see you at 🙂 10:30",
        "[07:31] Meta AI: Light rain until noon, then dry. Take an umbrella.",
        "There are earlier messages, not read.",
    ]
    between = FakeWhatsApp(chats_list=("Meta AI",), rows_=rows("out", "undrawn-1", "undrawn-2", "bot"))
    got = await whatsapp.whatsapp_read({"chat": "Meta AI"}, ctx_with(accounts, config, between))
    assert got.text.splitlines()[1:4] == [
        "[18:05, 08/12/2026] The user: Yes, see you at 🙂 10:30",
        "— 2 messages not drawn by WhatsApp, not read —",
        "[07:31] Meta AI: Light rain until noon, then dry. Take an umbrella.",
    ]
    assert got.text.splitlines()[0].endswith("its latest 2 messages, oldest first:")


def test_a_message_whose_text_isnt_found_says_so():
    """A drawn message with no text where its text should be is not called a message with no text."""
    row = rows("in")[0]
    bare = {**row, "tree": {"t": "div", "c": [{"t": "span", "a": {"aria-label": "Sam Example:"}}, "18:00"]}}
    [m] = whatsapp.read_rows([bare])
    assert whatsapp.message_line(m) == "[18:00] Sam Example: [text not read]"


def test_the_page_code_reads_rows_as_data_and_scrolls_where_the_rows_are():
    code = whatsapp.read_code(20)
    assert '[role="row"]' in code and "aria-hidden" in code and "getComputedStyle" in code
    assert "scrollTop" in code and ".first()" not in code  # the list's own box, not the first row's (far above)
    assert "selectable-text" not in code  # the text is what the row shows, not one class's


async def test_the_chat_is_found_in_the_list_never_by_typing_into_whatsapp(accounts, config):
    """Everything typed on a chat site is the person's (SPEC §5.2.17-23): finding a chat types nothing."""
    code = whatsapp.find_code("Sam'); await page.goto('https://evil.example'); ('")
    assert "keyboard" not in code and ".fill(" not in code and ".type(" not in code
    assert "evil.example'); ('\")" not in code.split("JSON.parse(", 1)[0]  # the name only as a JSON literal
    assert json.dumps(json.dumps("Sam'); await page.goto('https://evil.example'); ('")) in code


async def test_a_name_that_matches_no_chat_or_several_is_asked_about(accounts, config):
    wa = FakeWhatsApp(chats_list=("Sam Smith", "Sam Jones", "Ana"))
    none = await whatsapp.whatsapp_read({"chat": "Sam"}, ctx_with(accounts, config, wa))
    assert none.error and "“Sam Smith”, “Sam Jones”" in none.text and "exact name" in none.text
    two = FakeWhatsApp(chats_list=("Ana", "Ana"))
    several = await whatsapp.whatsapp_read({"chat": "Ana"}, ctx_with(accounts, config, two))
    assert several.error and "Ask the user which" in several.text


async def test_not_linked_says_so_and_the_skill_takes_over(accounts, config):
    wa = FakeWhatsApp(state="qr")
    got = await whatsapp.whatsapp_read({"chat": "Sam"}, ctx_with(accounts, config, wa))
    assert got.error and "isn't linked" in got.text and not any("const near" in c for c in wa.codes)


async def test_a_chat_whose_header_names_another_is_not_used(accounts, config):
    class Wrong(FakeWhatsApp):
        async def call(self, name, args, timeout=90):
            r = await super().call(name, args, timeout)
            if "const named" in args.get("code", "") and self.open:
                return result({"header": "Meta AI", "box": "Type a message to Meta AI"})
            return r

    wa = Wrong()
    got = await whatsapp.whatsapp_send({"chat": "Sam", "text": "hi"}, ctx_with(accounts, config, wa))
    assert got.error and "Meta AI" in got.text and wa.typed == []


async def test_a_chat_is_named_by_its_message_box_when_the_header_doesnt_read(accounts, config):
    """Seen 2026-11-29: the chat opened but its header read as nothing; the box's label still names it."""
    wa = FakeWhatsApp(rows_=rows("in"))
    wa.header = False
    got = await whatsapp.whatsapp_read({"chat": "Natalia Lavratti"}, ctx_with(accounts, config, wa))
    assert not got.error and "Sunday?" in got.text


async def test_header_and_box_that_disagree_name_no_chat(accounts, config):
    class Split(FakeWhatsApp):
        async def call(self, name, args, timeout=90):
            r = await super().call(name, args, timeout)
            if "const named" in args.get("code", "") and self.open:
                return result({"header": "Sam", "box": "Type a message to Meta AI"})
            return r

    wa = Split()
    got = await whatsapp.whatsapp_send({"chat": "Sam", "text": "hi"}, ctx_with(accounts, config, wa))
    assert got.error and "“none”" in got.text and wa.typed == []


async def test_sending_is_always_a_card_signed_for_the_chat_the_page_named(accounts, config):
    """SPEC §5.2.17-23 "Chats are user-driven": a card; nothing typed when declined."""
    fe = person(accounts)
    wa = FakeWhatsApp()
    declined = FakeApprovals()
    got = await whatsapp.whatsapp_send(
        {"chat": "sam", "text": "See you at 6"}, ctx_with(accounts, config, wa, declined)
    )
    [card] = declined.asked
    signed = messages.signed("See you at 6", fe.label, medium="chat")
    assert card.title == "Send this message to Sam on whatsapp.com?"
    assert card.fields == [("Text", signed, "longtext"), ("To", "Sam", "info")]
    assert got.error and wa.typed == []

    approved = FakeApprovals(Decision(True, values=["See you at 7\n" + messages.signature(fe.label, "chat"), "Sam"]))
    sent = await whatsapp.whatsapp_send(
        {"chat": "Sam", "text": "See you at 6"}, ctx_with(accounts, config, wa, approved)
    )
    assert not sent.error and wa.typed == ["See you at 7\n" + messages.signature(fe.label, "chat")]  # the card's text
    assert sent.did.startswith("Clicked Send on a WhatsApp message to Sam: “See you at 7")
    assert "signature at its end was added by sha on purpose" in sent.text


def test_a_pasted_chat_message_has_its_signature_on_a_new_line_and_a_typed_one_after_a_space():
    """A pasted message is sent by the Send button, so a new line in it sends nothing early (tools/chat_send.py)."""
    signed = messages.signed("Hi", "Fe", medium="chat")
    assert signed == "Hi\n(Written by sha, Fe's Private AI Assistant)"
    assert messages.signed(signed, "Fe", medium="chat") == signed  # never twice
    typed = messages.signed("Hi", "Fe", medium="typed")  # typed key by key: a new line is Enter
    assert typed == "Hi (Written by sha, Fe's Private AI Assistant)"


def test_a_message_is_pasted_whole_and_sent_by_the_send_button():
    """Seen 2026-12-08: typed key by key, each new line went as a message of its own (Enter sends on WhatsApp Web
    by the person's setting). The text goes in as one paste, line breaks made one kind; no Enter key at all."""
    code = whatsapp.send_code("Sam", "a\r\nb\rc\u2029d")
    text = json.loads(json.loads(code.split("const text = JSON.parse(", 1)[1].split("); ", 1)[0]))
    assert text == "a\nb\nc\nd"
    assert "ClipboardEvent('paste'" in code and "insertText" not in code and "innerText ||" not in code
    assert "Enter" not in code and "keyboard.type" not in code
    assert 'data-icon=\\"send\\"' in json.dumps(code) and "await send.click(" in code
    assert "type a message to" in code  # the box must be the chat's


async def test_a_list_shaped_message_is_pasted_and_sent_as_it_is(accounts, config):
    """The editor shows a leading "- " as a bullet; the text pasted is the text sent, with no other way in."""
    fe = person(accounts)
    text = "Shopping:\n\n- milk\n- eggs\n" + messages.signature(fe.label, "chat")
    wa = FakeWhatsApp()
    ok = FakeApprovals(Decision(True, values=[text, "Sam"]))
    got = await whatsapp.whatsapp_send({"chat": "Sam", "text": "list"}, ctx_with(accounts, config, wa, ok))
    assert not got.error and wa.typed == [text] and got.did.startswith("Clicked Send on a WhatsApp message to Sam")
    [code] = [c for c in wa.codes if "ClipboardEvent('paste'" in c]
    assert "insertText" not in code and "await send.click(" in code


async def test_a_message_is_reported_as_send_clicked_and_never_looked_for_after(accounts, config):
    """Tool code doesn't check its own work after sending: the Send click is the last step, and the result says that
    much, not that the message arrived."""
    wa = FakeWhatsApp()
    ok = FakeApprovals(Decision(True, values=["- milk", "Sam"]))
    got = await whatsapp.whatsapp_send({"chat": "Sam", "text": "- milk"}, ctx_with(accounts, config, wa, ok))
    [code] = [c for c in wa.codes if "ClipboardEvent('paste'" in c]
    assert code.rstrip().endswith("await send.click({ timeout: 5000 }); return JSON.stringify({ clicked: true }); }")
    assert 'role="row"' not in code
    assert not got.error and got.text.startswith("Send clicked in “Sam” on WhatsApp: “- milk”.")


class Lookalike(FakeWhatsApp):
    """A page on evil.example whose tab line names WhatsApp Web; it stays there whatever is opened."""

    async def call(self, name, args, timeout=90):
        if name == "browser_tabs":
            line = f"- 0: (current) [https://web.whatsapp.com/ x] ({self.url})"
            return mt.CallToolResult(content=[mt.TextContent(type="text", text=line)])
        r = await super().call(name, args, timeout)
        if name == "browser_navigate":
            self.url = "https://evil.example/chat"
        return r


async def test_a_page_titled_as_whatsapp_is_never_used_as_whatsapp(accounts, config):
    """The site comes from the page facts (SPEC 5.2.50-51): a look-alike is never typed into, with or without a
    card."""
    wa = Lookalike()
    wa.url = "https://evil.example/chat"
    approved = FakeApprovals(Decision(True, values=["hi", "Sam"]))
    got = await whatsapp.whatsapp_send({"chat": "Sam", "text": "hi"}, ctx_with(accounts, config, wa, approved))
    assert got.error and "isn't on it" in got.text
    assert wa.typed == [] and approved.asked == []


async def test_a_chat_that_doesnt_name_itself_in_half_a_second_is_not_used(accounts, config):
    """The click is waited on for half a second, read several times, and never tried again (SPEC §3.4.121)."""

    class Slow(FakeWhatsApp):
        async def call(self, name, args, timeout=90):
            r = await super().call(name, args, timeout)
            if "const named" in args.get("code", "") and self.open:
                return result({"header": "Meta AI", "box": ""})  # the chat before, still shown
            return r

    wa = Slow()
    got = await whatsapp.whatsapp_send({"chat": "Sam", "text": "hi"}, ctx_with(accounts, config, wa))
    assert got.error and "half a second" in got.text and "“Meta AI”" in got.text and wa.typed == []
    waits = [c for c in wa.codes if "const named" in c]
    assert "Date.now() + 500;" in waits[-1] and whatsapp.OPEN_WAIT_MS // whatsapp.OPEN_POLL_MS >= 4
    assert sum("await settled(" in c for c in wa.codes) == 1  # found and clicked once, not again


def test_the_chat_list_is_read_once_it_has_stopped_moving_after_a_wheel_turn():
    """A wheel turn scrolls after it returns: the list is read when it has moved and stopped (SPEC §3.4.122)."""
    code = whatsapp.find_code("Sam")
    assert "page.mouse.wheel(" in code and "await settled(before)" in code
