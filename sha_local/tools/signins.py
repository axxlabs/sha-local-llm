# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""The sites each person's browser keeps data for, and forgetting one.

The browser itself remembers everything, in the person's own profile folder: nothing is exported
or put back, and sha keeps no notes of its own about it. The sites are read from the browser, and a site is
forgotten in the browser, with fixed code of this module through `browser_run_code_unsafe`, a tool the model
can't call.
"""

from __future__ import annotations

import json

from ..accounts import Account
from ..policy.urls import site_of

TIMEOUT = 30  # seconds for the harness's own browser code
PROFILE = "(page.context().browser()?.contexts()[0] ?? page.context())"
COOKIE_DOMAINS = "async (page) => JSON.stringify([...new Set((await " + PROFILE + ".cookies()).map((c) => c.domain))])"


def site_name(text: str) -> str:
    """What the person or the app called a site ('www.waitrose.com', 'https://x.co.uk/a') → 'waitrose.com'."""
    name = text.strip().lower().removeprefix("https://").removeprefix("http://").split("/", 1)[0]
    name = name.split(":", 1)[0].removeprefix("www.")
    return site_of(name) if "." in name else ""


async def sites(session) -> list[str]:
    """The sites the browser keeps cookies for, sorted."""
    names: set[str] = set()
    if session is not None:
        from .browser_page import code_result

        domains = code_result(await session.call("browser_run_code_unsafe", {"code": COOKIE_DOMAINS}, timeout=TIMEOUT))
        names = {site_of(str(d).lstrip(".")) for d in json.loads(domains)} if isinstance(domains, str) else set()
    return sorted(names - {""})


def forget_code(site: str) -> str:
    """Fixed code: the site's cookies, and its origins' storage (local storage, IndexedDB, caches, service
    workers), cleared in the person's own browser. The site goes in as a JSON string literal, never as code."""
    literal = json.dumps(json.dumps(site))
    return (
        "async (page) => { const site = JSON.parse(" + literal + "); const ctx = " + PROFILE + "; "
        "const mine = (d) => { d = d.replace(/^\\./, ''); return d === site || d.endsWith('.' + site); }; "
        "const hosts = new Set([site, 'www.' + site, ...(await ctx.cookies()).map((c) => c.domain).filter(mine)"
        ".map((d) => d.replace(/^\\./, ''))]); "
        "await ctx.clearCookies({ domain: new RegExp('(^|\\\\.)' + site.replace(/\\./g, '\\\\.') + '$') }); "
        "const cdp = await ctx.newCDPSession(ctx.pages()[0] ?? page); "
        "for (const h of hosts) for (const p of ['https://', 'http://']) { "
        "try { await cdp.send('Storage.clearDataForOrigin', { origin: p + h, storageTypes: 'all' }); } catch {} } "
        "await cdp.detach(); return JSON.stringify(hosts.size); }"
    )


async def forget(account: Account, session, site: str) -> bool:
    """Forget one site in the person's browser (its domain and subdomains)."""
    name = site_name(site)
    if not name:
        return False
    known = name in await sites(session)
    if session is not None:
        from .browser_page import code_result

        code_result(await session.call("browser_run_code_unsafe", {"code": forget_code(name)}, timeout=TIMEOUT))
    return known
