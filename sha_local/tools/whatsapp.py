# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""WhatsApp Web, read and sent by fixed code in the person's own browser (SPEC §3.4.59-63).

The model names a chat; this code opens WhatsApp Web if it isn't open, types the name into WhatsApp Web's search
box, clicks the one chat or contact result titled exactly that name, empties the box, and waits for the chat's
header title and message box to name it. Reading gives the latest messages; sending is a card like any message typed
on a site, then the text pasted in one piece and the Send button clicked (tools/chat_send.py); nothing looks for the
message after. Listing reads the chat list's rows and opens no chat.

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
from ..policy.urls import host_of
from . import chat_send, guard, human
from .browser_page import code_result, page_url, place
from .registry import (
    PRIVATE_READ,
    PRIVATE_WRITE,
    Outside,
    Tool,
    ToolContext,
    ToolResult,
    bounded,
    integer,
    params,
    string,
)

log = logging.getLogger("sha.whatsapp")

SITE = "whatsapp.com"
SOURCE = "a WhatsApp contact"
HOME = "https://web.whatsapp.com/"
READ_SCREENS = 10  # of a chat, scrolling up for older messages
DEFAULT_COUNT, MAX_COUNT = 20, 50
MAX_TEXT = 4000
OPEN_WAIT_MS = 500  # for a clicked chat to name itself (SPEC §3.4.121)
OPEN_POLL_MS = 80
SEARCH_WAIT_MS = 3000
SEARCH_QUIET_MS = 600
TIMEOUT = 120  # seconds for one piece of harness code

NOT_LINKED = "WhatsApp Web isn't linked in this browser."
NOT_LOADED = "WhatsApp Web didn't load its chats in 45 seconds. Try again."
FAILED = "WhatsApp Web didn't do what was expected ({what})."
NOT_CONFIRMED = "Tool failed: clicked “{title}” but {seen}, so the chat isn't confirmed. Calling again won't help."
SEEN = {
    "unread": "WhatsApp showed no chat name",
    "disagree": "the chat's header and message box name different chats",
    "other": "WhatsApp shows “{shown}”",
}


def _literal(value: str) -> str:
    """A value for the harness code: a JSON string inside a JSON string, parsed there, never code."""
    return json.dumps(json.dumps(value))


# The page's state: the chat list, a QR code (not linked), or still loading. Fixed code.
LOAD = (
    "async (page) => { const until = Date.now() + 45000; "
    "while (Date.now() < until) { "
    "if (await page.locator('#pane-side').count()) "
    f"return JSON.stringify({{ state: 'chats', locales: await page.evaluate(() => {chats.LOCALES}) }}); "
    "if (await page.locator('canvas[aria-label], [data-ref] canvas').count()) return JSON.stringify({ state: 'qr' }); "
    "await page.waitForTimeout(500); } "
    "return JSON.stringify({ state: 'loading' }); }"
)

# Mouse to a point in steps, as a fast person moves it (tools/human.py does the same for elements).
_MOVE = (
    "const move = async (x, y) => { "
    "await page.mouse.move(x + (Math.random() - 0.5) * 30, y + (Math.random() - 0.5) * 12, "
    "{ steps: 5 + Math.floor(Math.random() * 5) }); "
    "await page.waitForTimeout(20 + Math.floor(Math.random() * 40)); "
    "await page.mouse.move(x, y, { steps: 2 + Math.floor(Math.random() * 3) }); "
    "await page.waitForTimeout(30 + Math.floor(Math.random() * 60)); }; "
)


SEARCH_BOX = '#side input[type="text"]'
RESULTS = '#pane-side [role="row"]:has([data-testid="cell-frame-container"])'
RESULT_TITLE = '[data-testid="cell-frame-title"] span[title]'


def find_code(chat: str, rng: random.Random | None = None) -> str:
    rng = rng or random.Random()
    return (
        "async (page) => { "
        f"const want = JSON.parse({_literal(chat)}); "
        + chats.NORM
        + f"const box = page.locator({json.dumps(SEARCH_BOX)}); "
        "if (!(await box.count())) return JSON.stringify({ error: 'no search box' }); "
        "const look = () => page.evaluate(([res, sel]) => JSON.stringify(["
        "document.querySelectorAll('#pane-side h2').length, Array.from(document.querySelectorAll(res), (r) => { "
        "const s = r.querySelector(sel); return s ? s.getAttribute('title') : ''; })]), "
        f"{json.dumps([RESULTS, RESULT_TITLE])}); "
        f"try {{ {{ const el = box; {human.move_to_element(rng)}}} "
        "await box.focus(); await box.fill(''); const before = await look(); await box.fill(want); "
        "let last = before, since = Date.now(), settled = false; "
        f"for (const until = Date.now() + {SEARCH_WAIT_MS}; Date.now() < until && !settled; ) {{ "
        "await page.waitForTimeout(100); const now = await look(); "
        "if (now !== last) { last = now; since = Date.now(); } "
        f"settled = last !== before && Date.now() - since >= {SEARCH_QUIET_MS}; }} "
        "if (!settled) return JSON.stringify({ error: 'its search results didn\\'t settle' }); "
        "const titles = JSON.parse(last)[1]; "
        "const hits = titles.flatMap((t, i) => (norm(t) === norm(want) ? [i] : [])); "
        "if (hits.length !== 1) return JSON.stringify({ titles, hits: hits.length }); "
        f"{{ const el = page.locator({json.dumps(RESULTS)}).nth(hits[0]); {human.move_to_element(rng)}"
        "await el.click({ timeout: 5000 }); } "
        "return JSON.stringify({ title: titles[hits[0]] }); "
        "} finally { await box.fill('').catch(() => {}); } }"
    )


def _box_names(page_words: dict) -> str:
    return (
        f"const BOX = {json.dumps(chats.box_patterns(page_words))}; "
        "const boxNames = (l) => BOX.map((p) => (plain(l).match(new RegExp(p, 'i')) || [])[1]).filter(Boolean); "
    )


def opened_code(chat: str, page_words: dict, wait_ms: int = OPEN_WAIT_MS) -> str:
    return (
        "async (page) => { "
        f"const want = JSON.parse({_literal(chat)}); "
        + chats.NORM
        + _box_names(page_words)
        + "const read = () => page.evaluate((title) => { "
        + chats.SHOWN_TEXT
        + "const h = document.querySelector('#main header'); "
        "const t = document.querySelector(title); "
        "const b = document.querySelector('#main footer div[contenteditable=\"true\"]'); "
        "const from = b ? ['aria-label', 'aria-placeholder', 'title'].find((a) => b.getAttribute(a)) || '' : ''; "
        "return { main: !!h, titled: !!t, header: t ? shown(t) : '', all: h ? shown(h) : '', input: !!b, from, "
        f"box: from ? b.getAttribute(from) : '' }}; }}, {json.dumps(chats.WHATSAPP_TITLE)}); "
        "const named = (n) => norm(n.header) === norm(want) || boxNames(n.box).some((x) => norm(x) === norm(want)); "
        f"const until = Date.now() + {int(wait_ms)}; let n = await read(); "
        f"while (!named(n) && Date.now() < until) {{ await page.waitForTimeout({OPEN_POLL_MS}); n = await read(); }} "
        "return JSON.stringify(n); }"
    )


MEDIA = [
    ['[data-testid="call-log-system-message"]', "call", True],
    ['[data-testid="poll-bubble"], [data-testid="poll-snapshot-bubble"]', "poll", True],
    ['[data-testid="location-msg"]', "location", True],
    ['[data-testid="event-creation-msg"], [data-testid="sharable_event_invite_msg_bubble"]', "event", True],
    ['[data-testid="upr_payment_bubble"]', "payment request", True],
    ['[data-testid="invite-v4-open-invite"], [data-testid="groups-v4-invite-photo"]', "group invite", False],
    ['[data-testid="status_mention_msg_bubble"]', "status mention", False],
    ['[data-testid="music-message-bubble"]', "music", True],
    ['[data-testid="view-sticker-pack"]', "sticker pack", False],
    ['[data-testid="sticker-container"]', "sticker", False],
    ['[data-testid="image-thumb-gif"]', "GIF", False],
    ['[data-testid="media-album"]', "album", False],
    ['[data-testid="image-thumb"]', "photo", False],
    ['[data-testid="video-content"]', "video", True],
    ['[data-testid="ptt_audio_body"]', "voice note", True],
    ['[data-testid="document-thumb-details"]', "file", True],
    ['[data-testid="vcard-msg"]', "contact", True],
]
MARKED = {
    "ic-block": "deleted",
    "wds-ic-view-once": "view once",
    "ic-schedule": "waiting for this message",
    "wds-ic-unsupported-message": "not shown on WhatsApp Web",
}
TICKS = ["wds-ic-status-pending", "wds-ic-delivered", "wds-ic-read", "ic-schedule"]
PIN = "ic-push-pin"
META_MARKS = {"ic-grade-filled": "starred", "ic-push-pin": "pinned", "ic-bookmark-filled": "kept"}


def _items(page_words: dict) -> str:
    return (
        chats.SHOWN_TEXT
        + chats.NORM
        + f"const SENDER = new RegExp({json.dumps(chats.template(page_words['sender'], 'author'))}, 'i'); "
        f"const OWN = plain({json.dumps(page_words['own_sender'])}); "
        f"const YOU = norm({json.dumps(page_words['you'])}); "
        'const OFF = \'[data-testid="quoted-message"], [data-testid="link-preview-container"]\'; '
        "const META = '[data-testid=\"msg-meta\"]'; const TEXT = '[data-testid~=\"selectable-text\"]'; "
        "const all = (r, s) => Array.from(r.querySelectorAll(s)).filter((e) => !e.closest(OFF)); "
        "const one = (r, s) => all(r, s)[0] || null; "
        "const icons = (e) => Array.from(e.querySelectorAll('svg title'), (t) => t.textContent); "
        f"const MEDIA = {json.dumps(MEDIA)}; "
        f"const MARKED = {json.dumps(MARKED)}; const TICKS = {json.dumps(TICKS)}; "
        f"const META_MARKS = {json.dumps(META_MARKS)}; "
        "const row = (r) => { const d = r.querySelector('[data-id]'); const id = d ? d.getAttribute('data-id') : ''; "
        "const drawn = !!(r.innerText || '').trim() || !!r.querySelector('img'); "
        "const key = id || 'div:' + (r.innerText || '').trim().slice(0, 40); const meta = one(r, META); "
        "if (!meta) return { key, id, drawn, row: drawn ? 'line' : 'undrawn', text: drawn ? shown(r) : '' }; "
        "const words = Array.from(meta.querySelectorAll('span'), (e) => (e.childElementCount ? '' : shown(e).trim()))"
        ".filter(Boolean); "
        'const tail = all(r, \'[data-icon="tail-out"], [data-icon="tail-in"]\')[0]; '
        "const pre = one(r, '[data-pre-plain-text]'); const author = one(r, '[data-testid=\"author\"]'); "
        "const label = all(r, '[aria-label]').map((e) => plain(e.getAttribute('aria-label')))"
        ".map((l) => (l === OWN ? '' : (l.match(SENDER) || [])[1])).find(Boolean); "
        "const texts = all(r, TEXT).filter((e) => !e.parentElement.closest(TEXT)); "
        "const media = MEDIA.find(([s]) => one(r, s)); const q = r.querySelector('[data-testid=\"quoted-message\"]'); "
        'const qa = q && q.querySelector(\'[data-testid="author"], [role=""] > span\'); '
        "const qt = q && q.querySelector(TEXT); "
        "return { key, id, drawn, row: 'message', tail: tail ? tail.getAttribute('data-icon') : '', "
        "tick: icons(meta).some((t) => TICKS.includes(t)), "
        "pre: pre ? pre.getAttribute('data-pre-plain-text') : '', author: author ? shown(author) : '', "
        "label: label || '', "
        "time: words.length ? words[words.length - 1] : '', marks: words.slice(0, -1)"
        ".concat(icons(meta).map((t) => META_MARKS[t]).filter(Boolean)), text: "
        "texts.map((e) => shown(e)).join(' '), "
        "media: media ? media[1] : all(r, 'svg title').map((t) => MARKED[t.textContent]).find(Boolean) || '', "
        "detail: media && media[2] ? shown(one(r, media[0]), META, ' ') : '', forwarded: !!one(r, "
        "'[data-testid=\"forwarded-header\"]'), "
        "cut: !!one(r, '[data-testid$=\"read-more-button\"]'), "
        "quote: q ? { author: qa ? shown(qa) : '', text: qt ? shown(qt) : '', mine: !!qa && norm(shown(qa)) === YOU } "
        ": null }; }; "
    )


_LIST = (
    "const list = () => { const rows = document.querySelectorAll('#main [role=\"row\"]'); "
    "let e = rows.length ? rows[rows.length - 1] : null; "
    "while (e && !/auto|scroll/.test(getComputedStyle(e).overflowY)) e = e.parentElement; return e; }; "
)


def read_code(count: int, page_words: dict, screens: int = READ_SCREENS) -> str:
    """The open chat's rows and day labels in page order, scrolling up a screen at a time for older ones until
    `count` messages + 1 are drawn. A row read once keeps what it showed when WhatsApp later stops drawing it."""
    return (
        "async (page) => { "
        "if (!(await page.locator('#main').count())) return JSON.stringify({ error: 'no chat open' }); "
        + _MOVE
        + "const grab = () => page.evaluate(() => { "
        + _items(page_words)
        + _LIST
        + "const e = list(); if (!e) return []; const out = []; "
        "const w = document.createTreeWalker(e, NodeFilter.SHOW_ELEMENT, { acceptNode: (n) => "
        "n.getAttribute('role') === 'row' ? NodeFilter.FILTER_ACCEPT : n.closest('[role=\"row\"], "
        'button, [role="button"]\') '
        "? NodeFilter.FILTER_REJECT : n.tagName === 'SPAN' && !n.childElementCount && n.textContent.trim() "
        "? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_SKIP }); "
        "for (let n = w.nextNode(); n; n = w.nextNode()) out.push(n.getAttribute('role') === 'row' ? row(n) "
        ": { key: 'day:' + n.textContent.trim(), day: shown(n), drawn: true }); return out; }); "
        "const scroller = () => page.evaluate(() => { "
        + _LIST
        + "const e = list(); if (!e) return null; const b = e.getBoundingClientRect(); "
        "return { x: b.x + b.width / 2, y: b.y + b.height / 2, top: e.scrollTop }; }); "
        "const seen = new Map(); let order = []; "
        "const take = (g) => { const now = g.map((r) => r.key); "
        "order = now.concat(order.filter((k) => !now.includes(k))); "
        "for (const r of g) { const had = seen.get(r.key); if (!had || r.drawn || !had.drawn) seen.set(r.key, r); } }; "
        "const drawn = () => order.filter((k) => { const r = seen.get(k); return r.id && r.drawn; }).length; "
        "take(await grab()); "
        f"for (let i = 0; i < {int(screens)} && drawn() < {int(count)} + 1; i++) {{ "
        "const s = await scroller(); if (!s) break; await move(s.x, s.y); "
        "await page.mouse.wheel(0, -500 - Math.floor(Math.random() * 300)); "
        "await page.waitForTimeout(700 + Math.floor(Math.random() * 600)); "
        "const before = order.length; take(await grab()); const after = await scroller(); "
        "if (after && after.top === s.top && order.length === before) break; } "
        "return JSON.stringify({ rows: order.map((k) => seen.get(k)) }); }"
    )


def chat_list(page_words: dict) -> str:
    label = json.dumps(page_words["chat_list"], ensure_ascii=False)
    return f'#pane-side [role="grid"][aria-label={label}][aria-rowcount]'


CHAT_ROW = '[role="row"]:has([data-chatlist-index])'
ARCHIVED_UNREAD = '#pane-side [data-testid="chatlist-panel-archived-button"] [data-testid="icon-unread-count"]'
LIST_SCREENS = 12
KINDS = {
    "ic-image": "photo",
    "ic-videocam": "video",
    "ic-keyboard-voice-filled": "voice note",
    "ic-description": "file",
    "ic-gif-box": "GIF",
    "wds-ic-sticker": "sticker",
    "ic-person": "contact",
}


def chats_code(count: int, page_words: dict, rng: random.Random | None = None) -> str:
    """The chat list's top `count` rows as data, by their place in the list, scrolling down for more; the list is
    left at its top. A search in the box is emptied first."""
    rng = rng or random.Random()
    return (
        "async (page) => { " + _MOVE + f"const box = page.locator({json.dumps(SEARCH_BOX)}); "
        "if (!(await box.count())) return JSON.stringify({ error: 'no search box' }); "
        f"if (await box.inputValue()) {{ {{ const el = box; {human.move_to_element(rng)}}} "
        "await box.focus(); await box.fill(''); } "
        f"const list = page.locator({json.dumps(chat_list(page_words))}); "
        f"await list.waitFor({{ timeout: {SEARCH_WAIT_MS} }}).catch(() => {{}}); "
        "if (!(await list.count())) return JSON.stringify({ error: 'no chat list' }); "
        "const pane = () => page.evaluate(() => { const p = document.querySelector('#pane-side'); "
        "const b = p.getBoundingClientRect(); "
        "return { x: b.x + b.width / 2, y: b.y + b.height / 2, top: p.scrollTop }; }); "
        "const wheel = async (down) => { const s = await pane(); await move(s.x, s.y); "
        "await page.mouse.wheel(0, (down ? 1 : -1) * (500 + Math.floor(Math.random() * 300))); "
        "await page.waitForTimeout(700 + Math.floor(Math.random() * 600)); return (await pane()).top !== s.top; }; "
        "const top = async () => { while ((await pane()).top > 0 && (await wheel(false))); }; "
        "const grab = () => page.evaluate(([list, row, archived]) => { "
        + chats.SHOWN_TEXT
        + "const icons = (e) => Array.from(e.querySelectorAll('svg title'), (t) => t.textContent); "
        f"const TICKS = {json.dumps(TICKS)}; "
        "const g = document.querySelector(list); const a = document.querySelector(archived); "
        "const rows = Array.from(g.querySelectorAll(row), (r) => { const q = (s) => r.querySelector(s); "
        "const i = q('[data-chatlist-index]'); const n = q('[data-testid=\"cell-frame-title\"] span[title]'); "
        "const t = q('[data-testid=\"chat-list-timestamp\"]'); const u = q('[data-testid=\"icon-unread-count\"]'); "
        'const line = q(\'[data-testid="cell-frame-secondary"] [data-testid="last-msg-status"]\'); '
        'const system = q(\'[data-testid="cell-frame-secondary"] [data-testid^="subtype-"]\'); '
        "return { i: Number(i.getAttribute('data-chatlist-index')), name: n ? n.getAttribute('title') : '', "
        "time: t ? shown(t) : '', unread: u ? shown(u) : '', "
        "pinned: Array.from(r.querySelectorAll('svg title')).some((x) => "
        f"x.textContent === {json.dumps(PIN)} && "
        "!x.closest('[data-testid=\"last-msg-status\"]')), "
        "muted: !!q('[data-testid=\"mute-notifications-refreshed\"]'), yourself: !!q('[data-testid=\"you-label\"]'), "
        "system: !line && !!system, "
        "mine: !!line && icons(line).some((t) => TICKS.includes(t)), "
        "line: line ? shown(line) : system ? shown(system) : '', last: line && line.lastElementChild "
        "? shown(line.lastElementChild) : '', "
        "icons: line ? Array.from(line.querySelectorAll('svg title'), (x) => x.textContent) : [] }; }); "
        "return { total: Number(g.getAttribute('aria-rowcount')), archived: a ? shown(a) : '', rows }; }, "
        f"{json.dumps([chat_list(page_words), CHAT_ROW, ARCHIVED_UNREAD])}); "
        "await top(); const seen = new Map(); let g = null; "
        "const take = async () => { g = await grab(); for (const r of g.rows) if (!seen.has(r.i)) seen.set(r.i, r); }; "
        "const read = () => { let n = 0; while (seen.has(n)) n++; return n; }; "
        f"await take(); for (let i = 0; i < {LIST_SCREENS} && read() < Math.min({int(count)}, g.total); i++) {{ "
        "if (!(await wheel(true))) break; await take(); } "
        "await top(); "
        "return JSON.stringify({ total: g.total, archived: g.archived, rows: Array.from(seen.values()) }); }"
    )


def chat_line(row: dict) -> str:
    """One chat for the model: its name, then what its row shows."""
    marks = [
        " ".join(str(row.get("time") or "").split()),
        f"{unread} unread" if (unread := str(row.get("unread") or "").strip()) else "",
        "pinned" if row.get("pinned") else "",
        "muted" if row.get("muted") else "",
        "the user's own chat" if row.get("yourself") else "",
    ]
    line = _line(row.get("last")) if row.get("mine") else _line(row.get("line"))
    kind = next((KINDS[i] for i in row.get("icons") or [] if i in KINDS), "")
    body = f"— {line} —" if row.get("system") else " ".join(p for p in (f"[{kind}]" if kind else "", line) if p)
    body = f"The user: {body}" if row.get("mine") else body
    return ", ".join([f"“{chats.clean(row.get('name'))}”", *(m for m in marks if m)]) + f": {body}"


BOX = "page.locator('#main footer div[contenteditable=\"true\"]').last()"
FOOTER = (
    "async (page) => JSON.stringify(await page.evaluate(() => { "
    + chats.SHOWN_TEXT
    + "const f = document.querySelector('#main footer'); "
    "return { box: !!(f && f.querySelector('div[contenteditable=\"true\"]')), "
    "shown: f ? shown(f, null, ' ') : '' }; }))"
)


def send_code(chat: str, text: str, page_words: dict) -> str:
    """Paste the text into the open chat's message box and click Send (tools/chat_send.py); the box must be named
    for the chat when it has a name. Returns {clicked: true} or {error}."""
    check = (
        f"const chat = JSON.parse({_literal(chat)}); "
        "const label = (await box.getAttribute('aria-label')) || (await box.getAttribute('aria-placeholder')) || "
        "(await box.getAttribute('title')) || ''; " + _box_names(page_words) + "const names = boxNames(label); "
        "if (names.length && !names.some((x) => norm(x) === norm(chat))) "
        "return JSON.stringify({ error: 'the message box is for ' + names[0] }); "
    )
    return chat_send.code(SITE, BOX, text, check)


async def _run(session, code: str):
    return code_result(await session.call("browser_run_code_unsafe", {"code": code}, timeout=TIMEOUT))


async def opened(session, chat: str, page_words: dict, wait_ms: int = OPEN_WAIT_MS) -> tuple[str, str, str]:
    n = json.loads(await _run(session, opened_code(chat, page_words, wait_ms)))
    header = chats.clean(n.get("header"))
    names = chats.box_names(page_words, str(n.get("box") or ""))
    box = names[0] if names else ""
    want = chats.norm(chat)
    same = chats.box_is(names, header)
    facts = (
        f"header: in page {bool(n.get('main'))}, title element {bool(n.get('titled'))}, length {len(header)}; "
        f"box: in page {bool(n.get('input'))}, label from {n.get('from') or 'none'}, "
        f"label form matched {bool(box)}, length {len(box)}; header=box {same}, "
        f"header=wanted {chats.norm(header) == want}, box=wanted {chats.box_is(names, chat)}, "
        f"wanted in header text {want in chats.norm(str(n.get('all') or ''))}"
    )
    if not header and not box:
        return "unread", "", facts
    if header and box and not same:
        return "disagree", "", facts
    named = chats.norm(header) == want if header else chats.box_is(names, chat)
    return ("ok" if named else "other"), header or box, facts


async def loaded(ctx: ToolContext, tool: str) -> tuple[object, dict] | ToolResult:
    """WhatsApp Web open with its chat list: the session, and WhatsApp's words in the page's language."""
    session = ctx.browser  # this account's own context (SPEC §3.4)
    if session is None:
        return ToolResult("The browser isn't available right now.", error=True)
    if place(await page_url(session))[0] != SITE:  # the page's address (SPEC 5.2.50-52)
        _, _, refused = await guard.open_address(ctx, HOME, tool)  # a home page (SPEC §5.2.24-32)
        if refused:
            return refused
        await session.call("browser_navigate", {"url": HOME})
        guard.opened(ctx, HOME)
        if place(await page_url(session))[0] != SITE:
            return ToolResult(FAILED.format(what="the browser isn't on it"), error=True)
    found = json.loads(await _run(session, LOAD))
    if found.get("state") == "qr":
        if refused := await guard.hand_over(ctx, host_of(HOME)):
            return refused
        found = json.loads(await _run(session, LOAD))
    if found.get("state") == "qr":
        return ToolResult(NOT_LINKED, error=True)
    if found.get("state") != "chats":
        return ToolResult(NOT_LOADED, error=True)
    page_words = chats.words(found)
    if page_words is None:
        return ToolResult(chats.UNKNOWN_LANGUAGE.format(language=chats.language(found)), error=True)
    return session, page_words


async def open_chat(ctx: ToolContext, chat: str, tool: str) -> tuple[object, str, dict] | ToolResult:
    """WhatsApp Web open, the chat named found by search and clicked, its name checked: (session, the chat's name,
    WhatsApp's words in the page's language)."""
    name = chats.clean(chat)
    if not name:
        return ToolResult("Give the chat's name as WhatsApp shows it.", error=True)
    try:
        ready = await loaded(ctx, tool)
        if isinstance(ready, ToolResult):
            return ready
        session, page_words = ready
        outcome, now, _ = await opened(session, name, page_words, 0)
        if outcome == "ok":
            return session, now, page_words
        found = json.loads(await _run(session, find_code(name)))
        if found.get("error"):
            return ToolResult(FAILED.format(what=found["error"]), error=True)
        if not found.get("title"):
            titles = ", ".join(f"“{t}”" for t in dict.fromkeys(chats.clean(t) for t in found.get("titles") or []) if t)
            if found.get("hits"):
                return ToolResult(f"{found['hits']} chats are called “{name}”: ask the user which one.", error=True)
            seen = f"Search results: {titles}." if titles else "Search found no chats."
            return ToolResult(f"No chat called “{name}”. {seen}", error=True)
        outcome, now, facts = await opened(session, name, page_words)
    except Exception as e:
        log.warning("whatsapp: %s", type(e).__name__)
        return ToolResult(FAILED.format(what="its page didn't answer"), error=True)
    if outcome != "ok":
        log.warning("whatsapp open-check %s: %s", outcome, facts)
        seen = SEEN[outcome].format(shown=now)
        return ToolResult(NOT_CONFIRMED.format(title=chats.clean(found["title"]), seen=seen), error=True)
    return session, now, page_words


META = re.compile(r"^\[(?P<when>[^\]]+)\]\s*(?P<who>.*?):\s*$")


def _line(text) -> str:
    return " ".join(str(text or "").split())


def _replied(quote: dict | None) -> tuple[str, str] | None:
    if not quote:
        return None
    return ("The user" if quote.get("mine") else chats.clean(quote.get("author"))), _line(quote.get("text"))


def read_rows(rows: list) -> list[dict]:
    """The rows and day labels read, oldest first, each as what the page marks it. A message with no sender of its
    own has its run's: from the message with a tail to the next tail, day, line or undrawn row."""
    out: list[dict] = []
    day, run = "", None
    for r in rows:
        if "day" in r:
            day, run = _line(r["day"]), None
            out.append({"kind": "line", "text": day})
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
                    "who": "The user" if mine else who or (run["who"] if run else ""),
                    "when": meta["when"].strip() if meta else f"{_line(r.get('time'))}, {day or 'day not shown'}",
                    "text": _line(r.get("text")),
                    "media": " ".join(p for p in (str(r.get("media") or ""), _line(r.get("detail"))) if p),
                    "marks": ["forwarded"] * bool(r.get("forwarded"))
                    + [_line(m) for m in r.get("marks") or []]
                    + ["text cut by WhatsApp"] * bool(r.get("cut")),
                    "replied": _replied(quote),
                }
            )
    return out


def message_line(m: dict) -> str:
    """One message for the model: when, who, kind of media (never opened), its text, its marks, what it replies to."""
    if m["kind"] == "line":
        return f"— {m['text']} —"
    body = " ".join(p for p in (f"[{m['media']}]" if m["media"] else "", m["text"]) if p) or "[unknown kind]"
    body += "".join(f" ({mark})" for mark in m["marks"])
    if m["replied"]:
        author, quoted = m["replied"]
        body += f" (reply to {author}: “{quoted}”)" if author else f" (reply to “{quoted}”)"
    return f"[{m['when']}] {m['who'] or 'sender not shown'}: {body}"


def _undrawn(n: int) -> str:
    return f"— {n} row{'s' if n > 1 else ''} not drawn by WhatsApp, not read —"


async def whatsapp_read(args: dict, ctx: ToolContext) -> ToolResult:
    count = bounded(args, "count", 1, MAX_COUNT, DEFAULT_COUNT)
    if isinstance(count, ToolResult):
        return count
    opened = await open_chat(ctx, str(args.get("chat", "")), "whatsapp_read")
    if isinstance(opened, ToolResult):
        return opened
    session, name, page_words = opened
    try:
        got = json.loads(await _run(session, read_code(count, page_words)))
    except Exception as e:
        log.warning("whatsapp read: %s", type(e).__name__)
        return ToolResult(FAILED.format(what="the chat couldn't be read"), error=True)
    if got.get("error"):
        return ToolResult(FAILED.format(what=got["error"]), error=True)
    rows = read_rows([r for r in got.get("rows") or [] if isinstance(r, dict)])
    kept: list[dict] = []
    for m in reversed(rows):  # the latest `count` messages, with the chat's own lines among them
        if sum(1 for k in kept if k["kind"] == "message") >= count:
            break
        kept.insert(0, m)
    more = len(kept) < len(rows)
    while kept and kept[0]["kind"] == "undrawn":  # older than what was read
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
    if not shown:
        return ToolResult(f"No messages shown in “{name}”.")
    head = f"WhatsApp chat “{name}”, its latest {shown} messages, oldest first:"
    tail = f"Earlier messages exist: count up to {MAX_COUNT}." if more else "Earlier messages weren't checked."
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
    session, name, page_words = opened
    try:
        footer = json.loads(await _run(session, FOOTER))
    except Exception as e:
        log.warning("whatsapp footer: %s", type(e).__name__)
        return ToolResult(FAILED.format(what="its page didn't answer"), error=True)
    if not footer.get("box"):
        shown = _line(footer.get("shown")) or "no message box"
        return ToolResult(f"Can't write in “{name}”: WhatsApp shows “{shown}”. Nothing was sent.", error=True)
    action = Action("send", SITE, chat=name)  # the chat the page named, never the model's words (SPEC §5.2)
    verdict = guard.check(ctx, action, "whatsapp_send")
    if verdict.outcome == "block":
        return guard.blocked(verdict.why)
    signed = messages.signed(text, ctx.account.label, medium="chat")  # in code, with or without its card (§3.4)
    if verdict.outcome != "run":
        fields = [Field("Text", signed, "longtext"), Field("To", name, "info")]
        title = f"Send this message to {name} on {SITE}?"
        _, refused = await guard.ask(
            ctx, "browser", title, fields, why=explain(verdict.why, SITE), allow=guard.allow_key(action), action=action
        )
        if refused:
            return refused
        # A card can wait for hours: the chat is opened and checked again before anything is typed.
        again = await open_chat(ctx, name, "whatsapp_send")
        if isinstance(again, ToolResult):
            return again
        session, name, page_words = again
    try:
        sent = json.loads(await _run(session, send_code(name, signed, page_words)))
    except Exception as e:
        log.warning("whatsapp send: %s", type(e).__name__)
        return ToolResult(FAILED.format(what="the message couldn't be typed") + " Check the chat first.", error=True)
    if sent.get("error"):
        return ToolResult(FAILED.format(what=chat_send.why(str(sent["error"]))), error=True)
    short = " ".join(signed.split())
    short = short if len(short) <= 160 else short[:160] + "…"
    return ToolResult(
        f"Send clicked in “{name}” on WhatsApp: “{signed}”.",
        did=f"Clicked Send on a WhatsApp message to {name}: “{short}”",
    )


async def whatsapp_chats(args: dict, ctx: ToolContext) -> ToolResult:
    count = bounded(args, "count", 1, MAX_COUNT, 0) or ToolResult(f"count: a whole number, 1-{MAX_COUNT}.", error=True)
    if isinstance(count, ToolResult):
        return count
    try:
        ready = await loaded(ctx, "whatsapp_chats")
        if isinstance(ready, ToolResult):
            return ready
        session, page_words = ready
        got = json.loads(await _run(session, chats_code(count, page_words)))
    except Exception as e:
        log.warning("whatsapp chats: %s", type(e).__name__)
        return ToolResult(FAILED.format(what="its chat list couldn't be read"), error=True)
    if got.get("error"):
        return ToolResult(FAILED.format(what=got["error"]), error=True)
    total = int(got.get("total") or 0)
    rows = {r["i"]: r for r in got.get("rows") or [] if isinstance(r, dict) and isinstance(r.get("i"), int)}
    shown = 0
    while shown < min(count, total) and shown in rows:
        shown += 1
    lines = [chat_line(rows[i]) for i in range(shown)]
    tail = [
        f"The list has only {total} chats." if count > total else "",
        "WhatsApp didn't draw the chats after these: not read." if shown < min(count, total) else "",
        f"Archived: {str(got.get('archived') or '').strip()} unread" if str(got.get("archived") or "").strip() else "",
    ]
    head = f"WhatsApp chat list, top first: {shown} of its {total} chats."
    return ToolResult("\n".join([head, *lines, *(t for t in tail if t)]), outside=[Outside(line) for line in lines])


TOOLS = [
    (
        PRIVATE_READ,
        Tool(
            "whatsapp_chats",
            "List the user's WhatsApp chats as WhatsApp Web's chat list shows them, top first: name, time, unread, "
            "pinned, muted, last message. Opens no chat. Archived chats aren't listed.",
            params(["count"], count=integer(f"Chats from the top, 1-{MAX_COUNT}")),
            whatsapp_chats,
        ),
    ),
    (
        PRIVATE_READ,
        Tool(
            "whatsapp_read",
            "Read a WhatsApp chat of the user's (WhatsApp Web in their browser): opens the chat by its exact name and "
            "gives its latest messages, oldest first, with day lines, time, sender (the user's own as The user), "
            "kind of media and the message a reply quotes. Media aren't opened.",
            params(
                ["chat"],
                chat=string("The chat's exact name as WhatsApp shows it, a person's or a group's"),
                count={
                    "type": "integer",
                    "description": f"Latest messages, 1-{MAX_COUNT}; {DEFAULT_COUNT} if not given",
                },
            ),
            whatsapp_read,
        ),
    ),
    (
        PRIVATE_WRITE,
        Tool(
            "whatsapp_send",
            "Send a WhatsApp message to one chat of the user's, in their name: the user approves it on a card first. "
            "Opens the chat by its exact name, types the message and sends it.",
            params(
                ["chat", "text"],
                chat=string("The chat's exact name as WhatsApp shows it"),
                text=string("The message, plain text; new lines are kept"),
            ),
            whatsapp_send,
        ),
    ),
]
