# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Connecting a person's Google account (SPEC §3.4.42-45): installed-app OAuth with PKCE and a loopback
redirect, one sign-in for both `sha mail connect` on the computer and Connect in the app.

`begin` makes the verifier, the state and the sign-in link; `finish` takes the address Google redirected to
(caught on the loopback, or pasted back), checks its state, exchanges the code and returns the address and the
refresh token. Storing it is `actions.connect_email`, the same for both. The app only ever gets the link and the
address.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
import time
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from . import google

USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
EXPIRES = 600  # an app sign-in waits this long for the address to be pasted back


class SignInError(Exception):
    """Why a sign-in didn't connect: a code the app and the CLI each put in words."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass
class Flow:
    client_id: str
    client_secret: str
    scopes: list[str]
    redirect_uri: str
    login_hint: str = ""
    verifier: str = field(default_factory=lambda: secrets.token_urlsafe(64))
    state: str = field(default_factory=lambda: secrets.token_urlsafe(16))
    started: float = field(default_factory=time.monotonic)

    @property
    def url(self) -> str:
        challenge = base64.urlsafe_b64encode(hashlib.sha256(self.verifier.encode()).digest()).decode().rstrip("=")
        query = {
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "response_type": "code",
            "scope": " ".join(self.scopes),
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "access_type": "offline",
            "prompt": "consent",
            "state": self.state,
            **({"login_hint": self.login_hint} if self.login_hint else {}),
        }
        return google.AUTH_URL + "?" + urlencode(query)

    def expired(self) -> bool:
        return time.monotonic() - self.started > EXPIRES


@dataclass
class Signed:
    email: str
    refresh_token: str
    scopes: list[str]


def begin(client: dict | None, services: list[str], port: int = 0, login_hint: str = "") -> Flow:
    """A sign-in asking Google for `services`, redirecting to the loopback on `port` (any port: nothing need
    listen there when the address is pasted back). Raises SignInError("no_client") before `sha mail setup`."""
    if not client or not client.get("client_id") or not client.get("client_secret"):
        raise SignInError("no_client")
    if not services or any(s not in google.SERVICES for s in services):
        raise SignInError("bad_services")
    port = port or 1024 + secrets.randbelow(64511)
    return Flow(
        client["client_id"],
        client["client_secret"],
        google.scopes_for(services),
        f"http://127.0.0.1:{port}/",
        login_hint,
    )


def code_from(flow: Flow, redirect: str) -> str:
    """The authorization code from the address Google redirected to. A wrong state leaves the sign-in waiting."""
    redirect = redirect.strip()
    if redirect.startswith("/"):  # the path the loopback caught
        redirect = "http://127.0.0.1" + redirect
    query = parse_qs(urlsplit(redirect).query)
    if query.get("error"):
        raise SignInError("denied")
    if query.get("state", [""])[0] != flow.state or not query.get("code"):
        raise SignInError("state")
    return query["code"][0]


async def finish(flow: Flow, code: str) -> Signed:
    """Exchange the code for the tokens and read the address they belong to."""
    async with google._http() as http:
        try:
            r = await http.post(
                google.TOKEN_URL,
                data={
                    "code": code,
                    "client_id": flow.client_id,
                    "client_secret": flow.client_secret,
                    "redirect_uri": flow.redirect_uri,
                    "grant_type": "authorization_code",
                    "code_verifier": flow.verifier,
                },
            )
        except httpx.HTTPError as e:
            raise SignInError("refused") from e
        if r.status_code != 200:
            raise SignInError("refused")
        tokens = r.json()
        granted = [s for s in tokens.get("scope", "").split() if s in google.SCOPES]
        if not granted:
            raise SignInError("no_scopes")
        if not tokens.get("refresh_token"):
            raise SignInError("no_refresh")
        # The address from the sign-in itself (openid email), whatever else was given: Gmail's profile needs Gmail.
        try:
            who = await http.get(USERINFO_URL, headers={"Authorization": f"Bearer {tokens['access_token']}"})
        except httpx.HTTPError as e:
            raise SignInError("refused") from e
    email = who.json().get("email", "") if who.status_code == 200 else ""
    if "@" not in email:
        raise SignInError("refused")
    return Signed(email, tokens["refresh_token"], granted)


class Pending:
    """The app's sign-ins waiting for the address to be pasted back: in memory, one per account, for EXPIRES."""

    def __init__(self) -> None:
        self._flows: dict[str, Flow] = {}

    def put(self, account_id: str, flow: Flow) -> None:
        self._flows[account_id] = flow  # a new Connect replaces the one before

    async def finish(self, account_id: str, redirect: str) -> Signed:
        """The account's own sign-in, finished with the pasted address. Raises SignInError."""
        flow = self._flows.get(account_id)
        if flow is None or flow.expired():
            self._flows.pop(account_id, None)
            raise SignInError("expired")
        code = code_from(flow, redirect)
        del self._flows[account_id]  # a code works once
        return await finish(flow, code)
