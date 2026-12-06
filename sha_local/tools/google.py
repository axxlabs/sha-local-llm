# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""A person's Google connections (SPEC §3.4.46-48), for email, calendar and Drive.

Each connection is a provider, an address and its refresh token, kept encrypted in the account's own folder and
never shown to the model. The tools reach Google only through `request`, which picks the running account's
connection, gets an access token and forgets it when Google says it's no longer valid.
"""

from __future__ import annotations

import logging
import re
import time

import httpx

from ..vault import Vault
from .registry import ToolContext

log = logging.getLogger("sha.google")

TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
_G = "https://www.googleapis.com/auth/"
READ, COMPOSE, MODIFY = _G + "gmail.readonly", _G + "gmail.compose", _G + "gmail.modify"
EVENTS, CALENDARS = _G + "calendar.events", _G + "calendar.calendarlist.readonly"
DRIVE = _G + "drive"
# What the person chooses to give, by service (SPEC §3.4.46-48, 2026-12-03: "the user will choose what
# permissions give, and the system can cope with that"). Each tool needs one scope, and uses only the connections
# Google granted it to; a person can untick any box on Google's page too.
SERVICES = {
    "gmail": (READ, COMPOSE, MODIFY),  # read; draft and send; archive, labels, read or not, trash (tools/mail.py)
    "calendar": (EVENTS, CALENDARS),  # events (tools/calendar.py); which calendars, by name (without it: the main one)
    "drive": (DRIVE,),  # files, Docs and Sheets (tools/drive.py)
}
SCOPES = tuple(s for scopes in SERVICES.values() for s in scopes)
IDENTITY = ("openid", "email")  # the address, whatever else is given: not Gmail's profile, which needs Gmail
# What each scope lets sha do, for the person (a tool that can't run says which one is missing).
SCOPE_WORDS = {
    READ: "read their Gmail",
    COMPOSE: "draft and send email",
    MODIFY: "archive, label or trash email",
    EVENTS: "see and change their calendar",
    CALENDARS: "list their calendars by name",
    DRIVE: "use their Google Drive",
}
SERVICE_OF = {s: name for name, scopes in SERVICES.items() for s in scopes}


def scopes_for(services: list[str]) -> list[str]:
    """The scopes to ask Google for: the identity, then the chosen services'."""
    return [*IDENTITY, *(s for name in services for s in SERVICES[name])]


TRANSPORT: httpx.AsyncBaseTransport | None = None  # tests put a fake Google here

NOT_GRANTED = (
    "This person connected Google without letting sha {what}, so this can't be done. Say so in plain words: to "
    "allow it, they connect again in the app (Settings → Connections → Add) with {service} ticked, and tick "
    "that box on Google's page. Don't suggest any other way."
)


def unavailable(account, scope: str) -> str:
    """Why a tool needing `scope` can't run: nothing connected, or connected without that permission."""
    if not connections(account):
        return NOT_CONNECTED
    return NOT_GRANTED.format(
        what=SCOPE_WORDS.get(scope, "do this"), service=SERVICE_OF.get(scope, "gmail").capitalize()
    )


NOT_CONNECTED = (
    "Email isn't connected for this person yet. Explain it in plain words: they connect it in the app (Settings → "
    "Connections → Add) and sign in with Google. Once per household first, whoever set up sha on the computer "
    "sets up a free Google Cloud app there (about 15 minutes; the steps are in `sha mail --help` and the Email "
    "section of the README at https://github.com/axxlabs/sha-local-llm#email-gmail). Their mail stays between "
    "Google and this computer. Don't suggest any other way to connect."
)

_tokens: dict[tuple[str, str], tuple[str, float]] = {}  # (account id, address) -> (access token, expiry), in memory

EMAIL = re.compile(r"[^@\s<>,;]+@[^@\s<>,;]+\.[^@\s<>,;]+")  # one address, as a guest or a recipient (fullmatch)

FILE = "mail.json"
PROVIDERS = ("gmail",)  # SPEC §3.4.46-48: each connection names its provider; only Gmail for now


class NotConnected(Exception):
    pass


def client_file(vault: Vault):
    return vault.root / "keys" / "google-oauth.json"


# ---- a person's connections (SPEC §3.4.46-48): several, each a provider, an address and its token


def connections(account, scope: str | None = None) -> list[dict]:
    """The person's connected accounts, in the order they were connected; with `scope`, only those Google granted it
    to. Never shown to the model."""
    path = account.dir / FILE
    data = account.vault.read_json(path, None) if path.exists() else None
    found = data.get("connections", []) if isinstance(data, dict) else []
    return [
        c
        for c in found
        if isinstance(c, dict)
        and c.get("refresh_token")
        and c.get("email")
        and c.get("provider", "gmail") in PROVIDERS
        and (scope is None or scope in c.get("scopes", []))
    ]


def granted(conn: dict, scope: str) -> bool:
    return scope in conn.get("scopes", [])


def _save(account, found: list[dict]) -> None:
    path = account.dir / FILE
    if found:
        account.vault.write_json(path, {"connections": found})
    else:
        path.unlink(missing_ok=True)


def add_connection(account, provider: str, email: str, refresh_token: str, scopes: list[str]) -> None:
    """Connect an account with the scopes Google granted; connecting the same address again replaces its token and
    its permissions."""
    kept = [c for c in connections(account) if c["email"].lower() != email.lower()]
    given = [s for s in SCOPES if s in scopes]
    _save(account, [*kept, {"provider": provider, "email": email, "refresh_token": refresh_token, "scopes": given}])
    forget_token(account.id, email)


def addresses(account, scope: str | None = None) -> list[str]:
    """The connected addresses (Settings → Connections, `sha mail status`); with `scope`, those granted it."""
    return [c["email"] for c in connections(account, scope)]


def services(conn: dict) -> list[str]:
    """The services a connection has at least one permission for, in order (Settings → Connections)."""
    return [name for name, scopes in SERVICES.items() if any(s in conn.get("scopes", []) for s in scopes)]


def address(account) -> str:
    """The first connected address, or ""."""
    found = addresses(account)
    return found[0] if found else ""


def pick(account, mailbox: str = "", scope: str | None = None) -> dict | None:
    """The connection for an address the model or the person named (exact, or a single partial match), or the
    first one when none was named; with `scope`, among those granted it."""
    conns = connections(account, scope)
    wanted = mailbox.strip().lower()
    if not wanted:
        return conns[0] if conns else None
    for match in (
        [c for c in conns if c["email"].lower() == wanted],
        [c for c in conns if wanted in c["email"].lower()],
    ):
        if len(match) == 1:
            return match[0]
    return None


def _http() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=TRANSPORT, timeout=20)


async def access_token(ctx: ToolContext, conn: dict | None = None) -> str:
    conn = conn or pick(ctx.account)
    if not conn:
        raise NotConnected
    key = (ctx.account.id, conn["email"].lower())
    cached = _tokens.get(key)
    if cached and cached[1] > time.time() + 60:
        return cached[0]
    client = ctx.account.vault.read_json(client_file(ctx.account.vault)) or {}
    async with _http() as http:
        r = await http.post(
            TOKEN_URL,
            data={
                "grant_type": "refresh_token",
                "refresh_token": conn["refresh_token"],
                "client_id": client.get("client_id", ""),
                "client_secret": client.get("client_secret", ""),
            },
        )
    if r.status_code != 200:
        raise NotConnected
    body = r.json()
    _tokens[key] = (body["access_token"], time.time() + int(body.get("expires_in", 3600)))
    return body["access_token"]


def forget_token(account_id: str, email: str = "") -> None:
    for key in [k for k in _tokens if k[0] == account_id and (not email or k[1] == email.lower())]:
        _tokens.pop(key, None)


async def disconnect(account, email: str = "") -> bool:
    """Revoke one connection's token at Google (every one, without an address) and delete it here. True if Google
    confirmed every revocation."""
    conns = connections(account)
    gone = [c for c in conns if not email or c["email"].lower() == email.lower()]
    if not gone:
        return False
    revoked = True
    for conn in gone:
        forget_token(account.id, conn["email"])
        try:
            async with _http() as http:
                r = await http.post(REVOKE_URL, data={"token": conn["refresh_token"]})
                revoked = revoked and r.status_code == 200
        except httpx.HTTPError:
            revoked = False
            log.warning("couldn't reach Google to revoke a mail token; deleted it here")
    _save(account, [c for c in conns if c not in gone])
    return revoked


async def request(ctx, method: str, url: str, conn: dict | None = None, scope: str | None = None, **kw):
    """A request to a Google API as the running account (its first connection granted `scope`, by default). Raises
    NotConnected."""
    conn = conn or pick(ctx.account, scope=scope)
    if conn is None:
        raise NotConnected
    token = await access_token(ctx, conn)
    async with _http() as http:
        headers = {**kw.pop("headers", {}), "Authorization": f"Bearer {token}"}
        r = await http.request(method, url, headers=headers, **kw)
    if r.status_code == 401:
        forget_token(ctx.account.id, conn["email"])
    return r
