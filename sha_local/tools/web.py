# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""web_search (Google's results page, in the browser) and fetch_url (SPEC §3.4)."""

from __future__ import annotations

import datetime as dt
import re
from urllib.parse import urlencode, urlsplit

import httpx
import trafilatura

from .. import RELEASE_NUMBER
from ..approvals import Field
from ..policy.gate import Action, explain
from ..policy.urls import check_url, host_of, public_address
from . import guard
from .registry import Outside, Registry, Tool, ToolContext, ToolResult, params, string

MAX_PAGE_BYTES = 5_000_000
MAX_PAGE_CHARS = 12_000
MAX_REDIRECTS = 5
# Say what we are (SPEC §3.4): a client that claims to be Chrome without Chrome's TLS handshake is what bot
# protection looks for, and gets refused where an honest one is let in.
USER_AGENT = (
    f"Sha/{'hot-staging' if RELEASE_NUMBER is None else RELEASE_NUMBER} (+https://github.com/axxlabs/sha-local-llm)"
)
HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-GB,en;q=0.9",
}


async def fetch_url(args: dict, ctx: ToolContext) -> ToolResult:
    """fetch_url's address (or a link's ref on the page in view) through the gate (SPEC §5.2), then read."""
    from .browser_page import REF, link_address

    url = str(args.get("url", "")).strip()
    by_ref = REF.match(url)
    if by_ref:  # a link on the page in view, by its reference: its address as the page has it
        url = link_address(ctx, by_ref.group(1)) or ""
        if not url:
            return ToolResult(
                f"No link {by_ref.group(1)} on the page in view. A ref lasts only while its page is open: "
                "search again, or open the page again, for new refs.",
                error=True,
            )
    url, _, refused = await guard.open_address(ctx, url, "fetch_url")
    if refused:
        return refused
    result = await read(url, ctx)
    if not result.error and not by_ref:  # a link followed opens its page's site, not the redirect's (google.com)
        guard.opened(ctx, url)
    result.url = url if url != str(args.get("url", "")).strip() else ""
    return result


async def web_search(args: dict, ctx: ToolContext) -> ToolResult:
    """Google's own results page, read in the person's browser (SPEC §3.4.23-24): its answer box first
    (directions, weather, opening hours, prices…), then the results. A list of links from a search proxy never
    had those (seen: a drive time took three cards and a typed search on google.com)."""
    query = " ".join(str(args.get("query", "")).split())
    if not query:
        return ToolResult("Give a search query.", error=True)
    if ctx.browser is None:
        return ToolResult("Searching needs the browser, which isn't available right now.", error=True)
    # Its own rule (SPEC §5.2.7-16): one "Search Google for this?" card with the words; never google.com's site
    # cards, and trusting google.com doesn't skip it.
    verdict = guard.check(ctx, Action("search"), "web_search")
    if verdict.outcome == "block":
        return guard.blocked(verdict.why)
    if verdict.outcome == "card":  # SPEC §5.2.7-16: the words that would go out, shown first
        fields = [Field("Search", query)]
        why = explain(verdict.why)
        decision, refused = await guard.ask(ctx, "action", "Search Google for this?", fields, why=why, allow="search")
        if refused:
            return refused
        query = " ".join(decision.values[0].split()) or query
    from .browser_page import call_with_snapshot

    url = google_url(query)
    result = await call_with_snapshot(ctx.browser, "browser_navigate", {"url": url}, ctx)
    # A search opens nothing: Google's results page is shown, but google.com doesn't count as opened, or every
    # Google host (an attacker's Apps Script) would open without a card after any search. Its result links are
    # Google's own redirects (`/goto?url=<token>`), the address only a breadcrumb ("theguardian.com › technology ›
    # dec › jens..."): seen 2026-12-04, the model rebuilt addresses from it for fetch_url, wrong ones, each a card.
    # A click follows the redirect to the real page.
    result.text = (
        f"Google's results for “{query}” (its answer box, when it has one, comes first; read a result with "
        f"fetch_url on its reference, e.g. e12):\n{result.text}"
    )
    keep_search(ctx, query, result)
    return result


KEPT_SEARCHES = 20


def keep_search(ctx: ToolContext, query: str, result: ToolResult) -> None:
    """Each search as the browser gave it and as the model got it, encrypted with the account's data (the last
    KEPT_SEARCHES), to look at when the model misreads results (2026-12-04, the owner: "make it so google search
    results are saved before sending to the model so you can look at it")."""
    if ctx.account is None:
        return
    folder = ctx.account.dir / "searches"
    folder.mkdir(mode=0o700, exist_ok=True)
    stamp = dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%S%fZ")
    ctx.account.vault.write_json(
        folder / f"{stamp}.json",
        {"query": query, "topic": ctx.task.topic, "browser": result.full or result.text, "model": result.text},
    )
    for old in sorted(folder.glob("*.json"))[:-KEPT_SEARCHES]:
        old.unlink(missing_ok=True)


def google_url(query: str) -> str:
    return "https://www.google.com/search?" + urlencode({"q": query})


class Fetched:
    def __init__(self, url: str, status: int, ctype: str, body: bytes, redirect: str | None) -> None:
        self.url, self.status, self.ctype, self.body, self.redirect = url, status, ctype, body, redirect


async def get_once(url: str, ip: str | None = None) -> Fetched:
    """One request, no redirects followed, the body capped at MAX_PAGE_BYTES. With `ip`, the connection goes to that
    address, the one that was checked, never to whatever the name resolves to a moment later (DNS rebinding); TLS
    still checks the certificate against the name."""
    target, extensions, headers = url, {}, dict(HEADERS)
    if ip is not None:
        parts = urlsplit(url)
        host = parts.hostname or ""
        literal = f"[{ip}]" if ":" in ip else ip
        target = parts._replace(netloc=literal + (f":{parts.port}" if parts.port else "")).geturl()
        headers["Host"] = parts.netloc.rsplit("@", 1)[-1]
        extensions = {"sni_hostname": host}
    async with (
        httpx.AsyncClient(timeout=20, follow_redirects=False, headers=headers) as c,
        c.stream("GET", target, extensions=extensions) as r,
    ):
        if r.is_redirect and "location" in r.headers:
            return Fetched(url, r.status_code, "", b"", str(httpx.URL(url).join(r.headers["location"])))
        body = bytearray()
        async for chunk in r.aiter_bytes():
            body += chunk
            if len(body) > MAX_PAGE_BYTES:
                break
        return Fetched(url, r.status_code, r.headers.get("content-type", ""), bytes(body), None)


BLOCKED_STATUSES = {401, 403, 405, 406, 408, 429, 451, 503}


async def read_with_browser(url: str, ctx: ToolContext, why: str) -> ToolResult:
    """Many sites block plain HTTP clients but not a real browser. The URL was already checked."""
    if ctx.browser is None:
        return ToolResult(f"Couldn't read {url}: {why}. Try the browser tools.", error=True)
    from .browser_page import CANT_TELL, call_with_snapshot, http_status

    # In a tab of its own, closed after: the page in view and its refs stay as they were (2026-12-04: a fetch_url
    # read with the browser left Google's results, the rest of the batch's refs then resolved on the new site, and
    # a Google redirect showed as an address on banking.senate.gov)
    task = ctx.task
    kept = (task.page_url, dict(task.ref_lines), task.last_snapshot, task.sign_in_page, task.challenge_page)
    tabs = (await call_with_snapshot(ctx.browser, "browser_tabs", {"action": "list"}, ctx)).text
    current = next((int(m.group(1)) for m in re.finditer(r"^- (\d+): \(current\)", tabs, re.M)), None)
    await ctx.browser.call("browser_tabs", {"action": "new"})
    result = await call_with_snapshot(ctx.browser, "browser_navigate", {"url": url}, ctx)
    status = http_status(result.text)
    landed = task.page_url or url  # after redirects: the page facts (browser_page.read_page)
    if task.challenge_page:  # an "are you human?" check: the person does it on a card, in this tab (SPEC §3.4)
        task.opened_hosts.add(host_of(landed))
        return result
    await ctx.browser.call("browser_tabs", {"action": "close"})
    if current is not None:
        await ctx.browser.call("browser_tabs", {"action": "select", "index": current})
    task.page_url, task.ref_lines, task.last_snapshot, task.sign_in_page, task.challenge_page = kept
    if result.error or (status and status >= 400):
        also = f"answered HTTP {status} to the browser too" if status else "and the browser failed too"
        return ToolResult(f"Couldn't read {url}: {why}, {also}. {CANT_TELL}", error=True)
    task.opened_hosts.add(host_of(landed))
    task.parts_url, task.parts_fence = landed, "yaml"  # its parts, read on with browser_read_more
    result.text = f"(Read with the browser because {why}.)\n{result.text}"
    return result


async def get_public(url: str) -> tuple[Fetched | None, ToolResult | None]:
    """An address that passed the gate, fetched: every hop of a redirect checked again, public addresses only
    (SPEC §5.2). The response, or the result to return instead."""
    page = None
    for _ in range(MAX_REDIRECTS + 1):
        _, why = check_url(url)
        if why:
            return None, guard.blocked(why)
        ip = await public_address(urlsplit(url).hostname or "")
        if ip is None:
            return None, guard.blocked("that name doesn't resolve to a public address")
        page = await get_once(url, ip)
        if page.redirect is None:
            return page, None
        url = page.redirect  # checked again at the top of the loop
    return None, ToolResult("Too many redirects.", error=True)


async def show_image(args: dict, ctx: ToolContext) -> ToolResult:
    """An image from the web, by its address, sent to the person's chat as a picture (SPEC §3.4, 2026-12-03: it said
    "let me show images" with no way to): through the gate like any address, fetched by the computer, decoded and
    sent as a JPEG of at most 1600 px. Nothing of the person's goes out."""
    from ..documents import image

    if ctx.send is None:
        return ToolResult("The chat isn't available right now.", error=True)
    url = str(args.get("url", "")).strip()
    url, _, refused = await guard.open_address(ctx, url, "show_image")
    if refused:
        return refused
    page, refused = await get_public(url)
    if refused:
        return refused
    assert page is not None
    if page.status >= 400:
        return ToolResult(f"The address returned HTTP {page.status}.", error=True)
    if len(page.body) > MAX_PAGE_BYTES:
        return ToolResult("That image is too large to send.", error=True)
    picture = image(page.body)
    if picture is None:
        return ToolResult(
            f"{page.url} isn't an image ({page.ctype or 'unknown type'}). Use the image's own address, or "
            "show_screenshot for a page.",
            error=True,
        )
    guard.opened(ctx, url)
    caption = " ".join(str(args.get("caption", "") or "").split())[:300]
    await ctx.send(caption, picture)
    return ToolResult("Sent the image to the person's chat. Carry on; don't describe it unless they ask.")


async def read(url: str, ctx: ToolContext) -> ToolResult:
    """An address that passed the gate, read: plain HTTP first, the browser when the site needs one."""
    page, refused = await get_public(url)
    if refused:
        return refused
    assert page is not None
    if page.status in BLOCKED_STATUSES:
        return await read_with_browser(url, ctx, f"the site refused a simple request (HTTP {page.status})")
    if page.status >= 400:
        return ToolResult(f"The page returned HTTP {page.status}.", error=True)
    final_url, ctype, body = page.url, page.ctype, page.body
    # Where a redirect went is the site's; the address asked for is the call's (SPEC 5.2.49)
    landed = [Outside(final_url)] if final_url != url else []
    html = body.decode("utf-8", errors="replace")
    if "html" not in ctype and "xml" not in ctype:
        return ToolResult(
            f"{final_url} ({ctype or 'unknown type'}):\n{in_parts(ctx, html, final_url)}",
            kind="page",
            outside=[*landed, Outside(html, base=final_url)],
        )
    meta = trafilatura.extract_metadata(html)
    text = trafilatura.extract(html, url=final_url, include_tables=True, include_links=False, favor_recall=True)
    if not text:
        return await read_with_browser(final_url, ctx, "the page has no readable text without JavaScript")
    title = (meta.title if meta and meta.title else "") or final_url
    date = f"\nPage date: {meta.date}" if meta and meta.date else ""
    return ToolResult(
        f"{title}\n{final_url}{date}\n\n{in_parts(ctx, text, final_url)}",
        kind="page",
        outside=[*landed, Outside(f"{meta.title if meta and meta.title else ''}\n{text}", base=final_url)],
    )


def in_parts(ctx: ToolContext, text: str, url: str) -> str:
    """A page's text, its first MAX_PAGE_CHARS; a longer one in parts that browser_read_more gives, never cut
    (2026-12-04: a hearing's transcript was cut at 12,000 characters and the model couldn't read on)."""
    from .page_view import more, split

    parts = split(text, MAX_PAGE_CHARS)
    if len(parts) < 2:
        return text
    ctx.task.page_parts, ctx.task.parts_url, ctx.task.parts_fence = parts, url, "text"
    return parts[0] + more(1, len(parts))


def register(reg: Registry) -> None:
    reg.add(
        Tool(
            "web_search",
            "Search the web with Google. Returns Google's results page: its answer box first when it has one "
            "(directions and travel times, weather, opening hours, prices, flights, scores, conversions), then "
            "the results. Read a result with fetch_url on its reference: its links hold no address.",
            params(["query"], query=string("Specific search words, e.g. 'Flat Iron Kings Cross opening hours'")),
            web_search,
        )
    )
    reg.add(
        Tool(
            "fetch_url",
            "Read a web page: returns its main text, title and date. Use it to check facts and "
            "numbers on the actual page.",
            params(
                ["url"],
                url=string(
                    "A link's reference on the page in view (e12), or an address the user gave or a page showed"
                ),
            ),
            fetch_url,
        )
    )
    reg.add(
        Tool(
            "show_image",
            "Send the user an image from the web in the chat, by the image's own address (a product, a place, a "
            "photo found while browsing). A whole page: show_screenshot.",
            params(["url"], url=string("The image's full http(s) address"), caption=string("A short caption")),
            show_image,
        )
    )
