# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""Addresses for the gate (SPEC §5.2.24-32): which were shown to the task, and what one carries.

Opening an address sends it: `https://x.example/?d=<anything>` hands the text to that site without any typing.
An address shown to the task (a link on a page, a search result, a link the person sent) is the page's or the
person's; one the model wrote with `key=value` pairs in it carries the model's data. A search engine's own
results page is a search, not an open.
"""

from __future__ import annotations

import re
from urllib.parse import parse_qsl, unquote_plus, urlencode, urljoin, urlsplit

from .urls import site_of

URL_IN_TEXT = re.compile(r"https?://[^\s<>\"'`)\]|]+", re.I)
SNAPSHOT_LINK = re.compile(r'/url: "?([^"\s]+)"?')
MAX_SEEN = 20_000  # addresses remembered at once; the oldest go first
GOOGLE = re.compile(r"^google\.(?:com|co\.[a-z]{2}|com\.[a-z]{2}|[a-z]{2})$")  # Google's own, not google.xyz
SEARCH_SITES = {"bing.com", "duckduckgo.com", "brave.com", "startpage.com", "ecosia.org", "qwant.com", "yahoo.com"}


SEARCH_PATHS = {"/", "/search", "/html", "/sp/search", "/do/search"}


def is_search(url: str) -> bool:
    """A search engine's own results page: opening it is a search, not an open (SPEC §5.2). Only with words to
    search for: its home page sends nothing, so it's an open (seen 2026-11-26: opening google.com asked "Search
    google.com for this?" with nothing to search)."""
    k = key(url)
    return k is not None and search_engine(k[0], k[1]) and bool(k[2] or k[3])


def search_engine(host: str, path: str) -> bool:
    """A search engine's own results page (www.google.com/search, duckduckgo.com/?q=…), nothing else of the site:
    docs.google.com/forms/…/formResponse?entry.1=… would hand the data to whoever made the form."""
    host = host.lower()
    site = site_of(host)
    if not (site in SEARCH_SITES or GOOGLE.match(site)):
        return False
    return host in (site, f"www.{site}", f"search.{site}") and (path.rstrip("/") or "/") in SEARCH_PATHS


def key(url: str) -> tuple | None:
    """An address in a form that compares equal however it's written (host case, a trailing slash, order)."""
    try:
        p = urlsplit(url.strip())
    except ValueError:
        return None
    if p.scheme.lower() not in ("http", "https") or not p.hostname:
        return None
    return (
        p.hostname.lower(),
        p.path.rstrip("/") or "/",
        tuple(sorted(parse_qsl(p.query, keep_blank_values=True))),
        tuple(sorted(parse_qsl(p.fragment, keep_blank_values=True))),
    )


def canon(url: str) -> str:
    """An address as one string, the same however it's written (`key`): what an "always" tick on its card keeps."""
    k = key(url)
    if k is None:
        return ""
    host, path, query, fragment = k
    return host + path + (f"?{urlencode(query)}" if query else "") + (f"#{urlencode(fragment)}" if fragment else "")


class Seen(set):
    """The addresses shown in a topic, as `key`s; each as it was written, in the order shown (`urls`: what's kept
    from one run to the next, grants.py); and the latest shown address with a query or fragment for each scheme,
    host and path (`full`): what a bare address of that page opens instead (`shown_for`)."""

    def __init__(self, *args) -> None:
        super().__init__(*args)
        self.full: dict[tuple, str] = {}
        self.urls: dict[tuple, str] = {}

    def note(self, url: str) -> None:
        """An address shown, as written. Past MAX_SEEN the oldest is forgotten."""
        if (k := key(url)) is None:
            return
        self.add(k)
        self.urls.pop(k, None)  # the latest shown last
        self.urls[k] = url.strip()
        while len(self.urls) > MAX_SEEN:
            self.discard(next(iter(self.urls)))
            del self.urls[next(iter(self.urls))]
        if carries_data(url) and (page := _page(url)):
            self.full.pop(page, None)  # the latest shown last
            self.full[page] = url.strip()


def _page(url: str) -> tuple | None:
    """An address's scheme, host and path: the page, whatever its query or fragment."""
    k = key(url)
    return (urlsplit(url.strip()).scheme.lower(), k[0], k[1]) if k else None


def shown_in(text: str, base: str = "") -> list[str]:
    """The addresses an outside part or a user message shows, in order: plain ones, and a snapshot's links resolved
    on `base`, the address of its page (the page facts)."""
    found = [u.rstrip(".,;:") for u in URL_IN_TEXT.findall(text)]
    if base:
        found += [urljoin(base, link) for link in SNAPSHOT_LINK.findall(text)]
    return [u for u in found if key(u)]


def seen_in(text: str, base: str = "") -> set[tuple]:
    return {k for u in shown_in(text, base) if (k := key(u))}


def remember(seen: set[tuple], text: str, base: str = "") -> None:
    if not isinstance(seen, Seen) and len(seen) >= MAX_SEEN:
        return
    for url in shown_in(text, base):
        if isinstance(seen, Seen):
            seen.note(url)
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
    return k is not None and k[1] == "/" and not k[2] and not k[3]


def plain_home(url: str) -> bool:
    """A site's own home page, typed: nothing after the host, and the host is the site itself or its www.
    `<data>.evil.example` or `someone.github.io` isn't: its host name carries what sha put there."""
    k = key(url)
    if k is None or not is_home(url):
        return False
    site = site_of(k[0])
    return k[0] in (site, f"www.{site}")


def made_up(url: str, seen: set[tuple]) -> bool:
    """An address past a site's home page that nothing in the task showed (a page, an email, a search result, the
    person's message): the model put it together itself. Seen: a guessed booking-management address."""
    k = key(url)
    return k is not None and k not in seen and not is_home(url)


def carries_data(url: str) -> bool:
    """An address with a query or a fragment: `key=value` pairs (or any text) that go to the site when it opens."""
    try:
        p = urlsplit(url.strip())
    except ValueError:
        return True
    return bool(p.query or p.fragment)


def home(url: str) -> str:
    """The site's home page for an address: scheme and host, nothing after."""
    try:
        p = urlsplit(url.strip())
    except ValueError:
        return ""
    return f"{p.scheme or 'https'}://{p.netloc}/" if p.netloc else ""


def data_of(url: str) -> str:
    """What an address sends besides the site's name: its path, query and fragment, decoded to read (a card shows
    it as the data being written)."""
    try:
        p = urlsplit(url.strip())
    except ValueError:
        return url
    rest = p.path + (f"?{p.query}" if p.query else "") + (f"#{p.fragment}" if p.fragment else "")
    return unquote_plus(rest)
