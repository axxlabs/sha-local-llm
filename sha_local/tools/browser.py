# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""The browser: Playwright MCP behind the policy (SPEC §3.4, §5.2).

One browser per person, each with its own profile folder in the encrypted mount (SPEC §3.4.64-68),
started by sha-browser's supervisor; one MCP connection to each of its tabs: cookies, storage and logins never cross
between people. The browser keeps everything itself, so nothing is exported or put back. A task only ever reaches
its own account's browser, through `ctx.browser`; the model can't name another. A connection opens on the
account's first browser call and keeps its page between tasks; Clear browser and `sha delete` delete the profile.

Each browser tool the model sees is wrapped: the policy decides auto, approval or block from the real
arguments; approvals are answered only by the person (approvals.py).
"""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from urllib.parse import urlsplit

from ..policy import chats
from ..policy.browser import TYPING, classify, form_for, is_message_box, offered, open_action, opens, signed
from ..policy.gate import explain
from ..policy.urls import check_url, site_of
from . import chat_send, guard, human
from .browser_page import (
    NO_FACTS,
    SECRET_FIELD,
    call_with_snapshot,
    code_result,
    element_label,
    human_type,
    landed_privately,
    place,
    read_page,
    run_code,
)
from .browser_pool import BrowserPool
from .page_view import browser_read_more
from .registry import NOT_A_PARAMETER, WEB, Registry, Tool, ToolContext, ToolResult, params

log = logging.getLogger("sha.browser")


async def run_approved(session, name: str, args: dict, ctx: ToolContext) -> ToolResult:
    """Run an approved action; typing goes at human pace where it can (SPEC §3.4)."""
    typing = name == "browser_type" and not args.get("slowly") and isinstance(args.get("text"), str)
    # In a message box Enter often sends: a new line in the text is Shift+Enter there (SPEC §3.4).
    newline = "Shift+Enter" if any(is_message_box(label) for label in labels_of(name, args, ctx)) else "Enter"
    if typing and await human_type(
        session, str(args.get("target", "")), args["text"], bool(args.get("submit")), newline
    ):
        return await call_with_snapshot(session, "browser_snapshot", {}, ctx)
    if name == "browser_fill_form" and isinstance(args.get("fields"), list):
        # In the form's order: text fields typed one key at a time, the others (checkboxes, lists) filled by the
        # MCP in between, so a choice that reveals a later field still comes first.
        pending: list = []
        for f in args["fields"]:
            text_field = isinstance(f, dict) and f.get("type") == "textbox" and isinstance(f.get("value"), str)
            if text_field and human.is_ref(f.get("target")):
                if pending:
                    filled = await call_with_snapshot(session, name, {**args, "fields": pending}, ctx)
                    if filled.error:
                        return filled
                    pending = []
                if await human_type(session, f["target"], f["value"], False):
                    continue
            pending.append(f)
        if pending:
            return await call_with_snapshot(session, name, {**args, "fields": pending}, ctx)
        return await call_with_snapshot(session, "browser_snapshot", {}, ctx)
    return await call_with_snapshot(session, name, args, ctx)


TARGET = f"The element's ref: {human.REF_FORM}"
TARGET_KEYS = {"target", "startTarget", "endTarget"}
ELEMENT_KEYS = {"element", "startElement", "endElement"}
NEW_TAB_KEYS = {"button", "modifiers"}
NOT_A_REF = "{param}: the element's ref, " + human.REF_FORM + "."
NOT_ON_PAGE = "{param}: {ref} isn't on the page now. Take a snapshot and use a ref from it."


def owned(schema):
    if not isinstance(schema, dict):
        return schema
    out = dict(schema)
    if isinstance(props := schema.get("properties"), dict):
        out["properties"] = {
            key: {**owned(value), "description": TARGET} if key in TARGET_KEYS else owned(value)
            for key, value in props.items()
            if key not in ELEMENT_KEYS | NEW_TAB_KEYS
        }
        out["required"] = [key for key in schema.get("required", []) if key not in ELEMENT_KEYS | NEW_TAB_KEYS]
    if isinstance(schema.get("items"), dict):
        out["items"] = owned(schema["items"])
    return out


def misfit(args: dict, schema: dict, where: str = "") -> ToolResult | None:
    props = schema.get("properties") or {}
    missing = [key for key in schema.get("required", []) if key in TARGET_KEYS and key not in args]
    for key in [*args, *missing]:
        value, param = args.get(key), where + key
        if key not in props:
            return ToolResult(NOT_A_PARAMETER.format(param=param), error=True)
        if key in TARGET_KEYS and not human.is_ref(value):
            return ToolResult(NOT_A_REF.format(param=param), error=True)
        items = props[key].get("items") or {}
        for item in value if isinstance(value, list) and "properties" in items else []:
            if isinstance(item, dict) and (refused := misfit(item, items, param + ".")):
                return refused
    return None


def element_args(args: dict, where: str = ""):
    for key, value in args.items():
        if key in TARGET_KEYS:
            yield where + key, value
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, dict):
                    yield from element_args(item, f"{where}{key}.")


def check_targets(name: str, args: dict, ctx: ToolContext) -> ToolResult | None:
    for param, ref in element_args(args):
        if ref not in ctx.task.ref_lines:
            return ToolResult(NOT_ON_PAGE.format(param=param, ref=ref), error=True)
        label = element_label(ctx.task.ref_lines[ref], ref)
        if name in TYPING and SECRET_FIELD.search(label):
            return ToolResult(f"“{label}” is a sign-in field. Call browser_hand_to_the_user.", error=True)
    return None


NO_CHAT = (
    "Not typed: no chat is open on {site}, or which one couldn't be read from the page (its name at the top and "
    "the message box must agree). Open the person's chat first, check its name at the top, take a snapshot, then "
    "type the message."
)


async def open_chat(session, site: str) -> str:
    """The name of the chat open on a chat site, read by the site's own fixed code (policy/chats.py); "" if none or
    unreadable."""
    code = chats.reader(site)
    if not code:
        return ""
    try:
        r = await session.call("browser_run_code_unsafe", {"code": code})
        return chats.named(json.loads(code_result(r)))
    except Exception:
        log.warning("couldn't read the open chat")
        return ""


def _label(ctx: ToolContext, ref: str) -> str:
    """An element's own label: from the latest snapshot, else from its line when the page last showed it."""
    return element_label(ctx.task.last_snapshot, ref) or element_label(ctx.task.ref_lines.get(ref, ""), ref)


def labels_of(name: str, args: dict, ctx: ToolContext) -> list[str]:
    """The page's own labels of the elements a typing call targets, from the latest snapshot."""
    if name == "browser_click":  # what it clicks: a button that commits something asks (policy/browser.py)
        return [_label(ctx, str(args.get("target", "")))]
    spec = TYPING.get(name)
    return [element_label(ctx.task.last_snapshot, ref) for ref in spec.targets(args)] if spec else []


def labelled(name: str, args: dict, ctx: ToolContext) -> dict:
    """Replace the model's element descriptions with the page's own labels, for the approval."""
    snap = ctx.task.last_snapshot
    out = dict(args)
    if name in ("browser_type", "browser_select_option", "browser_click") and (
        label := element_label(snap, str(args.get("target", ""))) or _label(ctx, str(args.get("target", "")))
    ):
        out["element"] = label
    if name == "browser_fill_form" and isinstance(args.get("fields"), list):
        fields = []
        for f in args["fields"]:
            label = element_label(snap, str(f.get("target", ""))) if isinstance(f, dict) else ""
            fields.append({**f, "name": label} if label else f)
        out["fields"] = fields
    return out


def make_handler(name: str, schema: dict):
    async def handler(args: dict, ctx: ToolContext) -> ToolResult:
        if refused := misfit(args, schema):
            return refused
        session = ctx.browser  # this account's own context, never another's (SPEC §3.4)
        if session is None:
            return ToolResult("The browser isn't available right now.", error=True)
        now = await read_page(session, ctx) if session.is_open() else ""
        if guard.closed_here(ctx, now) and (refused := await landed_privately(session, now, ctx)) and not opens(name):
            return refused
        if refused := check_targets(name, args, ctx):  # before any card: a call that would fail never asks
            return refused
        if opens(name):  # the same rules as fetch_url (SPEC §5.2 rules 5–7)
            asked = str(args.get("url", ""))
            url, _, refused = await guard.open_address(ctx, asked, name)
            if refused:
                return refused
            action = open_action(url)
            result = await ran(session, name, {**args, "url": url}, action, ctx)
            result.url = url if url != asked.strip() else ""
            return result
        site = host = ""
        if classify(name, args, "", labels_of(name, args, ctx)).kind in ("type", "other", "send"):
            url = await read_page(session, ctx)  # from the browser, never the model's words or the page's title
            if not url:
                return ToolResult(NO_FACTS, error=True)
            site, host = place(url)
        labels = labels_of(name, args, ctx)
        action = replace(classify(name, args, site, labels), host=host)
        if action.kind == "send" and action.what == "post":  # everyone: a destination of its own
            action = replace(action, chat=chats.PUBLIC)
        elif action.kind == "send":  # who it goes to, from the page (chats.py)
            chat = chats.resolve(action.site, await open_chat(session, action.site), labels)
            if not chat and chats.is_chat_site(action.site):
                return ToolResult(NO_CHAT.format(site=action.site), error=True)
            if chat:  # elsewhere, unread: the card names the site only, and nothing trusts it
                action = replace(action, chat=chat)
        if chat_message(action) and name != "browser_type":  # one way in for a chat message: no keys (SPEC §3.4)
            return ToolResult(f"On {action.site}, put a message in with browser_type.", error=True)
        if action.kind == "send" and action.what != "post":  # signed in code, with or without its card (SPEC §3.4)
            args = signed(name, args, labels, ctx.account.label, chat_message(action))
        verdict = guard.check(ctx, action, name)  # SPEC §5.2: the one place that decides
        if verdict.outcome == "block":
            return guard.blocked(verdict.why)
        if verdict.outcome == "run":
            if action.kind == "read":
                clicked = clicked_on(args, ctx) if name == "browser_click" else ""  # before the page changes
                if name == "browser_click" and human.is_ref(args.get("target")):
                    await run_code(session, human.move_code(args["target"]))  # the mouse gets there first (§3.4)
                result = await call_with_snapshot(session, name, args, ctx)
                if clicked and not result.error:
                    result.did = clicked
                return result
            return await ran(session, name, args, action, ctx)
        send = action.kind == "send"
        form = form_for(name, labelled(name, args, ctx), action.site, send, action.chat, action.what == "post")
        why = explain(verdict.why, action.site)
        allow = guard.allow_key(action)
        anyone = f"anyone on {action.site}" if allow.endswith(":" + chats.ANYONE) else ""  # named on the tick
        _, refused = await guard.ask(
            ctx, "browser", form.title, form.fields, why=why, allow=allow, allow_for=anyone, action=action
        )
        if refused:
            return refused
        return await ran(session, name, args, action, ctx)

    return handler


async def ran(session, name: str, args: dict, action, ctx: ToolContext) -> ToolResult:
    """Run an action that may go out (it passed the gate, with or without a card), and say what went, in the same
    words either way (SPEC §5.1)."""
    if name == "browser_type" and chat_message(action):
        return await send_chat(session, args, action, ctx)
    what = entered(name, args, ctx)  # before the page changes: its labels are this page's
    result = await run_approved(session, name, args, ctx)
    if action.kind == "open":
        if not result.error:
            guard.opened(ctx, str(args.get("url", "")))
        return result
    if what:
        result.text = what + "\n\n" + result.text
    if not result.error:  # the request's record (SPEC §4.2.25-29)
        result.did = (what or name.removeprefix("browser_")) + (f" (on {action.site})" if action.site else "")
    return result


NO_PASTE = "Not typed: the browser didn't run the paste. Check the chat before trying again."


def chat_message(action) -> bool:
    """A message to a chat the page named, on a site whose Send button the harness knows: pasted in one piece and
    sent by that button (tools/chat_send.py), never typed key by key."""
    return action.kind == "send" and action.what != "post" and bool(action.chat) and chat_send.handles(action.site)


async def send_chat(session, args: dict, action, ctx: ToolContext) -> ToolResult:
    """Paste the approved message into its box and click Send; `slowly` and `submit` don't apply. Nothing falls
    back to the browser's own typing: there each new line is Enter, which sends on a chat."""
    text = chat_send.normalise(str(args.get("text", "")))
    try:
        code = chat_send.code(action.site, chat_send.ref_box(str(args.get("target", ""))), text)
        got = json.loads(code_result(await session.call("browser_run_code_unsafe", {"code": code}, timeout=60)))
    except Exception as e:
        log.warning("chat send: %s", type(e).__name__)
        return ToolResult(NO_PASTE, error=True)
    if err := str(got.get("error") or ""):
        return ToolResult(f"Not sent: {chat_send.why(err)}.", error=True)
    result = await call_with_snapshot(session, "browser_snapshot", {}, ctx)
    what = f"Send clicked for {action.chat}: “{text}”."
    result.text = what + "\n\n" + result.text
    if not result.error:
        result.did = f"{what} (on {action.site})"
    return result


def clicked_on(args: dict, ctx: ToolContext) -> str:
    """A click for the request's record (SPEC §4): the page's own label of what it clicks, and the site. A click
    may change things (a basket, a booking), so a later request must know it happened."""
    ref = str(args.get("target", ""))
    label = element_label(ctx.task.ref_lines.get(ref, ""), ref)
    host = urlsplit(ctx.task.page_url).hostname or ""
    site = site_of(host) if host else ""
    return f"Clicked “{label}”" + (f" on {site}" if site else "")


def entered(name: str, args: dict, ctx: ToolContext) -> str:
    """What was typed or chosen, as plain fact."""
    spec = TYPING.get(name)
    return spec.entered(args, labels_of(name, args, ctx)) if spec else ""


HANDED = "The user is done. The page now:\n\n"


async def browser_hand_to_the_user(args: dict, ctx: ToolContext) -> ToolResult:
    """The person operates their browser in the Browser panel, on a card (SPEC §5.8): the run waits on it, so no
    action of the model reaches the page meanwhile. The model gets only the page after."""
    session = ctx.browser
    if session is None:
        return ToolResult("The browser isn't available right now.", error=True)
    url = await read_page(session, ctx) if session.is_open() else ""
    if not url.startswith("http"):
        return ToolResult("No page is open in the browser: open one with browser_navigate first.", error=True)
    site, why = check_url(url)
    if why or not site:
        return guard.blocked(why)
    host = (urlsplit(url).hostname or site).lower().removeprefix("www.")  # the exact host (SPEC 5.8.3)
    if refused := await guard.hand_over(ctx, host):
        return refused
    page = await call_with_snapshot(session, "browser_snapshot", {}, ctx)
    page.text = HANDED + page.text
    return page


READ_MORE = Tool(
    "browser_read_more",
    "Read the next part of a long page: the page says when it has more parts. Read on before you say "
    "something isn't on the page.",
    params(["part"], part={"type": "integer", "description": "The part to read, e.g. 2"}),
    browser_read_more,
)
HARNESS_TOOLS = (
    Tool(
        "browser_hand_to_the_user",
        "Hand the browser to the user: sign-ins, human checks, or when stuck. Returns the page after.",
        params(),
        browser_hand_to_the_user,
    ),
)


async def register(reg: Registry, pool: BrowserPool, wait: float = 60) -> int:
    """The browser's tools, as its image defines them: the image is pinned by digest (SPEC §9.2), so a change is a
    reviewed commit."""
    try:
        tools = await pool.tools(wait)
    except TimeoutError:
        log.warning("browser not reachable; browsing is unavailable until restart")
        return 0
    count = 0
    for t in tools:
        if not offered(t.name):
            continue
        schema = owned(t.inputSchema)
        reg.add(Tool(t.name, t.description or "", schema, make_handler(t.name, schema)), WEB, browser=True)
        count += 1
    if count:
        from . import whatsapp  # it uses this module's pieces

        reg.add(READ_MORE, WEB)
        for tool in HARNESS_TOOLS:
            reg.add(tool, WEB, browser=True)
        for side, tool in whatsapp.TOOLS.items():
            reg.add(tool, side, whatsapp.SOURCE, browser=True, whatsapp=True)
    log.info("browser: %d tools, one context per account", count)
    return count
