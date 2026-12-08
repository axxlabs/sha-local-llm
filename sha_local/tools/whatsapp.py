# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""WhatsApp Web, read and sent by fixed code in the person's own browser (SPEC §3.4.59-63).

The model names a chat; this code opens WhatsApp Web if it isn't open, finds the chat in the chat list (scrolled a
screen at a time, never typed into the search box: on a chat site everything typed is the person's, SPEC §5.2
rule 2), clicks it with the mouse brought there first, and waits for the chat's header and message box to name it.
Reading gives the latest messages; sending is a card like any message typed on a site, then the text pasted in one
piece and the Send button clicked (tools/chat_send.py); nothing looks for the message after. Seen 2026-11-29:
opening one chat through the page took a request's 40 steps.

The code runs through `browser_run_code_unsafe`, a tool the model can't call. Only validated values go into it:
the chat's name and the text as JSON string literals, numbers made here. Its results echo the code, so they're
read here and never passed on.
"""

from __future__ import annotations

import json
import logging
import re

from .. import messages
from ..approvals import Field
from ..policy import chats
from ..policy.gate import Action, explain
from . import chat_send, guard
from .browser import SIGNED_NOTE
from .browser_page import code_result, page_facts, place, screenshot
from .registry import Outside, Tool, ToolContext, ToolResult, params, string

log = logging.getLogger("sha.whatsapp")

SITE = "whatsapp.com"
HOME = "https://web.whatsapp.com/"
MAX_SCREENS = 15  # of the chat list, looking for a chat
READ_SCREENS = 10  # of a chat, scrolling up for older messages
DEFAULT_COUNT, MAX_COUNT = 20, 50
MAX_TEXT = 4000
OPEN_WAIT_MS = 500  # for a clicked chat to name itself (SPEC §3.4.121)
OPEN_POLL_MS = 80
TIMEOUT = 120  # seconds for one piece of harness code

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

# Mouse to a point in steps, as a fast person moves it (tools/human.py does the same for elements, SPEC §3.4.123).
_MOVE = (
    "const move = async (x, y) => { "
    "await page.mouse.move(x + (Math.random() - 0.5) * 30, y + (Math.random() - 0.5) * 12, "
    "{ steps: 5 + Math.floor(Math.random() * 5) }); "
    "await page.waitForTimeout(20 + Math.floor(Math.random() * 40)); "
    "await page.mouse.move(x, y, { steps: 2 + Math.floor(Math.random() * 3) }); "
    "await page.waitForTimeout(30 + Math.floor(Math.random() * 60)); }; "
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
        # A wheel turn scrolls after it returns: wait until the list has moved and stopped (SPEC §3.4.122)
        "const settled = async (before) => { let last = before; "
        "for (const until = Date.now() + 600; Date.now() < until; ) { await page.waitForTimeout(40); "
        "const t = await pane.evaluate((el) => el.scrollTop); if (t !== before && t === last) return t; "
        "last = t; } return last; }; "
        "await pane.evaluate((el) => { el.scrollTop = 0; }); "
        "await page.waitForTimeout(60 + Math.floor(Math.random() * 80)); "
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
        "if ((await settled(before)) === before) break; "
        "await page.waitForTimeout(60 + Math.floor(Math.random() * 100)); } "
        "await pane.evaluate((el) => { el.scrollTop = 0; }); "
        "return JSON.stringify({ near: Array.from(near).slice(0, 10) }); }"
    )


def opened_code(chat: str, wait_ms: int = OPEN_WAIT_MS) -> str:
    """The open chat's names: its header's and its message box's label ("Type a message to Sam"), read again until
    either names the chat wanted, for `wait_ms` at most."""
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
        f"while (!named(n) && Date.now() < until) {{ await page.waitForTimeout({OPEN_POLL_MS}); n = await read(); }} "
        "return JSON.stringify(n); }"
    )


# A chat row as data (SPEC §3.4.112-120): its elements' roles, labels and text, nothing read into it here. The
# reading is `read_row`'s. What a screen reader is not given (aria-hidden: WhatsApp's hidden copy of the time, the
# bubble's tail) and what isn't shown are left out; spans with nothing of their own are merged into their parent.
# `side`: where the row's text sits in the chat, right for the person's own (WhatsApp's ids and classes for this
# changed under us). A row WhatsApp hasn't drawn (it draws only rows near the screen) has an id and no text.
_ROW_DATA = (
    "const KEEP = ['role', 'aria-label', 'data-testid', 'data-pre-plain-text', 'data-icon', 'alt']; "
    "const BLOCK = /^(div|p|li|ul|ol|table|tbody|thead|tr|td|th|blockquote|h[1-6]|br|img|video|audio)$/; "
    "const tree = (el) => { if (el.nodeType === 3) return el.textContent.replace(/\\s+/g, ' '); "
    "if (el.nodeType !== 1 || el.namespaceURI === 'http://www.w3.org/2000/svg' || "
    "el.getAttribute('aria-hidden') === 'true') return null; "
    "const st = getComputedStyle(el); if (st.display === 'none' || st.visibility === 'hidden') return null; "
    "const t = el.tagName.toLowerCase(); const a = {}; "
    "for (const k of KEEP) { const v = el.getAttribute(k); if (v) a[k] = v; } "
    "if (t === 'img') a.src = (el.getAttribute('src') || '').split(':')[0]; "
    "const c = []; for (const k of el.childNodes) { const n = tree(k); if (!n) continue; "
    "if (n.flat) c.push(...n.c); else c.push(n); } "
    "if (!Object.keys(a).length && !BLOCK.test(t)) return { flat: true, c }; "
    "const n = { t }; if (Object.keys(a).length) n.a = a; if (c.length) n.c = c; return n; }; "
    "const main = document.querySelector('#main'); const mr = main ? main.getBoundingClientRect() : null; "
    "const side = (r) => { let l = Infinity, rt = -Infinity; "
    "const w = document.createTreeWalker(r, NodeFilter.SHOW_TEXT); let x; "
    "while ((x = w.nextNode())) { if (!x.textContent.trim()) continue; const g = document.createRange(); "
    "g.selectNodeContents(x); const b = g.getBoundingClientRect(); if (!b.width) continue; "
    "l = Math.min(l, b.left); rt = Math.max(rt, b.right); } "
    "if (!mr || rt < l) return ''; return mr.right - rt < l - mr.left ? 'right' : 'left'; }; "
)


def read_code(count: int, screens: int = READ_SCREENS) -> str:
    """The open chat's rows as data, scrolling up a screen at a time for older ones until `count` messages + 1 are
    drawn. A row read once keeps what it showed when WhatsApp later stops drawing it."""
    return (
        "async (page) => { "
        "if (!(await page.locator('#main').count())) return JSON.stringify({ error: 'no chat open' }); "
        + _MOVE
        + "const grab = () => page.evaluate(() => { "
        + _ROW_DATA
        + "return Array.from(document.querySelectorAll('#main [role=\"row\"]')).map((r) => { "
        "const d = r.querySelector('[data-id]'); const id = d ? d.getAttribute('data-id') : ''; "
        "const t = tree(r); "
        "const data = { id, side: side(r), tree: t && !t.flat ? t : { t: 'div', c: t ? t.c : [] } }; "
        "data.key = id || 'div:' + (r.innerText || '').trim().slice(0, 40); "
        "data.drawn = !!(r.innerText || '').trim() || !!r.querySelector('img, video, audio'); "
        "return data; }); }); "
        # The list scrolls in the element around the rows: the mouse goes there (the first row may be far above it)
        "const scroller = () => page.evaluate(() => { const rows = document.querySelectorAll('#main [role=\"row\"]'); "
        "let e = rows.length ? rows[rows.length - 1] : null; "
        "while (e && !(e.scrollHeight > e.clientHeight + 10 && /auto|scroll/.test(getComputedStyle(e).overflowY))) "
        "e = e.parentElement; if (!e) return null; const b = e.getBoundingClientRect(); "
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


BOX = "page.locator('#main footer div[contenteditable=\"true\"]').last()"


def send_code(chat: str, text: str) -> str:
    """Paste the text into the open chat's message box and click Send (tools/chat_send.py); the box must be named
    for the chat when it has a name. Returns {clicked: true} or {error}."""
    check = (
        f"const chat = JSON.parse({_literal(chat)}); "
        "const label = (await box.getAttribute('aria-label')) || (await box.getAttribute('aria-placeholder')) || "
        "(await box.getAttribute('title')) || ''; "
        "const m = label.match(/^\\s*type a message to (.+?)\\s*$/i); "
        "if (m && norm(m[1]) !== norm(chat)) return JSON.stringify({ error: 'the message box is for ' + m[1] }); "
    )
    return chat_send.code(SITE, BOX, text, check)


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
            FAILED.format(
                what=f"half a second after the click the chat shown is “{now or 'none'}”, not "
                f"“{chats.clean(found['title'])}”"
            ),
            error=True,
        )
    return session, now


META = re.compile(r"^\[(?P<when>[^\]]+)\]\s*(?P<who>.*?):\s*$")
TIME = re.compile(r"\d{1,2}:\d{2}(?:\s?[AaPp]\.?[Mm]\.?)?")
BLOCKS = frozenset(["div", "p", "li", "ul", "ol", "table", "tbody", "thead", "tr", "blockquote", "h1", "h2", "h3"])
QUOTE_MAX = 120


def _walk(node, path: tuple = ()):
    """(path, node) for the node and everything in it, in page order; text is a str."""
    yield path, node
    if isinstance(node, dict):
        for i, child in enumerate(node.get("c") or []):
            yield from _walk(child, (*path, i))


def _attr(node, name: str) -> str:
    return str((node.get("a") or {}).get(name) or "") if isinstance(node, dict) else ""


def _within(path: tuple, parts) -> bool:
    return any(p is not None and path[: len(p)] == p for p in parts)


def _text(node, leave=(), controls: bool = True) -> str:
    """The text a node shows, on one line: lists as "• ", table cells with " | ". `leave`: paths not taken;
    `controls`: buttons left out too (the message's menu, "Read more", the time and ticks of the person's own)."""
    out: list[str] = []

    def walk(n, path):
        if _within(path, leave):
            return
        if isinstance(n, str):
            out.append(n)
            return
        if not isinstance(n, dict) or (controls and _attr(n, "role") == "button"):
            return
        tag = n.get("t")
        if tag == "img":
            out.append("" if _attr(n, "src") == "blob" else _attr(n, "alt"))  # an emoji is an image with its text
            return
        if tag in ("br", *BLOCKS):
            out.append("\n")
        out.append("• " if tag == "li" else " | " if tag in ("td", "th") else "")
        for i, child in enumerate(n.get("c") or []):
            walk(child, (*path, i))
        if tag in BLOCKS:
            out.append("\n")

    walk(node, ())
    return " ".join(" ".join(line.split()) for line in "".join(out).split("\n") if line.strip())


def _media(tree, leave) -> str:
    for path, n in _walk(tree):
        if not isinstance(n, dict) or _within(path, leave):
            continue
        icon = _attr(n, "data-icon")
        if n.get("t") == "img" and _attr(n, "src") == "blob":
            return "photo"
        if n.get("t") == "video":
            return "video"
        if n.get("t") == "audio" or "audio" in icon or "ptt" in icon:
            return "voice note"
        if "document" in icon:
            return "file"
    return ""


def read_row(row: dict) -> dict:
    """One chat row read as what it is: a message (who, when, its own text, what it replies to, media), a line of the
    chat's own (a day, a notice), or a message WhatsApp hasn't drawn. Each part comes from the part of the row that
    is that thing: the quoted message from its block, the sender from the label a screen reader is given, the time
    from the last time shown outside the text, the text from what is left (SPEC §3.4.112-120)."""
    tree = row.get("tree") if isinstance(row.get("tree"), dict) else {}
    if not row.get("id"):
        text = _text(tree)
        return {"kind": "line", "text": text} if text else {"kind": "none"}
    quote = next((p for p, n in _walk(tree) if _attr(n, "data-testid") == "quoted-message"), None)
    media = _media(tree, [quote])
    times = [p for p, n in _walk(tree) if isinstance(n, str) and not _within(p, [quote]) and TIME.fullmatch(n.strip())]
    if not row.get("drawn") or not (_text(tree) or media):
        return {"kind": "undrawn"}
    when, who = _leaf(tree, times[-1]).strip() if times else "", ""
    for path, n in _walk(tree):
        if not isinstance(n, dict) or _within(path, [quote]):
            continue
        if not who and (label := _attr(n, "aria-label")).rstrip().endswith(":"):
            who = label.rstrip()[:-1].strip()  # the sender, as a screen reader hears it ("Meta AI:")
        if (meta := META.match(_attr(n, "data-pre-plain-text"))) is not None:
            when, who = meta["when"].strip(), who or meta["who"]  # WhatsApp's own "[time, date] sender: "
            break
    replied = None
    if quote is not None:
        q = _leaf(tree, quote)
        author = next((p for p, n in _walk(q) if _attr(n, "data-testid") == "author"), None)
        replied = (_text(_leaf(q, author)) if author is not None else "", _text(q, [author], controls=False))
    return {
        "kind": "message",
        "mine": row.get("side") == "right",
        "who": who,
        "when": when,
        "text": _text(tree, [quote, times[-1] if times else None]),
        "media": media,
        "replied": replied,
    }


def _leaf(tree, path: tuple):
    for i in path:
        tree = tree["c"][i]
    return tree


def read_rows(rows: list) -> list[dict]:
    """The rows read, oldest first. A message with no sender label is the one before's sender's (WhatsApp labels
    the first of a run of messages)."""
    out: list[dict] = []
    for row in rows:
        m = read_row(row) if isinstance(row, dict) else {"kind": "none"}
        if m["kind"] == "none":
            continue
        last = out[-1] if out else None
        if m["kind"] == "message" and not m["mine"] and not m["who"] and last and last["kind"] == "message":
            m["who"] = "" if last["mine"] else last["who"]
        out.append(m)
    return out


def message_line(m: dict) -> str:
    """One message for the model: when, who (the person's own as "The user"), its text, what it replies to; media
    by kind, never opened. A message whose text couldn't be read says so."""
    if m["kind"] == "line":
        return f"— {chats.clean(m['text'])} —"
    who = "The user" if m["mine"] else (chats.clean(m["who"]) or "them")
    media = f"[{m['media']}]" if m["media"] else ""
    body = " ".join(p for p in (media, m["text"]) if p) or "[text not read]"
    if m["replied"]:
        author, quoted = m["replied"]
        author = "The user" if author.strip().casefold() == "you" else chats.clean(author)
        quoted = quoted if len(quoted) <= QUOTE_MAX else quoted[:QUOTE_MAX] + "…"
        body += f" (reply to {author}: “{quoted}”)" if author else f" (reply to “{quoted}”)"
    return f"[{m['when']}] {who}: {body}"


def _undrawn(n: int) -> str:
    return f"— {n} message{'s' if n > 1 else ''} not drawn by WhatsApp, not read —"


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
    tail = "There are earlier messages, not read." if more else "Earlier messages weren't checked."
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
        return ToolResult(FAILED.format(what=chat_send.why(str(sent["error"]))), error=True)
    short = " ".join(final.split())
    short = short if len(short) <= 160 else short[:160] + "…"
    return ToolResult(
        f"Send clicked in “{name}” on WhatsApp: “{final}”.{SIGNED_NOTE}",
        did=f"Clicked Send on a WhatsApp message to {name}: “{short}”",
    )


TOOLS = (
    Tool(
        "whatsapp_read",
        "Read a WhatsApp chat of the user's (WhatsApp Web in their browser): opens the chat by its name and gives its "
        "latest messages, oldest first, with date, time and sender (the user's own as The user), and the message a "
        "reply quotes. Media aren't opened.",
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
