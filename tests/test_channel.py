# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""The end-to-end channel with a device played in Python (SPEC §6.4–§6.6)."""

import asyncio
import base64
import json
import os

import http_ece
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from sha_local import actions
from sha_local.accounts import Accounts
from sha_local.certs import issue_cert, new_key, public_b64
from sha_local.e2e import crypto as c
from sha_local.e2e.channel import Channel
from sha_local.protocol import E2E, CertIssued, CertRequest, DeviceStatus, Pair, Push
from sha_local.tools import google as gapi
from sha_local.vault import Vault


class FakeAgent:
    def __init__(self) -> None:
        self.remembered: dict[str, set[str]] = {}  # account id → the sites their browser keeps data for
        self.browser = None
        self.browser_actions = FakeBrowser(self)
        self.said: list[str] = []
        self.photos: list = []
        self.replies: list[tuple] = []
        self.stopped = 0

    def runs_in(self, account, topic):
        return topic == getattr(self, "running_topic", 0)

    def waits(self, account):
        return []

    async def warm(self):
        self.warmed = getattr(self, "warmed", 0) + 1

    async def inbound(self, account, text, image=None, topic=0):
        self.said.append(text)
        self.photos.append(image)
        self.topics = [*getattr(self, "topics", []), topic]

    async def approval_reply(self, account, approval_id, decision, values=None, note="", always=False):
        self.replies.append((approval_id, decision, values, note))

    async def halt_all(self, why):
        self.halted = [*getattr(self, "halted", []), why]

    async def stop(self, account, quiet=False, topic=0):
        self.stopped += 1
        self.stopped_in = topic
        self.quiet = quiet


class FakeBrowser(actions.Browser):
    """What the person's browser keeps data for (the real one reads it from the browser)."""

    async def sites(self, account):
        return sorted(self.agent.remembered.get(account.id, set()))

    async def forget_site(self, account, site, via):
        from sha_local.tools import signins

        name = signins.site_name(site)
        known = name in self.agent.remembered.get(account.id, set())
        self.agent.remembered.get(account.id, set()).discard(name)
        return await super().forget_site(account, site, via) or known

    async def clear(self, account, via):
        self.agent.remembered.pop(account.id, None)
        await super().clear(account, via)


class Rig:
    """A channel, a fake gateway that signs certificates, and helpers to play a device."""

    def __init__(self, tmp_path) -> None:
        self.gw = new_key()
        self.instance = public_b64(new_key())
        self.frames: list = []
        self.accounts = Accounts(Vault(tmp_path / "data", os.urandom(32)))
        self.channel = Channel(
            self.accounts,
            tmp_path / "data" / "keys",
            self.send,
            "https://app.example",
            "wss://gw.example/v1/device",
            "Home",
        )
        self.agent = FakeAgent()
        self.channel.agent = self.agent

    async def send(self, frame) -> None:
        self.frames.append(frame)
        if isinstance(frame, CertRequest):
            cert = issue_cert(self.gw, frame.device, self.instance, frame.tag)
            asyncio.get_running_loop().call_soon(self.channel.on_cert, CertIssued(id=frame.id, cert=cert))

    def take(self, kind):
        found = [f for f in self.frames if isinstance(f, kind)]
        self.frames = [f for f in self.frames if not isinstance(f, kind)]
        return found

    async def pair(self, name="Ana", psk_override=None):
        acct = self.accounts.find(name) or self.accounts.create(name)
        code = "ABC-DEF"
        state = self.channel.new_pairing(code, acct)
        link = self.channel.pairing_link(code, state, acct, public_b64(self.gw))
        data = json.loads(c.b64url_d(link.split("#pair=")[1]))
        assert data["gw"] == "wss://gw.example/v1/device" and data["name"] == name and data["code"] == code
        await self.channel.on_pair(Pair(code=code, body={"t": "hello"}))
        bundle = self.take(Pair)[0].body
        keys = c.DeviceKeys.generate()
        psk = psk_override or c.b64url_d(data["psk"])
        msg, pk, kept = c.device_finish(bundle, c.b64url_d(data["fp"]), psk, keys)
        await self.channel.on_pair(Pair(code=code, body={"t": "finish", **msg}))
        reply = self.take(Pair)[0].body
        if reply["t"] != "ok":
            return reply, None
        c.device_check_computer(pk, c.b64d(reply["mac"]))
        ratchet = c.Ratchet.init_device(
            pk.sk, c.session_ad(keys.ik_pub, kept["ikc"]), kept["ekc"], keys.kem_seed, kept["kemc"]
        )
        return reply, PyDevice(self, acct, keys, ratchet, pk)


class PyDevice:
    def __init__(self, rig, acct, keys, ratchet, pk) -> None:
        self.rig, self.acct, self.keys, self.ratchet, self.pk = rig, acct, keys, ratchet, pk
        self.dev = c.b64e(keys.sig_pub)

    async def send(self, message: dict) -> None:
        await self.rig.channel.on_e2e(E2E(dev=self.dev, box=c.encrypt_json(self.ratchet, message)))
        await self.rig.channel.drained()

    def inbox(self) -> list[dict]:
        """What came for this device (another device's frames stay for it)."""
        mine = [f for f in self.rig.frames if isinstance(f, E2E) and f.dev == self.dev]
        self.rig.frames = [f for f in self.rig.frames if f not in mine]
        return [c.decrypt_json(self.ratchet, f.box) for f in mine]


async def test_pairing_then_messages_both_ways(tmp_path):
    rig = Rig(tmp_path)
    reply, phone = await rig.pair()
    cert = json.loads(reply["cert"])
    assert cert["device"] == phone.dev and cert["instance"] == rig.instance
    acct = rig.accounts.find("Ana")
    assert list(acct.devices) == [phone.dev] and acct.devices[phone.dev].name == "New device"
    await phone.send({"t": "hello", "name": "Ana's phone"})
    assert acct.devices[phone.dev].name == "Ana's phone"
    assert phone.inbox() == []  # no welcome message: the app says what sha is while there are no topics (SPEC §7.4)
    await phone.send({"t": "say", "text": "book a table", "cid": "c1"})
    assert rig.agent.said == ["book a table"]
    echo = phone.inbox()
    assert echo[0]["role"] == "me" and echo[0]["cid"] == "c1" and echo[0]["seq"] == 1
    await rig.channel.message(acct, "Which day?")
    assert phone.inbox()[0]["text"] == "Which day?"
    from sha_local import topics

    n = topics.new(acct)
    topics.WATCHERS.append(rig.channel.topic_changed)
    try:  # what works in a topic is the topic's own: its `topic` item carries it (SPEC §3.3)
        topics.update(acct, n, lambda e: {**e, "run": {"task": "t1", "by": "user", "since": 1, "waits": ""}})
        await asyncio.sleep(0)
    finally:
        topics.WATCHERS.remove(rig.channel.topic_changed)
    [item] = [m for m in phone.inbox() if m.get("t") == "topic"]
    assert item["run"] == {"task": "t1", "by": "user", "since": 1, "waits": ""}


JPEG = base64.b64encode(b"\xff\xd8\xff\xe0 a fictional receipt").decode()


async def test_a_photo_reaches_the_agent_and_every_device_and_a_fake_one_doesnt(tmp_path):
    rig = Rig(tmp_path)
    _, phone = await rig.pair()
    await phone.send({"t": "hello", "name": "P"})
    phone.inbox()
    await phone.send({"t": "say", "text": "", "cid": "c9", "image": {"mime": "image/jpeg", "b64": JPEG}})
    assert rig.agent.said == [""] and rig.agent.photos[0].b64 == JPEG
    (echo,) = phone.inbox()
    assert echo["role"] == "me" and echo["image"] == {"mime": "image/jpeg", "b64": JPEG}
    for bad in (
        {"mime": "image/jpeg", "b64": base64.b64encode(b"<svg onload=x>").decode()},  # not what it says
        {"mime": "image/svg+xml", "b64": JPEG},
        {"mime": "image/png", "b64": "not base64!"},
        {"mime": "image/jpeg", "b64": base64.b64encode(b"\xff\xd8\xff" + b"0" * 1_100_000).decode()},
    ):
        await phone.send({"t": "say", "text": "look", "image": bad})
        assert phone.inbox() == [{"t": "error", "code": "bad_image"}]
    assert len(rig.agent.said) == 1


async def test_a_wrong_pairing_secret_fails_and_closes_the_code(tmp_path):
    rig = Rig(tmp_path)
    reply, phone = await rig.pair(psk_override=b"\x00" * 32)
    assert reply == {"t": "error", "code": "proof"} and phone is None
    assert rig.accounts.find("Ana").devices == {}
    assert "ABC-DEF" not in rig.channel.pairings
    assert rig.take(CertRequest) == []  # no certificate was ever asked for


async def test_unknown_devices_and_bad_boxes_are_dropped_without_changing_state(tmp_path):
    rig = Rig(tmp_path)
    _, phone = await rig.pair()
    await phone.send({"t": "hello", "name": "P"})
    phone.inbox()
    stranger = public_b64(new_key())
    await rig.channel.on_e2e(E2E(dev=stranger, box=c.b64e(b"x" * 2000)))
    acct = rig.accounts.find("Ana")
    before = json.dumps(acct.devices[phone.dev].ratchet, sort_keys=True)
    box = bytearray(phone.ratchet.encrypt(b'{"t":"say","text":"x"}'))
    box[-1] ^= 1
    await rig.channel.on_e2e(E2E(dev=phone.dev, box=c.b64e(bytes(box))))
    assert json.dumps(acct.devices[phone.dev].ratchet, sort_keys=True) == before
    assert rig.agent.said == []


async def test_sync_and_history(tmp_path):
    rig = Rig(tmp_path)
    _, phone = await rig.pair()
    await phone.send({"t": "hello", "name": "P"})
    acct = rig.accounts.find("Ana")
    for i in range(5):
        await rig.channel.message(acct, f"m{i}")
    phone.inbox()
    await phone.send({"t": "sync_request", "after": 3})
    sync = phone.inbox()[0]
    assert sync["t"] == "sync" and [x["seq"] for x in sync["items"]] == [4, 5] and sync["last"] == 5
    assert "working" not in sync  # the topics' own run state says it (SPEC §3.3)
    await phone.send({"t": "history_request", "before": 4, "limit": 2})
    assert [x["seq"] for x in phone.inbox()[0]["items"]] == [2, 3]
    await phone.send({"t": "sync_request", "after": 0, "days": 0})
    assert phone.inbox()[0]["items"] == []  # this device keeps no cache


async def test_approval_cards_and_replies(tmp_path):
    rig = Rig(tmp_path)
    _, phone = await rig.pair()
    await phone.send({"t": "hello", "name": "P"})
    phone.inbox()
    acct = rig.accounts.find("Ana")
    await rig.channel.card(
        acct, {"t": "approval", "id": "abcd1234", "kind": "action", "title": "Fill in?", "fields": [], "buttons": []}
    )
    assert phone.inbox()[0]["t"] == "approval"
    await phone.send({"t": "approval_reply", "id": "abcd1234", "decision": "approve", "values": ["x"]})
    await phone.send({"t": "approval_reply", "id": "abcd1234", "decision": "hack"})  # unknown decisions are ignored
    assert rig.agent.replies == [("abcd1234", "approve", ["x"], "")]
    await phone.send({"t": "stop"})  # Stop with no topic: what runs
    assert rig.agent.stopped == 1
    await phone.send({"t": "nonsense"})
    assert phone.inbox()[-1] == {"t": "error", "code": "unknown_type"}


async def test_offline_devices_get_a_sealed_push_without_content(tmp_path):
    rig = Rig(tmp_path)
    _, phone = await rig.pair()
    sub_key = ec.generate_private_key(ec.SECP256R1())
    point = sub_key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    auth = b"\x05" * 16
    b64u = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()  # noqa: E731
    sub = {"endpoint": "https://fcm.googleapis.com/fcm/send/abc", "keys": {"p256dh": b64u(point), "auth": b64u(auth)}}
    await phone.send({"t": "hello", "name": "P", "push": sub})
    phone.inbox()
    await rig.channel.on_device_status(DeviceStatus(dev=phone.dev, online=False))
    acct = rig.accounts.find("Ana")
    await rig.channel.message(acct, "Booked: ref FX7Q2")
    assert rig.take(E2E) == []
    (push,) = rig.take(Push)
    assert push.endpoint == sub["endpoint"]
    plain = http_ece.decrypt(base64.b64decode(push.body), private_key=sub_key, auth_secret=auth, version="aes128gcm")
    payload = c.push_open(phone.pk.push_key, json.loads(plain))
    assert payload == {"seq": acct.seq}  # no text unless push_preview is on
    assert b"FX7Q2" not in plain


async def test_a_bad_push_subscription_is_ignored(tmp_path):
    rig = Rig(tmp_path)
    _, phone = await rig.pair()
    await phone.send({"t": "hello", "name": "P", "push": {"endpoint": "http://169.254.169.254/x", "keys": {}}})
    assert rig.accounts.find("Ana").devices[phone.dev].push is None


async def test_revoking_another_device(tmp_path):
    rig = Rig(tmp_path)
    _, phone = await rig.pair()
    await phone.send({"t": "hello", "name": "Phone"})
    phone.inbox()
    _, laptop = await rig.pair()
    phone.inbox()  # the "new device paired" pop-up
    await laptop.send({"t": "hello", "name": "Laptop"})
    laptop.inbox()
    rig.take(E2E)
    await phone.send({"t": "revoke_device", "device": laptop.dev})
    acct = rig.accounts.find("Ana")
    assert list(acct.devices) == [phone.dev]
    from sha_local.protocol import Revoke

    assert rig.take(Revoke) == [Revoke(dev=laptop.dev)]
    await laptop.send({"t": "say", "text": "still here?"})
    assert rig.agent.said == []  # its frames are dropped now


async def test_settings_show_and_forget_what_the_browser_remembers(tmp_path):
    """Settings → Your browser (SPEC §7.4): the sites, Forget one, Clear browser data."""
    from sha_local.tools import signins

    rig = Rig(tmp_path)
    _, phone = await rig.pair()
    await phone.send({"t": "hello", "name": "P"})
    phone.inbox()
    acct = rig.accounts.find("Ana")
    rig.agent.remembered[acct.id] = {"waitrose.com", "news.example"}
    await phone.send({"t": "browser_request"})
    assert phone.inbox() == [
        {
            "t": "browser",
            "sites": [{"site": "news.example"}, {"site": "waitrose.com"}],
        }
    ]
    await phone.send({"t": "browser_forget", "site": "waitrose.com"})
    left = [{"site": "news.example"}]
    assert phone.inbox()[0]["sites"] == left
    await phone.send({"t": "browser_forget", "site": 5})  # malformed: nothing forgotten
    assert phone.inbox()[0]["sites"] == left
    await phone.send({"t": "browser_clear"})
    assert phone.inbox() == [{"t": "browser", "sites": []}]
    assert not (acct.dir / signins.FILE).exists()


class FakeModelServer:
    """The model server in router mode: its /models listing names the presets of models.ini, each with its status;
    /models/load loads one (`loads` says how: "ok", "fail" or "hang"), /models/unload stops one."""

    url = "http://llm/v1"
    urls = (url,)

    def __init__(self, ids, loads=None) -> None:
        self.where: dict[str, str] = {}
        self.ids, self.model, self.client = ids, "bonsai-2-9b-ptq1", self
        self.preset: str | None = None
        self.lock = asyncio.Lock()
        self.loads = loads or {}
        self.state = {i: {"value": "loaded" if i == "bonsai-2-9b-ptq1" else "unloaded"} for i in ids}
        self.calls: list[tuple[str, str]] = []

    @property
    def served(self) -> str:
        return self.preset or self.model

    async def context_tokens(self, cap: int) -> int:  # the preset's own `c` (`sha install`)
        return min(cap, 131072 if self.served.endswith("-128k") else 65536)

    async def get(self, url, timeout=None):
        import httpx

        return httpx.Response(200, json={"data": [{"id": i, "status": self.state[i]} for i in self.ids]})

    async def post(self, url, json=None, timeout=None):
        import httpx

        name, action = json["model"], url.rsplit("/", 1)[-1]
        self.calls.append((action, name))
        if name not in self.state:
            return httpx.Response(404, json={"error": {"message": "File Not Found"}})
        if action == "unload":
            self.state[name] = {"value": "unloaded"}
            return httpx.Response(200, json={"success": True})
        for other in self.state:  # --models-max 1
            self.state[other] = {"value": "unloaded"}
        how = self.loads.get(name, "ok")
        self.state[name] = {
            "ok": {"value": "loaded"},
            "fail": {"value": "unloaded", "failed": True, "exit_code": 1},
            "hang": {"value": "loading"},
        }[how]
        return httpx.Response(200, json={"success": True})


async def test_settings_show_the_households_model(tmp_path):
    """Settings → Model (SPEC §3.2): the one model and why; one not offered is refused, and a saved choice that's
    gone falls back to the default."""
    from sha_local import models
    from sha_local.models import FILE, ModelChoice

    rig = Rig(tmp_path)
    llm = FakeModelServer(["bonsai-2-9b-ptq1"])
    rig.channel.models = ModelChoice(rig.accounts.vault, tmp_path / "data", llm, "bonsai-2-9b-ptq1")
    _, phone = await rig.pair()
    await phone.send({"t": "hello", "name": "P"})
    phone.inbox()
    await phone.send({"t": "model_request"})
    listing = phone.inbox()[0]
    assert listing["current"] == "bonsai-2-9b-ptq1"
    assert listing["choices"] == [
        # listed, but the model server doesn't offer it (not this computer's preset): the app can't choose it
        {
            "id": "qwen4-35b",
            "name": "Qwen4-35B-A3B-UD-IQ2_XXS",
            "note": models.MODELS["qwen4-35b"].note,
            "ready": False,
            "size": 24_296_065_568,
            "fits": True,
            "fit": "fits",
        },
        {
            "id": "bonsai-2.5-27b-ptq1",
            "name": "Ternary-Bonsai-2.5-27B-PTQ1_0",
            "note": "Best for very long tasks and coding; most people won't need it. Needs 12 GB of video memory and is"
            " a bit slow there; fast with 16 GB.",
            "ready": False,
            "size": 6_924_980_704,
            "fits": True,
            "fit": "fits",
        },
        {
            "id": "bonsai-2-9b-ptq1",
            "name": "Ternary-Bonsai-2-9B-PTQ1_0",
            "note": "Good all-round model that fits almost any computer. sha is built around it. Fast on strong"
            " hardware.",
            "ready": True,
            "size": 2_621_716_640,
            "fits": True,
            "fit": "fits",
        },
    ]
    await phone.send({"t": "model_set", "model": "bonsai-2.5-27b-ptq1"})
    assert phone.inbox() == [{"t": "error", "code": "bad_model"}]
    await phone.send({"t": "model_set", "model": "qwen3.6-35b-8gb"})  # removed (2026-12-08)
    assert phone.inbox() == [{"t": "error", "code": "bad_model"}]
    await phone.send({"t": "model_set", "model": "qwen3-vl-2b"})  # removed (2026-12-02)
    assert phone.inbox() == [{"t": "error", "code": "bad_model"}]
    await phone.send({"t": "model_set", "model": "qwen3.5-9b"})  # removed (2026-12-01)
    assert phone.inbox() == [{"t": "error", "code": "bad_model"}]
    await phone.send({"t": "model_set", "model": "bonsai-2-9b-ptq1"})  # the one in use: nothing to try
    await asyncio.sleep(0)
    assert phone.inbox()[0]["current"] == "bonsai-2-9b-ptq1" and "load" not in phone.inbox()
    rig.accounts.vault.write_json(tmp_path / "data" / FILE, {"model": "gemma-4-12b"})  # chosen before the removal
    again = ModelChoice(rig.accounts.vault, tmp_path / "data", FakeModelServer([]), "bonsai-2-9b-ptq1")
    assert again.current == "bonsai-2-9b-ptq1"
    for gone in ("qwen3.6-35b", "qwen3.6-35b-8gb", "qwen3.6-35b-12gb"):  # removed (2026-12-08): the 4B, kept
        rig.accounts.vault.write_json(tmp_path / "data" / FILE, {"model": gone, "context": "128k"})
        again = ModelChoice(rig.accounts.vault, tmp_path / "data", FakeModelServer([]), "bonsai-2.5-27b-ptq1")
        assert (again.current, again.context) == ("bonsai-2-9b-ptq1", "128k")


async def test_the_context_is_the_households_and_changes_only_when_nothing_runs(tmp_path, monkeypatch):
    """SPEC §3.2: Settings → Model → Context, 64k or 128k for every request. A change waits until no task runs
    ("Changes when sha is idle" on every device), then the model server starts the model's preset at that context;
    the window is the one the server gives. Kept across a restart; one that doesn't load leaves the one before."""
    from sha_local import models
    from sha_local.models import FILE, ModelChoice

    monkeypatch.setattr(models, "LOAD_POLL", 0.001)
    monkeypatch.setattr(models, "IDLE_POLL", 0.001)
    rig = Rig(tmp_path)
    llm = FakeModelServer([*models.MODELS, *(f"{m}-128k" for m in models.MODELS)])
    choice = ModelChoice(rig.accounts.vault, tmp_path / "data", llm, "bonsai-2-9b-ptq1")
    rig.channel.models = choice
    running = [True]
    choice.busy = lambda: running[0]
    _, ana = await rig.pair("Ana")
    await ana.send({"t": "hello", "name": "A"})
    ana.inbox()
    await ana.send({"t": "model_request"})
    assert ana.inbox()[0]["context"] == {"value": "64k", "tokens": 65536}
    assert [c["id"] for c in (await choice.listing())["choices"]] == list(models.MODELS)  # no 128k ones among them

    await ana.send({"t": "model_context", "context": "128k"})  # a task runs: it waits
    assert ana.inbox()[-1]["context"] == {"value": "64k", "tokens": 65536, "want": "128k"}
    await asyncio.sleep(0.02)
    assert not llm.calls and llm.served == "bonsai-2-9b-ptq1"
    running[0] = False  # nothing runs: the model server starts the 128k preset
    for _ in range(200):
        if choice.context == "128k" and ana.inbox():
            break
        await asyncio.sleep(0.005)
    assert llm.calls == [("load", "bonsai-2-9b-ptq1-128k")] and llm.served == "bonsai-2-9b-ptq1-128k"
    assert llm.model == "bonsai-2-9b-ptq1"  # the model's own prompt and records
    assert (await choice.listing())["context"] == {"value": "128k", "tokens": 131072}
    assert rig.accounts.vault.read_json(tmp_path / "data" / FILE, None) == {
        "model": "bonsai-2-9b-ptq1",
        "context": "128k",
    }
    await ana.send({"t": "model_context", "context": "256k"})
    assert ana.inbox() == [{"t": "error", "code": "bad_context"}]

    llm.loads["qwen4-35b-128k"] = "ok"  # a model chosen now loads at the household's context
    assert await choice.trial("qwen4-35b") == "loaded" and llm.calls[-1] == ("load", "qwen4-35b-128k")
    restarted = ModelChoice(rig.accounts.vault, tmp_path / "data", llm, "bonsai-2-9b-ptq1")
    await restarted.start()  # the server starts the default at 64k; the household's comes back
    assert restarted.context == "128k" and llm.calls[-1] == ("load", "qwen4-35b-128k")

    llm.loads["qwen4-35b"] = "fail"  # one that doesn't load: back on the one before
    restarted.busy = lambda: False
    assert restarted.choose_context("64k") and await restarted.change_context() is False
    assert restarted.context == "128k" and llm.served == "qwen4-35b-128k" and restarted.want is None
    assert llm.calls[-2:] == [("unload", "qwen4-35b"), ("load", "qwen4-35b-128k")]


async def until_tried(choice) -> None:
    for _ in range(400):
        if not choice.trying:
            break
        await asyncio.sleep(0.005)
    await asyncio.sleep(0)


async def test_a_model_is_tried_and_saved_only_once_it_loads(tmp_path, monkeypatch):
    """SPEC §3.2.23-27: the household hears "Trying…" (`load` loading), the new model is the
    household's only once the model server says it loaded; one that fails or never loads leaves the one before,
    loaded again, and the choice isn't saved; Cancel goes back too."""
    from sha_local import models
    from sha_local.models import FILE, ModelChoice

    monkeypatch.setattr(models, "LOAD_POLL", 0.001)
    rig = Rig(tmp_path)
    llm = FakeModelServer(list(models.MODELS), {"qwen4-35b": "fail", "bonsai-2.5-27b-ptq1": "hang"})
    choice = ModelChoice(rig.accounts.vault, tmp_path / "data", llm, "bonsai-2-9b-ptq1")
    rig.channel.models = choice
    _, ana = await rig.pair("Ana")
    await ana.send({"t": "hello", "name": "A"})
    ana.inbox()
    saved = tmp_path / "data" / FILE

    await ana.send({"t": "model_set", "model": "qwen4-35b"})  # its process ends: back on the one before
    trying = ana.inbox()
    assert trying[0]["load"] == {"model": "qwen4-35b", "state": "loading"}
    assert trying[0]["current"] == "bonsai-2-9b-ptq1"
    await until_tried(choice)
    done = ana.inbox()[-1]
    assert done["current"] == "bonsai-2-9b-ptq1" and choice.current == "bonsai-2-9b-ptq1" and not saved.exists()
    assert done["load"] == {"model": "qwen4-35b", "back": "bonsai-2-9b-ptq1", "state": "failed"}
    assert llm.calls[-2:] == [("unload", "qwen4-35b"), ("load", "bonsai-2-9b-ptq1")]
    assert llm.state["bonsai-2-9b-ptq1"]["value"] == "loaded"
    await ana.send({"t": "model_request"})  # a device asking later hears it too
    assert ana.inbox()[0]["load"]["state"] == "failed"

    monkeypatch.setattr(models, "LOAD_TIMEOUT", 0.05)  # still loading after the timeout: the same
    await ana.send({"t": "model_set", "model": "bonsai-2.5-27b-ptq1"})
    await until_tried(choice)
    done = ana.inbox()[-1]
    assert done["load"] == {"model": "bonsai-2.5-27b-ptq1", "back": "bonsai-2-9b-ptq1", "state": "failed"}
    assert choice.current == "bonsai-2-9b-ptq1" and not saved.exists()

    monkeypatch.setattr(models, "LOAD_TIMEOUT", 60)  # Cancel while it loads: back, nothing said
    await ana.send({"t": "model_set", "model": "bonsai-2.5-27b-ptq1"})
    assert choice.trying == "bonsai-2.5-27b-ptq1"
    ana.inbox()
    await ana.send({"t": "model_set_cancel"})
    await until_tried(choice)
    done = ana.inbox()[-1]
    assert "load" not in done and done["current"] == "bonsai-2-9b-ptq1" and not saved.exists()
    assert llm.calls[-2:] == [("unload", "bonsai-2.5-27b-ptq1"), ("load", "bonsai-2-9b-ptq1")]

    llm.loads["qwen4-35b"] = "ok"  # it loads: now the household's, saved, audited
    await ana.send({"t": "model_set", "model": "qwen4-35b"})
    await until_tried(choice)
    done = ana.inbox()[-1]
    assert done["current"] == "qwen4-35b" and "load" not in done and choice.current == "qwen4-35b"
    assert rig.accounts.vault.read_json(saved, None) == {"model": "qwen4-35b", "context": "64k"}
    audit = [json.loads(x) for x in rig.accounts.vault.records(ana.acct.dir / "audit.jsonl")]
    assert [a.get("model_set") for a in audit if "model_set" in a] == ["qwen4-35b"]


async def test_a_trial_waits_for_the_task_holding_the_model(tmp_path, monkeypatch):
    """No request swaps the model during a trial: it waits for the model (a task's turn), and Cancel then just
    drops it."""
    from sha_local import models
    from sha_local.models import ModelChoice

    monkeypatch.setattr(models, "LOAD_POLL", 0.001)
    llm = FakeModelServer(list(models.MODELS))
    choice = ModelChoice(Rig(tmp_path).accounts.vault, tmp_path / "data", llm, "bonsai-2-9b-ptq1")
    await llm.lock.acquire()  # a task holds the model
    trial = asyncio.create_task(choice.trial("qwen4-35b"))
    await asyncio.sleep(0.01)
    assert choice.trying == "qwen4-35b" and llm.calls == [] and await choice.trial("bonsai-2.5-27b-ptq1") == "busy"
    await choice.cancel()
    assert await trial == "cancelled" and choice.current == "bonsai-2-9b-ptq1" and llm.calls == []
    llm.lock.release()


async def test_a_saved_choice_that_cannot_load_goes_back_to_the_default_once(tmp_path, monkeypatch):
    """An older sha saved a choice that can't load here: at start it's tried once, then the default, the choice
    forgotten (so no loop) and the household told when it asks."""
    from sha_local import models
    from sha_local.models import FILE, ModelChoice

    monkeypatch.setattr(models, "LOAD_POLL", 0.001)
    vault = Rig(tmp_path).accounts.vault
    saved = tmp_path / "data" / FILE
    saved.parent.mkdir(exist_ok=True)
    vault.write_json(saved, {"model": "qwen4-35b"})
    llm = FakeModelServer(list(models.MODELS), {"qwen4-35b": "fail"})
    choice = ModelChoice(vault, tmp_path / "data", llm, "bonsai-2-9b-ptq1")
    assert choice.current == "qwen4-35b"
    await choice.start()
    assert choice.current == "bonsai-2-9b-ptq1" and not saved.exists()
    assert llm.calls == [("load", "qwen4-35b"), ("unload", "qwen4-35b"), ("load", "bonsai-2-9b-ptq1")]
    listing = await choice.listing()
    assert listing["load"] == {"model": "qwen4-35b", "back": "bonsai-2-9b-ptq1", "state": "failed"}
    llm.calls.clear()
    again = ModelChoice(vault, tmp_path / "data", llm, "bonsai-2-9b-ptq1")  # the next start: the default, loaded
    await again.start()
    assert again.current == "bonsai-2-9b-ptq1" and llm.calls == [("load", "bonsai-2-9b-ptq1")]
    vault.write_json(saved, {"model": "bonsai-2.5-27b-ptq1"})  # one that loads stays, as saved
    ok = ModelChoice(vault, tmp_path / "data", llm, "bonsai-2-9b-ptq1")
    await ok.start()
    assert ok.current == "bonsai-2.5-27b-ptq1" and saved.exists()


async def test_a_download_from_settings_reaches_the_household_and_switches_nobody(tmp_path, monkeypatch):
    """Settings → Model → Download (SPEC §3.2): anyone may start one, audited; its progress and its end go to every
    connected device of everyone; once its files are checked the model is ready, and the model in use stays."""
    import hashlib

    import httpx

    from sha_local import downloads, models
    from sha_local.models import ModelChoice

    def content(name):
        return (name.encode() * 100)[:1000]

    for name in models.FILE_SIZE:
        monkeypatch.setitem(models.FILE_SIZE, name, 1000)
        monkeypatch.setitem(models.FILE_SHA256, name, hashlib.sha256(content(name)).hexdigest())
    monkeypatch.setattr(downloads, "CHUNK", 100)
    urls = {u: n for fs in models.MODEL_FILES.values() for n, u in fs.items()}
    transport = httpx.MockTransport(lambda r: httpx.Response(200, content=content(urls[str(r.url)])))
    folder = tmp_path / "models"
    folder.mkdir()
    for name in models.MODEL_FILES["bonsai-2-9b-ptq1"]:  # the household's, here and checked
        (folder / name).write_bytes(content(name))
        models.write_stamp(folder / name)

    rig = Rig(tmp_path)
    llm = FakeModelServer(list(models.MODELS))  # the server lists every preset this machine runs
    choice = ModelChoice(rig.accounts.vault, tmp_path / "data", llm, "bonsai-2-9b-ptq1", folder, (16303, 125))
    choice.downloads = downloads.Downloads(
        rig.accounts.vault, tmp_path / "data", folder, rig.channel.download_progress, transport
    )
    rig.channel.models = choice
    _, ana = await rig.pair("Ana")
    await ana.send({"t": "hello", "name": "A"})
    ana.inbox()
    _, ben = await rig.pair("Ben")
    await ben.send({"t": "hello", "name": "B"})
    ana.inbox(), ben.inbox()

    await ana.send({"t": "model_request"})
    ready = {c["id"]: c["ready"] for c in ana.inbox()[0]["choices"]}
    assert ready == {  # listed, no files
        "qwen4-35b": False,
        "bonsai-2.5-27b-ptq1": False,
        "bonsai-2-9b-ptq1": True,
    }
    await ana.send({"t": "model_set", "model": "qwen4-35b"})
    assert ana.inbox() == [{"t": "error", "code": "bad_model"}]

    await ana.send({"t": "model_download", "model": "qwen4-35b"})
    while choice.downloads.running():
        await asyncio.sleep(0.005)
    await asyncio.sleep(0)
    frames = ana.inbox()
    seen = ben.inbox()
    assert [f["t"] for f in frames] == ["model"] * len(frames) and len(seen) == len(frames)  # both heard it all
    assert seen[0]["download"]["model"] == "qwen4-35b" and seen[0]["download"]["total"] == 3000  # three files
    assert "download" not in seen[-1] and {c["id"]: c["ready"] for c in seen[-1]["choices"]}["qwen4-35b"]
    assert (
        all(f["current"] == "bonsai-2-9b-ptq1" for f in seen) and choice.current == "bonsai-2-9b-ptq1"
    )  # nobody switched
    audit = [json.loads(x) for x in rig.accounts.vault.records(ana.acct.dir / "audit.jsonl")]
    assert {"model_download": "qwen4-35b", "via": "settings"} in [{k: a[k] for k in a if k != "ts"} for a in audit]

    await ben.send({"t": "model_set", "model": "qwen4-35b"})  # now anyone may choose it, and everyone hears
    while choice.trying:
        await asyncio.sleep(0.005)
    await asyncio.sleep(0)
    assert ben.inbox()[-1]["current"] == "qwen4-35b" and ana.inbox()[-1]["current"] == "qwen4-35b"

    choice.machine = (4096, 5)  # too small for any: each may still be downloaded and tried
    await ana.send({"t": "model_download", "model": "bonsai-2.5-27b-ptq1"})
    while choice.downloads.running():
        await asyncio.sleep(0.005)
    await asyncio.sleep(0)
    fits = {c["id"]: (c["fit"], c["fits"]) for c in ana.inbox()[-1]["choices"]}
    assert set(fits.values()) == {("wont_fit", True)}  # older apps show Download all the same
    ben.inbox()
    await ana.send({"t": "model_download_cancel"})  # nothing running: just the listing
    assert ana.inbox()[0]["t"] == "model" and ben.inbox()[0]["t"] == "model"


async def test_security_lists_cards_by_use_and_trusts_and_settings_forget_memories(tmp_path):
    """SPEC §5.7 and §5.4: set only by the person, from Security and Settings."""
    from sha_local.tools import memory, trust

    rig = Rig(tmp_path)
    _, phone = await rig.pair()
    await phone.send({"t": "hello", "name": "P"})
    phone.inbox()
    acct = rig.accounts.find("Ana")

    async def pushed():  # a change reaches every device by itself (trust.WATCHERS, as service.py wires it)
        await asyncio.gather(*rig.channel._tasks)
        return phone.inbox()

    for _ in range(2):
        trust.seen(acct, [("chat:whatsapp.com:Natalia", "message")])
    trust.seen(acct, [("site:waitrose.com", "read")])
    await phone.send({"t": "security_request"})
    [listing] = phone.inbox()
    assert [(e["name"], e["how"], e["count"], e["level"]) for e in listing["items"]] == [
        ("Natalia", "whatsapp.com", 2, "ask"),  # all asking: the most asked first
        ("waitrose.com", "site", 1, "ask"),
    ]
    trust.WATCHERS.append(rig.channel.security_changed)
    await phone.send({"t": "security_set", "dest": "site:waitrose.com", "level": "read"})
    [got] = await pushed()
    assert [e["name"] for e in got["items"]] == ["waitrose.com", "Natalia"]  # trusted on top
    trust.seen(acct, [("site:waitrose.com", "read")])  # a card came up: the open pane follows
    [got] = await pushed()
    assert got["items"][0]["count"] == 2
    await phone.send({"t": "security_set", "dest": "site:never.example", "level": "read"})
    assert phone.inbox()[0] == {"t": "error", "code": "bad_value"}  # only where a card went, then the list again
    await phone.send({"t": "security_set", "dest": "chat:whatsapp.com:Natalia", "level": "write"})
    assert phone.inbox()[0] == {"t": "error", "code": "bad_value"}  # a person has no "write"
    await phone.send({"t": "browser_clear"})
    phone.inbox()
    assert trust.level(acct, "site:waitrose.com") == "read"  # the browser's data isn't Security's
    trust.seen(acct, [("email:natalia@x.com", "message")])
    await pushed()
    await phone.send({"t": "security_link", "dest": "email:natalia@x.com", "to": "chat:whatsapp.com:Natalia"})
    natalia = next(e for e in (await pushed())[-1]["items"] if e["name"] == "Natalia")
    assert natalia["how"] == "whatsapp.com, email" and natalia["count"] == 3
    await phone.send({"t": "security_link", "dest": "email:natalia@x.com", "to": ""})  # undone
    assert len((await pushed())[-1]["items"]) == 3
    trust.WATCHERS.remove(rig.channel.security_changed)

    keep, drop = memory.add_fact(acct, "Prefers window seats"), memory.add_fact(acct, "Lives in Leeds")
    await phone.send({"t": "memory_forget", "id": drop["id"]})
    assert phone.inbox() == [
        {
            "t": "memories",
            "items": [{"id": keep["id"], "text": "Prefers window seats"}],
            "topics": [],
            "rules": "",
            "wakeups": "",
        }
    ]


@pytest.mark.parametrize(
    "bad", [{"t": "say", "text": 5}, {"t": "say", "text": "  "}, {"t": "sync_request", "after": -1}]
)
async def test_malformed_messages_do_nothing_harmful(tmp_path, bad):
    rig = Rig(tmp_path)
    _, phone = await rig.pair()
    await phone.send({"t": "hello", "name": "P"})
    phone.inbox()
    await phone.send(bad)
    assert rig.agent.said == []


async def test_a_corrupted_ratchet_state_drops_messages_but_keeps_the_channel_alive(tmp_path):
    rig = Rig(tmp_path)
    _, phone = await rig.pair()
    await phone.send({"t": "hello", "name": "P"})
    phone.inbox()
    acct = rig.accounts.find("Ana")
    acct.devices[phone.dev].ratchet = {"v": 1, "rk": "not base64!"}
    await phone.send({"t": "say", "text": "hello?"})  # must not raise into the tunnel loop
    await rig.channel.message(acct, "still alive")
    assert rig.agent.said == []


async def test_a_new_device_certificate_names_its_pairing_code(tmp_path):
    """The gateway signs only for a device that joined this computer's code (SPEC §6.4)."""
    rig = Rig(tmp_path)
    await rig.pair()
    requests = rig.take(CertRequest)
    assert len(requests) == 1 and requests[0].code == "ABC-DEF"


def test_short_fingerprint_is_what_people_compare():
    fp = bytes(range(32))
    short = c.short_fingerprint(fp)
    assert len(short) == 19 and short.count(" ") == 3 and short.replace(" ", "").isalnum()
    assert short == "AAAQ EAYE AUDA OCAJ"


def test_a_reply_never_outgrows_a_message():
    """Seen 2026-11-22: a sync with many card screenshots was over the 2 MB limit, so a device couldn't sync."""
    from sha_local.e2e.channel import fit

    shot = {"mime": "image/jpeg", "b64": "A" * 300_000}
    items = [{"seq": i, "t": "approval", "title": f"card {i}", "image": shot} for i in range(1, 11)]
    out = fit(items, budget=1_000_000)
    assert [it["seq"] for it in out] == list(range(1, 11))  # every item kept…
    assert [("image" in it) for it in out] == [False] * 7 + [True] * 3  # …the oldest without their pictures
    assert len(json.dumps(out)) <= 1_000_000
    big = [{"seq": i, "t": "msg", "text": "x" * 400_000} for i in range(1, 6)]
    assert [it["seq"] for it in fit(big, budget=1_000_000)] == [4, 5]  # text alone too big: oldest dropped
    assert fit(items[:2]) == items[:2]  # small replies are untouched


async def test_settings_show_and_disconnect_the_persons_email(tmp_path, monkeypatch):
    """Settings → Connections (SPEC §7.4): the addresses only, never a token; Disconnect revokes one."""
    revoked = []

    async def revoke(account, email=""):
        revoked.append(email)
        gapi._save(account, [c for c in gapi.connections(account) if c["email"] != email])
        return True

    monkeypatch.setattr(gapi, "disconnect", revoke)
    rig = Rig(tmp_path)
    _, phone = await rig.pair()
    await phone.send({"t": "hello", "name": "P"})
    phone.inbox()
    acct = rig.accounts.find("Ana")
    await phone.send({"t": "connections_request"})
    assert phone.inbox() == [{"t": "connections", "email": "", "emails": [], "accounts": []}]
    acct.vault.write_json(acct.dir / "mail.json", {"connections": []})
    gapi.add_connection(acct, "gmail", "ana@example.com", "rt", list(gapi.SCOPES))
    gapi.add_connection(acct, "gmail", "ana.work@example.com", "rt2", list(gapi.SCOPES))
    await phone.send({"t": "connections_request"})
    both = ["ana@example.com", "ana.work@example.com"]
    assert phone.inbox() == [
        {
            "t": "connections",
            "email": "ana@example.com",
            "emails": both,
            "accounts": [{"email": e, "services": ["gmail", "calendar", "drive"]} for e in both],  # what each was given
        }
    ]
    assert b"rt2" not in (acct.dir / "mail.json").read_bytes()
    await phone.send({"t": "email_disconnect", "email": "ana.work@example.com"})
    assert phone.inbox() == [
        {
            "t": "connections",
            "email": "ana@example.com",
            "emails": ["ana@example.com"],
            "accounts": [{"email": "ana@example.com", "services": ["gmail", "calendar", "drive"]}],
        }
    ]
    assert revoked == ["ana.work@example.com"]
    await phone.send({"t": "email_disconnect"})  # no address: nothing goes, never every account
    assert phone.inbox() == [
        {
            "t": "connections",
            "email": "ana@example.com",
            "emails": ["ana@example.com"],
            "accounts": [{"email": "ana@example.com", "services": ["gmail", "calendar", "drive"]}],
        }
    ]
    assert revoked == ["ana.work@example.com"]


async def test_a_message_goes_to_the_open_topic_or_starts_a_new_one(tmp_path):
    """Routing (SPEC §4.1): the topic open in the app gets the message; with every topic collapsed (no topic, or
    one that doesn't exist), a new topic starts. The echo carries its topic."""
    from sha_local import topics

    rig = Rig(tmp_path)
    _, phone = await rig.pair()
    acct = rig.accounts.find("Ana")
    await phone.send({"t": "say", "text": "first", "cid": "a"})
    seen = phone.inbox()  # what the phone was sent (taken: each call returns only what's new)
    echo = next(m for m in seen if m.get("t") == "msg" and m.get("cid") == "a")
    first = echo["topic"]
    assert topics.get(acct, first) is not None
    await phone.send({"t": "say", "text": "more", "cid": "b", "topic": first})
    await phone.send({"t": "say", "text": "other", "cid": "c"})
    await phone.send({"t": "say", "text": "stray", "cid": "d", "topic": 999})
    seen += phone.inbox()
    got = {m["cid"]: m["topic"] for m in seen if m.get("t") == "msg" and m.get("cid")}
    assert got["b"] == first and got["c"] not in (first, got["d"]) and got["d"] != first
    assert rig.agent.topics == [first, first, got["c"], got["d"]]


async def test_items_published_while_a_run_works_belong_to_its_topic(tmp_path):
    """Every chat item carries the topic it happened in (SPEC §4.1); a topic change reaches the app as a `topic`
    item."""
    from sha_local import topics

    rig = Rig(tmp_path)
    _, phone = await rig.pair()
    acct = rig.accounts.find("Ana")
    await phone.send({"t": "sync_request", "after": 0})  # the phone is online
    phone.inbox()
    n = topics.new(acct)
    token = topics.TOPIC.set(n)
    try:
        await rig.channel.message(acct, "hello")
        await rig.channel.act(acct, "Searched the web")
    finally:
        topics.TOPIC.reset(token)
    shown = [m for m in phone.inbox() if m.get("t") in ("msg", "act")]
    assert len(shown) == 2 and all(m["topic"] == n for m in shown)
    await rig.channel.publish(acct, {"t": "topic", **topics.for_app(topics.set_title(acct, n, "Dinner"))})
    last = phone.inbox()[-1]
    assert last["t"] == "topic" and last["title"] == "Dinner" and last["topic"] == n


async def test_a_runs_record_item_comes_again_at_its_end_with_its_numbers(tmp_path):
    """SPEC §7.4.37: the `steps` item at a run's start, and again at its end with its steps and calls, kept for a
    device that syncs later."""
    rig = Rig(tmp_path)
    _, phone = await rig.pair()
    acct = rig.accounts.find("Ana")
    await phone.send({"t": "sync_request", "after": 0})
    phone.inbox()
    await rig.channel.steps(acct, check=True)
    await rig.channel.steps(acct, counts=(4, 7))
    start, end = [m for m in phone.inbox() if m.get("t") == "steps"]
    assert start["check"] is True and "steps" not in start and "calls" not in start
    assert end["steps"] == 4 and end["calls"] == 7 and end["task"] == start["task"]
    assert [i.get("steps") for i in acct.items() if i["t"] == "steps"] == [None, 4]


async def test_one_persons_slow_message_doesnt_hold_up_anothers(tmp_path, monkeypatch):
    """Device messages are handled off the gateway's frame loop, in order for each person (SPEC §6.5): seen, a card
    answered while a background check stopped held up everyone's messages for up to 10 seconds."""
    import asyncio

    from sha_local.e2e import channel as ch

    rig = Rig(tmp_path)
    _, ana = await rig.pair("Ana")
    _, bo = await rig.pair("Bo")
    release, order = asyncio.Event(), []

    async def slow(self, r):
        order.append("slow")
        await release.wait()

    async def quick(self, r):
        order.append(f"quick:{r.account.name}")

    monkeypatch.setitem(ch.HANDLERS, "slow", slow)
    monkeypatch.setitem(ch.HANDLERS, "quick", quick)
    await rig.channel.on_e2e(E2E(dev=ana.dev, box=c.encrypt_json(ana.ratchet, {"t": "slow"})))
    await rig.channel.on_e2e(E2E(dev=ana.dev, box=c.encrypt_json(ana.ratchet, {"t": "quick"})))
    await rig.channel.on_e2e(E2E(dev=bo.dev, box=c.encrypt_json(bo.ratchet, {"t": "quick"})))
    for _ in range(5):
        await asyncio.sleep(0)
    assert order == ["slow", "quick:Bo"]  # Bo isn't held up; Ana's second waits for her first
    release.set()
    await rig.channel.drained()
    assert order == ["slow", "quick:Bo", "quick:Ana"]


async def test_diagnostics_go_only_to_a_device_showing_the_app_and_only_when_changed(tmp_path):
    """SPEC §7.4: each message to a device is a saved step of its encryption; readings to every online device
    every 3 s were ~29,000 writes a day each, app open or not."""
    rig = Rig(tmp_path)
    _, phone = await rig.pair()
    await phone.send({"t": "hello", "name": "Phone"})
    phone.inbox()
    readings = iter([{"t": "stats", "cpu": {"load": 5}}] * 2 + [{"t": "stats", "cpu": {"load": 9}}])

    class Reader:
        async def read(self):
            return next(readings)

    reader = Reader()
    await rig.channel.diagnostics_once(reader)
    assert phone.inbox() == []  # online, but not showing the app
    await phone.send({"t": "stats_watch", "on": True})
    await rig.channel.diagnostics_once(reader)
    await rig.channel.diagnostics_once(reader)  # the same reading: not sent again
    await rig.channel.diagnostics_once(reader)
    assert [m["cpu"]["load"] for m in phone.inbox()] == [5, 9]
    await phone.send({"t": "stats_watch", "on": False})
    await rig.channel.diagnostics_once(reader)
    assert phone.inbox() == []


async def test_clear_history_deletes_every_topic_and_what_it_checked_on(tmp_path):
    """Clear history (SPEC §3.8.10-15): the topics go too, with their schedules; numbers carry on."""
    from sha_local import topics

    rig = Rig(tmp_path)
    _, phone = await rig.pair()
    acct = rig.accounts.find("Ana")
    n = topics.new(acct, title="Parcel")
    topics.update(acct, n, lambda e: {**e, "schedule": {"title": "x", "every": 30, "next": 0}})
    await phone.send({"t": "history_clear"})
    assert topics.all_topics(acct) == [] and topics.new(acct) == n + 1


async def test_delete_topic_removes_its_messages_turns_and_memory_on_every_device(tmp_path):
    """Delete topic (SPEC §4.1): the person's own action; its items, turns and memory entry go, and every device is
    told with a `topic` item "deleted"."""
    from sha_local import context, topics

    rig = Rig(tmp_path)
    _, phone = await rig.pair()
    acct = rig.accounts.find("Ana")
    await phone.send({"t": "sync_request", "after": 0})
    phone.inbox()
    keep, gone = topics.new(acct, title="Keep"), topics.new(acct, title="Gone")
    for n in (keep, gone):
        token = topics.TOPIC.set(n)
        try:
            await rig.channel.message(acct, f"in {n}")
        finally:
            topics.TOPIC.reset(token)
        context.record_turn(acct, n, f"q{n}", f"a{n}")
        context.save_topic(acct, n, f"T{n}", f"memory {n}")
    await phone.send({"t": "topic_delete", "topic": gone})
    assert topics.get(acct, gone) is None and topics.get(acct, keep) is not None
    assert [it["topic"] for it in acct.items() if it.get("t") == "msg"] == [keep]
    conv = acct.load_context()
    assert {t["topic"] for t in conv["turns"]} == {keep} and [e["n"] for e in conv["topics"]] == [keep]
    told = phone.inbox()[-1]
    assert told["t"] == "topic" and told["topic"] == gone and told["state"] == "deleted"


async def test_seen_only_moves_on_and_every_device_gets_it(tmp_path):
    """SPEC §4.1.25-28: a topic seen on one device has no dot on the others; it's kept with the topic."""
    from sha_local import topics

    rig = Rig(tmp_path)
    _, phone = await rig.pair()
    await phone.send({"t": "hello", "name": "P"})
    phone.inbox()
    acct = rig.accounts.find("Ana")
    n = topics.new(acct)
    for _ in range(5):
        acct.next_seq()
    await phone.send({"t": "seen", "topic": n, "seq": 4})
    assert phone.inbox() == [{"t": "seen", "topic": n, "seq": 4}]
    await phone.send({"t": "seen", "topic": n, "seq": 2})  # an older mark from a slower device: it stays at 4
    assert phone.inbox() == [{"t": "seen", "topic": n, "seq": 4}]
    await phone.send({"t": "seen", "topic": n, "seq": 999})  # never past what exists
    assert phone.inbox() == [{"t": "seen", "topic": n, "seq": acct.seq}]
    await phone.send({"t": "seen", "topic": 404, "seq": 1})  # no such topic: nothing
    assert phone.inbox() == []
    assert topics.for_app(topics.get(acct, n))["seen"] == acct.seq


async def test_stop_stops_only_its_own_topics_run(tmp_path):
    """One stop frame, with its topic (SPEC §3.3): the message box's Stop and the strip's stop that topic's run
    now, never another topic's."""
    rig = Rig(tmp_path)
    _, phone = await rig.pair()
    await phone.send({"t": "hello", "name": "P"})
    phone.inbox()
    rig.agent.running_topic = 5
    await phone.send({"t": "stop", "topic": 73})  # topic 5 runs, not 73: nothing stops
    assert rig.agent.stopped == 0
    await phone.send({"t": "stop", "topic": 5})
    assert rig.agent.stopped == 1 and rig.agent.stopped_in == 5


async def test_the_other_devices_hear_when_a_new_one_pairs(tmp_path):
    """Whoever scans the QR code first gets in; the person's other devices show a pop-up, the new one doesn't."""
    rig = Rig(tmp_path)
    _, phone = await rig.pair()
    await phone.send({"t": "hello", "name": "Ana's phone"})
    assert phone.inbox() == []  # the first device: nothing to tell
    acct = rig.accounts.find("Ana")
    seq = acct.seq
    _, laptop = await rig.pair()
    (alert,) = phone.inbox()
    assert alert["t"] == "alert" and alert["kind"] == "device_paired" and alert["id"]
    assert acct.seq == seq and acct.items() == []  # not a chat item: no transcript record, no seq
    assert acct.devices[laptop.dev].alerts == []
    await laptop.send({"t": "hello", "name": "Laptop"})
    await laptop.send({"t": "sync_request", "after": 0})
    assert [m for m in laptop.inbox() if m.get("t") == "alert"] == []


async def test_an_alert_is_resent_at_each_sync_until_seen(tmp_path):
    rig = Rig(tmp_path)
    _, phone = await rig.pair()
    await phone.send({"t": "hello", "name": "P"})
    phone.inbox()
    await rig.channel.on_device_status(DeviceStatus(dev=phone.dev, online=False))
    await rig.pair()
    assert phone.inbox() == []  # offline: kept for its next connect
    await phone.send({"t": "sync_request", "after": 0})
    got = phone.inbox()
    assert [m["t"] for m in got] == ["sync", "alert"]
    alert = got[1]
    await phone.send({"t": "sync_request", "after": 0})
    assert phone.inbox()[1] == alert  # not closed yet: again
    await phone.send({"t": "alert_seen", "id": alert["id"]})
    await phone.send({"t": "sync_request", "after": 0})
    assert [m["t"] for m in phone.inbox()] == ["sync"]


async def test_an_offline_device_gets_a_push_for_an_alert(tmp_path):
    rig = Rig(tmp_path)
    _, phone = await rig.pair()
    sub_key = ec.generate_private_key(ec.SECP256R1())
    point = sub_key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    auth = b"\x05" * 16
    b64u = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()  # noqa: E731
    sub = {"endpoint": "https://fcm.googleapis.com/fcm/send/abc", "keys": {"p256dh": b64u(point), "auth": b64u(auth)}}
    await phone.send({"t": "hello", "name": "P", "push": sub})
    phone.inbox()
    await rig.channel.on_device_status(DeviceStatus(dev=phone.dev, online=False))
    rig.take(Push)
    await rig.pair()
    (push,) = rig.take(Push)
    plain = http_ece.decrypt(base64.b64decode(push.body), private_key=sub_key, auth_secret=auth, version="aes128gcm")
    assert c.push_open(phone.pk.push_key, json.loads(plain)) == {"seq": rig.accounts.find("Ana").seq}
    await phone.send({"t": "sync_request", "after": 0})
    assert [m["t"] for m in phone.inbox()] == ["sync", "alert"]


async def test_closing_an_alert_on_one_device_leaves_the_others(tmp_path):
    rig = Rig(tmp_path)
    _, phone = await rig.pair()
    await phone.send({"t": "hello", "name": "P"})
    _, tablet = await rig.pair()
    await tablet.send({"t": "hello", "name": "T"})
    rig.take(E2E)
    await rig.pair()
    frames = rig.take(E2E)
    (a1,) = [c.decrypt_json(phone.ratchet, f.box) for f in frames if f.dev == phone.dev]
    (a2,) = [c.decrypt_json(tablet.ratchet, f.box) for f in frames if f.dev == tablet.dev]
    await phone.send({"t": "alert_seen", "id": a1["id"]})
    acct = rig.accounts.find("Ana")
    assert a1["id"] not in [a["id"] for a in acct.devices[phone.dev].alerts]
    assert [a["id"] for a in acct.devices[tablet.dev].alerts] == [a2["id"]]


async def test_every_sync_carries_each_topics_open_card_last_and_news(tmp_path):
    """What the screen shows now is the computer's record, sent whole at every sync (SPEC §6.6); a card's state
    goes in its own topic."""
    from sha_local import cards, topics

    rig = Rig(tmp_path)
    _, phone = await rig.pair()
    acct = rig.accounts.find("Ana")
    n = topics.new(acct)
    token = topics.TOPIC.set(n)
    try:
        await rig.channel.message(acct, "hello")
    finally:
        topics.TOPIC.reset(token)
    cards.open_card(acct, "c1", n, "action", "Fill?")
    phone.inbox()
    await phone.send({"t": "sync_request", "after": 0})
    sync = next(m for m in phone.inbox() if m["t"] == "sync")
    entry = next(t for t in sync["topics"] if t["topic"] == n)
    assert entry["open_card"] == "c1" and entry["news"] == 1 and entry["last"] > 0
    cards.close(acct, "c1", "stopped")
    await rig.channel.state(acct, "c1", "stopped", n)
    await phone.send({"t": "sync_request", "after": sync["last"]})
    sync = next(m for m in phone.inbox() if m["t"] == "sync")
    state = next(m for m in sync["items"] if m["t"] == "approval_state")
    assert state["topic"] == n and state["state"] == "stopped"
    assert next(t for t in sync["topics"] if t["topic"] == n)["open_card"] is None


# A local preset as `sha install` writes it: at each context (SPEC §3.2)
TRIAL = (
    "\n[trial]\nc = 65536\nparallel = 1\nmodel = /models/Trial-Q1.gguf\n\n; trial at 128k (Settings → Model → Context)."
    "\n[trial-128k]\nc = 131072\nparallel = 1\nmodel = /models/Trial-Q1.gguf\n"
)


async def test_hot_staging_offers_its_local_presets_and_a_release_ignores_them(tmp_path, monkeypatch):
    """models.local.ini (hot-staging): install adds its presets to models.ini; the app lists those the model server
    lists, named after their model file, and they load like any. A release ignores both."""
    import sha_local
    from sha_local import cli, models
    from sha_local.config import Config
    from sha_local.models import ModelChoice

    monkeypatch.setattr(models, "LOAD_POLL", 0.001)
    for module in (sha_local, models):
        monkeypatch.setattr(module, "RELEASE_NUMBER", None)
    monkeypatch.setattr(cli, "LOCAL_PRESETS", tmp_path / "models.local.ini")
    cli.LOCAL_PRESETS.write_text("[trial]\nmodel = /models/Trial-Q1.gguf\n")
    config = Config(gateway_url="wss://g.example/v1/tunnel", gateway_pin="x", models_dir=tmp_path)
    assert cli.render_models_ini(config).endswith(TRIAL)
    llm = FakeModelServer([*models.MODELS, "trial", "trial-128k"])
    for t in ("trial", "trial-128k"):
        llm.state[t]["args"] = ["/app/llama-server", "--model", "/models/Trial-Q1.gguf"]
    vault = Rig(tmp_path).accounts.vault
    choice = ModelChoice(vault, tmp_path / "data", llm, "bonsai-2-9b-ptq1", tmp_path, (16303, 125))
    trial = (await choice.listing())["choices"][-1]  # its 128k preset isn't another choice
    assert trial["id"] == "trial" and trial["name"] == "Trial-Q1" and trial["ready"] and trial["fit"] == "fits"
    assert await choice.trial("trial") == "loaded" and choice.current == "trial"
    restarted = ModelChoice(vault, tmp_path / "data", llm, "bonsai-2-9b-ptq1")
    await restarted.start()
    assert restarted.current == "trial"  # kept across a restart
    for module in (sha_local, models):
        monkeypatch.setattr(module, "RELEASE_NUMBER", 7)
    assert "[trial]" not in cli.render_models_ini(config)
    released = ModelChoice(vault, tmp_path / "data", llm, "bonsai-2-9b-ptq1")
    assert released.current == "bonsai-2-9b-ptq1" and not await released.choosable("trial")
    assert "trial" not in [c["id"] for c in (await released.listing())["choices"]]


def test_a_local_preset_named_like_a_shipped_one_is_left_out(tmp_path, monkeypatch):
    """models.local.ini (hot-staging) may still hold a preset a release now ships: the shipped one stays, once, with
    its own settings; the file's other presets are added as before."""
    import configparser

    import sha_local
    from sha_local import cli, models
    from sha_local.config import Config

    for module in (sha_local, models):
        monkeypatch.setattr(module, "RELEASE_NUMBER", None)
    monkeypatch.setattr(cli, "LOCAL_PRESETS", tmp_path / "models.local.ini")
    cli.LOCAL_PRESETS.write_text(
        "; Hot-staging only\n; (two lines)\n[bonsai-2.5-27b-ptq1]\nmodel = /models/Other.gguf\nc = 4096\n\n"
        "; a trial\n[trial]\nmodel = /models/Trial-Q1.gguf\n"
    )
    config = Config(gateway_url="wss://g.example/v1/tunnel", gateway_pin="x", models_dir=tmp_path)
    text = cli.render_models_ini(config)
    assert text.count("[bonsai-2.5-27b-ptq1]") == 1 and "Other.gguf" not in text and "Hot-staging only" not in text
    assert text.endswith("\n; a trial" + TRIAL) and text.count("[bonsai-2.5-27b-ptq1-128k]") == 1
    ini = configparser.ConfigParser(interpolation=None)  # strict: a preset named twice wouldn't parse
    ini.read_string(text.split("\n", 1)[1])
    assert ini["bonsai-2.5-27b-ptq1"]["c"] == "65536" and ini["trial"]["model"] == "/models/Trial-Q1.gguf"


# ---- wrong-version mode (SPEC §3.9)


def in_mode(rig, tmp_path, mine=8, **k):
    """The channel with the real updater: what the gateway says decides the mode."""
    from sha_local import update

    follower = update.Follower(tmp_path, k.pop("auto", True), release=mine)
    rig.channel.wrong_version = follower.wrong_version
    return follower


REFUSED = (
    {"t": "sync_request", "after": 0},
    {"t": "say", "text": "hello", "cid": "c1"},
    {"t": "approval_reply", "id": "a1", "decision": "approve"},
    {"t": "stop"},
    {"t": "history_request", "before": 5, "limit": 5},
    {"t": "history_clear"},
    {"t": "memories_request"},
    {"t": "model_set", "model": "x"},
    {"t": "topic_run", "topic": 1},
    {"t": "browser_clear"},
    {"t": "security_request"},
    {"t": "connect_start"},
    {"t": "stats_watch", "on": True},
    {"t": "report_preview", "count": 1, "note": "", "details": False, "app": ""},
    {"t": "from_a_newer_app"},
)


@pytest.mark.parametrize("gateway, state", [("release 9 (abc1234)", {"update": "asked"}), ("release 7 (abc1234)", {})])
async def test_in_wrong_version_mode_a_device_gets_only_the_error(tmp_path, gateway, state):
    """Behind or ahead of the gateway: no chat, no task, no settings; every message is answered with both
    releases (and, behind, how the update stands)."""
    rig = Rig(tmp_path)
    _, phone = await rig.pair()
    follower = in_mode(rig, tmp_path)
    follower.said(gateway)
    error = {"t": "error", "code": "wrong_version", "computer": 8, "gateway": int(gateway.split()[1]), **state}
    for message in REFUSED:
        await phone.send(message)
        assert phone.inbox() == [error], message
    agent = rig.agent
    assert agent.said == [] and agent.replies == [] and agent.stopped == 0 and not rig.channel.watching
    assert rig.accounts.find("Ana").seq == 0  # nothing reached the chat


@pytest.mark.parametrize(
    "mine, gateway", [(8, "release 8 (abc1234)"), (None, "release 9 (abc1234)"), (8, "hot-staging (abc1234)"), (8, "")]
)
async def test_the_same_release_or_one_without_a_number_serves_as_ever(tmp_path, mine, gateway):
    rig = Rig(tmp_path)
    _, phone = await rig.pair()
    follower = in_mode(rig, tmp_path, mine)
    follower.said(gateway)
    await rig.channel.version_changed()
    await phone.send({"t": "say", "text": "hello", "cid": "c1"})
    await phone.send({"t": "sync_request", "after": 0})
    assert rig.agent.said == ["hello"] and [m["t"] for m in phone.inbox()] == ["msg", "sync"]
    assert not getattr(rig.agent, "halted", [])


async def test_pairing_and_device_management_go_on_in_wrong_version_mode(tmp_path):
    """A device pairs and authenticates as ever, so the app can show the message; a person's devices are listed
    and one can be revoked."""
    from sha_local.protocol import Revoke

    rig = Rig(tmp_path)
    follower = in_mode(rig, tmp_path)
    follower.said("release 9 (abc1234)")
    reply, phone = await rig.pair()
    assert reply["t"] == "ok" and phone is not None
    push = {"endpoint": "https://push.example/x", "keys": {"p256dh": "B" * 87, "auth": "A" * 22}}
    await phone.send({"t": "hello", "name": "Phone", "push": push})
    assert phone.inbox() == [] and rig.accounts.find("Ana").devices[phone.dev].name == "Phone"
    await phone.send({"t": "sync_request", "after": 0})
    assert phone.inbox()[0]["code"] == "wrong_version"
    _, laptop = await rig.pair()
    rig.take(E2E)
    await phone.send({"t": "devices_request"})
    assert [d["this"] for d in phone.inbox()[0]["items"]] == [True, False]
    await phone.send({"t": "revoke_device", "device": laptop.dev})
    assert list(rig.accounts.find("Ana").devices) == [phone.dev] and rig.take(Revoke) == [Revoke(dev=laptop.dev)]


async def test_entering_the_mode_stops_what_runs_and_tells_connected_devices_and_leaving_serves_again(tmp_path):
    from sha_local import messages

    rig = Rig(tmp_path)
    _, phone = await rig.pair()
    await phone.send({"t": "hello", "name": "Phone"})
    await phone.send({"t": "stats_watch", "on": True})
    follower = in_mode(rig, tmp_path)
    follower.said("release 8 (abc1234)")
    await rig.channel.version_changed()
    assert phone.inbox() == [] and rig.channel.watching

    follower.said("release 9")  # the gateway is about to restart onto release 9
    await rig.channel.version_changed()
    assert rig.agent.halted == [messages.WRONG_VERSION] and not rig.channel.watching
    assert phone.inbox() == [{"t": "error", "code": "wrong_version", "computer": 8, "gateway": 9, "update": "asked"}]
    follower.said("release 9 (abc1234)")  # said again when it reconnects: the same mode, entered once
    await rig.channel.version_changed()
    assert rig.agent.halted == [messages.WRONG_VERSION] and phone.inbox() == []

    updated = in_mode(rig, tmp_path, mine=9)  # after the update: release 9 hears the same gateway
    updated.said("release 9 (abc1234)")
    await rig.channel.version_changed()
    await phone.send({"t": "say", "text": "back?", "cid": "c2"})
    await phone.send({"t": "sync_request", "after": 0})
    got = phone.inbox()
    assert rig.agent.said == ["back?"] and [m["t"] for m in got] == ["msg", "sync"]


async def test_anything_in_a_topic_moves_its_last_and_the_app_is_told(tmp_path):
    """A card shown, its answer, a ✓ line: each moves the topic's last to now, so it moves to today (SPEC §7.4.10)."""
    import time

    from sha_local import cards, topics

    rig = Rig(tmp_path)
    _, phone = await rig.pair()
    await phone.send({"t": "hello", "name": "P"})
    acct = rig.accounts.find("Ana")
    topics.WATCHERS.append(rig.channel.topic_changed)
    old = 1000

    def aged() -> None:
        topics.update(acct, n, lambda e: {**e, "last": old}, quiet=True)

    try:
        n = topics.new(acct, now=old)
        token = topics.TOPIC.set(n)
        try:
            aged()
            phone.inbox()
            card = await rig.channel.publish(acct, {"t": "approval", "id": "c1", "title": "Fill?"}, notify=True)
            assert topics.get(acct, n)["last"] == card["ts"] > old  # the card shown
            aged()
            cards.open_card(acct, "c1", n, "action", "Fill?")
            await asyncio.sleep(0)
            assert topics.get(acct, n)["last"] >= int(time.time()) - 1  # its open card: the app is told
            told = [m for m in phone.inbox() if m.get("t") == "topic" and m.get("topic") == n]
            assert told and told[-1]["last"] > old
            aged()
            await rig.channel.state(acct, "c1", "approved", n)  # its answer
            assert topics.get(acct, n)["last"] > old
            aged()
            await rig.channel.act(acct, "Opened fedex.com")  # a ✓ line
            assert topics.get(acct, n)["last"] > old
            topics.see(acct, n, 99)  # a mark isn't something that happened
            assert topics.get(acct, n)["last"] > old
        finally:
            topics.TOPIC.reset(token)
    finally:
        topics.WATCHERS.remove(rig.channel.topic_changed)
