# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""web_search (Google's results page, in the browser), a page's article and show_image."""

from __future__ import annotations

import asyncio
from urllib.parse import urlencode, urlsplit

import httpx
import trafilatura

from .. import RELEASE_NUMBER, lan
from ..approvals import Field
from ..policy.gate import Action, explain
from ..policy.urls import check_url, parse_web_address, public_address
from . import guard
from .browser import INCOGNITO_PARAM, incognito_of
from .registry import TOPIC, WEB, Registry, Tool, ToolContext, ToolResult, params, string

RESULTS = "The results of Google for “{query}”. When Google gives an answer box, it is first.\n"
MAX_PAGE_BYTES = 5_000_000
MAX_REDIRECTS = 5
# Say what we are: a client that claims to be Chrome without Chrome's TLS handshake is what bot
# protection looks for, and gets refused where an honest one is let in.
USER_AGENT = (
    f"Sha/{'hot-staging' if RELEASE_NUMBER is None else RELEASE_NUMBER} (+https://github.com/axxlabs/sha-local-llm)"
)
HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-GB,en;q=0.9",
}


async def web_search(args: dict, ctx: ToolContext) -> ToolResult:
    """Google's own results page, read in the person's browser: its answer box first
    (directions, weather, opening hours, prices…), then the results. A list of links from a search proxy never
    had those (seen: a drive time took three cards and a typed search on google.com)."""
    query = " ".join(str(args.get("query", "")).split())
    if not query:
        return ToolResult("query: the search words.", error=True)
    if isinstance(incognito := incognito_of(args), ToolResult):
        return incognito
    if ctx.browser is None:
        return ToolResult("The browser is not available at this time, and a search needs it.", error=True)
    # Its own rule: one "Search Google for this?" card with the words; never google.com's site
    # cards, and trusting google.com doesn't skip it.
    action = Action("search")
    verdict = guard.check(ctx, action, "web_search")
    if verdict.outcome == "block":
        return guard.blocked(verdict.why)
    if verdict.outcome == "card":  # The words that would go out, shown first
        fields = [Field("Search", query)]
        why = explain(verdict.why)
        _, refused = await guard.ask(
            ctx, "action", "Search Google for this?", fields, why=why, allow="search", action=action
        )
        if refused:
            return refused
    from .browser_page import call_with_snapshot

    url = google_url(query)
    await ctx.browser.incognito(incognito)
    result = await call_with_snapshot(ctx.browser, "browser_navigate", {"url": url}, ctx)
    # A search opens nothing: Google's results page is shown, but google.com doesn't count as opened, or every
    # Google host (an attacker's Apps Script) would open without a card after any search. Its result links are
    # Google's own redirects (`/goto?url=<token>`), the address only a breadcrumb ("theguardian.com › technology ›
    # dec › jens..."): seen 2026-12-04, the model rebuilt addresses from it for a fetch, wrong ones, each a card.
    # A click follows the redirect to the real page.
    result.text = RESULTS.format(query=query) + result.text
    return result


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


async def get_public(url: str, ctx: ToolContext) -> tuple[Fetched | None, ToolResult | None]:
    """An address that passed the gate, fetched: every hop of a redirect checked again, public addresses only.
    The response, or the result to return instead."""
    page = None
    for _ in range(MAX_REDIRECTS + 1):
        own = lan.of(None)
        _, why = check_url(url, own)
        if why := why or guard.closed_here(ctx, url):
            return None, guard.blocked(why)
        address = parse_web_address(url)
        ip = await public_address(address.host, own)
        if ip is None:
            return None, guard.blocked("that name doesn't resolve to a public address")
        page = await get_once(address.href, ip)
        if page.redirect is None:
            return page, None
        url = page.redirect  # checked again at the top of the loop
    return None, ToolResult("Too many redirects.", error=True)


async def show_image(args: dict, ctx: ToolContext) -> ToolResult:
    """An image from the web, by its address, sent to the person's chat as a picture (2026-12-03: it said
    "let me show images" with no way to): through the gate like any address, fetched by the computer, decoded and
    sent as a JPEG of at most 1600 px. Nothing of the person's goes out."""
    from ..documents import image

    if ctx.send is None:
        return ToolResult("The chat isn't available right now.", error=True)
    url = str(args.get("url", "")).strip()
    url, _, refused = await guard.open_address(ctx, url, "show_image")
    if refused:
        return refused
    page, refused = await get_public(url, ctx)
    if refused:
        return refused
    assert page is not None
    if page.status >= 400:
        return ToolResult(f"The address returned HTTP {page.status}.", error=True)
    if len(page.body) > MAX_PAGE_BYTES:
        return ToolResult("That image is too large to send.", error=True)
    picture = await asyncio.to_thread(image, page.body)
    if picture is None:
        return ToolResult(
            f"{page.url} isn't an image ({page.ctype or 'unknown type'}). Use the image's own address.",
            error=True,
        )
    guard.opened(ctx, url)
    caption = " ".join(str(args.get("caption", "") or "").split())
    await ctx.send(caption, picture)
    return ToolResult("Sent the image to the person's chat. Carry on; don't describe it unless they ask.")


NO_ARTICLE = "This page has no article. Call web_page."
ARTICLE_MIN = 200


def article(html: str, url: str) -> str:
    """The article of a page: its title, address, date and story, plain; "" when the page holds none."""
    meta = trafilatura.extract_metadata(html)
    text = trafilatura.extract(html, url=url, include_tables=True, include_links=False, favor_recall=True) or ""
    if len(text) < ARTICLE_MIN:
        return ""
    title = (meta.title if meta and meta.title else "") or url
    date = f"\nPage date: {meta.date}" if meta and meta.date else ""
    return f"Title: {title}\n{url}{date}\n\n{text}"


def register(reg: Registry) -> None:
    reg.add(
        Tool(
            "web_search",
            "Search Google. Loads the results page of Google into the tab: an answer box when Google gives one, "
            "then the results.",
            params(["query"], query=string("The search words"), incognito=INCOGNITO_PARAM),
            web_search,
        ),
        WEB,
        browser=True,
        reads=True,
    )
    reg.add(
        Tool(
            "show_image",
            "Show the user an image from the web in the chat, by the address of the image.",
            params(["url"], url=string("The whole address of the image"), caption=string()),
            show_image,
        ),
        TOPIC,
    )
