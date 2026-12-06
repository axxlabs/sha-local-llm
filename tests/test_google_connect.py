# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""Connecting Google (SPEC §3.4.42-45): one sign-in for `sha mail connect` and the app's Connect, against
a fake Google. The app gets the link and the address, never a token."""

from __future__ import annotations

import json
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from sha_local.tools import google as gapi
from sha_local.tools import google_connect as gc

from .test_channel import Rig

CLIENT = {"client_id": "id.apps.googleusercontent.com", "client_secret": "fake-secret"}


class FakeGoogle:
    """Google's token and userinfo endpoints: grants what it's told and remembers what it was sent."""

    def __init__(self, scope: str = " ".join(gapi.SCOPES), refresh: bool = True, status: int = 200) -> None:
        self.scope, self.refresh, self.status = scope, refresh, status
        self.sent: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token":
            self.sent.append({k: v[0] for k, v in parse_qs(request.content.decode()).items()})
            body = {"access_token": "at", "scope": f"openid email {self.scope}"}
            if self.refresh:
                body["refresh_token"] = "rt-fake"
            return httpx.Response(self.status, json=body)
        if request.url.path == "/v1/userinfo":
            assert request.headers["Authorization"] == "Bearer at"
            return httpx.Response(200, json={"email": "ana@example.com"})
        return httpx.Response(404)


@pytest.fixture
def google(monkeypatch):
    fake = FakeGoogle()
    monkeypatch.setattr(gapi, "TRANSPORT", httpx.MockTransport(fake))
    return fake


def back(url: str, code: str = "the-code", state: str | None = None) -> str:
    """The address Google redirects to after consent, on the loopback the link named."""
    q = parse_qs(urlsplit(url).query)
    return f"{q['redirect_uri'][0]}?state={state or q['state'][0]}&code={code}&scope=x"


def test_the_link_asks_for_the_chosen_services_with_pkce_on_the_loopback():
    flow = gc.begin(CLIENT, ["gmail"], port=8123, login_hint="ana@example.com")
    q = {k: v[0] for k, v in parse_qs(urlsplit(flow.url).query).items()}
    assert q["redirect_uri"] == "http://127.0.0.1:8123/" and q["code_challenge_method"] == "S256"
    assert q["scope"].split() == ["openid", "email", *gapi.SERVICES["gmail"]]
    assert q["state"] == flow.state and q["login_hint"] == "ana@example.com" and flow.verifier not in flow.url
    assert gc.begin(CLIENT, ["drive"]).redirect_uri.startswith("http://127.0.0.1:")  # any port: nothing listens


@pytest.mark.parametrize(
    ("client", "services", "code"),
    [(None, ["gmail"], "no_client"), (CLIENT, ["fax"], "bad_services"), (CLIENT, [], "bad_services")],
)
def test_no_client_or_unknown_services_never_start(client, services, code):
    with pytest.raises(gc.SignInError) as e:
        gc.begin(client, services)
    assert e.value.code == code


async def test_the_code_is_exchanged_with_the_verifier_and_the_address_read(google):
    flow = gc.begin(CLIENT, ["gmail", "calendar", "drive"])
    signed = await gc.finish(flow, gc.code_from(flow, back(flow.url)))
    assert (signed.email, signed.refresh_token, signed.scopes) == ("ana@example.com", "rt-fake", list(gapi.SCOPES))
    sent = google.sent[0]
    assert sent["code_verifier"] == flow.verifier and sent["redirect_uri"] == flow.redirect_uri
    assert sent["client_secret"] == "fake-secret" and sent["grant_type"] == "authorization_code"


def test_the_loopbacks_path_and_a_pasted_address_both_give_the_code():
    flow = gc.begin(CLIENT, ["gmail"], port=9000)
    assert gc.code_from(flow, f"/?state={flow.state}&code=c1") == "c1"
    assert gc.code_from(flow, f"  127.0.0.1:9000/?state={flow.state}&code=c2 ") == "c2"
    for bad, code in (
        ("/?state=other&code=c", "state"),
        (f"/?state={flow.state}", "state"),
        ("/?error=access_denied", "denied"),
    ):
        with pytest.raises(gc.SignInError) as e:
            gc.code_from(flow, bad)
        assert e.value.code == code


@pytest.mark.parametrize(
    ("fake", "code"),
    [
        (FakeGoogle(status=400), "refused"),
        (FakeGoogle(scope=""), "no_scopes"),
        (FakeGoogle(refresh=False), "no_refresh"),
    ],
)
async def test_what_google_refused_or_left_out_saves_nothing(monkeypatch, fake, code):
    monkeypatch.setattr(gapi, "TRANSPORT", httpx.MockTransport(fake))
    flow = gc.begin(CLIENT, ["gmail"])
    with pytest.raises(gc.SignInError) as e:
        await gc.finish(flow, "c")
    assert e.value.code == code


# ---- the app's Connect (Settings → Connections), over the end-to-end channel


async def connected_rig(tmp_path, client=CLIENT):
    rig = Rig(tmp_path)
    _, ana = await rig.pair("Ana")
    _, bo = await rig.pair("Bo")
    for d in (ana, bo):
        await d.send({"t": "hello", "name": "P"})
        d.inbox()
    if client:
        vault = rig.accounts.vault
        vault.write_json(gapi.client_file(vault), client)
    return rig, ana, bo


async def test_connect_in_the_app_stores_the_token_like_the_cli_and_sends_only_the_address(tmp_path, google):
    rig, ana, _ = await connected_rig(tmp_path)
    await ana.send({"t": "connect_start", "services": ["gmail", "drive"]})
    [start] = ana.inbox()
    url = start["url"]
    assert set(start) == {"t", "url"} and "rt-fake" not in url
    assert parse_qs(urlsplit(url).query)["scope"][0].split() == gapi.scopes_for(["gmail", "drive"])
    await ana.send({"t": "connect_finish", "redirect": back(url)})
    got = ana.inbox()
    assert got[0] == {"t": "connect", "email": "ana@example.com"}
    assert got[1]["t"] == "connections" and got[1]["emails"] == ["ana@example.com"]
    assert "rt-fake" not in json.dumps(got)  # the app never gets a token
    acct = rig.accounts.find("Ana")
    [conn] = gapi.connections(acct)
    assert conn["refresh_token"] == "rt-fake" and conn["email"] == "ana@example.com"
    assert b"rt-fake" not in (acct.dir / gapi.FILE).read_bytes()  # encrypted, as from `sha mail connect`
    assert not gapi.connections(rig.accounts.find("Bo"))
    await ana.send({"t": "connect_finish", "redirect": back(url)})  # a code works once
    assert ana.inbox() == [{"t": "connect", "error": "expired"}]


async def test_another_persons_sign_in_or_another_state_doesnt_connect(tmp_path, google):
    rig, ana, bo = await connected_rig(tmp_path)
    await ana.send({"t": "connect_start"})
    url = ana.inbox()[0]["url"]
    await bo.send({"t": "connect_finish", "redirect": back(url)})  # Ana's address, pasted on Bo's phone
    assert bo.inbox() == [{"t": "connect", "error": "expired"}]
    await bo.send({"t": "connect_start"})
    bo.inbox()
    await bo.send({"t": "connect_finish", "redirect": back(url)})
    assert bo.inbox() == [{"t": "connect", "error": "state"}]
    await ana.send({"t": "connect_finish", "redirect": back(url, state="forged")})
    assert ana.inbox() == [{"t": "connect", "error": "state"}]
    assert google.sent == []  # nothing reached Google
    await ana.send({"t": "connect_finish", "redirect": back(url)})  # a wrong paste leaves the sign-in waiting
    assert ana.inbox()[0] == {"t": "connect", "email": "ana@example.com"}
    assert gapi.addresses(rig.accounts.find("Ana")) == ["ana@example.com"]
    assert not gapi.connections(rig.accounts.find("Bo"))


async def test_a_sign_in_expires_and_a_new_connect_replaces_the_old(tmp_path, google, monkeypatch):
    rig, ana, _ = await connected_rig(tmp_path)
    await ana.send({"t": "connect_start"})
    first = ana.inbox()[0]["url"]
    await ana.send({"t": "connect_start"})
    second = ana.inbox()[0]["url"]
    await ana.send({"t": "connect_finish", "redirect": back(first)})
    assert ana.inbox() == [{"t": "connect", "error": "state"}]
    monkeypatch.setattr(gc, "EXPIRES", -1)
    await ana.send({"t": "connect_finish", "redirect": back(second)})
    assert ana.inbox() == [{"t": "connect", "error": "expired"}]
    assert google.sent == [] and not gapi.connections(rig.accounts.find("Ana"))


async def test_without_a_google_client_connect_says_so(tmp_path, google):
    _, ana, _ = await connected_rig(tmp_path, client=None)
    await ana.send({"t": "connect_start", "services": ["gmail"]})
    assert ana.inbox() == [{"t": "connect", "error": "no_client"}]
    await ana.send({"t": "connect_start", "services": "gmail"})
    assert ana.inbox() == [{"t": "connect", "error": "bad_services"}]


async def test_a_refused_exchange_ends_the_sign_in(tmp_path, monkeypatch):
    monkeypatch.setattr(gapi, "TRANSPORT", httpx.MockTransport(FakeGoogle(status=400)))
    rig, ana, _ = await connected_rig(tmp_path)
    await ana.send({"t": "connect_start"})
    url = ana.inbox()[0]["url"]
    await ana.send({"t": "connect_finish", "redirect": back(url)})
    assert ana.inbox() == [{"t": "connect", "error": "refused"}]
    assert not gapi.connections(rig.accounts.find("Ana"))


async def test_the_cli_and_the_app_store_a_connection_the_same_way(tmp_path, google):
    """`sha mail connect` hands its sign-in to the agent's socket, which stores it through the same action as the
    app's Connect: the same file, the same audit line."""
    from types import SimpleNamespace

    from sha_local.service import Service

    rig, ana, _ = await connected_rig(tmp_path)
    service = SimpleNamespace(accounts=rig.accounts, vault=rig.accounts.vault)
    flow = gc.begin(CLIENT, ["gmail"])
    signed = await gc.finish(flow, gc.code_from(flow, back(flow.url)))
    req = {"cmd": "mail_connect", "account": "Bo", "email": signed.email, "refresh_token": signed.refresh_token}
    assert (await Service._handle(service, {**req, "scopes": signed.scopes}))["ok"]
    assert not (await Service._handle(service, {**req, "scopes": []}))["ok"]
    await ana.send({"t": "connect_start"})
    await ana.send({"t": "connect_finish", "redirect": back(ana.inbox()[0]["url"])})
    bo, an = rig.accounts.find("Bo"), rig.accounts.find("Ana")
    assert [c["email"] for c in gapi.connections(bo)] == [c["email"] for c in gapi.connections(an)]
    audit = [json.loads(x) for a in (bo, an) for x in a.vault.records(a.dir / "audit.jsonl")]
    assert [(e["email_connected"], e["via"]) for e in audit if "email_connected" in e] == [
        ("ana@example.com", "cli"),
        ("ana@example.com", "settings"),
    ]
