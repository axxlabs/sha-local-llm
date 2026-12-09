# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""Live in the app (SPEC §7.4.37-39, "Live diagnostics"): a request's records as they happen, under one
Details line; the computer's load and temperatures in the header."""

import asyncio

from sha_local import messages
from sha_local.diagnostics import Reader
from sha_local.tools import guard
from sha_local.tools.registry import Tool, ToolResult, params

from .conftest import person, say, settle


async def test_a_requests_records_go_live_under_one_details_line(agent, llm, chat):
    async def look(args, ctx):
        return ToolResult("a page")

    agent.registry.add(Tool("web_search", "", params(), look))
    llm.call("web_search")
    llm.call("web_search")
    llm.answer("Found it.")
    await say(agent, "find it")
    await settle(agent)
    assert chat.details == 1  # one line, however many steps
    kinds = [e["kind"] for e in chat.events]
    assert kinds == ["prompt", "model", "tool", "model", "tool", "model"]  # the prompt once, at its start
    assert chat.events[1]["calls"][0]["label"] == "web search"  # what it's starting, before the tool runs
    assert chat.events[2]["label"] == "web search" and chat.events[2]["result"] == "a page"
    assert chat.tools == ["web search"]
    assert chat.texts() == ["Found it."]  # the answer is still a message of its own
    assert chat.counts == [(3, 2)]  # at its end: its steps and calls, for a device that wasn't there live


async def test_each_thing_done_is_in_the_chat_where_it_happened(agent, llm, chat, accounts):
    """SPEC §7.4.34-36: every tool call is a chat item of its own, as it happens, between the cards and
    messages around it, never moved to the end: a change in its own words, anything else as what it looked at."""

    async def act(args, ctx):
        return ToolResult("done", did="Sent a message on whatsapp.com")

    async def look(args, ctx):
        return ToolResult("a page")

    agent.registry.add(Tool("act", "", params(), act))
    agent.registry.add(Tool("look", "", params(), look))
    llm.call("look")
    llm.call("act")
    llm.call("memory_add", text="Likes tea")
    llm.answer("Sent.")
    await say(agent, "message her")
    card = await chat.next()
    while card.card is None:
        card = await chat.next()
    await say(agent, "ok", button=card.buttons[0].id)
    await settle(agent)
    [saved] = person(accounts).load_memory()
    assert [k for k, _ in chat.order] == ["act", "act", "card", "act", "msg"]
    assert chat.acts == ["Used look", "Sent a message on whatsapp.com", f"Saved [{saved['id']}]: Likes tea"]
    assert chat.order[-1] == ("msg", "Sent.")


async def test_a_failed_call_is_flagged_and_an_opened_address_is_the_real_one(agent, llm, chat):
    """The line's glyph is the app's, from `failed`; its words keep " (didn't work)" for apps from before."""

    async def broken(args, ctx):
        return ToolResult("no", error=True)

    async def fetch(args, ctx):
        return ToolResult("a page", url="https://shop.example/order/7?wrint=1")

    agent.registry.add(Tool("broken", "", params(), broken))
    agent.registry.add(Tool("fetch_url", "", params(), fetch))
    llm.call("broken")
    llm.call("fetch_url", url="https://shop.example/order/7")
    llm.answer("Done.")
    await say(agent, "go")
    await settle(agent)
    assert chat.lines == [
        {"text": "Used broken (didn't work)", "failed": True, "why": "no"},
        {"text": "Read shop.example/order/7?wrint=1"},  # the address opened
    ]
    tool = [e for e in chat.events if e["kind"] == "tool"]
    assert tool[0]["error"] and "opened" not in tool[0]
    assert tool[1]["opened"] == "https://shop.example/order/7?wrint=1"


async def test_a_failed_calls_line_says_why_and_a_working_one_does_not(agent, llm, chat):
    """SPEC §6.5.34, §7.4.122-124: a ✗ line's tip says why, from its result: an HTTP status, a block, a declined
    card, a timeout, else the first sentence of the error, cut short."""
    results = {
        "http": ToolResult("Couldn't read https://shop.example/: answered HTTP 402 to the browser too.", error=True),
        "block": guard.blocked("local and private network addresses are blocked"),
        "slow": ToolResult("browser_click failed: TimeoutError: Timeout 5000ms exceeded.", error=True),
        "plain": ToolResult("Give the event's id from calendar_list. Ask the user.\nMore.", error=True),
        "long": ToolResult("x" * 300, error=True),
        "fine": ToolResult("a page"),
    }
    for name, result in results.items():
        agent.registry.add(Tool(name, "", params(), lambda args, ctx, r=result: _async(r)))
        llm.call(name)
    llm.answer("Done.")
    await say(agent, "go")
    await settle(agent)
    whys = [line.get("why") for line in chat.lines]
    assert whys[:5] == [
        "HTTP 402",
        "Blocked: local and private network addresses are blocked",
        "Timed out",
        "Give the event's id from calendar_list",
        "x" * (messages.MAX_WHY - 1) + "…",
    ]
    assert chat.lines[5] == {"text": "Used fine"}  # it worked: no reason


async def test_a_declined_cards_line_says_declined(agent, llm, chat):
    llm.call("memory_add", text="Likes tea")
    llm.answer("Not saved.")
    await say(agent, "remember I like tea")
    card = await chat.next()
    while card.card is None:
        card = await chat.next()
    await say(agent, "", button=card.buttons[-1].id)  # no
    await settle(agent)
    [line] = [x for x in chat.lines if x.get("failed")]
    assert line["why"] == messages.DECLINED == "Declined"


async def _async(result: ToolResult) -> ToolResult:
    return result


async def test_a_plain_answer_has_its_details_too(agent, llm, chat):
    llm.answer("Hello.")
    await say(agent, "hi")
    await settle(agent)
    assert chat.details == 1 and [e["kind"] for e in chat.events] == ["prompt", "model"]
    assert chat.counts == [(1, 0)]


def test_the_readings_come_from_the_hosts_counters(tmp_path):
    proc, sys = tmp_path / "proc", tmp_path / "sys"
    proc.mkdir()
    (proc / "meminfo").write_text("MemTotal:       16777216 kB\nMemFree:  1 kB\nMemAvailable:    8388608 kB\n")
    mon = sys / "class" / "hwmon" / "hwmon2"
    mon.mkdir(parents=True)
    (mon / "name").write_text("k10temp\n")
    (mon / "temp1_input").write_text("54250\n")
    other = sys / "class" / "hwmon" / "hwmon0"
    other.mkdir(parents=True)
    (other / "name").write_text("nvme\n")
    (other / "temp1_input").write_text("39000\n")
    reader = Reader(proc, sys)
    reader._gpu = False  # no NVIDIA GPU here
    (proc / "stat").write_text("cpu  100 0 100 800 0 0 0 0 0 0\n")
    first = asyncio.run(reader.read())
    assert first == {"t": "stats", "cpu": {"temp": 54}, "mem": {"used": 8.0, "total": 16.0}}  # no load yet
    (proc / "stat").write_text("cpu  175 0 175 850 0 0 0 0 0 0\n")  # 150 busy of 200 since
    assert asyncio.run(reader.read())["cpu"] == {"load": 75, "temp": 54}


def test_what_cant_be_read_is_left_out(tmp_path):
    reader = Reader(tmp_path / "none", tmp_path / "none")
    reader._gpu = False
    assert asyncio.run(reader.read()) == {"t": "stats"}


def test_the_gpus_load_is_the_average_since_the_last_reading(monkeypatch):
    """nvidia-smi's one figure is the last moment's: the model works in bursts, so it read 0% almost always."""
    import sys
    from types import SimpleNamespace

    def sample(ts, v):
        return SimpleNamespace(timeStamp=ts, sampleValue=SimpleNamespace(uiVal=v))

    fake = SimpleNamespace(
        NVML_GPU_UTILIZATION_SAMPLES=1,
        NVML_TEMPERATURE_GPU=0,
        nvmlDeviceGetSamples=lambda h, kind, since: (
            0,
            [s for s in (sample(10, 0), sample(20, 90), sample(30, 60)) if s.timeStamp > since],
        ),
        nvmlDeviceGetTemperature=lambda h, which: 61,
        nvmlDeviceGetMemoryInfo=lambda h: SimpleNamespace(used=14 * 1024**3, total=16 * 1024**3),
        nvmlDeviceGetUtilizationRates=lambda h: SimpleNamespace(gpu=0),
    )
    monkeypatch.setitem(sys.modules, "pynvml", fake)
    reader = Reader()
    reader._gpu, reader._gpu_since = "handle", 5
    assert reader.gpu() == {"load": 50, "temp": 61, "mem": 14.0, "mem_total": 16.0}
    assert reader._gpu_since == 30  # the next reading counts only newer samples


def test_every_call_has_its_line_and_reads_never_show_what_they_found():
    from sha_local.messages import call_line

    assert call_line("web_search", {"query": "Flat Iron hours"}, False) == "Searched Google for “Flat Iron hours”"
    assert call_line("browser_navigate", {"url": "https://www.waitrose.com/"}, False) == "Opened www.waitrose.com/"
    assert call_line("email_read", {"id": "m1"}, False) == "Read an email"  # never what it said
    assert call_line("fetch_url", {"url": "https://x.example/a"}, True) == "Read x.example/a (didn't work)"
    assert call_line("something_new", {}, False) == "Used something new"


def _listed(value="loaded", **extra):
    args = ["/app/llama-server", "--alias", "bonsai-2-9b-ptq1", "--ctx-size", "65536", "--cache-ram", "16384"]
    args += ["--fit", "on", "--model", "/models/Ternary-Bonsai-2-9B-PTQ1_0.gguf"]
    args += ["--mmproj", "/models/Ternary-Bonsai-2-9B-mmproj-Q8_0.gguf", "--parallel", "1"]
    for k, v in extra.items():
        args += [f"--{k.replace('_', '-')}", v]
    return {"id": "bonsai-2-9b-ptq1", "status": {"value": value, "args": args}}


def test_the_model_load_comes_from_the_servers_listing_and_the_files(tmp_path):
    """What the model server holds, for the tip of the computer's state (SPEC §7.4.129-135)."""
    from sha_local.models import load_info

    (tmp_path / "Ternary-Bonsai-2-9B-PTQ1_0.gguf").write_bytes(b"\0" * (3 * 1024**2))
    (tmp_path / "Ternary-Bonsai-2-9B-mmproj-Q8_0.gguf").write_bytes(b"\0" * 1024**2)
    info = load_info(_listed(cache_type_k="q8_0", cache_type_v="q4_0", fit_target="3072"), tmp_path, "gpu")
    assert info == {
        "id": "bonsai-2-9b-ptq1",
        "state": "loaded",
        "device": "gpu",
        "name": "Ternary-Bonsai-2-9B-PTQ1_0",
        "ctx": 65536,
        "slots": 1,
        "cache_ram": 16384,
        "fit_target": 3072,
        "kv": ["q8_0", "q4_0"],
        "weights": 3,
        "vision": 1,
    }
    # No cache type set: llama.cpp's f16. No files here: no sizes, but the vision file is still named.
    bare = load_info(_listed(), tmp_path / "none", "cpu")
    assert bare["kv"] == ["f16", "f16"] and "weights" not in bare and bare["vision"] == 0 and bare["device"] == "cpu"


def test_a_split_model_counts_all_its_parts(tmp_path):
    from sha_local.models import load_info

    for i in (1, 2):
        (tmp_path / f"Big-Q4-0000{i}-of-00002.gguf").write_bytes(b"\0" * (2 * 1024**2))
    listed = {"id": "big", "status": {"value": "loading", "args": ["--model", "/models/Big-Q4-00001-of-00002.gguf"]}}
    assert load_info(listed, tmp_path, "gpu") == {
        "id": "big",
        "state": "loading",
        "device": "gpu",
        "name": "Big-Q4",
        "kv": ["f16", "f16"],
        "weights": 4,
    }


def test_the_load_names_the_loaded_preset_else_the_households(tmp_path):
    import os

    import httpx

    from sha_local.models import ModelChoice
    from sha_local.vault import Vault

    class Server:
        url, model, preset = "http://llm/v1", "bonsai-2-9b-ptq1", None
        urls = (url,)
        served = "bonsai-2-9b-ptq1"

        def __init__(self, data):
            self.data, self.client, self.where = data, self, {}

        async def get(self, url, timeout=None):
            if self.data is None:
                raise httpx.ConnectError("down")
            return httpx.Response(200, json={"data": self.data})

    vault = Vault(tmp_path / "data", os.urandom(32))
    other = {**_listed("loaded"), "id": "bonsai-2.5-27b-ptq1"}
    choice = ModelChoice(vault, tmp_path / "data", Server([_listed("unloaded"), other]), "bonsai-2-9b-ptq1")
    assert asyncio.run(choice.load_info())["id"] == "bonsai-2.5-27b-ptq1"  # what the server holds, not the choice
    choice = ModelChoice(vault, tmp_path / "data", Server([_listed("unloaded")]), "bonsai-2-9b-ptq1")
    assert asyncio.run(choice.load_info())["state"] == "unloaded"
    choice = ModelChoice(vault, tmp_path / "data", Server(None), "bonsai-2-9b-ptq1")
    assert asyncio.run(choice.load_info()) is None


def test_a_reading_carries_the_model_load(tmp_path):
    async def model():
        return {"id": "bonsai-2-9b-ptq1", "state": "loaded"}

    async def none():
        return None

    reader = Reader(tmp_path / "none", tmp_path / "none", model=model)
    reader._gpu = False
    assert asyncio.run(reader.read()) == {"t": "stats", "model": {"id": "bonsai-2-9b-ptq1", "state": "loaded"}}
    reader = Reader(tmp_path / "none", tmp_path / "none", model=none)
    reader._gpu = False
    assert asyncio.run(reader.read()) == {"t": "stats"}
