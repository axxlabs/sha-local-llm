# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""WhatsApp Web, read and sent by fixed code in the person's own browser (SPEC §3.4.59-63).

The model names a chat; this code opens WhatsApp Web if it isn't open, finds the chat in the chat list (scrolled a
screen at a time, never typed into the search box: on a chat site everything typed is the person's, SPEC §5.2
rule 2), clicks it with the mouse brought there first, and waits for the chat's header and message box to name it.
Reading gives the latest messages; sending is a card like any message typed on a site, then the text typed one key
at a time and checked as sent. Seen 2026-11-29: opening one chat through the page took a request's 40 steps.

The code runs through `browser_run_code_unsafe`, a tool the model can't call. Only validated values go into it:
the chat's name and the text as JSON string literals, numbers made here. Its results echo the code, so they're
read here and never passed on.
"""

from __future__ import annotations

import json
import logging
import random
import re

from .. import messages
from ..approvals import Field
from ..policy import chats
from ..policy.gate import Action, explain
from . import guard
from .browser import SIGNED_NOTE
from .browser_page import code_result, page_facts, place, screenshot
from .registry import Outside, Tool, ToolContext, ToolResult, params, string

log = logging.getLogger("sha.whatsapp")

SITE = "whatsapp.com"
HOME = "https://web.whatsapp.com/"
MAX_SCREENS = 15  # of the chat list, looking for a chat
READ_SCREENS = 4  # of a chat, scrolling up for older messages
DEFAULT_COUNT, MAX_COUNT = 20, 50
MAX_TEXT = 4000
OPEN_WAIT_MS = 10000  # for a clicked chat to open
SENT_WAIT_MS = 10000  # for a sent message to show in the chat
TIMEOUT = 120  # seconds for one piece of harness code: the list is scrolled at a person's pace

NOT_LINKED = (
    "WhatsApp Web isn't linked to the user's phone in this browser. Follow the whatsapp skill's linking steps with "
    "the browser (show_screenshot of the QR code), then call this again."
)
NOT_LOADED = "WhatsApp Web didn't load its chats in 45 seconds. Try again, or use the browser."
FAILED = "WhatsApp Web didn't do what was expected ({what}). Use the browser instead (the whatsapp skill)."


def _literal(value: str) -> str:
    """A value for the harness code: a JSON string inside a JSON string, parsed there, never code."""
    return json.dumps(json.dumps(value))


def _norm(name: str) -> str:
    return " ".join(chats.clean(name).split()).casefold()


# The page's state: the chat list, a QR code (not linked), or still loading. Fixed code.
LOAD = (
    "async (page) => { const until = Date.now() + 45000; "
    "while (Date.now() < until) { "
    "if (await page.locator('#pane-side').count()) return JSON.stringify({ state: 'chats' }); "
    "if (await page.locator('canvas[aria-label], [data-ref] canvas').count()) return JSON.stringify({ state: 'qr' }); "
    "await page.waitForTimeout(500); } "
    "return JSON.stringify({ state: 'loading' }); }"
)

# Mouse to a point in steps, as a person moves it (tools/human.py does the same for elements).
_MOVE = (
    "const move = async (x, y) => { "
    "await page.mouse.move(x + (Math.random() - 0.5) * 30, y + (Math.random() - 0.5) * 12, "
    "{ steps: 8 + Math.floor(Math.random() * 10) }); "
    "await page.waitForTimeout(40 + Math.floor(Math.random() * 80)); "
    "await page.mouse.move(x, y, { steps: 4 + Math.floor(Math.random() * 5) }); "
    "await page.waitForTimeout(60 + Math.floor(Math.random() * 160)); }; "
)


def find_code(chat: str, screens: int = MAX_SCREENS) -> str:
    """Find the chat named in the chat list and click it: the list from its top, a screen at a time. Returns the
    title clicked, or the titles seen that contain the name's words."""
    return (
        "async (page) => { "
        f"const want = JSON.parse({_literal(chat)}); "
        "const norm = (t) => (t || '').normalize('NFC').replace(/\\s+/g, ' ').trim().toLowerCase(); "
        "const w = norm(want), words = w.split(' ').filter(Boolean); "
        "const pane = page.locator('#pane-side'); "
        "if (!(await pane.count())) return JSON.stringify({ error: 'no chat list' }); "
        + _MOVE
        + "const box = await pane.boundingBox(); if (!box) return JSON.stringify({ error: 'no chat list' }); "
        "await move(box.x + box.width / 2, box.y + box.height / 2); "
        "await pane.evaluate((el) => { el.scrollTop = 0; }); await page.waitForTimeout(500); "
        "const near = new Set(); "
        f"for (let i = 0; i < {int(screens)}; i++) {{ "
        "const rows = await pane.evaluate((el) => { const top = el.getBoundingClientRect(); "
        'return Array.from(el.querySelectorAll(\'[role="row"], [role="listitem"]\')).map((r) => { '
        "const s = r.querySelector('span[title]'); const b = r.getBoundingClientRect(); "
        "return { title: s ? s.getAttribute('title') : (r.innerText || '').split('\\n')[0], "
        "x: b.x + b.width / 3, y: b.y + b.height / 2, "
        "seen: b.y >= top.y && b.y + b.height <= top.y + top.height }; }); }); "
        "const hits = rows.filter((r) => r.title && norm(r.title) === w); "
        "rows.forEach((r) => { if (r.title && words.every((x) => norm(r.title).includes(x))) near.add(r.title); }); "
        "if (hits.length > 1) return JSON.stringify({ several: hits.map((r) => r.title) }); "
        "const hit = hits.find((r) => r.seen) || hits[0]; "
        "if (hit) { await move(hit.x, hit.y); await page.mouse.click(hit.x, hit.y); "
        "return JSON.stringify({ title: hit.title }); } "
        "const before = await pane.evaluate((el) => el.scrollTop); "
        "await page.mouse.wheel(0, Math.floor(box.height * (0.7 + Math.random() * 0.2))); "
        "await page.waitForTimeout(400 + Math.floor(Math.random() * 500)); "
        "if ((await pane.evaluate((el) => el.scrollTop)) === before) break; } "
        "await pane.evaluate((el) => { el.scrollTop = 0; }); "
        "return JSON.stringify({ near: Array.from(near).slice(0, 10) }); }"
    )


# Whether a message row is the person's own: its bubble sits to the right of the chat (WhatsApp Web's ids and
# classes for this changed under us, seen 2026-11-29: the person's own message read as from "Felipe Lavratti").
_OWN = (
    "const main = document.querySelector('#main'); const mr = main ? main.getBoundingClientRect() : null; "
    "const own = (r) => { "
    "const b = r.querySelector('[data-pre-plain-text]') || r.querySelector('span.selectable-text'); "
    "if (!b || !mr) return false; const x = b.getBoundingClientRect(); "
    "return x.width > 0 && mr.right - x.right < x.left - mr.left; }; "
)


def opened_code(chat: str, wait_ms: int = OPEN_WAIT_MS) -> str:
    """The open chat's names: its header's and its message box's label ("Type a message to Sam"), waited for until
    either names the chat wanted (a chat opens slowly while WhatsApp Web is still loading its messages)."""
    return (
        "async (page) => { "
        f"const want = JSON.parse({_literal(chat)}); "
        "const norm = (t) => (t || '').normalize('NFC').replace(/\\s+/g, ' ').trim().toLowerCase(); "
        "const read = () => page.evaluate(() => { const h = document.querySelector('#main header'); "
        "let header = ''; if (h) { const s = Array.from(h.querySelectorAll('span[dir=\"auto\"], span[title]'))"
        ".map((x) => (x.innerText || x.getAttribute('title') || '').trim()).find(Boolean); "
        "header = s || (h.innerText || '').trim().split('\\n')[0]; } "
        "const b = document.querySelector('#main footer div[contenteditable=\"true\"]'); "
        "const box = b ? (b.getAttribute('aria-label') || b.getAttribute('aria-placeholder') || "
        "b.getAttribute('title') || '') : ''; return { header, box }; }); "
        "const named = (n) => { const m = n.box.match(/^\\s*type a message to (.+?)\\s*$/i); "
        "return norm(n.header) === norm(want) || (m && norm(m[1]) === norm(want)); }; "
        f"const until = Date.now() + {int(wait_ms)}; let n = await read(); "
        "while (!named(n) && Date.now() < until) { await page.waitForTimeout(400); n = await read(); } "
        "return JSON.stringify(n); }"
    )


def read_code(count: int, screens: int = READ_SCREENS) -> str:
    """The open chat's latest messages, scrolling up a screen at a time for older ones. Each: WhatsApp's own
    "[time, date] sender: " line, whether it's the person's own, its text, the kind of media it has."""
    return (
        "async (page) => { "
        "if (!(await page.locator('#main').count())) return JSON.stringify({ error: 'no chat open' }); "
        + _MOVE
        + "const grab = () => page.evaluate(() => { "
        + _OWN
        + "return Array.from(document.querySelectorAll('#main [role=\"row\"]'))"
        ".map((r) => { const d = r.querySelector('[data-id]'); const id = d ? d.getAttribute('data-id') : ''; "
        "const pre = r.querySelector('[data-pre-plain-text]'); "
        "const t = r.querySelector('.copyable-text span.selectable-text, span.selectable-text'); "
        "let media = ''; if (r.querySelector('img[src^=\"blob:\"]')) media = 'photo'; "
        "else if (r.querySelector('video')) media = 'video'; "
        "else if (r.querySelector('audio, [data-icon*=\"audio\"], [data-icon*=\"ptt\"]')) media = 'voice note'; "
        "else if (r.querySelector('[data-icon*=\"document\"]')) media = 'file'; "
        "const times = (r.innerText || '').match(/\\b\\d{1,2}:\\d{2}\\b/g) || []; "
        "return { id: id || 'div:' + (r.innerText || '').trim().slice(0, 40), meta: pre ? pre.getAttribute("
        "'data-pre-plain-text') : '', mine: id.startsWith('true_') || !!r.querySelector('.message-out') || own(r), "
        "text: t ? t.innerText : '', media, time: times.length ? times[times.length - 1] : '', "
        "divider: !id ? (r.innerText || '').trim().slice(0, 40) : '' }; }); }); "
        "let all = await grab(); "
        f"for (let i = 0; i < {int(screens)} && all.filter((m) => !m.divider).length < {int(count)} + 1; i++) {{ "
        "const first = page.locator('#main [role=\"row\"]').first(); const b = await first.boundingBox(); "
        "if (!b) break; await move(b.x + b.width / 2, b.y + 40); "
        "await page.mouse.wheel(0, -500 - Math.floor(Math.random() * 300)); "
        "await page.waitForTimeout(700 + Math.floor(Math.random() * 600)); "
        "const g = await grab(); const ids = new Set(g.map((m) => m.id)); "
        "const older = g.length && !all.some((m) => m.id === g[0].id); "
        "all = g.concat(all.filter((m) => !ids.has(m.id))); if (!older) break; } "
        "return JSON.stringify({ messages: all }); }"
    )


def send_code(chat: str, text: str) -> str:
    """Type the text into the open chat's message box, one key at a time (a new line as Shift+Enter), then Enter;
    the box must be named for the chat when it has a name. Returns the latest message of the person's own."""
    fast = len(text) > 300
    pause = "15 + Math.floor(Math.random() * 45)" if fast else "40 + Math.floor(Math.random() * 110)"
    rng = random.Random()
    return (
        "async (page) => { "
        f"const text = JSON.parse({_literal(text)}), chat = JSON.parse({_literal(chat)}); "
        "const norm = (t) => (t || '').normalize('NFC').replace(/\\s+/g, ' ').trim().toLowerCase(); "
        "const box = page.locator('#main footer div[contenteditable=\"true\"]').last(); "
        "if (!(await box.count())) return JSON.stringify({ error: 'no message box' }); "
        "const label = (await box.getAttribute('aria-label')) || (await box.getAttribute('aria-placeholder')) || "
        "(await box.getAttribute('title')) || ''; "
        "const m = label.match(/^\\s*type a message to (.+?)\\s*$/i); "
        "if (m && norm(m[1]) !== norm(chat)) return JSON.stringify({ error: 'the message box is for ' + m[1] }); "
        + _MOVE
        + "const b = await box.boundingBox(); if (!b) return JSON.stringify({ error: 'no message box' }); "
        "await move(b.x + b.width / 2, b.y + b.height / 2); await box.click({ timeout: 5000 }); "
        "const texts = () => page.evaluate(() => Array.from(document.querySelectorAll('#main [role=\"row\"]'))"
        ".map((r) => { const t = r.querySelector('span.selectable-text'); return t ? t.innerText : ''; })); "
        "const head = norm(text).slice(0, 40); const like = (all) => all.filter((t) => norm(t).startsWith(head)); "
        "const before = like(await texts()).length; "
        "await page.keyboard.press('ControlOrMeta+A'); await page.keyboard.press('Backspace'); "
        "for (const ch of text) { if (ch === '\\n') await page.keyboard.press('Shift+Enter'); "
        f"else await page.keyboard.type(ch); await page.waitForTimeout({pause}); }} "
        f"await page.waitForTimeout({rng.randint(200, 500)}); await page.keyboard.press('Enter'); "
        f"const until = Date.now() + {int(SENT_WAIT_MS)}; let now = like(await texts()); "
        "while (now.length <= before && Date.now() < until) { "
        "await page.waitForTimeout(500); now = like(await texts()); } "
        "return JSON.stringify({ sent: now.length > before ? now[now.length - 1] : '' }); }"
    )


async def _run(session, code: str):
    return code_result(await session.call("browser_run_code_unsafe", {"code": code}, timeout=TIMEOUT))


async def opened(session, chat: str, wait_ms: int = OPEN_WAIT_MS) -> str:
    """The open chat's name: its header and its message box's label, which must agree when both read
    (policy/chats.py), waited for until they name the chat wanted. "" if neither reads, or they disagree."""
    try:
        n = json.loads(await _run(session, opened_code(chat, wait_ms)))
        return chats.resolve(SITE, str(n.get("header") or ""), [str(n.get("box") or "")])
    except Exception:
        log.warning("couldn't read the open chat")
        return ""


async def open_chat(ctx: ToolContext, chat: str, tool: str) -> tuple[object, str] | ToolResult:
    """WhatsApp Web open, the chat named found and clicked, its header checked: (session, the chat's name)."""
    session = ctx.browser  # this account's own context (SPEC §3.4)
    if session is None:
        return ToolResult("The browser isn't available right now.", error=True)
    name = chats.clean(chat)
    if not name:
        return ToolResult("Give the chat's name as WhatsApp shows it, e.g. 'Sam Smith'.", error=True)
    try:
        if place((await page_facts(session)).url)[0] != SITE:  # the page facts (SPEC 5.2.50-52)
            _, _, refused = await guard.open_address(ctx, HOME, tool)  # a home page (SPEC §5.2.24-32)
            if refused:
                return refused
            await session.call("browser_navigate", {"url": HOME})
            guard.opened(ctx, HOME)
            if place((await page_facts(session)).url)[0] != SITE:
                return ToolResult(FAILED.format(what="the browser isn't on it"), error=True)
        state = json.loads(await _run(session, LOAD)).get("state")
        if state == "qr":
            return ToolResult(NOT_LINKED, error=True)
        if state != "chats":
            return ToolResult(NOT_LOADED, error=True)
        if _norm(now := await opened(session, name, 0)) == _norm(name):  # already open
            return session, now
        found = json.loads(await _run(session, find_code(name)))
    except Exception as e:
        log.warning("whatsapp: %s", type(e).__name__)
        return ToolResult(FAILED.format(what="its page didn't answer"), error=True)
    if found.get("error"):
        return ToolResult(FAILED.format(what=found["error"]), error=True)
    if found.get("several"):
        names = ", ".join(f"“{chats.clean(n)}”" for n in found["several"])
        return ToolResult(f"Several chats are called that ({names}). Ask the user which one.", error=True)
    if not found.get("title"):
        near = [chats.clean(n) for n in found.get("near") or [] if chats.clean(n)]
        seen = "Chats whose names contain those words: " + ", ".join(f"“{n}”" for n in near) + ". " if near else ""
        return ToolResult(
            f"No chat called “{name}” in the chat list. {seen}Call again with the exact name, or ask the user; an "
            "older chat may need WhatsApp's search box, in the browser.",
            error=True,
        )
    now = await opened(session, found["title"])
    if _norm(now) != _norm(found["title"]):
        return ToolResult(
            FAILED.format(what=f"the chat that opened is “{now or 'none'}”, not “{chats.clean(found['title'])}”"),
            error=True,
        )
    return session, now


META = re.compile(r"^\[(?P<when>[^\]]+)\]\s*(?P<who>.*?):\s*$")


def message_line(m: dict) -> str:
    """One message for the model: when, who (the person's own as "The user"), what; media by kind, never opened."""
    if m.get("divider"):
        return f"— {chats.clean(m['divider'])} —"
    meta = META.match(str(m.get("meta") or ""))
    when = meta["when"].strip() if meta else str(m.get("time") or "")
    who = "The user" if m.get("mine") else (chats.clean(meta["who"]) if meta else "them")
    text = " ".join(str(m.get("text") or "").split("\n")).strip()
    media = f"[{m['media']}]" if m.get("media") else ""
    body = " ".join(p for p in (media, text) if p) or "[a message with no text]"
    return f"[{when}] {who}: {body}"


async def whatsapp_read(args: dict, ctx: ToolContext) -> ToolResult:
    opened = await open_chat(ctx, str(args.get("chat", "")), "whatsapp_read")
    if isinstance(opened, ToolResult):
        return opened
    session, name = opened
    try:
        count = max(1, min(MAX_COUNT, int(args.get("count") or DEFAULT_COUNT)))
    except (TypeError, ValueError):
        count = DEFAULT_COUNT
    try:
        got = json.loads(await _run(session, read_code(count)))
    except Exception as e:
        log.warning("whatsapp read: %s", type(e).__name__)
        return ToolResult(FAILED.format(what="the chat couldn't be read"), error=True)
    if got.get("error"):
        return ToolResult(FAILED.format(what=got["error"]), error=True)
    rows = [m for m in got.get("messages") or [] if isinstance(m, dict)]
    kept: list[dict] = []
    for m in reversed(rows):  # the latest `count` messages, with the day dividers among them
        if sum(1 for k in kept if not k.get("divider")) >= count:
            break
        kept.insert(0, m)
    more = len([m for m in rows if not m.get("divider")]) > count
    lines = [message_line(m) for m in kept]
    head = f"WhatsApp chat “{name}”, its latest {sum(1 for k in kept if not k.get('divider'))} messages, oldest first:"
    tail = "There are earlier messages, not read." if more else "Earlier messages weren't checked."
    if not lines:
        return ToolResult(f"No messages shown in “{name}”.")
    # The messages as the chat shows them; the chat's name the call gave is never in them
    return ToolResult(head + "\n" + "\n".join(lines) + "\n" + tail, outside=[Outside(line) for line in lines])


async def whatsapp_send(args: dict, ctx: ToolContext) -> ToolResult:
    text = str(args.get("text", "") or "").strip()
    if not text:
        return ToolResult("Give the message's text.", error=True)
    if len(text) > MAX_TEXT:
        return ToolResult(
            f"That message is too long for one WhatsApp message here ({MAX_TEXT} characters).", error=True
        )
    opened = await open_chat(ctx, str(args.get("chat", "")), "whatsapp_send")
    if isinstance(opened, ToolResult):
        return opened
    session, name = opened
    action = Action("send", SITE, chat=name)  # the chat the page named, never the model's words (SPEC §5.2)
    verdict = guard.check(ctx, action, "whatsapp_send")
    if verdict.outcome == "block":
        return guard.blocked(verdict.why)
    signed = messages.signed(text, ctx.account.label, medium="chat")  # in code, with or without its card (§3.4)
    if verdict.outcome == "run":
        final = signed
    else:
        fields = [Field("Text", signed, "longtext"), Field("To", name, "info")]
        title = f"Send this message to {name} on {SITE}?"
        decision, refused = await guard.ask(
            ctx,
            "action",
            title,
            fields,
            await screenshot(session),
            why=explain(verdict.why, SITE),
            allow=guard.allow_key(action),
        )
        if refused:
            return refused
        final = str(decision.values[0] if decision.values else signed).strip()
        # A card can wait for hours: the chat is opened and checked again before anything is typed.
        again = await open_chat(ctx, name, "whatsapp_send")
        if isinstance(again, ToolResult):
            return again
        session, name = again
    try:
        sent = json.loads(await _run(session, send_code(name, final)))
    except Exception as e:
        log.warning("whatsapp send: %s", type(e).__name__)
        return ToolResult(FAILED.format(what="the message couldn't be typed") + " Check the chat first.", error=True)
    if sent.get("error"):
        return ToolResult(FAILED.format(what=str(sent["error"])[:120]), error=True)
    shown = " ".join(str(sent.get("sent") or "").split())
    if not shown or not shown.startswith(" ".join(final.split())[:40]):
        return ToolResult(
            f"The message was typed in “{name}”, but it doesn't show as sent yet. Read the chat to check before "
            "saying it went.",
            error=True,
        )
    short = " ".join(final.split())
    short = short if len(short) <= 160 else short[:160] + "…"
    return ToolResult(
        f"Sent to “{name}” on WhatsApp: “{final}”.{SIGNED_NOTE}", did=f"Sent a WhatsApp message to {name}: “{short}”"
    )


TOOLS = (
    Tool(
        "whatsapp_read",
        "Read a WhatsApp chat of the user's (WhatsApp Web in their browser): opens the chat by its name and gives its "
        "latest messages, oldest first, with date, time and sender (the user's own as The user). Media aren't opened.",
        params(
            ["chat"],
            chat=string("The chat's name as WhatsApp shows it, e.g. 'Natalia Lavratti' or a group's name"),
            count={
                "type": "integer",
                "description": f"How many of the latest messages, up to {MAX_COUNT}; 20 if not given",
            },
        ),
        whatsapp_read,
    ),
    Tool(
        "whatsapp_send",
        "Send a WhatsApp message to one chat of the user's, in their name: the user approves it on a card first. "
        "Opens the chat by its name, types the message and sends it.",
        params(
            ["chat", "text"],
            chat=string("The chat's name as WhatsApp shows it"),
            text=string("The message, plain text; new lines are kept"),
        ),
        whatsapp_send,
    ),
)
