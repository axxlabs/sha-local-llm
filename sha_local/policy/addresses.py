# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Addresses for the gate: which were shown to the task, and what one carries.

Opening an address sends it: `https://x.example/?d=<anything>` hands the text to that site without any typing.
An address shown to the task (a link on a page, a search result, a link the person sent) is the page's or the
person's; one the model wrote with `key=value` pairs in it carries the model's data. A search engine's own
results page is a search, not an open.
"""

from __future__ import annotations

import re
from typing import NamedTuple
from urllib.parse import parse_qsl, urlencode, urljoin

from .urls import parse_web_address, site_of

URL_IN_TEXT = re.compile(r"https?://[^\s<>\"'`)\]|]+", re.I)
SNAPSHOT_LINK = re.compile(r'^\s*- /url: "?([^"\s]+)"?\s*$', re.M)
MAX_SEEN = 5_000  # addresses remembered per topic in a run; the oldest go first (grants.py keeps fewer shown ones)
GOOGLE = re.compile(r"^google\.(?:com|co\.[a-z]{2}|com\.[a-z]{2}|[a-z]{2})$")  # Google's own, not google.xyz
SEARCH_SITES = {"bing.com", "duckduckgo.com", "brave.com", "startpage.com", "ecosia.org", "qwant.com", "yahoo.com"}


SEARCH_PATHS = {"/", "/search", "/html", "/sp/search", "/do/search"}


def is_search(url: str) -> bool:
    """A search engine's own results page: opening it is a search, not an open. Only with words to
    search for: its home page sends nothing, so it's an open (seen 2026-11-26: opening google.com asked "Search
    google.com for this?" with nothing to search)."""
    k = key(url)
    return k is not None and search_engine(k.host, k.path) and bool(k.query or k.fragment)


def search_engine(host: str, path: str) -> bool:
    """A search engine's own results page (www.google.com/search, duckduckgo.com/?q=…), nothing else of the site:
    docs.google.com/forms/…/formResponse?entry.1=… would hand the data to whoever made the form."""
    host = host.lower()
    site = site_of(host)
    if not (site in SEARCH_SITES or GOOGLE.match(site)):
        return False
    return host in (site, f"www.{site}", f"search.{site}") and (path.rstrip("/") or "/") in SEARCH_PATHS


class Key(NamedTuple):
    scheme: str
    host: str
    port: int
    path: str
    query: tuple
    fragment: tuple


def key(url: str) -> Key | None:
    """An address in a form that compares equal however a browser would read it the same (urls.parse_web_address;
    a trailing slash, the order of its pairs)."""
    a = parse_web_address(url)
    if a is None:
        return None
    return Key(
        a.scheme,
        a.host,
        a.port,
        a.path.rstrip("/") or "/",
        tuple(sorted(parse_qsl(a.query, keep_blank_values=True))),
        tuple(sorted(parse_qsl(a.fragment, keep_blank_values=True))),
    )


def canon(url: str) -> str:
    """An address as one string, the same however it's written (`key`): what an "always" tick on its card keeps."""
    k = key(url)
    if k is None:
        return ""
    port = "" if (k.scheme, k.port) in (("http", 80), ("https", 443)) else f":{k.port}"
    query = f"?{urlencode(k.query)}" if k.query else ""
    return f"{k.scheme}://{k.host}{port}{k.path}{query}" + (f"#{urlencode(k.fragment)}" if k.fragment else "")


class Seen(set):
    """The addresses shown in a topic, as `key`s; each as it was written, in the order shown (`urls`: what's kept
    from one run to the next, grants.py); and the latest shown address with a query or fragment for each scheme,
    host and path (`full`): what a bare address of that page opens instead (`shown_for`); and the service that showed
    each last, when one did (`sources`)."""

    def __init__(self, *args) -> None:
        super().__init__(*args)
        self.full: dict[tuple, str] = {}
        self.urls: dict[tuple, str] = {}
        self.sources: dict[tuple, str] = {}

    def note(self, url: str, source: str = "") -> None:
        """An address shown, as written. Past MAX_SEEN the oldest is forgotten."""
        if (k := key(url)) is None:
            return
        self.add(k)
        self.urls.pop(k, None)  # the latest shown last
        self.urls[k] = url.strip()
        if source:
            self.sources[k] = source
        while len(self.urls) > MAX_SEEN:
            oldest = next(iter(self.urls))
            self.discard(oldest)
            del self.urls[oldest]
            self.sources.pop(oldest, None)
        if carries_data(url) and (page := _page(url)):
            self.full.pop(page, None)  # the latest shown last
            self.full[page] = url.strip()
        while len(self.full) > MAX_SEEN:
            del self.full[next(iter(self.full))]

    def forget(self, url: str) -> None:
        k = key(url)
        self.discard(k)
        self.urls.pop(k, None)
        self.sources.pop(k, None)


def _page(url: str) -> tuple | None:
    """An address's scheme, host, port and path: the page, whatever its query or fragment."""
    k = key(url)
    return k[:4] if k else None


def shown_in(text: str, base: str = "") -> list[str]:
    """The addresses an outside part or a user message shows, in order: from a page (`base`, its address, the page
    facts), only its links' targets, resolved on `base`; text printed on a page shows none; elsewhere the plain
    ones."""
    if base:
        found = [urljoin(base, link) for link in SNAPSHOT_LINK.findall(text)]
    else:
        found = [u.rstrip(".,;:") for u in URL_IN_TEXT.findall(text)]
    return [u for u in found if key(u)]


def remember(seen: set[tuple], text: str, base: str = "", source: str = "") -> None:
    if not isinstance(seen, Seen) and len(seen) >= MAX_SEEN:
        return
    for url in shown_in(text, base):
        if isinstance(seen, Seen):
            seen.note(url, source)
        elif k := key(url):
            seen.add(k)


def shown_for(url: str, seen: set[tuple]) -> str:
    """The shown address to open for an address the task wasn't shown: one with no query and no fragment opens the
    latest shown address of the same scheme, host and path that has them, as a click on its link would (seen: an
    order page written without the `?wrint=…` its link had). Several shown: the latest. "": none, or the address
    isn't bare. Nothing the model wrote goes out: a search engine's results page isn't one."""
    if carries_data(url) or key(url) in seen or is_home(url) or not isinstance(seen, Seen):
        return ""
    shown = seen.full.get(_page(url) or ())
    return "" if not shown or is_search(shown) else shown


def is_home(url: str) -> bool:
    """A site's home page: its address with nothing after the host."""
    k = key(url)
    return k is not None and k.path == "/" and not k.query and not k.fragment


def made_up(url: str, seen: set[tuple]) -> bool:
    """An address past a site's home page that nothing in the task showed (a page, an email, a search result, the
    person's message): the model put it together itself. Seen: a guessed booking-management address."""
    k = key(url)
    return k is not None and k not in seen and not is_home(url)


def carries_data(url: str) -> bool:
    """An address with a query or a fragment: `key=value` pairs (or any text) that go to the site when it opens."""
    a = parse_web_address(url)
    return a is None or bool(a.query or a.fragment)
