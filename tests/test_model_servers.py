# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""Two model servers (SPEC §3.2): sha-llm (Prism ML's llama.cpp) and sha-llm-upstream (upstream llama.cpp), each in
router mode with one model at a time. The agent merges their listings, sends each request to the server that lists
its preset, and unloads the other server's model before it loads one, so the two together hold one model."""

import asyncio
import os

import httpx

from sha_local import models
from sha_local.llm import LLM
from sha_local.models import FILE, ModelChoice
from sha_local.vault import Vault

A, B = "http://sha-llm:8081/v1", "http://sha-llm-upstream:8081/v1"
ON_A = ["bonsai-2.5-27b-ptq1", "bonsai-2.5-27b-ptq1-128k", "bonsai-2-9b-ptq1", "bonsai-2-9b-ptq1-128k"]
ON_B = ["qwen4-35b", "qwen4-35b-128k"]


class Servers:
    """Both model servers: /models lists each one's presets with their status; /models/load loads one (`loads`
    says how: "ok" or "fail"), stopping that server's other model (`--models-max 1`); /models/unload stops one."""

    def __init__(self, loaded: str | None = None, loads: dict | None = None) -> None:
        self.urls = (A, B)
        self.where: dict[str, str] = {}
        self.model, self.preset, self.client = "bonsai-2-9b-ptq1", None, self
        self.lock = asyncio.Lock()
        self.state = {A: {i: {"value": "unloaded"} for i in ON_A}, B: {i: {"value": "unloaded"} for i in ON_B}}
        if loaded:
            self.state[A if loaded in ON_A else B][loaded] = {"value": "loaded"}
        self.loads = loads or {}
        self.down: set[str] = set()
        self.calls: list[tuple[str, str, str]] = []  # (server, action, preset)
        self.two_held: list[str] = []  # loads asked while the other server held a model

    @property
    def served(self) -> str:
        return self.preset or self.model

    async def context_tokens(self, cap: int) -> int:
        return min(cap, 131072 if self.served.endswith("-128k") else 65536)

    def _server(self, url: str) -> str:
        return A if url.startswith(A.removesuffix("/v1")) else B

    async def get(self, url, timeout=None):
        server = self._server(url)
        if server in self.down:
            raise httpx.ConnectError("down")
        return httpx.Response(200, json={"data": [{"id": i, "status": s} for i, s in self.state[server].items()]})

    async def post(self, url, json=None, timeout=None):
        server, name, action = self._server(url), json["model"], url.rsplit("/", 1)[-1]
        if server in self.down:
            raise httpx.ConnectError("down")
        self.calls.append(("A" if server == A else "B", action, name))
        if name not in self.state[server]:
            return httpx.Response(404, json={"error": {"message": "File Not Found"}})
        if action == "unload":
            self.state[server][name] = {"value": "unloaded"}
            return httpx.Response(200, json={"success": True})
        other = B if server == A else A
        if any(s["value"] != "unloaded" for s in self.state[other].values()):
            self.two_held.append(name)
        for preset in self.state[server]:
            self.state[server][preset] = {"value": "unloaded"}
        fail = self.loads.get(name) == "fail"
        self.state[server][name] = {"value": "unloaded", "failed": True} if fail else {"value": "loaded"}
        return httpx.Response(200, json={"success": True})


def choice_on(tmp_path, monkeypatch, servers: Servers) -> ModelChoice:
    monkeypatch.setattr(models, "LOAD_POLL", 0.001)
    return ModelChoice(Vault(tmp_path / "data", os.urandom(32)), tmp_path / "data", servers, "bonsai-2-9b-ptq1")


async def test_the_listings_merge_and_each_request_goes_to_the_server_of_its_preset(tmp_path, monkeypatch):
    servers = Servers("bonsai-2-9b-ptq1")
    choice = choice_on(tmp_path, monkeypatch, servers)
    assert await choice.available() == {*ON_A, *ON_B}
    assert servers.where == {**dict.fromkeys(ON_A, A), **dict.fromkeys(ON_B, B)}
    ready = {c["id"]: c["ready"] for c in (await choice.listing())["choices"]}
    assert ready == {"qwen4-35b": True, "bonsai-2.5-27b-ptq1": True, "bonsai-2-9b-ptq1": True}

    llm = LLM(A, "bonsai-2-9b-ptq1", upstream=B)  # the real client: the server that lists the preset, else the first
    assert llm.urls == [A, B] and llm.url == A and LLM(A, "m").urls == [A]
    llm.where = dict(servers.where)
    assert llm.url == A
    llm.model = "qwen4-35b"
    assert llm.url == B
    llm.preset = "qwen4-35b-128k"
    assert llm.url == B
    await llm.close()


async def test_the_other_servers_model_is_unloaded_before_a_load(tmp_path, monkeypatch):
    servers = Servers("bonsai-2-9b-ptq1")
    choice = choice_on(tmp_path, monkeypatch, servers)
    assert await choice.trial("qwen4-35b") == "loaded"
    assert servers.calls == [("A", "unload", "bonsai-2-9b-ptq1"), ("B", "load", "qwen4-35b")]
    assert choice.current == "qwen4-35b" and servers.where[servers.served] == B
    servers.calls.clear()
    assert await choice.trial("bonsai-2.5-27b-ptq1") == "loaded"
    assert servers.calls == [("B", "unload", "qwen4-35b"), ("A", "load", "bonsai-2.5-27b-ptq1")]
    servers.calls.clear()
    assert await choice.trial("bonsai-2-9b-ptq1") == "loaded"  # the same server: it swaps on its own
    assert servers.calls == [("A", "load", "bonsai-2-9b-ptq1")]
    assert servers.two_held == []


async def test_a_failed_load_on_one_server_goes_back_to_the_model_on_the_other(tmp_path, monkeypatch):
    servers = Servers("bonsai-2-9b-ptq1", {"qwen4-35b": "fail"})
    choice = choice_on(tmp_path, monkeypatch, servers)
    assert await choice.trial("qwen4-35b") == "failed"
    assert servers.calls == [
        ("A", "unload", "bonsai-2-9b-ptq1"),
        ("B", "load", "qwen4-35b"),
        ("B", "unload", "qwen4-35b"),
        ("A", "load", "bonsai-2-9b-ptq1"),
    ]
    assert choice.current == "bonsai-2-9b-ptq1" and servers.state[A]["bonsai-2-9b-ptq1"] == {"value": "loaded"}
    assert choice.notice == {"model": "qwen4-35b", "back": "bonsai-2-9b-ptq1"} and servers.two_held == []


async def test_a_server_that_does_not_answer_makes_its_presets_not_ready(tmp_path, monkeypatch):
    servers = Servers("bonsai-2-9b-ptq1")
    servers.down.add(B)
    choice = choice_on(tmp_path, monkeypatch, servers)
    assert await choice.available() == set(ON_A)
    ready = {c["id"]: c["ready"] for c in (await choice.listing())["choices"]}
    assert ready == {"qwen4-35b": False, "bonsai-2.5-27b-ptq1": True, "bonsai-2-9b-ptq1": True}
    assert not await choice.choosable("qwen4-35b") and await choice.load("qwen4-35b") == "failed"
    assert await choice.trial("bonsai-2.5-27b-ptq1") == "loaded"  # the other server still serves its own
    assert servers.calls == [("A", "load", "bonsai-2.5-27b-ptq1")]
    assert (await choice.load_info())["id"] == "bonsai-2.5-27b-ptq1"
    servers.down.add(A)
    assert await choice.load_info() is None


async def test_a_context_change_stays_on_one_server(tmp_path, monkeypatch):
    servers = Servers("bonsai-2-9b-ptq1")
    choice = choice_on(tmp_path, monkeypatch, servers)
    assert await choice.trial("qwen4-35b") == "loaded"
    servers.calls.clear()
    assert choice.choose_context("128k") and await choice.change_context()
    assert servers.calls == [("B", "load", "qwen4-35b-128k")] and servers.served == "qwen4-35b-128k"
    assert (await choice.load_info())["id"] == "qwen4-35b-128k"


async def test_start_loads_a_saved_choice_on_its_server(tmp_path, monkeypatch):
    """No model server loads anything at start: the agent loads the household's preset, on its server."""
    servers = Servers()  # nothing loaded
    choice = choice_on(tmp_path, monkeypatch, servers)
    choice.vault.write_json(choice.path, {"model": "qwen4-35b", "context": "128k"})
    again = ModelChoice(choice.vault, tmp_path / "data", servers, "bonsai-2-9b-ptq1")
    await again.start()
    assert servers.calls == [("B", "load", "qwen4-35b-128k")] and servers.served == "qwen4-35b-128k"
    assert servers.where[servers.served] == B

    servers = Servers(loads={"qwen4-35b-128k": "fail"})  # it doesn't load: the default, on the other server
    failing = ModelChoice(choice.vault, tmp_path / "data", servers, "bonsai-2-9b-ptq1")
    await failing.start()
    assert servers.calls == [
        ("B", "load", "qwen4-35b-128k"),
        ("B", "unload", "qwen4-35b-128k"),
        ("A", "load", "bonsai-2-9b-ptq1"),
    ]
    assert failing.current == "bonsai-2-9b-ptq1" and not (tmp_path / "data" / FILE).exists() and servers.two_held == []
