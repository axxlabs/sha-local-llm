# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""WhatsApp Web as tables for tools/site.py: the fields of its page, its dialog table and the steps of each tool.

A part with more than one right state is one field whose value names the state (`app_state`, `composer`,
`search_results`, `chat_matches`). The field code carries WhatsApp's words for every language and picks by the
language of the page.
"""

from __future__ import annotations

import json

from ..policy import chats
from . import chat_send
from .site import (
    Field,
    Site,
    absent,
    act,
    clear,
    click,
    dismiss,
    empty,
    equals,
    exists,
    expect,
    fill,
    filled,
    given,
    go,
    part,
    paste,
    read,
    repeat,
    scroll,
)

HOME = "https://web.whatsapp.com/"
FIRST_DAY = "2009-01-01"
SEND_ICONS = chat_send.SEND_ICONS["whatsapp.com"]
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
ON_PHONE = "older messages from your phone"
CHATS_ICON = "wds-ic-chat-filled"
ALL_CHATS = "all-filter"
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

PRELUDE = (
    chats.SHOWN_TEXT
    + chats.NORM
    + f"const LABELS = JSON.parse({json.dumps(json.dumps(chats.LABELS))}); "
    + f"const locales = () => {chats.LOCALES}; "
    + f"const SEND_ICONS = {json.dumps(SEND_ICONS)}; const DECLINING = {json.dumps(DECLINING)}; "
    + f"const KEPT = {json.dumps(KEPT)}; const ON_PHONE = {json.dumps(ON_PHONE)}; "
    + f"const MEDIA = {json.dumps(MEDIA)}; const MARKED = {json.dumps(MARKED)}; const TICKS = {json.dumps(TICKS)}; "
    + f"const PIN = {json.dumps(PIN)}; const META_MARKS = {json.dumps(META_MARKS)}; "
    + f"const FIRST_DAY = {json.dumps(FIRST_DAY)}; const CHAT_TITLE = {json.dumps(chats.WHATSAPP_TITLE)}; "
    + r"""
const q = (s, root = document) => root.querySelector(s);
const all = (s, root = document) => Array.from(root.querySelectorAll(s));
const words = () => { const l = locales(); return (l.length === 1 && LABELS[l[0]]) || null; };
const sentence = (text, value) => { const [before, after] = plain(text).split('{' + value + '}')
  .map((t) => t.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'));
  return new RegExp('^' + before + '(.+?)' + after + '$', 'iu'); };
const drawn = (e) => { const b = e.getBoundingClientRect(); return b.width > 0 && b.height > 0; };
const icons = (e) => all('svg title', e).map((t) => t.textContent);
const scroller = (e) => { while (e && !/auto|scroll/.test(getComputedStyle(e).overflowY)) e = e.parentElement;
  return e || null; };
const position = (e) => (e ? [e.scrollTop, e.scrollHeight] : null);
const atEnd = (e) => e.scrollTop + e.clientHeight >= e.scrollHeight - 2;

const TITLE = '[data-testid="cell-frame-title"] span[title]';
const HIGHLIGHT = '[data-testid="text-highlight"]';
const NO_RESULTS = '[data-testid="search-no-chats-or-contacts-container"]';
const titleOf = (r) => { const s = q(TITLE, r); return s ? s.getAttribute('title') : ''; };
const CHAT_RESULT = '[role="row"]:has([data-testid="cell-frame-container"], [data-testid="message-yourself-row"])';
const results = () => { const pane = q('#pane-side'); if (!pane) return null; if (q(NO_RESULTS, pane)) return [];
  return q('h2', pane) && q(HIGHLIGHT, pane) && !q('[role="row"] [data-chatlist-index]', pane)
    ? all(CHAT_RESULT, pane) : null; };
const titled = (name) => (results() || []).filter((r) => norm(titleOf(r)) === norm(name));

const PANEL = '[data-testid="conversation-panel-messages"]';
const messageScroller = () => scroller(all('#main [role="row"]').pop());
const box = () => all('#main footer div[contenteditable="true"]').pop() || null;

const OFF = '[data-testid="quoted-message"], [data-testid="link-preview-container"]';
const META = '[data-testid="msg-meta"]'; const TEXT = '[data-testid~="selectable-text"]';
const outside = (r, s) => all(s, r).filter((e) => !e.closest(OFF));
const one = (r, s) => outside(r, s)[0] || null;
const digits = (g) => Array.from(g).reduce((n, c) => { const p = c.codePointAt(0); let z = p;
  while (/\p{Nd}/u.test(String.fromCodePoint(z - 1))) z--; return n * 10 + ((p - z) % 10); }, 0);
const groups = (t) => t.match(/\p{Nd}+/gu) || []; const long = (g) => Array.from(g).length;
const day = (y, mo, d) => { const t = new Date(Date.UTC(y, mo - 1, d));
  const s = String(y).padStart(4, '0') + '-' + String(mo).padStart(2, '0') + '-' + String(d).padStart(2, '0');
  return t.getUTCFullYear() === y && t.getUTCMonth() === mo - 1 && t.getUTCDate() === d && s >= FIRST_DAY ? s : null; };
const days = (pre) => { const m = /^\[([^\]]*)\]/.exec((pre || '').replace(unshown, ''));
  const parts = m ? m[1].split(/[,\u060c]\s*/).map(groups) : []; if (parts.length !== 2) return null;
  const at = parts.findIndex((g) => g.length === 3 && (long(g[0]) === 4) !== (long(g[2]) === 4) && long(g[1]) <= 2
    && long(g[0]) + long(g[2]) <= 6); if (at < 0 || parts[1 - at].length !== 2) return null;
  const g = parts[at].map(digits); const [y, a, b] = long(parts[at][0]) === 4 ? g : [g[2], g[0], g[1]];
  return { md: day(y, a, b), dm: day(y, b, a) }; };
const messageRow = (r, w) => { const own = '[data-testid^="conv-msg-"]';
  const c = r.closest(own) || q(own, r); const d = q('[data-id]', r);
  const id = c ? c.getAttribute('data-testid') : d ? d.getAttribute('data-id') : '';
  const shows = !!(r.innerText || '').trim() || !!q('img', r);
  const key = id || 'div:' + (r.innerText || '').trim().slice(0, 40); const meta = one(r, META);
  if (!meta) return { key, id, drawn: shows, row: shows ? 'line' : 'undrawn', text: shows ? shown(r) : '' };
  const said = Array.from(meta.querySelectorAll('span'), (e) => (e.childElementCount ? '' : shown(e).trim()))
    .filter(Boolean);
  const tail = outside(r, '[data-icon="tail-out"], [data-icon="tail-in"]')[0];
  const pre = one(r, '[data-pre-plain-text]'); const author = one(r, '[data-testid="author"]');
  const sender = sentence(w.sender, 'author'); const mine = plain(w.own_sender);
  const label = outside(r, '[aria-label]').map((e) => plain(e.getAttribute('aria-label')))
    .map((l) => (l === mine ? '' : (l.match(sender) || [])[1])).find(Boolean);
  const texts = outside(r, TEXT).filter((e) => !e.parentElement.closest(TEXT));
  const media = MEDIA.find(([s]) => one(r, s)); const quoted = q('[data-testid="quoted-message"]', r);
  const qa = quoted && q('[data-testid="author"], [role=""] > span', quoted); const qt = quoted && q(TEXT, quoted);
  return { key, id, drawn: shows, row: 'message', tail: tail ? tail.getAttribute('data-icon') : '',
    tick: icons(meta).some((t) => TICKS.includes(t)),
    pre: pre ? pre.getAttribute('data-pre-plain-text') : '', author: author ? shown(author) : '',
    days: pre ? days(pre.getAttribute('data-pre-plain-text')) : null, label: label || '',
    time: said.length ? said[said.length - 1] : '',
    marks: said.slice(0, -1).concat(icons(meta).map((t) => META_MARKS[t]).filter(Boolean)),
    text: texts.map((e) => shown(e)).join(' '),
    media: media ? media[1] : outside(r, 'svg title').map((t) => MARKED[t.textContent]).find(Boolean) || '',
    detail: media && media[2] ? shown(one(r, media[0]), META, ' ') : '',
    forwarded: !!one(r, '[data-testid="forwarded-header"]'), cut: !!one(r, '[data-testid$="read-more-button"]'),
    quote: quoted ? { author: qa ? shown(qa) : '', text: qt ? shown(qt) : '',
      mine: !!qa && norm(shown(qa)) === norm(w.you) } : null }; };
const messageRows = () => { const w = words(); if (!w || !q(PANEL)) return null;
  const e = messageScroller(); if (!e) return []; const out = [];
  const walk = document.createTreeWalker(e, NodeFilter.SHOW_ELEMENT, { acceptNode: (n) =>
    n.getAttribute('role') === 'row' ? NodeFilter.FILTER_ACCEPT
    : n.closest('[role="row"], button, [role="button"]') ? NodeFilter.FILTER_REJECT
    : n.tagName === 'SPAN' && !n.childElementCount && n.textContent.trim() ? NodeFilter.FILTER_ACCEPT
    : NodeFilter.FILTER_SKIP });
  for (let n = walk.nextNode(); n; n = walk.nextNode()) out.push(n.getAttribute('role') === 'row' ? messageRow(n, w)
    : { key: 'day:' + n.textContent.trim(), day: shown(n), drawn: true });
  return out; };

const grid = () => { const w = words();
  return (w && all('#pane-side [role="grid"][aria-rowcount]').find((g) => g.getAttribute('aria-label') === w.chat_list))
    || null; };
const ARCHIVED = '#pane-side [data-testid="chatlist-panel-archived-button"]';
const DRAWER = '[data-testid="archived-drawer"]';
const listRow = (r) => { const sec = q('[data-testid="cell-frame-secondary"]', r);
  const i = q('[data-chatlist-index]', r); const n = q(TITLE, r);
  const t = q('[data-testid="chat-list-timestamp"]', r); const u = q('[data-testid="icon-unread-count"]', r);
  const c = q('[data-testid="missed-call-counter"]', r); const line = sec && q('[data-testid="last-msg-status"]', sec);
  return { i: Number(i.getAttribute('data-chatlist-index')), name: n ? n.getAttribute('title') : '',
    time: t ? shown(t) : '', unread: u ? shown(u) : '', missed: c ? shown(c) : '',
    pinned: all('svg title', r).some((x) => x.textContent === PIN && !x.closest('[data-testid="last-msg-status"]')),
    muted: !!q('[data-testid="mute-notifications-refreshed"]', r), yourself: !!q('[data-testid="you-label"]', r),
    mine: !!line && icons(line).some((x) => TICKS.includes(x)),
    line: line ? shown(line) : '', other: !line && sec ? shown(sec, '[role="gridcell"]', ' ') : '',
    last: line && line.lastElementChild ? shown(line.lastElementChild) : '', icons: line ? icons(line) : [] }; };
const chatRows = () => { const g = grid(); if (!g) return null;
  const rows = all('[role="row"]:has([data-chatlist-index])', g);
  return rows.length || g.getAttribute('aria-rowcount') === '0' ? rows : null; };
const archivedRows = () => all(DRAWER + ' [role="listitem"]:has([data-chatlist-index])');

const topDialog = () => all('[role="dialog"], [role="alertdialog"]').filter(drawn).pop() || null;
const dialogButtons = (d) => all('button, [role="button"]', d).filter(drawn);
const buttonName = (b) => b.getAttribute('aria-label') || shown(b);
const decline = () => { const d = topDialog(); if (!d) return null;
  const buttons = dialogButtons(d); const names = buttons.map((b) => norm(buttonName(b)));
  if (!names.some((n) => n && !DECLINING.includes(n)) || names.some((n) => KEPT.some((k) => n.startsWith(k))))
    return null;
  const word = DECLINING.find((w) => names.includes(w)); return word ? buttons[names.indexOf(word)] : null; };
"""
)

FIELDS = {
    "app_state": Field(read="() => (q('#pane-side') ? 'chats' : q('canvas[aria-label]') ? 'qr' : null)"),
    "page_language": Field(read="() => locales()"),
    "language_known": Field(read="() => !!words()"),
    "search_box": Field(find="""() => q('#side input[type="text"]')""", read="(el) => el.value"),
    "search_results": Field(
        read="() => { const r = results(); return r ? (r.length || !q(NO_RESULTS) ? 'rows' : 'none') : null; }",
        settle=0.6,
    ),
    "result_titles": Field(read="() => { const r = results(); return r ? r.map(titleOf) : null; }"),
    "chat_matches": Field(read="(el, name) => (results() ? titled(name).length : null)", takes=True),
    "chat_row": Field(
        find="(name) => { const rows = titled(name); return rows.length === 1 ? rows[0] : null; }",
        read="(el) => titleOf(el)",
        takes=True,
    ),
    "chat_panel": Field(find="() => q('#main')"),
    "chat_title": Field(
        find="() => q(CHAT_TITLE)", read="(el) => (norm(shown(el)) ? shown(el) : null)", same="(name) => norm(name)"
    ),
    "message_list": Field(find="() => messageScroller() || q(PANEL)"),
    "message_rows": Field(read="() => messageRows()", settle=0.6),
    "message_position": Field(read="() => position(messageScroller())"),
    "message_list_at_end": Field(
        read="() => { if (!q(PANEL)) return null; const e = messageScroller(); return !e || atEnd(e); }"
    ),
    "message_list_at_top": Field(
        read="() => { if (!q(PANEL)) return null; const e = messageScroller(); return !e || e.scrollTop === 0; }"
    ),
    "loading_mark": Field(
        find="""() => all('#main [data-testid="loading-spinner"]').find((s) => !s.closest('[role="row"]')) || null"""
    ),
    "older_on_phone": Field(
        find="""() => all(PANEL + ' button').find((b) => !b.closest('[role="row"]')
            && b.textContent.toLowerCase().includes(ON_PHONE)) || null"""
    ),
    "composer": Field(
        read="""() => (box() ? 'box' : q('#main footer [data-testid="block-message"]') ? 'notice' : null)"""
    ),
    "composer_notice": Field(find="() => q('#main footer')", read="(el) => (box() ? null : shown(el, null, ' '))"),
    "message_box": Field(
        find="() => box()", read="(el) => el.textContent.trim().length + el.querySelectorAll('img').length", settle=0.3
    ),
    "chat_kind": Field(
        find="() => box()",
        read="""(el) => { const w = words(); if (!w) return null;
            const from = ['aria-label', 'aria-placeholder', 'title'].find((a) => el.getAttribute(a));
            const label = plain(from ? el.getAttribute(from) : '');
            const group = sentence(w.group, 'chatName').test(label);
            const person = sentence(w.person, 'chatName').test(label);
            return group && w.group !== w.person ? 'group' : person && !group ? 'person' : ''; }""",
    ),
    "send_button": Field(
        find="""() => { const b = box(); const f = b && b.closest('footer');
            return (f && all('button', f).filter((x) => drawn(x) && icons(x).some((t) => SEND_ICONS.includes(t))).pop())
              || null; }"""
    ),
    "chat_list": Field(find="() => scroller(grid())"),
    "chat_total": Field(read="() => { const g = grid(); return g ? g.getAttribute('aria-rowcount') : null; }"),
    "chat_rows": Field(read="() => { const rows = chatRows(); return rows ? rows.map(listRow) : null; }"),
    "chat_list_position": Field(read="() => position(scroller(grid()))"),
    "chat_list_at_end": Field(read="() => { const e = scroller(grid()); return e ? atEnd(e) : null; }"),
    "nav_selected": Field(
        read="""() => { const on = q('button[data-navbar-item-selected="true"]');
            return on ? icons(on)[0] || '' : null; }"""
    ),
    "chat_filter": Field(
        read="""() => { const row = q('[data-testid="chat_list_filters_row"]');
            const on = row && q('button[aria-pressed="true"]', row); return row ? (on ? on.id : '') : null; }"""
    ),
    "has_archived": Field(read="() => (chatRows() ? !!q(ARCHIVED) : null)"),
    "archived_entry": Field(find="() => q(ARCHIVED)"),
    "archived_unread": Field(
        find="""() => q(ARCHIVED + ' [data-testid="icon-unread-count"]')""", read="(el) => shown(el)"
    ),
    "archived_drawer": Field(find="() => scroller(archivedRows().pop()) || q(DRAWER)"),
    "archived_rows": Field(
        read="() => { const rows = archivedRows(); return rows.length ? rows.map(listRow) : null; }"
    ),
    "archived_position": Field(read="() => position(scroller(archivedRows().pop()))"),
    "archived_at_end": Field(read="() => { const e = scroller(archivedRows().pop()); return e ? atEnd(e) : null; }"),
    "dialog": Field(
        read="""() => { const d = topDialog(); if (!d) return null; const head = q('h1, h2, h3, [role="heading"]', d);
            return { heading: head ? shown(head) : d.getAttribute('aria-label') || shown(d, null, ' '),
              names: dialogButtons(d).map(buttonName) }; }"""
    ),
    "declinable_dialog": Field(read="() => (decline() ? true : null)"),
    "decline_button": Field(find="() => decline()"),
}

WHATSAPP = Site(
    FIELDS, [dismiss(exists("declinable_dialog"), click="decline_button")], witnesses=("dialog",), prelude=PRELUDE
)


def merged(reads: list) -> list[dict]:
    """The message rows of every read of a chat as one list in page order, a row once by its key. A row read drawn
    keeps what it showed when a later read finds it not drawn."""
    order: list[str] = []
    rows: dict[str, dict] = {}
    for now in (r for r in reads if isinstance(r, list)):
        keys = [r["key"] for r in now]
        order = keys + [k for k in order if k not in keys]
        for r in now:
            had = rows.get(r["key"])
            if not had or r.get("drawn") or not had.get("drawn"):
                rows[r["key"]] = r
    return [rows[k] for k in order]


def days_read(row: dict, latest: str) -> dict | None:
    """The two readings of the date of a message, month first and day first, each a real day up to `latest`."""
    days = row.get("days")
    return {o: d if (d := days.get(o)) and d <= latest else None for o in ("md", "dm")} if days else None


def enough(values: dict, given: dict) -> bool:
    rows = merged(values["message_rows"])
    dated = [d for r in rows if (d := days_read(r, given["latest"])) and (d["md"] or d["dm"])]
    return (
        sum(r.get("row") == "message" for r in rows) > given["count"]
        or any(all(not d[o] or d[o] < given["not_before"] for o in d) for d in dated)
        or values["message_list_at_top"][-1] is True
    )


def indexed(reads: list) -> dict[int, dict]:
    """The chat rows of every read of a list by their place in it, the first read of a place kept."""
    rows: dict[int, dict] = {}
    for r in (r for now in reads if isinstance(now, list) for r in now):
        rows.setdefault(r["i"], r)
    return rows


def run_from_top(rows: dict[int, dict]) -> int:
    n = 0
    while n in rows:
        n += 1
    return n


def listed(values: dict, given: dict) -> bool:
    return run_from_top(indexed(values["chat_rows"])) >= given["count"] or values["chat_list_at_end"][-1] is True


def listed_archived(values: dict, given: dict) -> bool:
    return run_from_top(indexed(values["archived_rows"])) >= given["count"] or values["archived_at_end"][-1] is True


LOAD = [
    go(HOME, refresh=True),
    expect(equals("app_state", "chats")),
    read("page_language"),
    expect(equals("language_known", True)),
]

OPEN_CHAT = [
    *LOAD,
    act(fill("search_box", given("chat"))),
    expect(exists("search_results")),
    read("result_titles"),
    expect(equals(part("chat_matches", given("chat")), 1)),
    act(click(part("chat_row", given("chat")))),
    expect(equals("chat_title", given("chat"))),
    read("chat_title"),
]

SEND_LOOK = [
    *OPEN_CHAT,
    expect(exists("composer")),
    read("composer", "composer_notice", "chat_kind"),
]

BOX_STAYS = expect(equals("composer", "box"))
DRAFT_CLEARED = expect(empty("message_box"))
BEFORE_SEND = expect(equals("chat_title", given("chat")))
CLICK_SEND = act(click("send_button"), changes="message_box")
BOX_EMPTIED = expect(empty("message_box"))

SEND_NOW = [
    go(HOME, refresh=False),
    BOX_STAYS,
    expect(equals("chat_kind", given("kind"))),
    act(clear("message_box")),
    DRAFT_CLEARED,
    act(paste("message_box", given("text"))),
    expect(filled("message_box")),
    BEFORE_SEND,
    CLICK_SEND,
    BOX_EMPTIED,
]

SCROLL_TO_END = act(scroll("message_list", "down"), changes="message_position")
AT_END = expect(equals("message_list_at_end", True))
SCROLL_BACK = act(scroll("message_list", "up"), changes="message_position")

READ_CHAT = [
    *OPEN_CHAT,
    expect(exists("message_list")),
    expect(exists("message_rows")),
    repeat(SCROLL_TO_END, until=equals("message_list_at_end", True), most=30),
    AT_END,
    read("message_rows", "message_list_at_top", "older_on_phone"),
    repeat(
        SCROLL_BACK,
        expect(absent("loading_mark")),
        read("message_rows", "message_list_at_top", "older_on_phone"),
        until=enough,
        most=10,
    ),
]

LIST_CHATS = [
    *LOAD,
    expect(exists("chat_rows")),
    expect(equals("nav_selected", CHATS_ICON)),
    expect(equals("chat_filter", ALL_CHATS)),
    read("chat_total", "archived_unread", "chat_rows", "chat_list_at_end"),
    repeat(
        act(scroll("chat_list", "down"), changes="chat_list_position"),
        read("chat_rows", "chat_list_at_end"),
        until=listed,
        most=12,
    ),
]

LIST_ARCHIVED = [
    *LOAD,
    expect(equals("has_archived", True)),
    act(click("archived_entry")),
    expect(exists("archived_rows")),
    read("archived_rows", "archived_at_end"),
    repeat(
        act(scroll("archived_drawer", "down"), changes="archived_position"),
        read("archived_rows", "archived_at_end"),
        until=listed_archived,
        most=12,
    ),
]

WHATSAPP.check(SEND_LOOK, {"chat"})
WHATSAPP.check(SEND_NOW, {"chat", "kind", "text"})
WHATSAPP.check(READ_CHAT, {"chat", "count", "not_before", "latest"})
WHATSAPP.check(LIST_CHATS, {"count"})
WHATSAPP.check(LIST_ARCHIVED, {"count"})
