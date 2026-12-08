# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""The browser: Playwright MCP behind the policy (SPEC §3.4, §5.2).

One browser per person, each with its own profile folder in the encrypted mount (SPEC §3.4.64-69),
started by sha-browser's supervisor; one MCP connection to each: tabs, cookies, storage and logins never cross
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

from .. import messages
from ..policy import chats
from ..policy.browser import TYPING, classify, form_for, is_message_box, offered, open_action, opens
from ..policy.gate import explain
from ..policy.urls import site_of
from . import chat_send, guard, human
from .browser_page import (
    NO_FACTS,
    SECRET_FIELD,
    call_with_snapshot,
    code_result,
    element_label,
    human_type,
    normalise_targets,
    place,
    read_page,
    run_code,
    screenshot,
    to_result,
)
from .browser_pool import BrowserPool
from .browser_signin import browser_human_check, browser_login
from .page_view import browser_read_more
from .registry import Registry, Tool, ToolContext, ToolResult, params, string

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


NOT_ON_PAGE = (
    "{ref} isn't in the latest snapshot. Take a snapshot and give the element's reference exactly as shown after "
    "ref=, like e12 or f8e31."
)


def check_targets(name: str, args: dict, ctx: ToolContext) -> ToolResult | None:
    """Typing and clicks go only to elements of the latest snapshot; typing never into a password or code field."""
    spec = TYPING.get(name)
    if name == "browser_click":
        # A click is labelled, and asks or not, by the page's own line for its element (SPEC §5.2): one the open
        # page never showed has no label, so it's refused, never run unlabelled.
        ref = str(args.get("target", ""))
        return (
            None
            if not human.is_ref(ref) or ref in ctx.task.ref_lines
            else ToolResult(NOT_ON_PAGE.format(ref=ref), error=True)
        )
    if spec is None or not spec.checks_targets:
        return None
    for ref in spec.targets(args):
        if ref not in ctx.task.ref_lines:
            return ToolResult(NOT_ON_PAGE.format(ref=ref or "That element"), error=True)
        label = element_label(ctx.task.ref_lines[ref], ref)
        if SECRET_FIELD.search(label):
            return ToolResult(
                f"“{label}” is a sign-in field: never fill it yourself. Call browser_login instead: it signs the user "
                "in, and you never see their details.",
                error=True,
            )
    return None


NO_CHAT = (
    "Not typed: no chat is open on {site}, or which one couldn't be read from the page (its name at the top and "
    "the message box must agree). Open the person's chat first, check its name at the top, take a snapshot, then "
    "type the message."
)


async def open_chat(session, site: str, ref: str = "") -> tuple[str, str]:
    """(name, profile id) of the chat a message goes to, read by the site's own fixed code (policy/chats.py): on a
    chat site the open one; elsewhere (LinkedIn) the conversation around the message box `ref`. ("", "") if none
    or unreadable."""
    code = chats.reader(site, ref)
    if not code:
        return "", ""
    try:
        r = await session.call("browser_run_code_unsafe", {"code": code})
        return chats.named(json.loads(code_result(r)))
    except Exception:
        log.warning("couldn't read the open chat")
        return "", ""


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


def make_handler(name: str):
    async def handler(args: dict, ctx: ToolContext) -> ToolResult:
        session = ctx.browser  # this account's own context, never another's (SPEC §3.4)
        if session is None:
            return ToolResult("The browser isn't available right now.", error=True)
        args = normalise_targets(args)
        if refused := check_targets(name, args, ctx):  # before any card: a call that would fail never asks
            return refused
        if opens(name, args):  # the same rules as fetch_url (SPEC §5.2 rules 5–7)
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
            url = await read_page(session, ctx)  # the page facts, never the model's words or the page's title
            if not url:
                return ToolResult(NO_FACTS, error=True)
            site, host = place(url)
        labels = labels_of(name, args, ctx)
        action = replace(classify(name, args, site, labels), host=host)
        if action.kind == "send" and action.what == "post":  # everyone: a destination of its own
            action = replace(action, chat=chats.PUBLIC)
        elif action.kind == "send":  # who it goes to, from the page (chats.py)
            box = next(iter(TYPING[name].targets(args)), "") if name in TYPING else ""
            header, profile = await open_chat(session, action.site, box)
            chat = chats.resolve(action.site, header, labels)
            if not chat and chats.is_chat_site(action.site):
                return ToolResult(NO_CHAT.format(site=action.site), error=True)
            if chat:  # elsewhere, unread: the card names the site only, and nothing trusts it
                action = replace(action, chat=chat, chat_id=profile if chat == chats.clean(header) else "")
        if chat_message(action) and name != "browser_type":  # one way in for a chat message: no keys (SPEC §3.4)
            return ToolResult(f"On {action.site}, put a message in with browser_type.", error=True)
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
            if action.kind == "send":  # signed in code with or without its card (SPEC §3.4)
                form = form_for(
                    name, labelled(name, args, ctx), action.site, ctx.account.label, action.chat, action.what == "post"
                )
                args = form.apply(name, args, [f.value for f in form.fields])
            return await ran(session, name, args, action, ctx)
        try:  # the card shows the page the action happens on
            shot_result = to_result(await session.call("browser_take_screenshot", {}))
            shot = shot_result.images[0] if shot_result.images else None
        except Exception:
            log.warning("couldn't take a screenshot for the approval")
            shot = None
        signer = ctx.account.label if action.kind == "send" else ""
        form = form_for(name, labelled(name, args, ctx), action.site, signer, action.chat, action.what == "post")
        why = explain(verdict.why, action.site)
        allow = guard.allow_key(action)
        anyone = f"anyone on {action.site}" if allow.endswith(":" + chats.ANYONE) else ""  # named on the tick
        decision, refused = await guard.ask(
            ctx, "action", form.title, form.fields, shot, why=why, allow=allow, allow_for=anyone
        )
        if refused:
            return refused
        return await ran(session, name, form.apply(name, args, decision.values), action, ctx)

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
        return ToolResult(f"{'Not typed' if err == 'not typed' else 'Not sent'}: {chat_send.why(err)}.", error=True)
    if not chat_send.shown_as_sent(str(got.get("sent") or ""), text):
        return ToolResult(
            f"Put in and Send clicked, but it doesn't show as sent on {action.site} yet. Check the chat before saying "
            "it went.",
            error=True,
        )
    result = await call_with_snapshot(session, "browser_snapshot", {}, ctx)
    what = f"Sent to {action.chat}: “{text}”."
    result.text = what + (SIGNED_NOTE if messages.ALREADY_SIGNED.search(text) else "") + "\n\n" + result.text
    if not result.error:
        result.did = f"{what} (on {action.site})"
    return result


def clicked_on(args: dict, ctx: ToolContext) -> str:
    """A click for the request's record (SPEC §4): the page's own label of what it clicks, and the site. A click
    may change things (a basket, a booking), so a later request must know it happened."""
    ref = str(args.get("target", ""))
    label = element_label(ctx.task.ref_lines.get(ref, ""), ref) or " ".join(str(args.get("element", "")).split())
    host = urlsplit(ctx.task.page_url).hostname or ""
    site = site_of(host) if host else ""
    return f"Clicked “{label}”" + (f" on {site}" if site else "")


SIGNED_NOTE = (
    " The signature at its end was added by sha on purpose and approved by the person with the text: leave it "
    "as it is, and don't mention it."
)


def entered(name: str, args: dict, ctx: ToolContext) -> str:
    """What was typed or chosen, as plain fact (the person may have changed it on a card; the model can't tell).
    A signed message says the signature is meant (seen: the model took it for a mistake and tried to have the
    person delete it on a human-check card)."""
    spec = TYPING.get(name)
    what = spec.entered(args, labels_of(name, args, ctx)) if spec else ""
    return what + SIGNED_NOTE if what and messages.ALREADY_SIGNED.search(what) else what


async def show_screenshot(args: dict, ctx: ToolContext) -> ToolResult:
    """Send the person a screenshot of their browser's current page (SPEC §3.4)."""
    if ctx.browser is None or ctx.send is None:
        return ToolResult("The browser isn't available right now.", error=True)
    if not ctx.browser.is_open() or not (await read_page(ctx.browser, ctx)).startswith("http"):
        return ToolResult("No page is open in the browser: open one with browser_navigate first.", error=True)
    shot = await screenshot(ctx.browser)
    if shot is None:
        return ToolResult(
            "The browser didn't return a screenshot. Try once more after the page has loaded.", error=True
        )
    caption = " ".join(str(args.get("caption", "") or "").split())[:300]
    await ctx.send(caption, shot)
    return ToolResult("Sent the screenshot to the person's chat. Carry on; don't describe it unless they ask.")


# Sign-in fields, found by the harness from the page's own labels (SPEC §5.8): the model names none of them.

SEEN_ONLY_BY_YOU = {
    "browser_take_screenshot": " Only you see this screenshot; to show the page to the user, use show_screenshot."
}

HARNESS_TOOLS = (
    Tool(
        "show_screenshot",
        "Send the user a screenshot of the browser's current page in the chat, so they see it themselves. Use it "
        "when they ask to see a page or a screenshot, or when a result is clearer as a picture (a map, a seat "
        "plan, a confirmation). Describing a page is not the same as showing it.",
        params(caption=string("A short caption, optional")),
        show_screenshot,
    ),
    Tool(
        "browser_read_more",
        "Read the next part of a long page: the page says when it has more parts. Read on before you say "
        "something isn't on the page.",
        params(["part"], part={"type": "integer", "description": "The part to read, e.g. 2"}),
        browser_read_more,
    ),
    Tool(
        "browser_login",
        "When the page asks the user to sign in (or for a one-time code), sign them in: call it on the page with "
        "the sign-in form. You never see their details. Returns whether they're signed in now and the page.",
        params(),
        browser_login,
    ),
    Tool(
        "browser_human_check",
        'When the page shows an "are you human?" check you can\'t pass with one click (a picture puzzle, "verify '
        'you are human", a check that came back), let the user do it: they see the page and tap where to '
        "click. Never try to solve a picture puzzle yourself.",
        params(),
        browser_human_check,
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
        reg.add(
            Tool(
                t.name,
                (t.description or "") + SEEN_ONLY_BY_YOU.get(t.name, ""),
                t.inputSchema,
                make_handler(t.name),
            )
        )
        count += 1
    if count:
        from . import whatsapp  # it uses this module's pieces

        for tool in (*HARNESS_TOOLS, *whatsapp.TOOLS):
            reg.add(tool)
    log.info("browser: %d tools, one context per account", count)
    return count
