# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""WhatsApp Web, read and sent in the person's own browser by the step tables of tools/whatsapp_page.py.

Each tool does its tables with tools/site.py and words the report. Every call loads WhatsApp Web anew. The model
names a chat; the table types the name into the search box, clicks the one chat or contact result titled exactly
that name and waits for the header to name it. Each wait ends when its part of the page shows, 10 seconds at most;
the part is then judged once. Sending is a card like any message typed on a site, then the text pasted in one piece
and the Send button clicked, the header checked right before; nothing reads the chat's messages after. A failed
send leaves the text in the box. Listing reads the chat list's rows and opens no chat.

Each tool has a wording table: one entry for every failure its tables can report, checked when this module loads.
The step code runs through `browser_run_code_unsafe`, a tool the model can't call; its results echo the code, so
they're read here and never passed on.
"""

from __future__ import annotations

import datetime as dt
import logging
import re

from .. import dates, messages
from ..approvals import Field
from ..policy import chats
from ..policy.gate import Action
from ..policy.urls import host_of
from . import chat_send, guard
from .browser_page import code_result, page_url, place
from .registry import (
    PRIVATE_READ,
    TOPIC,
    Outside,
    Tool,
    ToolContext,
    ToolResult,
    bounded,
    integer,
    params,
    string,
)
from .site import ABSENT, LOST, RAISED, TIMED_OUT, UNCHANGED, WRONG, Given, Report, check_wording, worded
from .whatsapp_page import (
    AT_END,
    BEFORE_SEND,
    BOX_EMPTIED,
    BOX_STAYS,
    CLICK_SEND,
    DRAFT_CLEARED,
    HOME,
    LIST_ARCHIVED,
    LIST_CHATS,
    LOAD,
    READ_CHAT,
    SCROLL_BACK,
    SCROLL_TO_END,
    SEND_LOOK,
    SEND_NOW,
    WHATSAPP,
    days_read,
    indexed,
    merged,
    run_from_top,
)

log = logging.getLogger("sha.whatsapp")

SITE = "whatsapp.com"
SOURCE = "a WhatsApp contact"
ENTRY = "Chat"


def held_in(text: str, chat: str) -> Outside:
    return Outside(text, kind=ENTRY, name=f"WhatsApp: {chat}")


DEFAULT_COUNT, MAX_COUNT = 5, 50
MAX_CHATS = 20
DAY = r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
MAX_TEXT = 4000
MAX_TITLES = 10
OWNER = "The user"
WAIT = f"{int(WHATSAPP.wait)} seconds"
CHAT_NAMES = {"group": "{name} (group)", "person": "{name}"}
UNKNOWN_KIND = "{name} (group or person not read)"

AGAIN = "Call the tool again."
NOT_LINKED = "WhatsApp Web is not linked in this browser."
NOT_LOADED = f"WhatsApp Web did not load its chats in {WAIT}. {AGAIN}"
NO_ANSWER = "WhatsApp Web did not do what the code expects (the page did not answer). Nothing was {done}."
NOT_THERE = "WhatsApp Web did not do what the code expects (the browser is not on WhatsApp Web)."
NO_BROWSER = "The browser is not available at this time."
DIALOG_STAYS = "WhatsApp Web shows a dialog: “{heading}”{buttons}. Nothing was {done}."
NO_NOTICE = "WhatsApp Web changed: neither a message box nor a notice. Nothing was {done}."
NO_SEARCH_BOX = "WhatsApp Web changed: no search box. Nothing was {done}."
NO_NAME = "WhatsApp Web did not do what the code expects (the name did not go into the search box). "
NO_RESULTS = f"WhatsApp Web did not do what the code expects (the search results did not show in {WAIT}). "
ROW_GONE = "WhatsApp Web did not do what the code expects (the search results changed before the click). "
NOT_OPENED = "No chat was opened. " + AGAIN
NO_HEADER = (
    f"The code clicked “{{chat}}” but WhatsApp showed no chat header in {WAIT}, so the chat is not confirmed. {AGAIN}"
)
OTHER_HEADER = (
    "The code clicked “{chat}” but the header shows another name, so the chat is not confirmed. "
    "Do not call the tool again."
)
CARD_WAITED = "The chat “{chat}” changed while the card waited. Nothing was sent."
NOT_TYPED = f"In the chat “{{chat}}”, the text did not go into the message box; nothing was sent. {AGAIN}"
DRAFT_STAYS = f"In the chat “{{chat}}”, the message box still held a draft; nothing was sent. {AGAIN}"
OTHER_AT_SEND = (
    "In the chat “{chat}”, the header showed another chat before the click on Send; nothing was sent, and the text "
    "can be a draft in the first chat."
)
NO_SEND_BUTTON = "WhatsApp Web changed: no Send button. Nothing was sent."
STILL_IN_BOX = (
    f"In the chat “{{chat}}”, the message box still held the text {WAIT} after the click on Send, so the message was "
    "not sent. The text stays in the box."
)
MAYBE = "The message was sent or was not sent. Read the chat with whatsapp_read before another whatsapp_send call."
NO_MESSAGE_LIST = "WhatsApp Web changed: the open chat showed no message list. Nothing was {done}."
NO_MESSAGES = f"WhatsApp Web did not do what the code expects (the messages did not show in {WAIT}). {AGAIN}"
NOT_AT_END = f"WhatsApp Web did not do what the code expects (the chat did not get to its latest message). {AGAIN}"
NO_CHAT_LIST = "WhatsApp Web changed: no chat list. Nothing was {done}."
NOT_ALL_CHATS = "WhatsApp Web changed: the chat list is not the list of all chats. Nothing was {done}."
NO_DRAWER = "WhatsApp Web changed: the Archived entry did not open the archived chats. Nothing was {done}."
NONE_ARCHIVED = "WhatsApp Web shows no archived chats."
READ_SO_FAR = None


class Elsewhere(Exception):
    pass


class Refused(Exception):
    def __init__(self, result: ToolResult) -> None:
        super().__init__(result.text)
        self.result = result


class Page:
    """The WhatsApp tab for tools/site.py: `go` by the rules for a home page, `run` for one piece of step code. The
    load of the page and the read of its address have the 10 seconds of every other wait."""

    def __init__(self, ctx: ToolContext, tool: str) -> None:
        self.ctx, self.session, self.tool = ctx, ctx.browser, tool

    async def here(self) -> bool:
        return place(await page_url(self.session, WHATSAPP.wait))[0] == SITE

    async def go(self, url: str, refresh: bool) -> None:
        if not refresh and await self.here():
            return
        _, _, refused = await guard.open_address(self.ctx, url, self.tool, own=True)
        if refused:
            raise Refused(refused)
        await self.session.call("browser_navigate", {"url": url}, timeout=WHATSAPP.wait)
        guard.opened(self.ctx, url)
        if not await self.here():
            raise Elsewhere

    async def run(self, code: str, seconds: float) -> str:
        return code_result(await self.session.call("browser_run_code_unsafe", {"code": code}, timeout=seconds))


def evidence(**seen) -> str:
    """What the code compared, a line each, for the step's details."""
    return "\n".join(
        f"{what.replace('_', ' ')}: {value if isinstance(value, bool | int) else f'“{chats.clean(value)}”'}"
        for what, value in seen.items()
    )


def compared(report: Report, given: dict) -> str:
    """The failed condition, the value it had and the short values read, as the evidence part."""
    c = report.condition
    seen: dict = {"check": f"{c.op} {c.field.name}" if c else report.kind}
    if c and c.value is not None:
        seen["wanted"] = given[c.value.name] if isinstance(c.value, Given) else c.value
    if report.kind != RAISED:
        seen["was"] = "not shown" if report.was is ABSENT else report.was
    for name, reads in report.values.items():
        last = reads[-1]
        if isinstance(last, str | bool | int):
            seen[name] = last
        elif isinstance(last, list) and all(isinstance(x, str) for x in last):
            seen |= {name: len(last)} | {f"{name}_{i}": x for i, x in enumerate(last, 1)}
    return evidence(**{k: v if isinstance(v, bool | int | str) else str(v) for k, v in seen.items()})


def _named(titles: list[str]) -> str:
    more = len(titles) - MAX_TITLES
    return ", ".join(f"“{t}”" for t in titles[:MAX_TITLES]) + (f" and {more} more" if more > 0 else "")


def not_there(report: Report, given: dict, done: str) -> ToolResult:
    if isinstance(report.raised, Refused):
        return report.raised.result
    return ToolResult(NOT_THERE if isinstance(report.raised, Elsewhere) else NO_ANSWER.format(done=done), error=True)


def unknown_language(report: Report, given: dict, done: str) -> ToolResult:
    found = {"locales": (report.values.get("page_language") or [None])[-1]}
    return ToolResult(chats.UNKNOWN_LANGUAGE.format(language=chats.language(found)), error=True)


def not_one_chat(report: Report, given: dict, done: str) -> ToolResult:
    name, seen = given["chat"], compared(report, given)
    if report.was:
        text = f"{report.was} chats have the name “{name}”. The tool cannot tell them apart, so it opened none."
        return ToolResult(text, error=True, evidence=seen)
    titles = [chats.clean(t) for t in (report.values.get("result_titles") or [None])[-1] or []]
    others = list(dict.fromkeys(t for t in titles if t))
    shows = f"The search shows these chats: {_named(others)}." if others else "The search shows no chat."
    return ToolResult(
        f"No chat has the name “{name}”. {shows}",
        error=True,
        evidence=seen,
        outside=[Outside(t) for t in others[:MAX_TITLES]],
    )


def none_archived(report: Report, given: dict, done: str) -> ToolResult:
    return ToolResult(NONE_ARCHIVED)


LOAD_WORDS = {
    ("", RAISED): not_there,
    ("app_state", TIMED_OUT): NOT_LOADED,
    ("app_state", WRONG): NOT_LINKED,
    ("language_known", TIMED_OUT): unknown_language,
    ("language_known", WRONG): unknown_language,
}
OPEN_WORDS = LOAD_WORDS | {
    ("search_box", TIMED_OUT): NO_SEARCH_BOX,
    ("search_box", RAISED): NO_NAME + NOT_OPENED,
    ("search_results", TIMED_OUT): NO_RESULTS + NOT_OPENED,
    ("chat_matches", TIMED_OUT): NO_RESULTS + NOT_OPENED,
    ("chat_matches", WRONG): not_one_chat,
    ("chat_row", TIMED_OUT): ROW_GONE + NOT_OPENED,
    ("chat_row", RAISED): ROW_GONE + NOT_OPENED,
    ("chat_title", TIMED_OUT): NO_HEADER,
    ("chat_title", WRONG): OTHER_HEADER,
}
SEND_WORDS = OPEN_WORDS | {
    ("composer", TIMED_OUT): NO_NOTICE,
    (BOX_STAYS, TIMED_OUT): CARD_WAITED,
    (BOX_STAYS, WRONG): CARD_WAITED,
    ("chat_kind", TIMED_OUT): CARD_WAITED,
    ("chat_kind", WRONG): CARD_WAITED,
    ("message_box", TIMED_OUT): NOT_TYPED,
    ("message_box", RAISED): NOT_TYPED,
    ("message_box", WRONG): NOT_TYPED,
    (DRAFT_CLEARED, TIMED_OUT): DRAFT_STAYS,
    (DRAFT_CLEARED, WRONG): DRAFT_STAYS,
    (BEFORE_SEND, TIMED_OUT): OTHER_AT_SEND,
    (BEFORE_SEND, WRONG): OTHER_AT_SEND,
    ("send_button", TIMED_OUT): NO_SEND_BUTTON,
    ("send_button", RAISED): MAYBE,
    ("message_box", UNCHANGED): STILL_IN_BOX,
    (BOX_EMPTIED, TIMED_OUT): MAYBE,
    (BOX_EMPTIED, WRONG): MAYBE,
}
READ_WORDS = OPEN_WORDS | {
    ("message_list", TIMED_OUT): NO_MESSAGE_LIST,
    ("message_rows", TIMED_OUT): NO_MESSAGES,
    (SCROLL_TO_END, TIMED_OUT): NOT_AT_END,
    (SCROLL_TO_END, RAISED): NOT_AT_END,
    (SCROLL_TO_END, UNCHANGED): NOT_AT_END,
    (AT_END, TIMED_OUT): NOT_AT_END,
    (AT_END, WRONG): NOT_AT_END,
    (SCROLL_BACK, TIMED_OUT): READ_SO_FAR,
    (SCROLL_BACK, RAISED): READ_SO_FAR,
    (SCROLL_BACK, UNCHANGED): READ_SO_FAR,
    ("loading_mark", TIMED_OUT): READ_SO_FAR,
}
LIST_WORDS = LOAD_WORDS | {
    ("chat_rows", TIMED_OUT): NO_CHAT_LIST,
    ("nav_selected", TIMED_OUT): NOT_ALL_CHATS,
    ("nav_selected", WRONG): NOT_ALL_CHATS,
    ("chat_filter", TIMED_OUT): NOT_ALL_CHATS,
    ("chat_filter", WRONG): NOT_ALL_CHATS,
    ("chat_list", TIMED_OUT): READ_SO_FAR,
    ("chat_list", RAISED): READ_SO_FAR,
    ("chat_list_position", UNCHANGED): READ_SO_FAR,
}
ARCHIVED_WORDS = LOAD_WORDS | {
    ("has_archived", TIMED_OUT): NO_CHAT_LIST,
    ("has_archived", WRONG): none_archived,
    ("archived_entry", TIMED_OUT): NO_DRAWER,
    ("archived_entry", RAISED): NO_DRAWER,
    ("archived_rows", TIMED_OUT): NO_DRAWER,
    ("archived_drawer", TIMED_OUT): READ_SO_FAR,
    ("archived_drawer", RAISED): READ_SO_FAR,
    ("archived_position", UNCHANGED): READ_SO_FAR,
}
check_wording([SEND_LOOK, SEND_NOW], SEND_WORDS)
check_wording([READ_CHAT], READ_WORDS)
check_wording([LIST_CHATS], LIST_WORDS)
check_wording([LIST_ARCHIVED], ARCHIVED_WORDS)


def unsent(report: Report) -> bool:
    """Whether the failed send did nothing that cannot be undone: the click on Send had not started."""
    return report.step is not BOX_EMPTIED and not (report.step is CLICK_SEND and report.acted)


def serves_no_chat(report: Report) -> bool:
    return report.kind == LOST or "dialog" in report.seen or report.field == "search_box" or report.step in LOAD


async def drive(
    page: Page, table: list, given: dict, wording: dict, done: str = "done", undone=lambda report: True
) -> tuple[Report, ToolResult | None]:
    """One table done and its failure worded: (the report, the result to give in place of going on). A QR code gets
    the hand-over card and the table once more. A failure with a dialog closed and nothing done that cannot be undone
    gets the table once more. A wording entry of READ_SO_FAR is no failure: the values read stand."""
    report = await WHATSAPP.run(page, table, given)
    if not report.ok and (report.field, report.was) == ("app_state", "qr"):
        if refused := await guard.hand_over(page.ctx, host_of(HOME)):
            return report, refused
        report = await WHATSAPP.run(page, table, given)
    elif not report.ok and report.dialog_dismissed and "dialog" not in report.seen and undone(report):
        report = await WHATSAPP.run(page, table, given)
    if report.ok:
        return report, None
    log.warning("%s: %s %s at step %s", page.tool, report.field or "page", report.kind, report.index)
    if (dialog := report.seen.get("dialog")) and undone(report):
        names = dialog.get("names") or []
        log.warning("whatsapp dialog stays: %d buttons", len(names))
        shown = ", ".join(f"“{n}”" for n in dict.fromkeys(chats.clean(n) for n in names) if n)
        buttons = f" with the buttons {shown}" if shown else ""
        text = DIALOG_STAYS.format(heading=chats.clean(dialog.get("heading")), buttons=buttons, done=done)
        return report, ToolResult(text, error=True)
    if report.kind == LOST:
        return report, ToolResult(NO_ANSWER.format(done=done) if undone(report) else MAYBE, error=True)
    entry = worded(wording, report.step, report.field, report.kind)
    if entry is READ_SO_FAR:
        return report, None
    if callable(entry):
        return report, entry(report, given, done)
    text = entry.format(chat=given.get("chat", ""), done=done)
    return report, ToolResult(text, error=True, evidence=compared(report, given))


KINDS = {
    "ic-image": "photo",
    "ic-videocam": "video",
    "ic-keyboard-voice-filled": "voice note",
    "ic-description": "file",
    "ic-gif-box": "GIF",
    "wds-ic-sticker": "sticker",
    "ic-person": "contact",
}


def chat_line(row: dict) -> str:
    """One chat for the model: its name, then what its row shows; a row showing something other than a last message
    (a draft, someone typing) says it between dashes."""
    marks = [
        " ".join(str(row.get("time") or "").split()),
        f"{unread} unread" if (unread := str(row.get("unread") or "").strip()) else "",
        f"{missed} missed calls" if (missed := str(row.get("missed") or "").strip()) else "",
        "pinned" if row.get("pinned") else "",
        "muted" if row.get("muted") else "",
        "the user's own chat" if row.get("yourself") else "",
    ]
    line = _line(row.get("last")) if row.get("mine") else _line(row.get("line"))
    kind = next((KINDS[i] for i in row.get("icons") or [] if i in KINDS), "")
    body = " ".join(p for p in (f"[{kind}]" if kind else "", line) if p)
    body = f"{OWNER}: {body}" if row.get("mine") else body if row.get("line") else f"— {_line(row.get('other'))} —"
    return ", ".join([f"“{chats.clean(row.get('name'))}”", *(m for m in marks if m)]) + f": {body}"


META = re.compile(r"^\[(?P<when>[^\]]+)\]\s*(?P<who>.*?):\s*$")


def _line(text) -> str:
    return " ".join(str(text or "").split())


def _other(name: str, you: str) -> str:
    """A sender who is not the user, told apart when the name reads as the words for the user."""
    return f"{name} (name of a contact)" if name and chats.norm(name) in (chats.norm(OWNER), chats.norm(you)) else name


def _replied(quote: dict | None, you: str) -> tuple[str, str] | None:
    if not quote:
        return None
    author = chats.clean(quote.get("author"))
    return (OWNER if quote.get("mine") else _other(author, "")), _line(quote.get("text"))


def read_rows(rows: list, you: str, latest: str) -> list[dict]:
    """The rows and day labels read, oldest first, each as what the page marks it. A message with no sender of its
    own has its run's: from the message with a tail to the next tail, day, line or undrawn row."""
    out: list[dict] = []
    day, run = "", None
    for r in rows:
        if "day" in r:
            day, run = _line(r["day"]), None
            out.append({"kind": "day", "text": day})
        elif r.get("row") != "message":
            run = None
            if r.get("row") == "undrawn" or _line(r.get("text")):
                out.append(
                    {"kind": "undrawn"} if r.get("row") == "undrawn" else {"kind": "line", "text": _line(r["text"])}
                )
        else:
            meta = META.match(str(r.get("pre") or ""))
            who = chats.clean(meta["who"] if meta else r.get("author") or r.get("label"))
            if r.get("tail"):
                run = {"mine": r["tail"] == "tail-out", "who": who}
            mine = bool(r.get("tick")) or bool(run and run["mine"])
            quote = r.get("quote") if isinstance(r.get("quote"), dict) else None
            out.append(
                {
                    "kind": "message",
                    "mine": mine,
                    "who": OWNER if mine else _other(who or (run["who"] if run else ""), you),
                    "when": meta["when"].strip()
                    if meta
                    else f"{_line(r.get('time')) or 'time not shown'}, {day or 'day not shown'}",
                    "text": _line(r.get("text")),
                    "media": " ".join(p for p in (str(r.get("media") or ""), _line(r.get("detail"))) if p),
                    "marks": ["forwarded"] * bool(r.get("forwarded"))
                    + [_line(m) for m in r.get("marks") or []]
                    + ["text cut by WhatsApp"] * bool(r.get("cut")),
                    "replied": _replied(quote, you),
                    "days": days_read(r, latest),
                }
            )
    return out


def message_line(m: dict) -> str:
    """One message for the model: when, who, kind of media (never opened), its text, its marks, what it replies to."""
    if m["kind"] in ("line", "day"):
        return f"— {m['text']} —"
    body = " ".join(p for p in (f"[{m['media']}]" if m["media"] else "", m["text"]) if p) or "[unknown kind]"
    body += "".join(f" ({mark})" for mark in m["marks"])
    if m["replied"]:
        author, quoted = m["replied"]
        body += f" (reply to {author}: “{quoted}”)" if author else f" (reply to “{quoted}”)"
    return f"[{m['when']}] {m['who'] or 'sender not shown'}: {body}"


def _undrawn(n: int) -> str:
    return f"— {n} row{'s' if n > 1 else ''} not drawn by WhatsApp, not read —"


def date_orders(read: list[list[dict]]) -> set[str]:
    """The ways the page's dates can be read, month or day first: those that make every date read a real day
    from 2009 to tomorrow."""
    orders = {"md", "dm"}
    for m in (m for rows in read for m in rows if m.get("days")):
        orders -= {o for o in orders if not m["days"].get(o)}
    return orders


def before(rows: list[dict], not_before: str, orders: set[str]) -> list[bool]:
    """Whether each row is before `not_before` however the dates read: a dated message by its own day, any other row by
    the next dated message's day, a day earlier when a day line lies between."""
    out, after, crossed = [], None, False
    for m in reversed(rows):
        if m.get("days"):
            after, crossed = m["days"], False
        out.append(bool(after) and all(after[o] < not_before or (crossed and after[o] == not_before) for o in orders))
        crossed = crossed or m["kind"] == "day"
    return out[::-1]


def chat_result(
    name: str, rows: list[dict], top: bool, phone: bool, count: int, not_before: str, orders: set[str]
) -> ToolResult:
    dated = bool(not_before and orders and any(m.get("days") for m in rows))
    low = max((i + 1 for i, x in enumerate(before(rows, not_before, orders)) if x), default=0) if dated else 0
    window = rows[low:]
    kept: list[dict] = []
    for m in reversed(window):  # the latest `count` messages, with the chat's own lines among them
        if sum(1 for k in kept if k["kind"] == "message") >= count:
            break
        kept.insert(0, m)
    more = len(kept) < len(window)
    while not low and kept and kept[0]["kind"] == "undrawn":  # older than what was read
        kept.pop(0)
        more = True
    lines: list[str] = []
    gap = 0  # messages in a row WhatsApp hasn't drawn
    for m in kept:
        if m["kind"] == "undrawn":
            gap += 1
            continue
        if gap:
            lines.append(_undrawn(gap))
            gap = 0
        lines.append(message_line(m))
    if gap:
        lines.append(_undrawn(gap))
    shown = sum(1 for k in kept if k["kind"] == "message")
    span = f" from {not_before} on" if dated else ""
    if not shown and low:
        return ToolResult(f"The chat “{name}” has no messages{span}.")
    if not shown:
        return ToolResult(f"The chat “{name}” shows no messages.")
    complete = not more and (low or (top and not phone))
    head = f"WhatsApp chat “{name}”, its {'' if complete else 'latest '}{shown} messages{span}, oldest first:"
    tail = [
        f"The chat has earlier messages{span}."
        if more
        else ""
        if low
        else "Older messages are on the phone. The code did not read them."
        if top and phone
        else "WhatsApp shows no older message."
        if top
        else f"The code read back to {next(m['when'] for m in kept if m['kind'] == 'message')} and no further.",
        "The code did not read the days of the messages, so not_before left out no message."
        if not_before and not dated
        else "",
        f"The dates read with the month first or with the day first. The code left out a message only when the "
        f"message is before {not_before} in both readings."
        if dated and len(orders) > 1
        else "",
    ]
    text = "\n".join([head, *lines, *(t for t in tail if t)])
    return ToolResult(text, outside=[held_in(part, name) for part in (name, *lines)])


def _day(args: dict, field: str, today: dt.date) -> str | ToolResult:
    value = args.get(field)
    if value is None:
        return ""
    try:
        day = dt.date.fromisoformat(value) if isinstance(value, str) and re.fullmatch(DAY, value) else None
    except ValueError:
        day = None
    if day is None:
        return ToolResult(f"The argument `{field}` is not valid. Give a day as YYYY-MM-DD.", error=True)
    if day > today:
        return ToolResult(
            f"The argument `{field}` is {value}, which is after today, {today.isoformat()}. "
            "Give today or an earlier day.",
            error=True,
        )
    return value


def chat_read(report: Report, given: dict) -> tuple[str, list[dict], bool, bool] | ToolResult:
    """A chat that was read: (its name as the page shows it, its rows oldest first, whether scrolling up got to the
    top, whether older messages are on the phone), or the part of the page that is missing."""
    values = report.values
    you = chats.words({"locales": values["page_language"][-1]})["you"]
    rows = read_rows(merged(values["message_rows"]), you, given["latest"])
    said = [m for m in rows if m["kind"] == "message"]
    if len(said) >= 3 and not any(m["text"] or m["media"] for m in said):
        log.warning("whatsapp changed: %d messages without text or a known kind", len(said))
        what = f"none of the {len(said)} messages read has text or a known kind"
        return ToolResult(f"WhatsApp Web changed: {what}. Nothing was done.", error=True)
    top = values["message_list_at_top"][-1] is True
    return chats.clean(values["chat_title"][-1]), rows, top, top and values["older_on_phone"][-1] is not None


async def whatsapp_read(args: dict, ctx: ToolContext) -> ToolResult:
    chat = args.get("chat")
    names = [chat] if isinstance(chat, str) else chat
    if not isinstance(names, list) or not names or not all(isinstance(c, str) and chats.clean(c) for c in names):
        return ToolResult("The argument `chat` is not valid. Give the name of a chat, or a list of names.", error=True)
    if len(names) > MAX_CHATS:
        return ToolResult(
            f"The argument `chat` has {len(names)} names. Give a maximum of {MAX_CHATS} names in one call, and call "
            "again for the other names.",
            error=True,
        )
    today = dates.now(ctx.config).date()
    not_before = _day(args, "not_before", today)
    if isinstance(not_before, ToolResult):
        return not_before
    count = bounded(args, "count", 1, MAX_COUNT, DEFAULT_COUNT)
    if isinstance(count, ToolResult):
        return count
    if ctx.browser is None:
        return ToolResult(NO_BROWSER, error=True)
    page = Page(ctx, "whatsapp_read")
    latest = (today + dt.timedelta(days=1)).isoformat()
    done: list = []
    stop = None
    for c in names:
        given = {"chat": chats.clean(c), "count": count, "not_before": not_before, "latest": latest}
        report, failed = await drive(page, READ_CHAT, given, READ_WORDS)
        if failed and serves_no_chat(report):
            stop = failed
            break
        done.append(failed or chat_read(report, given))
    orders = date_orders([d[1] for d in done if not isinstance(d, ToolResult)])
    results = [d if isinstance(d, ToolResult) else chat_result(*d, count, not_before, orders) for d in done]
    if isinstance(chat, str):
        return stop or results[0]
    ok = sum(not r.error for r in results)
    head = f"WhatsApp: {ok} of {len(names)} chats read" + (f", {len(names) - ok} failed." if ok < len(names) else ".")
    parts = [f"“{chats.clean(c)}”: {r.text}" if r.error else r.text for c, r in zip(names, results, strict=False)]
    if stop:
        left = ", ".join(f"“{chats.clean(c)}”" for c in names[len(results) :])
        parts.append(f"{stop.text.replace(' Nothing was done.', '')} These chats were not read: {left}.")
    outside = [o for r in results if not r.error for o in r.outside]
    seen = "\n\n".join(r.evidence for r in results if r.evidence)
    return ToolResult("\n\n".join([head, *parts]), error=not ok, outside=outside, evidence=seen)


async def whatsapp_send(args: dict, ctx: ToolContext) -> ToolResult:
    text = str(args.get("text") or "").strip()
    if not text:
        return ToolResult("The argument `text` is empty, so nothing was sent. Give the message.", error=True)
    if len(text) > MAX_TEXT:
        return ToolResult(
            f"The argument `text` is too long for one WhatsApp message. Give a maximum of {MAX_TEXT} characters.",
            error=True,
        )
    chat = chats.clean(args.get("chat"))
    if not chat:
        return ToolResult("The argument `chat` is empty. Give the name of the chat as WhatsApp shows it.", error=True)
    if ctx.browser is None:
        return ToolResult(NO_BROWSER, error=True)
    page = Page(ctx, "whatsapp_send")
    look, failed = await drive(page, SEND_LOOK, {"chat": chat}, SEND_WORDS, "sent")
    if failed:
        return failed
    name = chats.clean(look.values["chat_title"][-1])
    if look.values["composer"][-1] != "box":
        shows = _line(look.values["composer_notice"][-1])
        return ToolResult(
            f"The chat “{name}” has no message box, and WhatsApp shows “{shows}” in its place. Nothing was sent.",
            error=True,
        )
    kind = look.values["chat_kind"][-1] or ""
    who = CHAT_NAMES.get(kind, UNKNOWN_KIND).format(name=name)
    action = Action("send", SITE, chat=who)
    ruling = guard.check(ctx, action, "whatsapp_send", each_time=not kind)
    if ruling.outcome == "block":
        return guard.blocked(ruling.why)
    signed = messages.signed(text, ctx.account.label, medium="chat")
    if ruling.outcome == "card":
        fields = [Field("Text", signed, "longtext"), Field("To", who, "info")]
        _, refused = await guard.ask(ctx, "browser", f"Send this message on {SITE}?", fields, ruling)
        if refused:
            return refused
        _, failed = await drive(page, SEND_LOOK, {"chat": name}, SEND_WORDS, "sent")
        if failed:
            return failed
    given = {"chat": name, "kind": kind, "text": chat_send.normalise(signed)}
    _, failed = await drive(page, SEND_NOW, given, SEND_WORDS, "sent", unsent)
    if failed:
        return failed
    short = " ".join(signed.split())
    short = short if len(short) <= 160 else short[:160] + "…"
    return ToolResult(
        f"The code clicked Send in the chat “{name}” on WhatsApp with the text “{signed}”.",
        did=f"Clicked Send on a WhatsApp message to {name}: “{short}”",
    )


def _listed(values: dict, count: int, archived: bool) -> ToolResult:
    def changed(what: str) -> ToolResult:
        log.warning("whatsapp changed: %s", what)
        return ToolResult(f"WhatsApp Web changed: {what}. Nothing was done.", error=True)

    rows = indexed(values["archived_rows" if archived else "chat_rows"])
    if any(not chats.clean(r.get("name")) for r in rows.values()):
        return changed("a chat row has no name")
    drawn = run_from_top(rows)
    if archived:
        total = drawn if values["archived_at_end"][-1] is True else None
    elif str(values["chat_total"][0] or "").isdigit():
        total = int(values["chat_total"][0])
    else:
        return changed("the chat list has no chat count")
    if (archived or total) and not rows:
        return changed("no chat rows drawn")
    shown = min(count, drawn)
    lines = [chat_line(rows[i]) for i in range(shown)]
    names = [chats.clean(rows[i].get("name")) for i in range(shown)]
    unread = "" if archived else str(values["archived_unread"][0] or "").strip()
    tail = [
        f"The list has only {total} chats." if total is not None and count > total else "",
        "WhatsApp did not draw the chats after these chats, so the code did not read them."
        if shown < min(count, count if total is None else total)
        else "",
        f"The archived chats show {unread} unread. whatsapp_archived_chats lists the archived chats." if unread else "",
    ]
    if archived:
        counted = f" of {total}" if total is not None else "; the total wasn't counted"
        head = f"WhatsApp archived chats, top first: {shown}{counted}."
    else:
        head = f"WhatsApp chat list, top first: {shown} of its {total} chats."
    return ToolResult(
        "\n".join(lines),
        outside=[held_in(line, name) for line, name in zip(lines, names, strict=True)],
        computer_lines=[head, *(t for t in tail if t)],
        each_line_is_an_entry=True,
    )


async def _list(args: dict, ctx: ToolContext, archived: bool) -> ToolResult:
    count = bounded(args, "count", 1, MAX_COUNT, 0) or ToolResult(
        f"The argument `count` is not valid. Give a whole number from 1 to {MAX_COUNT}.", error=True
    )
    if isinstance(count, ToolResult):
        return count
    if ctx.browser is None:
        return ToolResult(NO_BROWSER, error=True)
    page = Page(ctx, "whatsapp_archived_chats" if archived else "whatsapp_chats")
    table, wording = (LIST_ARCHIVED, ARCHIVED_WORDS) if archived else (LIST_CHATS, LIST_WORDS)
    report, failed = await drive(page, table, {"count": count}, wording)
    return failed or _listed(report.values, count, archived)


async def whatsapp_chats(args: dict, ctx: ToolContext) -> ToolResult:
    return await _list(args, ctx, False)


async def whatsapp_archived_chats(args: dict, ctx: ToolContext) -> ToolResult:
    return await _list(args, ctx, True)


TOOLS = [
    (
        PRIVATE_READ,
        Tool(
            "whatsapp_chats",
            "List the WhatsApp chats of the user, top first, each with its name, its time, its unread count and its "
            "last message. The tool opens no chat.",
            params(["count"], count=integer(f"The number of chats from the top, 1 to {MAX_COUNT}")),
            whatsapp_chats,
        ),
    ),
    (
        PRIVATE_READ,
        Tool(
            "whatsapp_archived_chats",
            "List the archived WhatsApp chats of the user, as whatsapp_chats lists the other chats.",
            params(["count"], count=integer(f"The number of chats from the top, 1 to {MAX_COUNT}")),
            whatsapp_archived_chats,
        ),
    ),
    (
        PRIVATE_READ,
        Tool(
            "whatsapp_read",
            "Read WhatsApp chats of the user by their exact names from whatsapp_chats. The result gives the latest "
            "messages of each chat, oldest first, with day lines, the time and the sender (“The user” for a message of "
            "the user). The tool does not open media.",
            params(
                ["chat"],
                chat={
                    "anyOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}],
                    "description": "The exact name of the chat from whatsapp_chats, of a contact or of a group, or "
                    f"a list of a maximum of {MAX_CHATS} names to read in one call",
                },
                count=integer(
                    f"The maximum number of the latest messages for each chat, 1 to {MAX_COUNT}. "
                    f"The default is {DEFAULT_COUNT}"
                ),
                not_before=string("The first day to read, as YYYY-MM-DD"),
            ),
            whatsapp_read,
        ),
    ),
    (
        TOPIC,
        Tool(
            "whatsapp_send",
            "Send a WhatsApp message to one chat of the user, by the exact name of the chat. Call it only after the "
            "user saw this text in an answer and agreed, or gave the exact words, or said to send without a review.",
            params(
                ["chat", "text"],
                chat=string("The exact name of the chat from whatsapp_chats"),
                text=string("The whole text of the message, without a signature. The code adds the signature"),
            ),
            whatsapp_send,
        ),
    ),
]
