# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""The page as the harness reads it: snapshots, the page's address, secret fields, element labels and
cookie banners.

The page's address comes only from `page_url`: fixed code in the browser, never the title or text of a page."""

from __future__ import annotations

import contextlib
import json
import logging
import re

import mcp.types as mt

from .. import lan
from ..policy.urls import host_of, parse_web_address, site_of
from . import human
from .page_view import YAML, for_model
from .registry import Outside, ToolContext, ToolResult

log = logging.getLogger("sha.browser")


OPEN_TABS = re.compile(r"^### Open tabs\n(?:(?!### ).*(?:\n|$))*", re.M)


def to_result(r: mt.CallToolResult) -> ToolResult:
    text = OPEN_TABS.sub("", "\n".join(c.text for c in r.content if isinstance(c, mt.TextContent)))
    return ToolResult(text, kind="page", error=bool(r.isError), full=text)


FACTS = "async (page) => page.url()"  # fixed harness code: the page's address, as the browser has it
FACTS_TIMEOUT = 30  # seconds
NO_FACTS = "Not done: the page's address couldn't be read."


BLOCKED_BY_DIALOG = re.compile(r'\A### Error\nError: Tool "\w+" does not handle the modal state\.\n')
MODAL = re.compile(
    r'^### Modal state\n- \["(\w+)" dialog with message "(.*?)"\]: can be handled by browser_handle_dialog$',
    re.M | re.S,
)
CURRENT_TAB = r"^- \d+: \(current\) \[\]\({url}\)(?: \[isolatedContext: [^\]\n]*\])?$"
LEAVING = "beforeunload"
DIALOG_SHOWN = 200
DIALOG = "A dialog of the page is open: {what}. Call web_act with accept or dismiss."
LEAVE_DIALOG = "the page asks before it is left (accept leaves it, dismiss stays)"
NO_DIALOG = "The page has no dialog open."
BOX_CLOSED = "The browser asked {what}. Closed unanswered."
BOXES = {
    "LoginView": "for a user name and a password, in a box of its own. Only the user signs in there: web_hand_to_user",
    "ExternalProtocolDialog": "to open another app",
    "PermissionPromptBubbleBaseView": "for a permission",
    "ConstrainedDialogWebView": "to print",
    "PasswordSaveUpdateView": "to save a password",
}
ANY_BOX = "something in a box of its own"


async def boxes_closed(session) -> str:
    """What to tell the model about the browser's own boxes closed over its tab: names of Chromium's, never a
    page's text."""
    asked = getattr(session, "boxes_closed", None)
    closed = await asked() if asked else []
    return "\n".join(BOX_CLOSED.format(what=BOXES.get(box, ANY_BOX)) for box in dict.fromkeys(closed))


class DialogOpen(RuntimeError):
    def __init__(self, dialog: tuple[str, str]) -> None:
        super().__init__("a dialog of the page is open")
        self.dialog = dialog


def dialog_in(text: str) -> tuple[str, str] | None:
    """The dialog a browser result says is open (its kind, its message), from the lines the browser itself writes:
    before the snapshot, or as the whole of a refused call."""
    m = MODAL.search(text)
    page = text.find("\n### Snapshot")
    if not m or -1 < page < m.start():
        return None
    return m.group(1), " ".join(m.group(2).split())[:DIALOG_SHOWN]


async def dialog_stands(session, ctx: ToolContext, dialog: tuple[str, str]) -> None:
    """A dialog stops the fixed code that reads the address. The address read last stands only while the browser
    lists exactly it for the tab; else the page has no known address."""
    ctx.task.dialog = dialog
    try:
        listed = "\n".join(
            c.text
            for c in (await session.call("browser_tabs", {"action": "list"})).content
            if isinstance(c, mt.TextContent)
        )
    except Exception:
        listed = ""
    url = ctx.task.page_url
    if not url or not re.search(CURRENT_TAB.format(url=re.escape(url)), listed, re.M):
        _keep_url(ctx, "")


def dialog_result(ctx: ToolContext) -> ToolResult:
    kind, message = ctx.task.dialog or ("", "")
    text = DIALOG.format(what=LEAVE_DIALOG if kind == LEAVING else f"{kind} “{message}”")
    return ToolResult(text, kind="page", found=text)


def code_result(r: mt.CallToolResult):
    """The value a `browser_run_code_unsafe` call returned: '### Result' then a JSON value."""
    text = "\n".join(c.text for c in r.content if isinstance(c, mt.TextContent))
    if r.isError and BLOCKED_BY_DIALOG.match(text) and (dialog := dialog_in(text)):
        raise DialogOpen(dialog)
    if r.isError or "### Result" not in text:
        raise RuntimeError("the browser didn't run the harness code")
    body = text.split("### Result", 1)[1].split("\n### ", 1)[0].strip()
    return json.loads(body)


async def page_url(session, timeout: float = FACTS_TIMEOUT) -> str:
    """The page's address, read by fixed code in the browser: its one reader. Raises when the
    browser doesn't run the code; nothing falls back to text."""
    url = code_result(await session.call("browser_run_code_unsafe", {"code": FACTS}, timeout=timeout))
    if not isinstance(url, str):
        raise RuntimeError("the page's address isn't a string")
    return url


def _keep_url(ctx: ToolContext, url: str) -> str:
    """The page's address, kept on the account's page state. Another page: its elements are forgotten."""
    if url != ctx.task.page_url:
        ctx.task.page_url, ctx.task.ref_lines = url, {}
        ctx.task.banners_tried = {b for b in ctx.task.banners_tried if b[0] == url}
    return url


async def read_page(session, ctx: ToolContext) -> str:
    """The page's address now, from `page_url`; "" when it can't be read (whoever needs it then
    refuses)."""
    try:
        url = await page_url(session)
    except DialogOpen as e:
        await dialog_stands(session, ctx, e.dialog)
        return ctx.task.page_url
    except Exception:
        log.warning("couldn't read the page's address")
        url = ""
    ctx.task.dialog = None
    return _keep_url(ctx, url)


# A snapshot line that carries a field's value: `- textbox "Password" [active] [ref=e8]: the value`, also quoted
# (`- 'textbox "Card: number" [ref=e8]': the value`), with the lines a value of several lines goes on.
VALUED = re.compile(
    r"^(?P<kept>(?P<indent>[ \t]*)- ['\"]?[^\n]*?\[ref=(?P<ref>(?:f\d+)?e\d+)\](?: \[[^\]\n]*\])*['\"]?): .*"
    r"(?:\n(?P=indent)[ \t]+(?!- ).*)*$",
    re.M,
)
# Fixed harness code: the page's address, and which of the given elements hold a secret by their type (a password,
# or a field the page marks as a code or a password), never by their label or value. One that can't be examined
# counts as one.
SECRETS = (
    "async (page) => ({ url: page.url(), ...(await page.evaluate(() => ({ doc: performance.timeOrigin + ' ' + "
    "location.href, tall: document.documentElement.scrollHeight > innerHeight }))), "
    "secret: (await Promise.all(%s.map(async (ref) => "
    "await page.locator('aria-ref=' + ref).evaluate((e) => e.tagName === 'INPUT' && (e.type === 'password' || "
    "/\\b(one-time-code|current-password|new-password|cc-[a-z-]+)\\b/i.test(e.getAttribute('autocomplete') || '')), "
    "null, "
    "{ timeout: 2000 }).catch(() => true) ? ref : ''))).filter(Boolean) })"
)


async def page_facts(session, ctx: ToolContext, text: str) -> tuple[str, set[str], str, bool]:
    """The page's address and the elements in `text` whose values are secrets, in one call of fixed
    code. When it fails: no address, and every value in `text` counts as a secret."""
    refs = sorted({m["ref"] for m in VALUED.finditer(text)})
    try:
        got = code_result(
            await session.call("browser_run_code_unsafe", {"code": SECRETS % json.dumps(refs)}, timeout=FACTS_TIMEOUT)
        )
        url, secret, doc, tall = got["url"], set(got["secret"]), got["doc"], got["tall"] is True
        if not isinstance(url, str) or not isinstance(doc, str) or not secret <= set(refs):
            raise RuntimeError("the page facts aren't well formed")
        ctx.task.dialog = None
    except DialogOpen as e:
        await dialog_stands(session, ctx, e.dialog)
        return ctx.task.page_url, set(refs), "", False
    except Exception:
        log.warning("couldn't read the page's facts")
        url, secret, doc, tall = "", set(refs), "", False
    return _keep_url(ctx, url), secret, doc, tall


def hide_values(text: str, secret: set[str]) -> str:
    """`text` without the values of the `secret` elements and of the fields whose label names a secret: their lines
    stay, ending at the element."""
    return VALUED.sub(lambda m: m["kept"] if m["ref"] in secret or SECRET_VALUE.search(m["kept"]) else m[0], text)


def place(url: str) -> tuple[str, str]:
    """(site, host) of an address: whatsapp.com, web.whatsapp.com; ("", "") with no host."""
    host = host_of(url)
    return (site_of(host), host) if host else ("", "")


SNAPSHOT_LINK = re.compile(r"### Snapshot\s*\n- \[Snapshot\]\([^)]*\)")
# A field the model never types into: its page label says password or code. The person does, in the
# Browser panel.
SECRET_FIELD = re.compile(r"pass ?word|passcode|\bpin\b|one[- ]time|verification code|security code|\botp\b|2fa", re.I)
# A field whose value never reaches a model: a secret field, or a card's number, code or expiry.
SECRET_VALUE = re.compile(
    SECRET_FIELD.pattern
    + r"|\bcode\b|card\W{0,3}number|\bcc ?num|\bcvc|\bcvv|\bcsc\b|\bexpir|\bexp(?:iry)? ?date|\biban\b",
    re.I,
)
YAML_BLOCK = YAML  # tolerant of a snapshot cut to fit
REJECT_BUTTON = re.compile(r'^\s*- button "([^"]{1,40})"[^\n]*\[ref=((?:f\d+)?e\d+)\]', re.M)
REJECT_NAME = re.compile(
    r"^(?:reject|decline|refuse|deny|(?:use |allow |accept )?(?:only )?(?:strictly )?(?:necessary|essential)\b|"
    r"only (?:allow|accept|use) (?:strictly )?(?:necessary|essential)\b|continue without accepting)",
    re.I,
)
COOKIE_NEAR = 40
WHOLE_PAGE_STEP_MS = 25
WHOLE_PAGE_GROW_MS = 60
WHOLE_PAGE_SCREENS = 10
WHOLE_PAGE_BUDGET_MS = 500
WHOLE_PAGE = (
    "async (page) => { const { budget, screens, grow, step } = "
    + json.dumps(
        {
            "budget": WHOLE_PAGE_BUDGET_MS,
            "screens": WHOLE_PAGE_SCREENS,
            "grow": WHOLE_PAGE_GROW_MS,
            "step": WHOLE_PAGE_STEP_MS,
        }
    )
    + "; const deadline = Date.now() + budget; "
    "const view = () => page.evaluate(() => ({ y: scrollY, screen: innerHeight, "
    "height: document.documentElement.scrollHeight })); "
    "const first = await view(); let at = first; "
    "for (let n = 0; n < screens && Date.now() < deadline; n++) { "
    "if (at.y + at.screen >= at.height - 2) { const height = at.height; "
    "const until = Math.min(Date.now() + grow, deadline); "
    "while ((at = await view()).height === height && Date.now() < until) await page.waitForTimeout(100); "
    "if (at.height === height) break; } "
    "const y = at.y; await page.mouse.wheel(0, at.screen); await page.waitForTimeout(step); "
    "if ((at = await view()).y === y) { await page.evaluate((dy) => scrollBy(0, dy), at.screen); "
    "if ((at = await view()).y === y) break; } } "
    "await page.evaluate((y) => scrollTo({ top: y, behavior: 'instant' }), first.y); return 'ok'; }"
)


def element_label(snapshot: str, ref: str, named: bool = False) -> str:
    """The element as the page describes it, e.g. 'searchbox "Search Wikipedia"' (not the model's words).
    `named`: only the name the page gives it, "" for none."""
    for line in snapshot.splitlines():
        if f"[ref={ref}]" in line:
            label = re.sub(r"\[[^\]]*\]", "", line).strip().lstrip("- ").rstrip(":").strip()
            if m := re.match(r'^[\w-]+\s+"(.+)"', label):  # 'textbox "Customer name:"' → 'Customer name'
                label = m.group(1).strip().rstrip(":").strip()
            elif named:
                return ""
            return label[:80]
    return ""


LANDED_PRIVATELY = (
    "Blocked by sha's safety policy: the page went to a local or private network address ({host}), so it was closed."
)
LANDED_OFF_WEB = "Blocked by sha's safety policy: the page left the web ({scheme}), so it was closed."
BROWSER_PAGES = ("about:blank", "chrome-error://")


async def landed_privately(session, url: str, ctx: ToolContext) -> ToolResult | None:
    """Where the browser actually is, after any click, redirect or script: a page on a local or private address (a
    router, this computer), one of the person's accounts outside the private agents, a page off the web (a file, a
    `data:` page) or one whose address can't be read, however it got there, is left at once and never read. Its
    address is checked as written and as its name resolves now."""
    from ..policy.urls import check_url, resolves_privately
    from .guard import blocked, closed_here

    if url.startswith(BROWSER_PAGES):
        return None
    address = parse_web_address(url)
    host = address.host if address else ""
    if not url:
        refused = ToolResult(NO_FACTS, error=True)
    elif address is None and not url.lower().startswith(("http://", "https://")):
        refused = ToolResult(LANDED_OFF_WEB.format(scheme=url.split(":", 1)[0][:20]), error=True)
    elif why := closed_here(ctx, url):
        refused = blocked(why)
    else:
        home = lan.of(ctx.account)
        _, why = check_url(url, home)
        if why is None and not await resolves_privately(host, address.port, home):
            return None
        refused = ToolResult(LANDED_PRIVATELY.format(host=host or url), error=True)
    with contextlib.suppress(Exception):
        await session.call("browser_navigate", {"url": "about:blank"})
    return refused


async def call_with_snapshot(session, name: str, args: dict, ctx: ToolContext, close_banner: bool = True) -> ToolResult:
    """Run a browser tool; when the result only links to its snapshot file, fetch the snapshot inline. No value of
    a secret field stays in it: cut before anything keeps or reads it."""
    result = to_result(await session.call(name, args))
    if dialog := dialog_in(result.text):
        await dialog_stands(session, ctx, dialog)
        return dialog_result(ctx)
    if SNAPSHOT_LINK.search(result.text):
        snap = to_result(await session.call("browser_snapshot", {}))
        if not snap.error:
            result.full = SNAPSHOT_LINK.sub(
                lambda _: "### Snapshot\n" + snap.full.split("### Snapshot", 1)[-1].strip(), result.full or result.text
            )
            result.text = SNAPSHOT_LINK.sub(
                lambda _: "### Snapshot\n" + snap.text.split("### Snapshot", 1)[-1].strip(), result.text
            )
    first = snapshot_of(result.full or result.text)
    url, secret, doc, tall = await page_facts(session, ctx, result.full or result.text)  # once per call
    if ctx.task.dialog:
        return dialog_result(ctx)
    if refused := await landed_privately(session, url, ctx):
        return refused
    result.text, result.full = hide_values(result.text, secret), hide_values(result.full, secret)
    if not result.error and first and doc and doc != ctx.task.whole_page:
        ctx.task.whole_page = doc
        if tall:
            await run_code(session, WHOLE_PAGE)
        again = to_result(await session.call("browser_snapshot", {}))
        if not again.error and snapshot_of(again.full) != first:
            after = await call_with_snapshot(session, "browser_snapshot", {}, ctx, close_banner)
            if not after.error and "### Page" in result.text:
                after.text = result.text.split("### Page", 1)[0] + after.text
            return after
    if close_banner and (closed := await close_cookie_banner(session, ctx, result)):
        return closed
    annotate(ctx, result)
    if not result.error:
        result.outside = page_outside(result.full or result.text, ctx.task.page_url)
    for_model(ctx, result)
    if closed := await boxes_closed(session):
        result.text = closed + "\n\n" + result.text
    return result


def snapshot_of(text: str) -> str:
    m = YAML_BLOCK.search(text)
    return m.group(1) if m else ""


SECTION = re.compile(r"^### (.+)$", re.M)


def page_outside(text: str, base: str) -> list[Outside]:
    """A browser result's outside content: the page's snapshot, its links resolved on the page's
    address. Only the Snapshot section: "Ran Playwright code" repeats the call's arguments, and the page's title
    is text the page wrote around no link."""
    heads = list(SECTION.finditer(text))
    out = []
    for n, head in enumerate(heads):
        if head.group(1).strip() != "Snapshot":
            continue
        body = text[head.end() : heads[n + 1].start() if n + 1 < len(heads) else len(text)]
        out += [Outside(m.group(1), base=base) for m in YAML_BLOCK.finditer(body)]
    return out


def cookie_banner(snapshot: str) -> tuple[str, str] | None:
    """The reference and name of a cookie banner's "reject" button in a snapshot, if the page shows one."""
    lines = snapshot.splitlines()
    for i, line in enumerate(lines):
        m = REJECT_BUTTON.match(line)
        if not m or not REJECT_NAME.match(m.group(1).strip()):
            continue
        if any("cookie" in near.lower() for near in lines[max(0, i - COOKIE_NEAR) : i + COOKIE_NEAR]):
            return m.group(2), m.group(1).strip()
    return None


async def close_cookie_banner(session, ctx: ToolContext, result: ToolResult) -> ToolResult | None:
    """Close a cookie banner in code, turning the optional cookies down: the page after it, or
    None when there's none or the click failed. Tried once per page and button. Looked for in the whole page: a
    banner is often the last thing on it, past where a long page is cut to fit."""
    m = YAML_BLOCK.search(result.full or result.text)
    found = cookie_banner(m.group(1)) if m else None
    if found is None:
        return None
    ref, label = found
    tried = (ctx.task.page_url, ref)
    if tried in ctx.task.banners_tried:
        return None
    ctx.task.banners_tried.add(tried)
    try:
        await run_code(session, human.move_code(ref))
        click = await session.call("browser_click", {"element": f'"{label}" on the cookie banner', "target": ref})
    except Exception:
        log.warning("couldn't close a cookie banner")
        return None
    if click.isError:
        log.info("closing a cookie banner didn't work")
        return None
    log.info("closed a cookie banner")
    after = await call_with_snapshot(session, "browser_snapshot", {}, ctx, close_banner=False)
    if not after.error and "### Page" in after.text:
        after.text = (
            f'(A cookie banner was over this page; sha closed it with "{label}". This is the page now.)\n\n'
            + result.text.split("### Page", 1)[0]
            + "### Page"
            + after.text.split("### Page", 1)[1]
        )
    return after


REF_IN_LINE = re.compile(r"\[ref=((?:f\d+)?e\d+)\]")
REF = re.compile(r"^\W*(?:ref\W*)?((?:f\d+)?e\d+)\W*$")


def remember_refs(ctx: ToolContext, text: str) -> None:
    """The elements seen on the current page (snapshots and finds), so a card is never shown for one that isn't."""
    for line in text.splitlines():
        for ref in REF_IN_LINE.findall(line):
            ctx.task.ref_lines[ref] = line


def annotate(ctx: ToolContext, result: ToolResult) -> None:
    """What the harness tells the model about a page it opened, in code."""
    remember_refs(ctx, result.text)
    if m := YAML_BLOCK.search(result.text):
        ctx.task.last_snapshot = m.group(1)


async def run_code(session, code: str) -> bool:
    """Run fixed harness code. Its result echoes the code, so it's never passed on."""
    try:
        return human.ran(await session.call("browser_run_code_unsafe", {"code": code}))
    except Exception:
        log.warning("harness browser code failed")
        return False
