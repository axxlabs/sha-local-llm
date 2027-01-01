# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""The browser: Playwright MCP behind the policy.

One browser per person, each in a container of its own with its own profile folder in an encrypted mount,
started by that container's supervisor; one MCP connection to each of its tabs: cookies, storage and logins never cross
between people. The browser keeps everything itself, so nothing is exported or put back. A task only ever reaches
its own account's browser, through `ctx.browser`; the model can't name another. A connection opens on the
account's first browser call and keeps its page between tasks; Clear browser and `sha delete` delete the profile.

The model gets sha's own web tools (`web_tools`), never the browser's: each makes the browser's calls in code,
and each of those is wrapped: the policy decides auto, approval or block from the real arguments; approvals are
answered only by the person (approvals.py).
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace

from .. import lan
from ..policy import chats
from ..policy.browser import TYPING, classify, form_for, offered, open_action, opens, signed, submits
from ..policy.urls import check_url, host_of
from . import chat_send, guard, human
from .browser_page import (
    LEAVING,
    NO_DIALOG,
    NO_FACTS,
    SECRET_FIELD,
    call_with_snapshot,
    code_result,
    dialog_result,
    element_label,
    landed_privately,
    place,
    read_page,
    run_code,
)
from .browser_pool import BrowserPool
from .registry import INNER, NOT_A_PARAMETER, WEB, Outside, Registry, Tool, ToolContext, ToolResult, params, string

log = logging.getLogger("sha.browser")


TARGET_KEYS = {"target", "startTarget", "endTarget"}
ELEMENT_KEYS = {"element", "startElement", "endElement"}
NEW_TAB_KEYS = {"button", "modifiers"}
DROPPED_KEYS = ELEMENT_KEYS | NEW_TAB_KEYS | {"slowly"}
NOT_A_REF = "{param}: a ref as a result gave it, " + human.REF_FORM + "."
NOT_ON_PAGE = "{ref} is not on the page now. web_find returns the refs of the page."


def owned(schema):
    if not isinstance(schema, dict):
        return schema
    out = dict(schema)
    if isinstance(props := schema.get("properties"), dict):
        out["properties"] = {key: owned(value) for key, value in props.items() if key not in DROPPED_KEYS}
        out["required"] = [key for key in schema.get("required", []) if key not in DROPPED_KEYS]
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
    for _, ref in element_args(args):
        if ref not in ctx.task.ref_lines:
            return ToolResult(NOT_ON_PAGE.format(ref=ref), error=True)
        label = element_label(ctx.task.ref_lines[ref], ref)
        if name in TYPING and TYPING[name].types(args) and SECRET_FIELD.search(label):
            return ToolResult(
                f"“{label}” is a sign-in field. Only the user types in it. Call web_hand_to_user.", error=True
            )
    return None


NO_CHAT = (
    "Not typed: no chat is open on {site}, or which one couldn't be read from the page (its name at the top). "
    "Open the person's chat first, check its name at the top, then type the message."
)


async def open_chat(session, site: str) -> dict:
    """What the site's own fixed code (policy/chats.py) reads of the chat open on a chat site: its name and the
    page's language; {} if none or unreadable."""
    code = chats.reader(site)
    if not code:
        return {}
    try:
        r = await session.call("browser_run_code_unsafe", {"code": code})
        found = json.loads(code_result(r))
        return found if isinstance(found, dict) else {}
    except Exception:
        log.warning("couldn't read the open chat")
        return {}


def _label(ctx: ToolContext, ref: str) -> str:
    """An element's own label: from the latest snapshot, else from its line when the page last showed it."""
    return element_label(ctx.task.last_snapshot, ref) or element_label(ctx.task.ref_lines.get(ref, ""), ref)


def labels_of(name: str, args: dict, ctx: ToolContext) -> list[str]:
    """The page's own labels of the elements a call targets: what it clicks (a button that commits something asks,
    policy/browser.py) or types into."""
    targets = [str(args.get("target", ""))] if name == "browser_click" else []
    if spec := TYPING.get(name):
        targets = spec.targets(args)
    return [element_label(ctx.task.ref_lines.get(ref, ""), ref, named=True) for ref in targets]


SUBMITTER = (
    "async (page) => { const ref = %s; const read = (e) => { e = e || document.activeElement; "
    "const text = (x) => (x.getAttribute('aria-label') || x.innerText || x.value || '').trim().slice(0, 80); "
    "if (e.matches('button, input[type=submit], input[type=button], input[type=image], a, [role=button], "
    "[role=link], summary')) return text(e); const form = e.form || e.closest('form'); "
    "if (!form || e.matches('textarea')) return ''; const button = form.querySelector('button[type=submit], "
    "input[type=submit], input[type=image], button:not([type])'); return button ? text(button) : 'Submit'; }; "
    "try { return ref ? await page.locator('aria-ref=' + ref).evaluate(read, null, { timeout: 2000 }) : "
    "await page.evaluate(read, null); } catch { return 'Submit'; } }"
)


async def submitter_of(session, args: dict) -> str:
    """The page's own label of what Enter presses: the focused (or typed-into) button, else the submit button of
    the form it submits, "Submit" for a form with none or when it can't be read."""
    ref = json.dumps(str(args.get("target", "")))
    try:
        found = code_result(await session.call("browser_run_code_unsafe", {"code": SUBMITTER % ref}))
    except Exception:
        return "Submit"
    return found if isinstance(found, str) else "Submit"


OWN_TEXT = (
    "async (page) => { try { return await page.locator('aria-ref=' + %s).evaluate((e) => "
    "(e.getAttribute('aria-label') || e.innerText || e.value || e.getAttribute('title') || '').trim().slice(0, 80), "
    "null, { timeout: 2000 }); } catch { return 'Submit'; } }"
)


async def labels_on(session, name: str, args: dict, ctx: ToolContext) -> list[str]:
    """`labels_of`, and for a click on an element the page gives no name, the element's own text, read by fixed
    code: "Submit" when it can't be read."""
    labels = labels_of(name, args, ctx)
    if name != "browser_click" or labels != [""]:
        return labels
    try:
        found = code_result(
            await session.call("browser_run_code_unsafe", {"code": OWN_TEXT % json.dumps(str(args.get("target", "")))})
        )
    except Exception:
        found = "Submit"
    return [found if isinstance(found, str) else "Submit"]


FRAME_ORIGINS = (
    "async (page) => Promise.all(%s.map((ref) => page.locator('aria-ref=' + ref)"
    ".evaluate(() => origin, null, { timeout: 2000 }).catch(() => '')))"
)
FOCUSED_FRAME = (
    "async (page) => { try { let frame = page.mainFrame(); for (let depth = 0; depth < 20; depth++) { "
    "const inner = await (await frame.evaluateHandle(() => document.activeElement)).asElement()?.contentFrame(); "
    "if (!inner) return depth ? await frame.evaluate(() => origin) : 'top'; frame = inner; } } catch {} return ''; }"
)
FOCUS = (
    "async (page) => { try { const target = page.locator('aria-ref=' + %s); await target.focus({ timeout: 3000 }); "
    "let frame = page.mainFrame(), focused = null; for (let depth = 0; depth < 20; depth++) { "
    "focused = (await frame.evaluateHandle(() => { let e = document.activeElement; "
    "while (e && e.shadowRoot && e.shadowRoot.activeElement) e = e.shadowRoot.activeElement; return e; }))"
    ".asElement(); "
    "const inner = focused && (await focused.contentFrame()); if (!inner) break; frame = inner; } "
    "return await target.evaluate((e, focused) => e === focused, focused, { timeout: 2000 }); } "
    "catch { return false; } }"
)
FOCUSED = {"browser_press_key"}
NO_FOCUS_ON = "Not done: {ref} did not take the focus, so no key went to it."
NO_FRAME = "Not done: the site of the frame of {ref} couldn't be read."
NO_FOCUS = "Not done: the site of the focused frame couldn't be read."
FRAMES_APART = "Not done: the elements are on different sites."
MOVED = "Not done: the page changed while the card waited."


async def standing(session, args: dict, ctx: ToolContext) -> tuple[str, str, str] | ToolResult:
    """Where an action lands, from the browser: the page's address, and the (site, host) its elements are on. An
    element in a frame is on the frame's own host, read by fixed code."""
    url = await read_page(session, ctx)
    if not url:
        return ToolResult(NO_FACTS, error=True)
    refs = [ref for _, ref in element_args(args)]
    framed = sorted({ref for ref in refs if ref.startswith("f")})
    if not refs and "key" in args:
        try:
            focused = code_result(await session.call("browser_run_code_unsafe", {"code": FOCUSED_FRAME}))
        except Exception:
            focused = ""
        if focused == "top":
            return (url, *place(url))
        if not isinstance(focused, str) or not host_of(focused):
            return ToolResult(NO_FOCUS, error=True)
        if why := guard.closed_here(ctx, focused) or check_url(focused, lan.of(ctx.account))[1]:
            return guard.blocked(why)
        return (url, *place(focused))
    if not framed:
        return (url, *place(url))
    try:
        origins = code_result(
            await session.call("browser_run_code_unsafe", {"code": FRAME_ORIGINS % json.dumps(framed)})
        )
    except Exception:
        origins = []
    if not isinstance(origins, list) or len(origins) != len(framed):
        return ToolResult(NO_FRAME.format(ref=framed[0]), error=True)
    on = dict.fromkeys(url for ref in refs if not ref.startswith("f"))
    for ref, origin in zip(framed, origins, strict=True):
        if not isinstance(origin, str) or not host_of(origin):
            return ToolResult(NO_FRAME.format(ref=ref), error=True)
        on[origin] = None
    if len({host_of(address) for address in on}) != 1:
        return ToolResult(FRAMES_APART, error=True)
    frame = next(iter(on))
    if why := guard.closed_here(ctx, frame) or check_url(frame, lan.of(ctx.account))[1]:
        return guard.blocked(why)
    return (url, *place(frame))


def aimed(schema: dict) -> dict:
    return {**schema, "properties": {**schema.get("properties", {}), "target": {"type": "string"}}}


async def on_target(session, name: str, args: dict) -> dict | ToolResult:
    """The arguments the browser's tool takes. One of FOCUSED has no element of its own: its target takes the
    focus first, read back from the browser, and the tool acts on the focused element."""
    if name not in FOCUSED or not (ref := args.get("target")):
        return args
    try:
        took = code_result(await session.call("browser_run_code_unsafe", {"code": FOCUS % json.dumps(ref)}))
    except Exception:
        took = False
    if took is not True:
        return ToolResult(NO_FOCUS_ON.format(ref=ref), error=True)
    return {key: value for key, value in args.items() if key != "target"}


def labelled(name: str, args: dict, ctx: ToolContext) -> dict:
    """Replace the model's element descriptions with the page's own labels, for the approval."""
    snap = ctx.task.last_snapshot
    out = dict(args)
    if "target" in args and (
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
        args = dict(args)
        incognito = args.pop(INCOGNITO, False) is True
        if refused := misfit(args, schema):
            return refused
        session = ctx.browser  # this account's own context, never another's
        if session is None:
            return ToolResult("The browser is not available at this time.", error=True)
        now = await read_page(session, ctx) if session.is_open() else ""
        dialog = ctx.task.dialog if session.is_open() else None
        if name == "browser_handle_dialog" and not dialog:
            return ToolResult(NO_DIALOG, error=True)
        if dialog and name != "browser_handle_dialog":
            return dialog_result(ctx)
        leaving = bool(dialog) and dialog[0] == LEAVING
        if guard.closed_here(ctx, now) and (refused := await landed_privately(session, now, ctx)) and not opens(name):
            return refused
        if refused := check_targets(name, args, ctx):  # before any card: a call that would fail never asks
            return refused
        if opens(name):  # the same rules as fetch_url
            asked = str(args.get("url", ""))
            home = lan.of(ctx.account)
            url, _, refused = await guard.open_address(ctx, asked, name)
            if refused:
                return refused
            action = open_action(url, home)
            await session.incognito(incognito, lan.of(ctx.account).entry_of(url))  # after every check
            result = await ran(session, name, {**args, "url": url}, action, ctx)
            result.url = url if url != asked.strip() else ""
            return result
        site = host = ""
        here = None
        submitter = await submitter_of(session, args) if submits(name, args) else ""
        labels = await labels_on(session, name, args, ctx)
        if classify(name, args, "", labels, submitter, leaving).kind in ("type", "other", "send"):
            here = await standing(session, args, ctx)  # from the browser, never the model's words or the page's title
            if isinstance(here, ToolResult):
                return here
            _, site, host = here
            labels = await labels_on(session, name, args, ctx)
        action = replace(classify(name, args, site, labels, submitter, leaving), host=host)
        if action.kind == "send" and action.what == "post":  # everyone: a destination of its own
            action = replace(action, chat=chats.PUBLIC)
        elif action.kind == "send":  # who it goes to, from the page (chats.py)
            found = await open_chat(session, action.site)
            chat = chats.resolve(found)
            if found and chats.words(found) is None:
                return ToolResult(chats.UNKNOWN_LANGUAGE.format(language=chats.language(found)), error=True)
            if not chat and chats.is_chat_site(action.site):
                return ToolResult(NO_CHAT.format(site=action.site), error=True)
            if chat:  # elsewhere, unread: the card names the site only, and nothing trusts it
                action = replace(action, chat=chat)
        if chat_message(action) and name != "browser_type":  # one way in for a chat message: no keys
            return ToolResult(f"On {action.site}, type a message with web_act and the action type.", error=True)
        if action.kind == "send":  # signed in code, with or without its card
            args = signed(name, args, labels, ctx.account.label)
        unlabelled = action.kind in ("type", "send") and not all(labels)
        ruling = guard.check(ctx, action, name, each_time=unlabelled)  # The one place that decides
        if ruling.outcome == "block":
            return guard.blocked(ruling.why)
        if ruling.outcome == "run":
            if action.kind == "read":
                clicked = clicked_on(args, ctx) if name == "browser_click" else ""  # before the page changes
                if name == "browser_click" and human.is_ref(args.get("target")):
                    await run_code(session, human.move_code(args["target"]))  # the mouse gets there first
                if isinstance(args := await on_target(session, name, args), ToolResult):
                    return args
                result = await call_with_snapshot(session, name, args, ctx)
                answered = entered(name, args, ctx) if name == "browser_handle_dialog" else ""
                if (clicked or answered) and not result.error:
                    result.did = clicked or answered
                return result
            return await ran(session, name, args, action, ctx)
        send = action.kind == "send"
        shown = labelled(name, args, ctx)
        if dialog:
            shown["dialog"] = dialog[1]
        if name == "browser_click" and any(labels):
            shown["element"] = labels[0]
        form = form_for(name, shown, action.site, send, action.chat, action.what == "post")
        _, refused = await guard.ask(ctx, "browser", form.title, form.fields, ruling)
        if refused:
            return refused
        if await standing(session, args, ctx) != here:  # a card can wait for hours
            return ToolResult(MOVED, error=True)
        if action.chat not in ("", chats.PUBLIC) and (
            chats.resolve(await open_chat(session, action.site)) != action.chat
        ):
            return ToolResult(MOVED, error=True)
        return await ran(session, name, args, action, ctx)

    return handler


WALLED = "This device's page gets nothing from the internet."


async def ran(session, name: str, args: dict, action, ctx: ToolContext) -> ToolResult:
    """Run an action that may go out (it passed the gate, with or without a card), and say what went, in the same
    words either way."""
    if name == "browser_type" and chat_message(action):
        return await send_chat(session, args, action, ctx)
    what = entered(name, args, ctx)  # before the page changes: its labels are this page's
    if isinstance(args := await on_target(session, name, args), ToolResult):
        return args
    result = await call_with_snapshot(session, name, args, ctx)
    if action.kind == "open":
        if not result.error and not ctx.task.dialog:
            guard.opened(ctx, str(args.get("url", "")))
        if await session.walled():
            result.text = WALLED + "\n\n" + result.text
        return result
    if what:
        result.text = what + "\n\n" + result.text
    if not result.error:  # the request's record
        result.did = (what or name.removeprefix("browser_")) + (f" (on {action.site})" if action.site else "")
    return result


NO_PASTE = "Not typed: the browser didn't run the paste. Check the chat before trying again."


def chat_message(action) -> bool:
    """A message to a chat the page named, on a site whose Send button the harness knows: pasted in one piece and
    sent by that button (tools/chat_send.py)."""
    return action.kind == "send" and action.what != "post" and bool(action.chat) and chat_send.handles(action.site)


async def send_chat(session, args: dict, action, ctx: ToolContext) -> ToolResult:
    """Paste the approved message into its box and click Send; `submit` doesn't apply."""
    text = chat_send.normalise(str(args.get("text", "")))
    try:
        code = chat_send.code(action.site, chat_send.ref_box(str(args.get("target", ""))), text, action.chat)
        run = session.call("browser_run_code_unsafe", {"code": code}, timeout=chat_send.TIMEOUT)
        got = json.loads(code_result(await run))
    except Exception as e:
        log.warning("chat send: %s", type(e).__name__)
        return ToolResult(NO_PASTE, error=True)
    if got.get("maybe"):
        return ToolResult(f"{chat_send.MAYBE} Check the chat before trying again.", error=True)
    if err := str(got.get("error") or ""):
        if "page" in got:
            log.warning("chat send: %s (%s)", err, chat_send.had(got))
        return ToolResult(f"Not sent: {chat_send.why(err)}.", error=True)
    result = await call_with_snapshot(session, "browser_snapshot", {}, ctx)
    what = f"Send clicked for {action.chat}: “{text}”."
    result.text = what + "\n\n" + result.text
    if not result.error:
        result.did = f"{what} (on {action.site})"
    return result


def clicked_on(args: dict, ctx: ToolContext) -> str:
    """A click for the request's record: the page's own label of what it clicks, and the site. A click
    may change things (a basket, a booking), so a later request must know it happened."""
    ref = str(args.get("target", ""))
    label = element_label(ctx.task.ref_lines.get(ref, ""), ref)
    site, _ = place(ctx.task.page_url)
    return f"Clicked “{label}”" + (f" on {site}" if site else "")


def entered(name: str, args: dict, ctx: ToolContext) -> str:
    """What was typed or chosen, as plain fact."""
    spec = TYPING.get(name)
    return spec.entered(args, labels_of(name, args, ctx)) if spec else ""


async def web_hand_to_user(args: dict, ctx: ToolContext) -> ToolResult:
    """The person operates their browser in the Browser panel, on a card: the run waits on it, so no
    action of the model reaches the page meanwhile. The model gets only the page after. Declined, the web agent
    ends with that as its reason: decided here alone."""
    session = ctx.browser
    if session is None:
        return ToolResult("The browser is not available at this time.", error=True)
    url = await read_page(session, ctx) if session.is_open() else ""
    if not url.startswith("http"):
        return ToolResult(NO_PAGE, error=True)
    site, why = check_url(url, lan.of(ctx.account))
    if why or not site:
        return guard.blocked(why)
    host = host_of(url)
    if refused := await guard.hand_over(ctx, host):
        return replace(refused, ends=refused.text)
    return await call_with_snapshot(session, "browser_snapshot", {}, ctx)


NO_PAGE = "The tab holds no page. Call web_open first."
INCOGNITO = "incognito"
INCOGNITO_FORM = f"{INCOGNITO}: true or false."
INCOGNITO_PARAM = {
    "type": "boolean",
    "description": "true: without the sign-ins and cookies of the user, for a public page. Nothing is kept",
}


def incognito_of(args: dict) -> bool | ToolResult:
    value = args.get(INCOGNITO, False)
    return value if isinstance(value, bool) else ToolResult(INCOGNITO_FORM, error=True)


PAGE_HTML = "async (page) => page.content()"
SCREEN = 800
MAX_WAIT = 30
FOUND_NOTHING = "text: the text to find on the page."
ACT_FORM = "action: one of {actions}."
ACT_NEEDS = "The action {action} needs {param}."
WAIT_FORM = f"The action wait needs value: 1 to {MAX_WAIT} seconds, or a text to wait for."
FIELDS_FORM = "fields: a list of fields. Each field has ref and value, and value is a text."
FIELD_KINDS = {
    "checkbox": "checkbox",
    "radio": "radio",
    "combobox": "combobox",
    "listbox": "combobox",
    "slider": "slider",
}


def waited(ref: str, value: str) -> dict:
    return {"time": int(value)} if value.isdigit() else {"text": value}


@dataclass(frozen=True)
class Act:
    tool: str
    args: Callable[[str, str], dict]
    ref: bool = False
    value: bool = False
    aims: bool = False


ACTS: dict[str, Act] = {
    "click": Act("browser_click", lambda ref, value: {"target": ref}, ref=True),
    "type": Act("browser_type", lambda ref, value: {"target": ref, "text": value}, ref=True, value=True),
    "type_enter": Act(
        "browser_type", lambda ref, value: {"target": ref, "text": value, "submit": True}, ref=True, value=True
    ),
    "select": Act("browser_select_option", lambda ref, value: {"target": ref, "values": [value]}, ref=True, value=True),
    "hover": Act("browser_hover", lambda ref, value: {"target": ref}, ref=True),
    "press": Act(
        "browser_press_key",
        lambda ref, value: {"key": value, **({"target": ref} if ref else {})},
        value=True,
        aims=True,
    ),
    "scroll": Act(
        "browser_mouse_wheel", lambda ref, value: {"deltaX": 0, "deltaY": -SCREEN if value.lower() == "up" else SCREEN}
    ),
    "back": Act("browser_navigate_back", lambda ref, value: {}),
    "wait": Act("browser_wait_for", waited, value=True),
    "accept": Act(
        "browser_handle_dialog", lambda ref, value: {"accept": True, **({"promptText": value} if value else {})}
    ),
    "dismiss": Act("browser_handle_dialog", lambda ref, value: {"accept": False}),
}


def unknown(args: dict, tool: Tool) -> ToolResult | None:
    extra = next((key for key in args if key not in tool.parameters["properties"]), None)
    return ToolResult(NOT_A_PARAMETER.format(param=extra), error=True) if extra else None


def field_kind(line: str) -> str:
    return FIELD_KINDS.get(line.strip().removeprefix("- ").split(" ", 1)[0].strip("'\":"), "textbox")


def web_tools(reg: Registry) -> list[tuple[Tool, bool]]:
    """sha's web tools on a tab, each with whether a reader reads its result."""

    async def web_open(args: dict, ctx: ToolContext) -> ToolResult:
        if isinstance(incognito := incognito_of(args), ToolResult):
            return incognito
        return await reg.inner("browser_navigate", {"url": str(args.get("url", "")), INCOGNITO: incognito}, ctx)

    async def web_page(args: dict, ctx: ToolContext) -> ToolResult:
        return await reg.inner("browser_snapshot", {}, ctx)

    async def web_article_text(args: dict, ctx: ToolContext) -> ToolResult:
        from . import web

        session = ctx.browser
        if session is None or not session.is_open():
            return ToolResult(NO_PAGE, error=True)
        url = await read_page(session, ctx)
        if ctx.task.dialog:
            return dialog_result(ctx)
        if refused := await landed_privately(session, url, ctx):
            return refused
        try:
            html = code_result(await session.call("browser_run_code_unsafe", {"code": PAGE_HTML}))
        except Exception:
            return ToolResult(NO_FACTS, error=True)
        text = await asyncio.to_thread(web.article, str(html), url)
        return ToolResult(text, kind="page", found=text or web.NO_ARTICLE, outside=[Outside(text, base=url)])

    async def web_find(args: dict, ctx: ToolContext) -> ToolResult:
        from .. import reading

        text = args.get("text")
        if not isinstance(text, str) or not text.strip():
            return ToolResult(FOUND_NOTHING, error=True)
        page = await reg.inner("browser_snapshot", {}, ctx)
        if not page.error and not page.found:
            page.found = reading.found(page.text, text)
        return page

    async def web_act(args: dict, ctx: ToolContext) -> ToolResult:
        action, ref, typed = (str(args.get(key) or "") for key in ("action", "ref", "value"))
        action, ref, value = action.strip(), ref.strip(), typed.strip()
        act = ACTS.get(action)
        if act is None:
            return ToolResult(ACT_FORM.format(actions=", ".join(ACTS)), error=True)
        if (act.ref or (act.aims and ref)) and not human.is_ref(ref):
            return ToolResult(NOT_A_REF.format(param="ref"), error=True)
        if act.value and not value:
            return ToolResult(ACT_NEEDS.format(action=action, param="value"), error=True)
        if action == "wait" and value.isdigit() and not 1 <= int(value) <= MAX_WAIT:
            return ToolResult(WAIT_FORM, error=True)
        result = await reg.inner(act.tool, act.args(ref, typed if act.tool == "browser_type" else value), ctx)
        if act.tool != "browser_handle_dialog" or result.error or ctx.task.dialog:
            return result
        page = await reg.inner("browser_snapshot", {}, ctx)
        page.did = result.did
        return page

    async def web_fill(args: dict, ctx: ToolContext) -> ToolResult:
        fields = args.get("fields")
        if not isinstance(fields, list) or not fields or not all(isinstance(f, dict) for f in fields):
            return ToolResult(FIELDS_FORM, error=True)
        filled = []
        for f in fields:
            ref, value = f.get("ref"), f.get("value")
            if not human.is_ref(ref):
                return ToolResult(NOT_A_REF.format(param="fields.ref"), error=True)
            if not isinstance(value, str):
                return ToolResult(FIELDS_FORM, error=True)
            line = ctx.task.ref_lines.get(ref)
            if line is None:
                return ToolResult(NOT_ON_PAGE.format(ref=ref), error=True)
            name = element_label(line, ref) or "field"
            filled.append({"target": ref, "name": name, "type": field_kind(line), "value": value})
        return await reg.inner("browser_fill_form", {"fields": filled}, ctx)

    field = params(
        ["ref", "value"],
        ref=string("The field"),
        value=string("The text. A checkbox: true or false. A list: its option."),
    )
    tools = [
        (
            Tool(
                "web_open",
                "Load an address into the tab.",
                params(["url"], url=string("A whole http or https address"), incognito=INCOGNITO_PARAM),
                web_open,
            ),
            True,
        ),
        (Tool("web_page", "Read the page in the tab again, for other values.", params(), web_page), True),
        (
            Tool(
                "web_article_text",
                "Return the article of the page in the tab: title, date and text, whole. No refs.",
                params(),
                web_article_text,
            ),
            False,
        ),
        (
            Tool(
                "web_find",
                "Find the entries of the page in the tab that hold a text. Returns each entry whole, "
                "with its refs. Done by code, exact.",
                params(["text"], text=string("The text, exactly as the page prints it")),
                web_find,
            ),
            False,
        ),
        (
            Tool(
                "web_act",
                "Do one action on the page in the tab. Returns what changed on the page.",
                params(
                    ["action"],
                    action={
                        **string(
                            "click, type, type_enter (type, then press Enter), select, hover: on the element of ref. "
                            "press: a key, on the element of ref if given. scroll: one screen. back: the page before. "
                            "wait: for the page. accept, dismiss: a dialog of the page."
                        ),
                        "enum": list(ACTS),
                    },
                    ref=string("The element, for click, type, type_enter, select, hover and press"),
                    value=string(
                        "type, type_enter: the text. select: the option. press: the key. scroll: up or down. "
                        "wait: seconds from 1 to 30, or a text to wait for. accept: the text for a prompt dialog. "
                        "A key is a name such as Enter, Escape, Tab or ArrowDown."
                    ),
                ),
                web_act,
            ),
            False,
        ),
        (
            Tool(
                "web_fill",
                "Fill several fields of one form on the page in the tab.",
                params(["fields"], fields={"type": "array", "items": field}),
                web_fill,
            ),
            False,
        ),
        (
            Tool(
                "web_hand_to_user",
                "Hand the tab to the user for a sign-in, a human check, or a page that blocks every "
                "way on. Returns the page after.",
                params(),
                web_hand_to_user,
            ),
            False,
        ),
    ]

    def checked(tool: Tool) -> Tool:
        async def handler(args: dict, ctx: ToolContext) -> ToolResult:
            return unknown(args, tool) or await tool.handler(args, ctx)

        return replace(tool, handler=handler)

    return [(checked(tool), reads) for tool, reads in tools]


def add_tools(reg: Registry, tools) -> int:
    count = 0
    for t in tools:
        if not offered(t.name):
            continue
        schema = aimed(owned(t.inputSchema)) if t.name in FOCUSED else owned(t.inputSchema)
        reg.add(Tool(t.name, "", schema, make_handler(t.name, schema)), INNER, browser=True)
        count += 1
    if count:
        from . import whatsapp  # it uses this module's pieces

        for tool, reads in web_tools(reg):
            reg.add(tool, WEB, browser=True, reads=reads)
        for side, reads, tool in whatsapp.TOOLS:
            reg.add(tool, side, whatsapp.SOURCE, whatsapp=True, reads=reads)
    return count


async def register(reg: Registry, pool: BrowserPool, wait: float = 60) -> int:
    """The browser's tools, as its image defines them: the image is pinned by digest, so a change is a
    reviewed commit."""
    while True:
        try:
            tools = await pool.tools(wait)
            break
        except TimeoutError:
            log.warning("browser not reachable; browsing is unavailable until it is")
    count = add_tools(reg, tools)
    log.info("browser: %d tools, one context per account", count)
    return count
