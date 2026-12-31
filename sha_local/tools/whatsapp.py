# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""WhatsApp Web, read and sent by fixed code in the person's own browser.

The model names a chat; this code opens WhatsApp Web if it isn't open, types the name into WhatsApp Web's search
box, clicks the one chat or contact result titled exactly that name, empties the box, and waits for the chat's
header title to name it. Each wait ends when the part of the page it waits for shows, 30 seconds at most; the part
is then judged once. Reading gives the latest messages; sending is a card like any message typed
on a site, then the text pasted in one piece and the Send button clicked (tools/chat_send.py); nothing reads the
chat's messages after. Listing reads the chat list's rows and opens no chat. A dialog that WhatsApp Web puts over
the page is closed with its declining button, never its accepting one; one that stays is the result.

The code runs through `browser_run_code_unsafe`, a tool the model can't call. Only validated values go into it:
the chat's name and the text as JSON string literals, numbers made here. Its results echo the code, so they're
read here and never passed on.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import re

from .. import dates, messages
from ..approvals import Field
from ..policy import chats
from ..policy.gate import Action, explain
from ..policy.urls import host_of
from . import chat_send, guard, human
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

log = logging.getLogger("sha.whatsapp")

SITE = "whatsapp.com"
SOURCE = "a WhatsApp contact"
HOME = "https://web.whatsapp.com/"
READ_SCREENS = 10  # of a chat, scrolling up for older messages
DEFAULT_COUNT, MAX_COUNT = 5, 50
MAX_CHATS = 20
FIRST_DAY = "2009-01-01"
DAY = r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
MAX_TEXT = 4000
WAIT_MS = 30000  # for a part of the page to show after the step that brings it: the wait ends when it shows
WAIT = f"{WAIT_MS // 1000} seconds"
POLL_MS = 80
QUIET_MS = 600  # a part that showed keeps its value this long before it is judged
MAX_TITLES = 10
OWNER = "The user"
TIMEOUT = 300  # seconds for one piece of harness code, more than the waits inside it
CHAT_NAMES = {"group": "{name} (group)", "person": "{name}"}  # how a chat is named on its card and in its trust
UNKNOWN_KIND = "{name} (group or person not read)"

NOT_LINKED = "WhatsApp Web is not linked in this browser."
AGAIN = "Call the tool again."
NOT_LOADED = f"WhatsApp Web did not load its chats in {WAIT}. {AGAIN}"
FAILED = "WhatsApp Web did not do what the code expects ({what})."
CHANGED = "WhatsApp Web changed: {what}. Nothing was {done}."
NOT_CONFIRMED = "The code clicked “{title}” but {seen}, so the chat is not confirmed. {then}"
DIALOG_STAYS = "WhatsApp Web shows a dialog: “{heading}”{buttons}. Nothing was {done}."
DECLINING = ("not now", "close", "cancel", "dismiss", "later", "no thanks")
KEPT = (
    "use here",
    "log out",
    "log in",
    "link",
    "delete",
    "remove",
    "discard",
    "send",
    "forward",
    "block",
    "report",
    "leave",
    "clear",
    "exit",
    "ok",
    "got it",
)
DIALOG_TRIES = 3
SEEN = {
    "unread": (f"WhatsApp showed no chat header in {WAIT}", AGAIN),
    "stale": (f"the header did not change in {WAIT}", AGAIN),
    "other": ("the header shows another name", "Do not call the tool again."),
}


def evidence(**seen) -> str:
    """What the code compared, a line each, for the step's details."""
    return "\n".join(
        f"{what.replace('_', ' ')}: {value if isinstance(value, bool | int) else f'“{chats.clean(value)}”'}"
        for what, value in seen.items()
    )


def _literal(value: str) -> str:
    """A value for the harness code: a JSON string inside a JSON string, parsed there, never code."""
    return json.dumps(json.dumps(value))


# The page's state: the chat list, a QR code (not linked), or still loading. Fixed code.
LOAD = (
    f"async (page) => {{ const until = Date.now() + {WAIT_MS}; "
    "while (Date.now() < until) { "
    "if (await page.locator('#pane-side').count()) "
    f"return JSON.stringify({{ state: 'chats', locales: await page.evaluate(() => {chats.LOCALES}) }}); "
    "if (await page.locator('canvas[aria-label]').count()) return JSON.stringify({ state: 'qr' }); "
    f"await page.waitForTimeout({POLL_MS}); }} "
    "return JSON.stringify({ state: 'loading' }); }"
)

SEARCH_BOX = '#side input[type="text"]'
RESULTS = '#pane-side [role="row"]:has([data-testid="cell-frame-container"])'
RESULT_TITLE = '[data-testid="cell-frame-title"] span[title]'
HIGHLIGHT = '[data-testid="text-highlight"]'
NO_RESULTS = '[data-testid="search-no-chats-or-contacts-container"]'
MESSAGE_BOX = '#main footer div[contenteditable="true"]'


def find_code(chat: str) -> str:
    """Type the name into the search box, wait for the results, click the one chat row titled exactly that name.

    The results are drawn when the list says that nothing was found, or when it has a section heading and a
    highlighted match and each titled row has its match highlighted: the heading alone comes while the rows from
    before the search are still drawn. They are judged once they kept one value for QUIET_MS. Only `RESULTS` rows
    count: a message that holds the name is a titled row too, without a `cell-frame-container`, and is never
    clicked. The row is clicked as its own element, its title read again after the mouse got to it; a row that
    changed is looked for once more, then nothing is clicked.

    Returns {title, header} (the row clicked, the header before the click), {titles, hits} (no row or several),
    or {error}."""
    return (
        "async (page) => { "
        f"const want = JSON.parse({_literal(chat)}); "
        + chats.NORM
        + human.MOVE
        + f"const box = page.locator({json.dumps(SEARCH_BOX)}); "
        f"await box.waitFor({{ timeout: {WAIT_MS} }}).catch(() => {{}}); "
        "if (!(await box.count())) return JSON.stringify({ error: 'no search box' }); "
        f"const header = () => page.evaluate((title) => {{ {chats.SHOWN_TEXT}"
        f"const t = document.querySelector(title); return t ? shown(t) : ''; }}, {json.dumps(chats.WHATSAPP_TITLE)}); "
        "const look = () => page.evaluate(([res, sel, lit, none]) => { "
        "const pane = document.querySelector('#pane-side'); if (!pane) return JSON.stringify({ drawn: false }); "
        "const name = (r) => { const s = r.querySelector(sel); return s ? s.getAttribute('title') : ''; }; "
        "const titled = Array.from(pane.querySelectorAll('[role=\"row\"]')).filter((r) => r.querySelector(sel)); "
        "const nothing = !!pane.querySelector(none); "
        "return JSON.stringify({ drawn: nothing || (!!pane.querySelector('h2') && !!pane.querySelector(lit) "
        "&& titled.every((r) => r.querySelector(lit))), nothing, rows: titled.map(name), "
        "titles: Array.from(document.querySelectorAll(res), name) }); }, "
        f"{json.dumps([RESULTS, RESULT_TITLE, HIGHLIGHT, NO_RESULTS])}); "
        f"const until = Date.now() + {WAIT_MS}; let showed = false; "
        "const results = async (drawn) => { let last = '', since = 0; while (Date.now() < until) { "
        "const now = await look(); if (now !== last) { last = now; since = Date.now(); } "
        "const seen = JSON.parse(now); showed = showed || (drawn && seen.drawn); "
        f"if (seen.drawn === drawn && Date.now() - since >= (drawn ? {QUIET_MS} : 0)) return seen; "
        f"await page.waitForTimeout({POLL_MS}); }} return null; }}; "
        "try { await move(box); await box.focus(); "
        "if (await box.inputValue()) { await box.fill(''); "
        "if (!(await results(false))) "
        f"return JSON.stringify({{ error: 'the search box did not empty in {WAIT}' }}); }} "
        "await box.fill(want); "
        "for (let tries = 0; tries < 2; tries++) { const seen = await results(true); "
        "if (!seen) return JSON.stringify({ error: showed "
        f"? 'the search results did not stop changing in {WAIT}' : 'the search results did not show in {WAIT}' }}); "
        "const hits = seen.titles.flatMap((t, i) => (norm(t) === norm(want) ? [i] : [])); "
        "if (hits.length !== 1) return JSON.stringify({ titles: seen.titles, hits: hits.length }); "
        f"const el = await page.locator({json.dumps(RESULTS)}).nth(hits[0]).elementHandle({{ timeout: 1000 }})"
        ".catch(() => null); if (!el) continue; const was = await header(); await move(el); "
        "const title = await el.evaluate((r, sel) => { const s = r.isConnected && r.querySelector(sel); "
        f"return s ? s.getAttribute('title') : ''; }}, {json.dumps(RESULT_TITLE)}).catch(() => ''); "
        "if (norm(title) === norm(want) && (await el.click({ timeout: 5000 }).then(() => true, () => false))) "
        "return JSON.stringify({ title, header: was }); } "
        "return JSON.stringify({ error: 'the search results changed before the click' }); "
        "} finally { await box.fill('').catch(() => {}); } }"
    )


def opened_code(chat: str, was: str) -> str:
    """The header and the message box once the header shows the click's chat: a name that is not the name before the
    click, or the wanted name when that was open already. `stale`: the header still has the name before the click."""
    return (
        "async (page) => { "
        f"const want = JSON.parse({_literal(chat)}); const was = JSON.parse({_literal(was)}); "
        + chats.NORM
        + "const read = () => page.evaluate(([title, box]) => { "
        + chats.SHOWN_TEXT
        + "const h = document.querySelector('#main header'); "
        "const t = document.querySelector(title); "
        "const b = Array.from(document.querySelectorAll(box)).pop(); "
        "const from = b ? ['aria-label', 'aria-placeholder', 'title'].find((a) => b.getAttribute(a)) || '' : ''; "
        "return { main: !!h, titled: !!t, header: t ? shown(t) : '', input: !!b, from, "
        f"box: from ? b.getAttribute(from) : '' }}; }}, {json.dumps([chats.WHATSAPP_TITLE, MESSAGE_BOX])}); "
        "const shows = (n) => !!norm(n.header) && (norm(n.header) !== norm(was) || norm(was) === norm(want)); "
        f"const until = Date.now() + {WAIT_MS}; let n = await read(); "
        f"while (!shows(n) && Date.now() < until) {{ await page.waitForTimeout({POLL_MS}); n = await read(); }} "
        "return JSON.stringify({ ...n, stale: !shows(n) }); }"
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


def _items(page_words: dict, latest: str) -> str:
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
        f"const META_MARKS = {json.dumps(META_MARKS)}; " + _DAYS + f"const LATEST = {json.dumps(latest)}; "
        "const row = (r) => { const own = '[data-testid^=\"conv-msg-\"]'; "
        "const c = r.closest(own) || r.querySelector(own); const d = r.querySelector('[data-id]'); "
        "const id = c ? c.getAttribute('data-testid') : d ? d.getAttribute('data-id') : ''; "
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
        "days: pre ? days(pre.getAttribute('data-pre-plain-text')) : null, "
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


_DAYS = (
    "const digits = (g) => Array.from(g).reduce((n, c) => { const p = c.codePointAt(0); let z = p; "
    "while (/\\p{Nd}/u.test(String.fromCodePoint(z - 1))) z--; return n * 10 + ((p - z) % 10); }, 0); "
    "const groups = (t) => t.match(/\\p{Nd}+/gu) || []; const long = (g) => Array.from(g).length; "
    "const day = (y, mo, d) => { const t = new Date(Date.UTC(y, mo - 1, d)); "
    "const s = String(y).padStart(4, '0') + '-' + String(mo).padStart(2, '0') + '-' + String(d).padStart(2, '0'); "
    "return t.getUTCFullYear() === y && t.getUTCMonth() === mo - 1 && t.getUTCDate() === d "
    f"&& s >= {json.dumps(FIRST_DAY)} && s <= LATEST ? s : null; }}; "
    "const days = (pre) => { const m = /^\\[([^\\]]*)\\]/.exec((pre || '').replace(unshown, '')); "
    "const parts = m ? m[1].split(/[,\u060c]\\s*/).map(groups) : []; if (parts.length !== 2) return null; "
    "const at = parts.findIndex((g) => g.length === 3 && (long(g[0]) === 4) !== (long(g[2]) === 4) && long(g[1]) <= 2 "
    "&& long(g[0]) + long(g[2]) <= 6); if (at < 0 || parts[1 - at].length !== 2) return null; "
    "const g = parts[at].map(digits); const [y, a, b] = long(parts[at][0]) === 4 ? g : [g[2], g[0], g[1]]; "
    "return { md: day(y, a, b), dm: day(y, b, a) }; }; "
)


_LIST = (
    "const list = () => { const rows = document.querySelectorAll('#main [role=\"row\"]'); "
    "let e = rows.length ? rows[rows.length - 1] : null; "
    "while (e && !/auto|scroll/.test(getComputedStyle(e).overflowY)) e = e.parentElement; return e; }; "
)


PANEL = '[data-testid="conversation-panel-messages"]'
SPINNER = '#main [data-testid="loading-spinner"]'
ON_PHONE = "older messages from your phone"


def read_code(count: int, page_words: dict, latest: str, not_before: str = "", screens: int = READ_SCREENS) -> str:
    """The open chat's rows and day labels in page order, scrolling up a screen at a time for older ones until
    `count` messages + 1 are drawn or a message is before `not_before` however its date reads. A row read once keeps
    what it showed when WhatsApp later stops drawing it; a row that is not drawn is no message and no change.

    A scroll is less than the height of the list, so no row passes between two reads. The list is at its end before
    the first read: a chat opened at its unread messages is scrolled down first.
    After a scroll up the code waits while WhatsApp's loading mark shows, then judges once: more messages or a
    longer list, go on; the list at its very top with nothing new, `top`; else it stops there. `phone`: at the top
    the list has the button that gets older messages from the phone."""
    return (
        "async (page) => { "
        "if (!(await page.locator('#main').count())) return JSON.stringify({ error: 'no chat open' }); "
        + human.MOVE
        + f"const panel = page.locator({json.dumps(PANEL)}); "
        f"await panel.first().waitFor({{ state: 'attached', timeout: {WAIT_MS} }}).catch(() => {{}}); "
        "if (!(await panel.count())) return JSON.stringify({ changed: "
        f"'the open chat showed no message list in {WAIT}' }}); "
        "const rows = page.locator('#main [role=\"row\"]'); "
        f"await rows.first().waitFor({{ state: 'attached', timeout: {QUIET_MS} }}).catch(() => {{}}); "
        "if (!(await rows.count())) return JSON.stringify({ rows: [], top: true, phone: false }); "
        "const grab = () => page.evaluate(() => { "
        + _items(page_words, latest)
        + _LIST
        + "const e = list(); if (!e) return []; const out = []; "
        "const w = document.createTreeWalker(e, NodeFilter.SHOW_ELEMENT, { acceptNode: (n) => "
        "n.getAttribute('role') === 'row' ? NodeFilter.FILTER_ACCEPT : n.closest('[role=\"row\"], "
        'button, [role="button"]\') '
        "? NodeFilter.FILTER_REJECT : n.tagName === 'SPAN' && !n.childElementCount && n.textContent.trim() "
        "? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_SKIP }); "
        "for (let n = w.nextNode(); n; n = w.nextNode()) out.push(n.getAttribute('role') === 'row' ? row(n) "
        ": { key: 'day:' + n.textContent.trim(), day: shown(n), drawn: true }); return out; }); "
        f"const pane = async () => (await page.evaluateHandle(() => {{ {_LIST}return list(); }})).asElement(); "
        "const at = async () => { const p = await pane(); return p ? p.evaluate((p, [spinner, panel, phone]) => ({ "
        "top: p.scrollTop, height: p.scrollHeight, end: p.scrollTop + p.clientHeight >= p.scrollHeight - 2, "
        "loading: Array.from(document.querySelectorAll(spinner)).some((s) => !s.closest('[role=\"row\"]')), "
        "phone: Array.from(document.querySelectorAll(panel + ' button')).some((b) => !b.closest('[role=\"row\"]') "
        f"&& b.textContent.toLowerCase().includes(phone)) }}), {json.dumps([SPINNER, PANEL, ON_PHONE])}) : null; }}; "
        "const wheel = async (by) => { const p = await pane(); if (!p) return; await move(p); "
        "const screen = await p.evaluate((p) => p.clientHeight); "
        "await page.mouse.wheel(0, by * Math.floor(screen * (0.6 + Math.random() * 0.3))); await pause(700, 1300); }; "
        "const seen = new Map(); let order = []; "
        "const take = (g) => { const now = g.map((r) => r.key); "
        "order = now.concat(order.filter((k) => !now.includes(k))); "
        "for (const r of g) { const had = seen.get(r.key); if (!had || r.drawn || !had.drawn) seen.set(r.key, r); } }; "
        "const drawn = () => order.filter((k) => seen.get(k).row === 'message').length; "
        f"const NOT_BEFORE = {json.dumps(not_before)}; "
        "const passed = () => order.some((k) => { const d = seen.get(k).days; "
        "return !!d && !!(d.md || d.dm) && [d.md, d.dm].every((x) => !x || x < NOT_BEFORE); }); "
        "let s = await at(); if (!s) return JSON.stringify({ changed: 'the message list does not scroll' }); "
        f"for (const until = Date.now() + {WAIT_MS}; s && !s.end && Date.now() < until; "
        "s = await at()) await wheel(1); "
        "if (!s || !s.end) "
        f"return JSON.stringify({{ error: 'the chat did not get to its latest message in {WAIT}' }}); "
        "take(await grab()); let top = false, phone = false; "
        f"for (let i = 0; i < {int(screens)} && drawn() < {int(count)} + 1 && !passed(); i++) {{ "
        "const had = drawn(); s = await at(); if (!s) break; await wheel(-1); let a = await at(); "
        f"for (const until = Date.now() + {WAIT_MS}; a && a.loading && Date.now() < until; a = await at()) "
        f"await page.waitForTimeout({POLL_MS}); "
        "take(await grab()); if (!a || a.loading) break; "
        "if (drawn() > had || a.height !== s.height) continue; "
        "top = a.top === 0; phone = top && a.phone; if (top || a.top === s.top) break; } "
        "return JSON.stringify({ rows: order.map((k) => seen.get(k)), top, phone }); }"
    )


def chat_list(page_words: dict) -> str:
    label = json.dumps(page_words["chat_list"], ensure_ascii=False)
    return f'#pane-side [role="grid"][aria-label={label}][aria-rowcount]'


LIST_ROW = '[role="row"]:has([data-chatlist-index])'
ARCHIVED_BUTTON = '#pane-side [data-testid="chatlist-panel-archived-button"]'
ARCHIVED_UNREAD = ARCHIVED_BUTTON + ' [data-testid="icon-unread-count"]'
DRAWER = '[data-testid="archived-drawer"]'
DRAWER_ROW = '[role="listitem"]:has([data-chatlist-index])'
BACK = "ic-arrow-back"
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
_LIST_ROW_DATA = (
    "const q = (s) => r.querySelector(s); const sec = q('[data-testid=\"cell-frame-secondary\"]'); "
    "const i = q('[data-chatlist-index]'); const n = q('[data-testid=\"cell-frame-title\"] span[title]'); "
    "const t = q('[data-testid=\"chat-list-timestamp\"]'); const u = q('[data-testid=\"icon-unread-count\"]'); "
    "const c = q('[data-testid=\"missed-call-counter\"]'); "
    "const line = sec && sec.querySelector('[data-testid=\"last-msg-status\"]'); "
    "return { i: Number(i.getAttribute('data-chatlist-index')), name: n ? n.getAttribute('title') : '', "
    "time: t ? shown(t) : '', unread: u ? shown(u) : '', missed: c ? shown(c) : '', "
    "pinned: Array.from(r.querySelectorAll('svg title')).some((x) => "
    f"x.textContent === {json.dumps(PIN)} && "
    "!x.closest('[data-testid=\"last-msg-status\"]')), "
    "muted: !!q('[data-testid=\"mute-notifications-refreshed\"]'), "
    "yourself: !!q('[data-testid=\"you-label\"]'), "
    "mine: !!line && icons(line).some((t) => TICKS.includes(t)), "
    "line: line ? shown(line) : '', other: !line && sec ? shown(sec, '[role=\"gridcell\"]', ' ') : '', "
    "last: line && line.lastElementChild ? shown(line.lastElementChild) : '', icons: line ? icons(line) : [] }; "
)


def list_code(count: int, page_words: dict, archived: bool) -> str:
    """The top `count` rows of the chat list, or of the archived chats, as data by their place in the list, scrolling
    down for more. The main list is brought to its top first and left there; the archived chats are opened from
    their entry and closed with their Back control. A search in the box is emptied first. Returns {changed: what}
    when the page lacks a part this relies on, {none: true} when there is no Archived entry."""
    main_rows = chat_list(page_words) + " " + LIST_ROW
    rows = DRAWER + " " + DRAWER_ROW if archived else main_rows
    return (
        "async (page) => { " + human.MOVE + "const changed = (what) => JSON.stringify({ changed: what }); "
        f"const box = page.locator({json.dumps(SEARCH_BOX)}); "
        f"await box.waitFor({{ timeout: {WAIT_MS} }}).catch(() => {{}}); "
        "if (!(await box.count())) return changed('no search box'); "
        "if (await box.inputValue()) { await move(box); await box.focus(); await box.fill(''); } "
        f"const list = page.locator({json.dumps(chat_list(page_words))}); "
        f"await list.waitFor({{ timeout: {WAIT_MS} }}).catch(() => {{}}); "
        f"if (!(await list.count())) return changed('no chat list in {WAIT}'); "
        "if ((await list.getAttribute('aria-rowcount')) !== '0') "
        f"await page.locator({json.dumps(main_rows)}).first().waitFor({{ timeout: {WAIT_MS} }}).catch(() => {{}}); "
        "const pane = async (rows) => (await page.evaluateHandle((rows) => { "
        "const r = document.querySelectorAll(rows); let p = r.length ? r[r.length - 1] : null; "
        "while (p && !/auto|scroll/.test(getComputedStyle(p).overflowY)) p = p.parentElement; return p; }, rows))"
        ".asElement(); "
        "const at = async (rows) => { const p = await pane(rows); return p ? p.evaluate((p) => ({ top: p.scrollTop, "
        "end: p.scrollTop + p.clientHeight >= p.scrollHeight - 2 })) : null; }; "
        "const wheel = async (rows, down) => { const p = await pane(rows); if (!p) return false; "
        "const s = await at(rows); await move(p); "
        "await page.mouse.wheel(0, (down ? 1 : -1) * (500 + Math.floor(Math.random() * 300))); "
        "await pause(700, 1300); const t = await at(rows); return !!s && !!t && t.top !== s.top; }; "
        "const top = async (rows) => { for (let s = await at(rows); s && s.top > 0 && (await wheel(rows, false)); "
        "s = await at(rows)); }; "
        f"await top({json.dumps(main_rows)}); "
        + (
            f"const entry = page.locator({json.dumps(ARCHIVED_BUTTON)}); "
            "if (!(await entry.count())) return JSON.stringify({ none: true }); "
            "await move(entry); await entry.click({ timeout: 5000 }); "
            f"const drawer = page.locator({json.dumps(DRAWER)}); "
            f"await page.locator({json.dumps(rows)}).first()"
            f".waitFor({{ timeout: {WAIT_MS} }}).catch(() => {{}}); "
            "if (!(await drawer.count())) return changed('the Archived entry did not open the archived chats'); "
            if archived
            else ""
        )
        + "const grab = () => page.evaluate(([rows, list, archived]) => { "
        + chats.SHOWN_TEXT
        + "const icons = (e) => Array.from(e.querySelectorAll('svg title'), (t) => t.textContent); "
        f"const TICKS = {json.dumps(TICKS)}; const g = document.querySelector(list); "
        "const a = document.querySelector(archived); "
        "return { total: g ? g.getAttribute('aria-rowcount') : null, archived: a ? shown(a) : '', "
        "rows: Array.from(document.querySelectorAll(rows), (r) => { "
        + _LIST_ROW_DATA
        + f"}}) }}; }}, {json.dumps([rows, chat_list(page_words), ARCHIVED_UNREAD])}); "
        "const seen = new Map(); let g = null; "
        "const take = async () => { g = await grab(); for (const r of g.rows) if (!seen.has(r.i)) seen.set(r.i, r); }; "
        "const read = () => { let n = 0; while (seen.has(n)) n++; return n; }; "
        f"await take(); const want = {int(count)}; "
        f"for (let i = 0; i < {LIST_SCREENS} && read() < want; i++) {{ "
        f"if (!(await wheel({json.dumps(rows)}, true))) break; await take(); }} "
        f"const last = await at({json.dumps(rows)}); "
        "const result = JSON.stringify({ total: g.total, archived: g.archived, end: !last || last.end, "
        "rows: Array.from(seen.values()) }); "
        + (
            "const back = (await page.evaluateHandle(([d, t]) => Array.from(document.querySelectorAll(d + ' button'))"
            ".find((b) => Array.from(b.querySelectorAll('svg title')).some((x) => x.textContent === t)) || null, "
            f"{json.dumps([DRAWER, BACK])})).asElement(); "
            "if (!back) return changed('the archived chats have no Back control'); "
            "await move(back); await back.click({ timeout: 5000 }); "
            f"await drawer.waitFor({{ state: 'detached', timeout: {WAIT_MS} }}).catch(() => {{}}); "
            "if (await drawer.count()) return changed('the Back control did not close the archived chats'); "
            if archived
            else f"await top({json.dumps(rows)}); "
        )
        + "return result; }"
    )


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


BOX = f"page.locator({json.dumps(MESSAGE_BOX)}).last()"
FOOTER = (
    "async (page) => { const read = () => page.evaluate((box) => { "
    + chats.SHOWN_TEXT
    + "const f = document.querySelector('#main footer'); "
    "const b = Array.from(document.querySelectorAll(box)).pop(); "
    "const from = b ? ['aria-label', 'aria-placeholder', 'title'].find((a) => b.getAttribute(a)) : ''; "
    "return { box: !!b, label: from ? b.getAttribute(from) : '', "
    "blocked: !!(f && f.querySelector('[data-testid=\"block-message\"]')), shown: f ? shown(f, null, ' ') : '' }; }, "
    f"{json.dumps(MESSAGE_BOX)}); "
    f"const until = Date.now() + {WAIT_MS}; let f = await read(); "
    f"while (!f.box && !f.blocked && Date.now() < until) {{ await page.waitForTimeout({POLL_MS}); f = await read(); }} "
    "return JSON.stringify(f); }"
)


def send_code(text: str, chat: str) -> str:
    """Paste the text into the message box of the open chat, whose header named `chat`, and click Send
    (tools/chat_send.py)."""
    return chat_send.code(SITE, BOX, text, chat)


async def _run(session, code: str):
    return code_result(await session.call("browser_run_code_unsafe", {"code": code}, timeout=TIMEOUT))


_DIALOG = (
    chats.SHOWN_TEXT
    + "const drawn = (e) => { const b = e.getBoundingClientRect(); return b.width > 0 && b.height > 0; }; "
    'const dialog = Array.from(document.querySelectorAll(\'[role="dialog"], [role="alertdialog"]\'))'
    ".filter(drawn).pop(); "
    "const buttons = dialog ? Array.from(dialog.querySelectorAll('button, [role=\"button\"]')).filter(drawn) : []; "
)
DIALOG = (
    "async (page) => JSON.stringify(await page.evaluate(() => { "
    + _DIALOG
    + "if (!dialog) return {}; const head = dialog.querySelector('h1, h2, h3, [role=\"heading\"]'); "
    "return { heading: head ? shown(head) : dialog.getAttribute('aria-label') || shown(dialog, null, ' '), "
    "names: buttons.map((b) => b.getAttribute('aria-label') || shown(b)) }; }))"
)


def decline_code(index: int, count: int) -> str:
    return (
        "async (page) => { "
        + human.MOVE
        + "const el = (await page.evaluateHandle(([index, count]) => { "
        + _DIALOG
        + f"return buttons.length === count ? buttons[index] : null; }}, {json.dumps([int(index), int(count)])}))"
        ".asElement(); if (!el) return JSON.stringify({ clicked: false }); "
        "await move(el); await el.click({ timeout: 5000 }); "
        f"await el.waitForElementState('hidden', {{ timeout: {WAIT_MS} }}).catch(() => {{}}); "
        "await pause(200, 400); return JSON.stringify({ clicked: true }); }"
    )


def declining_button(names: list) -> int | None:
    named = [chats.norm(n) for n in names]
    offers = any(n and n not in DECLINING for n in named)
    if not offers or any(n.startswith(KEPT) for n in named):
        return None
    return next((named.index(d) for d in DECLINING if d in named), None)


async def decline_dialogs(session, done: str = "done") -> tuple[bool, ToolResult | None]:
    declined = False
    for left in range(DIALOG_TRIES, -1, -1):
        found = json.loads(await _run(session, DIALOG))
        names = found.get("names")
        if not isinstance(names, list):
            return declined, None
        index = declining_button(names) if left else None
        if index is None:
            log.warning("whatsapp dialog stays: %d buttons, %d declined before", len(names), DIALOG_TRIES - left)
            shown = ", ".join(f"“{n}”" for n in dict.fromkeys(chats.clean(n) for n in names) if n)
            heading = chats.clean(found.get("heading"))
            buttons = f" with the buttons {shown}" if shown else ""
            return declined, ToolResult(DIALOG_STAYS.format(heading=heading, buttons=buttons, done=done), error=True)
        await _run(session, decline_code(index, len(names)))
        declined = True
    return declined, None


def _failed(out) -> bool:
    return (
        isinstance(out, Exception)
        or (isinstance(out, ToolResult) and out.error)
        or (isinstance(out, dict) and bool(out.get("error") or out.get("changed")))
    )


async def past_dialogs(session, step, done: str = "done"):
    await decline_dialogs(session)
    try:
        out = await step()
    except Exception as e:
        out = e
    if _failed(out):
        declined, stays = await decline_dialogs(session, done)
        if stays:
            raise Unusable(stays)
        if declined:
            return await step()
    if isinstance(out, Exception):
        raise out
    return out


async def opened(session, chat: str, page_words: dict, clicked: dict) -> tuple[str, str, str, str]:
    """Whether the chat named is open, by its header: (ok, other, stale or unread, the header's name, the facts for
    the log, the evidence for the step)."""
    was = chats.clean(clicked.get("header"))
    n = json.loads(await _run(session, opened_code(chat, was)))
    header = chats.clean(n.get("header"))
    label = str(n.get("box") or "")
    kind = chats.box_kind(page_words, label)
    named = chats.norm(header) == chats.norm(chat)
    facts = (
        f"header: in page {bool(n.get('main'))}, title element {bool(n.get('titled'))}, length {len(header)}, "
        f"header=wanted {named}; box: in page {bool(n.get('input'))}, label from {n.get('from') or 'none'}, "
        f"kind {kind or 'not read'}"
    )
    seen = evidence(
        wanted=chat,
        row_clicked=clicked.get("title"),
        header_before_the_click=was,
        header=header,
        kind=kind or "not read",
        message_box_label=label,
    )
    outcome = "unread" if not header else "stale" if n.get("stale") else "ok" if named else "other"
    return outcome, header, facts, seen


def changed(what: str, done: str = "done", had: str = "") -> ToolResult:
    """WhatsApp Web's page lacks a part the tools rely on: said, and logged with what is missing and what the page
    had instead, never a name or text."""
    log.warning("whatsapp changed: %s%s", what, f" ({had})" if had else "")
    return ToolResult(CHANGED.format(what=what, done=done), error=True, evidence=had)


async def loaded(ctx: ToolContext, tool: str) -> tuple[object, dict] | ToolResult:
    """WhatsApp Web open with its chat list: the session, and WhatsApp's words in the page's language."""
    session = ctx.browser  # this account's own context
    if session is None:
        return ToolResult("The browser is not available at this time.", error=True)
    if place(await page_url(session))[0] != SITE:  # the page's address
        _, _, refused = await guard.open_address(ctx, HOME, tool, own=True)  # a home page
        if refused:
            return refused
        await session.call("browser_navigate", {"url": HOME})
        guard.opened(ctx, HOME)
        if place(await page_url(session))[0] != SITE:
            return ToolResult(FAILED.format(what="the browser is not on WhatsApp Web"), error=True)
    found = json.loads(await _run(session, LOAD))
    if found.get("state") == "qr":
        if refused := await guard.hand_over(ctx, host_of(HOME)):
            return refused
        found = json.loads(await _run(session, LOAD))
    if found.get("state") == "qr":
        return ToolResult(NOT_LINKED, error=True)
    if found.get("state") != "chats":
        return (await decline_dialogs(session))[1] or ToolResult(NOT_LOADED, error=True)
    page_words = chats.words(found)
    if page_words is None:
        return ToolResult(chats.UNKNOWN_LANGUAGE.format(language=chats.language(found)), error=True)
    return session, page_words


class Unusable(Exception):
    """The page can't serve any chat: its result says why."""

    def __init__(self, result: ToolResult) -> None:
        super().__init__(result.text)
        self.result = result


def stopped(e: Exception, done: str = "done") -> ToolResult:
    if isinstance(e, Unusable):
        return e.result
    log.warning("whatsapp: %s", type(e).__name__)
    return ToolResult(f"{FAILED.format(what='the page did not answer')} Nothing was {done}.", error=True)


def _named(titles: list[str]) -> str:
    more = len(titles) - MAX_TITLES
    return ", ".join(f"“{t}”" for t in titles[:MAX_TITLES]) + (f" and {more} more" if more > 0 else "")


async def find_open(session, name: str, page_words: dict) -> str | ToolResult:
    """The chat named found by search and clicked, its name checked: the chat's name as the page shows it. Searched
    even when it is open already: a name only one chat has."""
    found = json.loads(await _run(session, find_code(name)))
    if found.get("error") == "no search box":
        raise Unusable(changed("no search box"))
    if found.get("error"):
        return ToolResult(
            f"{FAILED.format(what=found['error'])} No chat was opened. {AGAIN}",
            error=True,
            evidence=evidence(searched=name),
        )
    if not found.get("title"):
        titles = [chats.clean(t) for t in found.get("titles") or []]
        rows = evidence(searched=name, rows=len(titles), **{f"row_{i}": t for i, t in enumerate(titles, 1)})
        if found.get("hits"):
            return ToolResult(
                f"{found['hits']} chats have the name “{name}”. The tool cannot tell them apart, so it opened none.",
                error=True,
                evidence=rows,
            )
        others = list(dict.fromkeys(t for t in titles if t))
        shows = f"The search shows these chats: {_named(others)}." if others else "The search shows no chat."
        return ToolResult(
            f"No chat has the name “{name}”. {shows}",
            error=True,
            evidence=rows,
            outside=[Outside(t) for t in others[:MAX_TITLES]],
        )
    outcome, now, facts, seen = await opened(session, name, page_words, found)
    if outcome != "ok":
        log.warning("whatsapp open-check %s: %s", outcome, facts)
        what, then = SEEN[outcome]
        return ToolResult(NOT_CONFIRMED.format(title=name, seen=what, then=then), error=True, evidence=seen)
    return now


async def open_chat(ctx: ToolContext, chat: str, tool: str) -> tuple[object, str, dict] | ToolResult:
    """WhatsApp Web open and the chat named open: (session, the chat's name, WhatsApp's words in the page's
    language)."""
    name = chats.clean(chat)
    if not name:
        return ToolResult("The argument `chat` is empty. Give the name of the chat as WhatsApp shows it.", error=True)
    done = "sent" if tool == "whatsapp_send" else "done"
    try:
        ready = await loaded(ctx, tool)
        if isinstance(ready, ToolResult):
            return ready
        session, page_words = ready
        now = await past_dialogs(session, lambda: find_open(session, name, page_words), done)
    except Exception as e:
        return stopped(e, done)
    return now if isinstance(now, ToolResult) else (session, now, page_words)


async def open_to_send(ctx: ToolContext, chat: str) -> tuple[object, str, str] | ToolResult:
    """The chat named open with its message box shown: (session, the chat's name, group or person by the label of
    the box)."""
    opened = await open_chat(ctx, chat, "whatsapp_send")
    if isinstance(opened, ToolResult):
        return opened
    session, name, page_words = opened
    try:
        footer = json.loads(await _run(session, FOOTER))
    except Exception as e:
        return stopped(e, "sent")
    if not footer.get("box") and not footer.get("blocked"):
        return changed(f"the chat showed neither a message box nor a notice in its place in {WAIT}", "sent")
    if not footer.get("box"):
        return ToolResult(
            f"The chat “{name}” has no message box, and WhatsApp shows “{_line(footer.get('shown'))}” in its place. "
            "Nothing was sent.",
            error=True,
        )
    return session, name, chats.box_kind(page_words, str(footer.get("label") or ""))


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


def read_rows(rows: list, you: str) -> list[dict]:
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
                    "days": r.get("days") if isinstance(r.get("days"), dict) else None,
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


async def read_chat(session, page_words: dict, chat: str, count: int, not_before: str, latest: str):
    """The chat named opened and read: (its name as the page shows it, its rows oldest first, whether scrolling up
    got to the top, whether older messages are on the phone), or why not."""
    found = await find_open(session, chats.clean(chat), page_words)
    if isinstance(found, ToolResult):
        return found
    name = found
    got = json.loads(await _run(session, read_code(count, page_words, latest, not_before)))
    if got.get("error"):
        return ToolResult(f"{FAILED.format(what=got['error'])} {AGAIN}", error=True)
    if got.get("changed"):
        return changed(str(got["changed"]))
    rows = read_rows([r for r in got.get("rows") or [] if isinstance(r, dict)], page_words["you"])
    messages = [m for m in rows if m["kind"] == "message"]
    if len(messages) >= 3 and not any(m["text"] or m["media"] for m in messages):
        return changed(f"none of the {len(messages)} messages read has text or a known kind")
    return name, rows, bool(got.get("top")), bool(got.get("phone"))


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
    # The messages as the chat shows them; the chat's name the call gave is never in them
    text = "\n".join([head, *lines, *(t for t in tail if t)])
    return ToolResult(text, outside=[Outside(line) for line in lines])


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


async def whatsapp_read(args: dict, ctx: ToolContext) -> ToolResult:
    chat = args.get("chat")
    given = [chat] if isinstance(chat, str) else chat
    if not isinstance(given, list) or not given or not all(isinstance(c, str) and chats.clean(c) for c in given):
        return ToolResult("The argument `chat` is not valid. Give the name of a chat, or a list of names.", error=True)
    if len(given) > MAX_CHATS:
        return ToolResult(
            f"The argument `chat` has {len(given)} names. Give a maximum of {MAX_CHATS} names in one call, and call "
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
    done: list = []
    stop = None
    try:
        ready = await loaded(ctx, "whatsapp_read")
    except Exception as e:
        return stopped(e)
    if isinstance(ready, ToolResult):
        return ready
    session, page_words = ready
    latest = (today + dt.timedelta(days=1)).isoformat()
    for c in given:
        try:
            done.append(
                await past_dialogs(session, lambda c=c: read_chat(session, page_words, c, count, not_before, latest))
            )
        except Exception as e:
            stop = stopped(e)
            break
    orders = date_orders([d[1] for d in done if not isinstance(d, ToolResult)])
    results = [d if isinstance(d, ToolResult) else chat_result(*d, count, not_before, orders) for d in done]
    if isinstance(chat, str):
        return stop or results[0]
    ok = sum(not r.error for r in results)
    head = f"WhatsApp: {ok} of {len(given)} chats read" + (f", {len(given) - ok} failed." if ok < len(given) else ".")
    parts = [f"“{chats.clean(c)}”: {r.text}" if r.error else r.text for c, r in zip(given, results, strict=False)]
    if stop:
        left = ", ".join(f"“{chats.clean(c)}”" for c in given[len(results) :])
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
    opened = await open_to_send(ctx, str(args.get("chat", "")))
    if isinstance(opened, ToolResult):
        return opened
    session, name, kind = opened
    who = CHAT_NAMES.get(kind, UNKNOWN_KIND).format(name=name)
    action = Action("send", SITE, chat=who)  # the chat the page named, never the model's words
    verdict = guard.check(ctx, action, "whatsapp_send")
    if verdict.outcome == "block":
        return guard.blocked(verdict.why)
    signed = messages.signed(text, ctx.account.label, medium="chat")  # in code, with or without its card
    if verdict.outcome != "run" or not kind:
        fields = [Field("Text", signed, "longtext"), Field("To", who, "info")]
        title = f"Send this message to {name} on {SITE}?"
        _, refused = await guard.ask(
            ctx,
            "browser",
            title,
            fields,
            why=explain(verdict.why, SITE),
            allow=guard.allow_key(action),
            action=action,
            each_time=not kind,
        )
        if refused:
            return refused
        # A card can wait for hours: the chat is opened and checked again before anything is typed.
        again = await open_to_send(ctx, name)
        if isinstance(again, ToolResult):
            return again
        if (chats.norm(again[1]), again[2]) != (chats.norm(name), kind):
            return ToolResult(
                f"The chat “{name}” changed while the card waited. Nothing was sent.",
                error=True,
                evidence=evidence(
                    chat=name, kind=kind or "not read", chat_now=again[1], kind_now=again[2] or "not read"
                ),
            )
        session, name, _ = again

    async def write() -> dict:
        try:
            return json.loads(await _run(session, send_code(signed, name)))
        except Exception as e:
            log.warning("whatsapp send: %s", type(e).__name__)
            return {"maybe": True}

    try:
        sent = await past_dialogs(session, write, "sent")
    except Exception as e:
        return stopped(e, "sent")
    return sent_result(sent, name, signed)


def sent_result(sent: dict, name: str, signed: str) -> ToolResult:
    """What the send code did, said for the model."""
    if sent.get("maybe"):
        return ToolResult(
            f"{chat_send.MAYBE} Read the chat with whatsapp_read before another whatsapp_send call.", error=True
        )
    if sent.get("error") == "no send button":
        return changed(f"no Send button showed next to the message box in {WAIT}", "sent", chat_send.had(sent))
    if error := str(sent.get("error") or ""):
        seen = {what: sent[k] for k, what in (("header", "header"), ("length", "characters_in_the_box")) if k in sent}
        return ToolResult(
            f"In the chat “{name}”, {chat_send.why(error)}." + f" {AGAIN}" * (error in chat_send.AGAIN),
            error=True,
            evidence=evidence(chat=name, **seen) if seen else "",
        )
    short = " ".join(signed.split())
    short = short if len(short) <= 160 else short[:160] + "…"
    return ToolResult(
        f"The code clicked Send in the chat “{name}” on WhatsApp with the text “{signed}”.",
        did=f"Clicked Send on a WhatsApp message to {name}: “{short}”",
    )


def _listed(got: dict, count: int, archived: bool) -> ToolResult:
    if got.get("changed"):
        return changed(str(got["changed"]))
    if got.get("none"):
        return ToolResult("WhatsApp Web shows no archived chats.")
    rows = {r["i"]: r for r in got.get("rows") or [] if isinstance(r, dict) and isinstance(r.get("i"), int)}
    if any(not chats.clean(r.get("name")) for r in rows.values()):
        return changed("a chat row has no name")
    drawn = 0
    while drawn in rows:
        drawn += 1
    if archived:
        total = drawn if got.get("end") else None
    elif str(got.get("total") or "").isdigit():
        total = int(got["total"])
    else:
        return changed("the chat list has no chat count")
    if (archived or total) and not rows:
        return changed("no chat rows drawn")
    shown = min(count, drawn)
    lines = [chat_line(rows[i]) for i in range(shown)]
    unread = str(got.get("archived") or "").strip()
    tail = [
        f"The list has only {total} chats." if total is not None and count > total else "",
        "WhatsApp did not draw the chats after these chats, so the code did not read them."
        if shown < min(count, total or count)
        else "",
        f"The archived chats show {unread} unread. whatsapp_archived_chats lists the archived chats."
        if unread and not archived
        else "",
    ]
    if archived:
        counted = f" of {total}" if total is not None else "; the total wasn't counted"
        head = f"WhatsApp archived chats, top first: {shown}{counted}."
    else:
        head = f"WhatsApp chat list, top first: {shown} of its {total} chats."
    return ToolResult("\n".join([head, *lines, *(t for t in tail if t)]), outside=[Outside(line) for line in lines])


async def _list(args: dict, ctx: ToolContext, archived: bool) -> ToolResult:
    count = bounded(args, "count", 1, MAX_COUNT, 0) or ToolResult(
        f"The argument `count` is not valid. Give a whole number from 1 to {MAX_COUNT}.", error=True
    )
    if isinstance(count, ToolResult):
        return count
    tool = "whatsapp_archived_chats" if archived else "whatsapp_chats"
    try:
        ready = await loaded(ctx, tool)
        if isinstance(ready, ToolResult):
            return ready
        session, page_words = ready

        async def read_list() -> dict:
            return json.loads(await _run(session, list_code(count, page_words, archived)))

        got = await past_dialogs(session, read_list)
    except Unusable as e:
        return e.result
    except Exception as e:
        log.warning("%s: %s", tool, type(e).__name__)
        return ToolResult(FAILED.format(what="the code did not read the chat list"), error=True)
    return _listed(got, count, archived)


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
