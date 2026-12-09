# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""fetch_url's address checks (SPEC §5.2) and the rendered Quadlet units (SPEC §3.6)."""

import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from sha_local.tools import web
from sha_local.tools.browser_page import FACTS
from sha_local.tools.registry import TaskState


@pytest.fixture
def ctx(config, accounts):
    return SimpleNamespace(config=config, task=TaskState(), account=accounts.create("Test Person"))


async def test_fetch_blocks_private_addresses(ctx):
    for url in ("http://127.0.0.1:8081/v1/models", "http://192.168.1.1", "file:///etc/passwd"):
        r = await web.fetch_url({"url": url}, ctx)
        assert r.error and r.text.startswith("Blocked")


async def test_fetch_blocks_a_redirect_to_the_lan(ctx, monkeypatch):
    async def public(host):
        return "93.184.215.14"

    async def once(url, ip=None):
        return web.Fetched(url, 302, "", b"", "http://10.0.0.1/admin")

    monkeypatch.setattr(web, "public_address", public)
    monkeypatch.setattr(web, "get_once", once)
    r = await web.fetch_url({"url": "https://example.com/go"}, ctx)
    assert r.error and "private" in r.text


async def test_fetch_blocks_names_that_resolve_to_the_lan(ctx, monkeypatch):
    async def private(host):
        return None

    monkeypatch.setattr(web, "public_address", private)
    r = await web.fetch_url({"url": "https://rebind.example.com/"}, ctx)
    assert r.error and "public address" in r.text


async def test_fetch_extracts_the_main_text(ctx, monkeypatch):
    html = (
        b"<html><head><title>Flat Iron Kings Cross</title></head><body><nav>menu</nav><article><h1>Opening "
        b"hours</h1><p>Monday to Sunday, 12:00 to 22:00. Walk-ins welcome, bookings for groups.</p>"
        b"<p>9 Pancras Square, London N1C 4AG.</p></article></body></html>"
    )

    async def public(host):
        return "93.184.215.14"

    async def once(url, ip=None):
        return web.Fetched(url, 200, "text/html", html, None)

    monkeypatch.setattr(web, "public_address", public)
    monkeypatch.setattr(web, "get_once", once)
    r = await web.fetch_url({"url": "https://flatironsteak.co.uk/kings-cross"}, ctx)
    assert not r.error and "12:00 to 22:00" in r.text and "https://flatironsteak.co.uk/kings-cross" in r.text
    assert "menu" not in r.text  # navigation is dropped


class FakeBrowser:
    def __init__(self, status: int | None) -> None:
        self.status = status
        self.calls: list[tuple] = []
        self.url = "https://www.google.com/search?q=x"

    async def call(self, name, args, timeout=90):
        import mcp.types as mt

        self.calls.append((name, args))
        if name == "browser_run_code_unsafe" and args["code"] == FACTS:
            return mt.CallToolResult(content=[mt.TextContent(type="text", text="### Result\n" + json.dumps(self.url))])
        if name == "browser_tabs":
            if args["action"] == "select":
                self.url = "https://www.google.com/search?q=x"
            listing = "- 0: (current) [Results](https://www.google.com/search?q=x)" if args["action"] == "list" else ""
            return mt.CallToolResult(content=[mt.TextContent(type="text", text=listing)], isError=False)
        self.url = args["url"]
        line = f"- HTTP status: {self.status}\n" if self.status else ""
        text = f"### Page\n- Page URL: {args['url']}\n{line}- Page Title: Laptop 13\n### Snapshot\nLaptop 13 Pro"
        return mt.CallToolResult(content=[mt.TextContent(type="text", text=text)], isError=False)


def browser_ctx(ctx, status):
    return SimpleNamespace(config=ctx.config, browser=FakeBrowser(status), task=TaskState(), account=ctx.account)


async def test_fetch_says_what_it_is():
    assert web.HEADERS["User-Agent"].startswith("Sha/") and "Chrome" not in web.HEADERS["User-Agent"]
    assert "text/html" in web.HEADERS["Accept"] and web.HEADERS["Accept-Language"]


@pytest.mark.parametrize("status", [408, 403, 429])
async def test_refused_or_timed_out_pages_are_read_with_the_browser(ctx, monkeypatch, status):
    async def public(host):
        return "93.184.215.14"

    async def once(url, ip=None):
        return web.Fetched(url, status, "text/html", b"", None)

    monkeypatch.setattr(web, "public_address", public)
    monkeypatch.setattr(web, "get_once", once)
    bctx = browser_ctx(ctx, None)
    bctx.task.page_url, bctx.task.ref_lines = "https://www.google.com/search?q=x", {"e196": '- link "A" [ref=e196]:'}
    r = await web.fetch_url({"url": "https://frame.work/gb/en/laptop13pro"}, bctx)
    assert not r.error and "Laptop 13 Pro" in r.text and f"HTTP {status}" in r.text
    # In a tab of its own, closed after: the page in view and its refs as they were (2026-12-04: a batch of
    # fetch_url refs on Google's results broke once one of them was read with the browser)
    assert [(n, a.get("action")) for n, a in bctx.browser.calls if n != "browser_run_code_unsafe"] == [
        ("browser_tabs", "list"),
        ("browser_tabs", "new"),
        ("browser_navigate", None),
        ("browser_tabs", "close"),
        ("browser_tabs", "select"),
    ]
    assert bctx.task.page_url == "https://www.google.com/search?q=x" and "e196" in bctx.task.ref_lines


async def test_a_browser_http_error_is_reported_plainly(ctx, monkeypatch):
    async def public(host):
        return "93.184.215.14"

    async def once(url, ip=None):
        return web.Fetched(url, 408, "text/html", b"", None)

    monkeypatch.setattr(web, "public_address", public)
    monkeypatch.setattr(web, "get_once", once)
    r = await web.fetch_url({"url": "https://frame.work/x"}, browser_ctx(ctx, 408))
    assert r.error and "HTTP 408 to the browser too" in r.text and "don't guess" in r.text


def test_browser_results_flag_http_errors():
    import mcp.types as mt

    from sha_local.tools.browser_page import to_result

    page = "### Page\n- Page URL: https://x.example\n- HTTP status: 503\n### Snapshot\n…"
    r = to_result(mt.CallToolResult(content=[mt.TextContent(type="text", text=page)], isError=False))
    assert r.text.startswith("The site answered HTTP 503.") and "don't guess" in r.text
    ok = to_result(mt.CallToolResult(content=[mt.TextContent(type="text", text="- HTTP status: 200")], isError=False))
    assert not ok.text.startswith("The site")


def test_the_browser_looks_like_a_persons(tmp_path, monkeypatch):
    """SPEC §3.4.77-81, test 20: headed, its own User-Agent, the household's ways."""
    from sha_local import cli
    from sha_local.config import Config

    root = Path(__file__).resolve().parents[1]
    unit = (root / "deploy/quadlet/sha-browser.container").read_text()
    assert "Image=@BROWSER_IMAGE@" in unit
    base = (root / "deploy/browser/Containerfile").read_text()
    assert "FROM mcr.microsoft.com/playwright/mcp@sha256:" in base and "gocryptfs" in base
    entry = json.loads(re.search(r"^Entrypoint=(.+)$", unit, re.M).group(1))
    assert entry == ["/usr/bin/tini", "-s", "--", "/etc/sha-browser/start.sh"]
    start = (root / "deploy/browser/start.sh").read_text()
    assert 'xvfb-run -a -s "-screen 0 1920x1080x24 -nolisten tcp" node /etc/sha-browser/supervisor.mjs' in start
    assert "--headless" not in start  # headed, in a virtual display; one browser per person (SPEC §3.4)
    supervisor = (root / "deploy/browser/supervisor.mjs").read_text()
    for flag in ("--headless", "--user-agent", "--viewport-size", "--shared-browser-context"):
        assert flag not in supervisor, flag
    assert '"--config", "/etc/sha-browser/config.json"' in supervisor

    monkeypatch.setattr(cli, "HOME_DATA", tmp_path / "data")
    config = Config(
        gateway_url="wss://g.example/v1/tunnel", gateway_pin="x", timezone="Europe/Lisbon", language="pt-PT"
    )
    browser_config = json.loads(cli.render_browser_config(config))["browser"]
    launch, context = browser_config["launchOptions"], browser_config["contextOptions"]
    assert launch["headless"] is False and launch["ignoreDefaultArgs"] == ["--enable-automation"]
    assert "--disable-blink-features=AutomationControlled" in launch["args"] and "--lang=pt-PT" in launch["args"]
    assert context == {"locale": "pt-PT", "timezoneId": "Europe/Lisbon", "viewport": None}
    assert browser_config["initScript"] == ["/etc/sha-browser/init.js"]
    rendered = cli.render_units(config)["sha-browser.container"]
    assert "Environment=TZ=Europe/Lisbon" in rendered and "Environment=LANG=pt_PT.UTF-8" in rendered
    assert f"Volume={cli.BROWSER_CONFIG}:/etc/sha-browser/config.json:ro" in rendered
    init = (root / "deploy/browser/init.js").read_text()
    assert "SPDX-License-Identifier: AGPL-3.0-or-later" in init and "new Proxy" in init


def test_the_browser_language_comes_from_the_computer(monkeypatch):
    from sha_local.config import host_language, language_tag

    assert language_tag("en_GB.UTF-8") == "en-GB" and language_tag("pt-br") == "pt-BR" and language_tag("de") == "de"
    assert language_tag("nonsense; rm -rf") == "en-GB"
    monkeypatch.setenv("LC_ALL", "")
    monkeypatch.setenv("LC_MESSAGES", "")
    monkeypatch.setenv("LANG", "fr_FR.UTF-8")
    assert host_language() == "fr-FR"
    monkeypatch.setenv("LANG", "C.UTF-8")
    assert host_language() == "en-GB"


def test_units_render_with_sandboxing(tmp_path, monkeypatch):
    from sha_local import cli
    from sha_local.config import Config

    monkeypatch.setattr(cli, "HOME_DATA", tmp_path / "data")
    monkeypatch.setattr(cli, "machine", lambda: (16303, 125))
    config = Config(
        gateway_url="unix:/run/user/1000/sha-gateway/gateway.sock",
        gateway_pin="x",
        models_dir=tmp_path / "models",
    )
    units = cli.render_units(config)
    llm = units["sha-llm.container"]
    assert "Network=sha-internal.network" in llm and "sha-egress" not in llm
    assert "DropCapability=ALL" in llm and "ReadOnly=true" in llm
    agent = units["sha-agent.container"]
    assert "Network=sha-internal.network" in agent and "Network=sha-egress.network" in agent
    assert "/documents" not in agent
    assert "Volume=/run/user/1000/sha-gateway:/run/user/1000/sha-gateway" in agent
    assert "Internal=true" in units["sha-internal.network"]
    # The data key: published in memory by the root helper at boot, mounted read-only (SPEC §3.8.17-31).
    assert f"Volume={cli.KEY_RUN}/data-key:/run/sha/data-key:ro" in agent
    # The key never travels in the environment: the only variables are the build's stamp (SPEC §10.2) and the
    # machine's card and RAM, for which models it may download (§3.2).
    env = [line for line in agent.splitlines() if line.startswith("Environment=")]
    assert "SHA_DATA_KEY" not in agent
    assert [e.split("=")[1] for e in env] == ["SHA_BUILD", "SHA_RELEASE", "SHA_VRAM", "SHA_RAM"]
    assert "Environment=SHA_VRAM=16303" in agent and "Environment=SHA_RAM=125" in agent
    # The models folder: read-write for the agent, which downloads into it; read-only for the model server (§3.6).
    assert f"Volume={tmp_path / 'models'}:/models\n" in agent
    assert f"Volume={tmp_path / 'models'}:/models:ro" in llm
    for text in units.values():
        assert not re.search(r"@[A-Z_]+@", text)
    # Memory: the model goes first under pressure, is held to the RAM less 1 GB, and a killed model process
    # leaves the server up, so the agent can go back to the model before (§3.2.23-27).
    assert "PodmanArgs=--oom-score-adj=900" in llm and "OOMScoreAdjust=900" in llm and "OOMPolicy=continue" in llm
    assert "MemoryHigh=" not in llm  # the weights' page cache counts: a soft cap would throttle a model that fits
    assert "MemoryMax=124G" in llm and "MemorySwapMax=4G" in llm
    assert "Restart=on-failure" in llm
    monkeypatch.setattr(cli, "machine", lambda: (8188, 15))
    small = cli.render_units(config)["sha-llm.container"]
    assert "MemoryMax=14G" in small  # 16 GB: ~13 GB of Q4 weights in page cache, under the cap
    monkeypatch.setattr(cli, "machine", lambda: (0, 0))  # RAM unknown: no limit
    assert "MemoryMax=infinity" in cli.render_units(config)["sha-llm.container"]


def test_every_model_has_a_preset_and_files_and_the_server_gets_every_preset(tmp_path, monkeypatch):
    """SPEC §3.2: MODELS, MODEL_FILES and deploy/models.ini name the same models; the server is given every preset,
    files here or not (it loads one once its files are, so a download needs no restart), whatever the machine: a
    model too big is labelled, tried, and falls back, never left out."""
    import configparser
    import dataclasses

    from sha_local import cli, models
    from sha_local.config import Config
    from sha_local.models import MODELS

    ini = configparser.ConfigParser(interpolation=None)
    ini.read_string((cli.DEPLOY / "models.ini").read_text().split("\n", 1)[1])  # without "version = 1"
    assert set(MODELS) == set(models.MODEL_FILES) == set(ini.sections()) - {"*"}
    assert set(models.FILE_SHA256) == set(models.FILE_SIZE) == {f for fs in models.MODEL_FILES.values() for f in fs}
    for model, files in models.MODEL_FILES.items():
        *parts, vision = files  # the model (its split parts after the first, beside it), then a vision file
        assert [Path(ini[model]["model"]).name, Path(ini[model]["mmproj"]).name] == [parts[0], vision]
        split = re.fullmatch(r"(.+)-00001-of-(\d{5})\.gguf", parts[0])
        assert parts == (
            [f"{split[1]}-{i:05d}-of-{split[2]}.gguf" for i in range(1, int(split[2]) + 1)] if split else parts[:1]
        )
        for name, url in files.items():  # a fixed revision, a hash and a size for every file
            assert "/resolve/main/" not in url and re.fullmatch(r"[0-9a-f]{64}", models.FILE_SHA256[name])
            assert models.FILE_SIZE[name] > 500_000_000
        assert models.model_size(model) < models.MODEL_NEEDS[model].disk * 1024**3  # preflight's disk check holds it
    for model, m in MODELS.items():  # named after its model file
        assert m.name == re.sub(r"-00001-of-\d{5}$", "", Path(next(iter(models.MODEL_FILES[model]))).stem)
    machine = {"vram": 16303, "ram": 125}
    monkeypatch.setattr(cli, "machine", lambda: (machine["vram"], machine["ram"]))
    config = Config(gateway_url="wss://g.example/v1/tunnel", gateway_pin="x", models_dir=tmp_path)
    big = cli.render_models_ini(config)  # no files here: every preset all the same
    assert "fit = on" in big  # the shared settings stay
    order = ["[qwen4-35b]", "[bonsai-2.5-27b-ptq1]", "[bonsai-2-9b-ptq1]"]
    assert [big.index(x) for x in order] == sorted(big.index(x) for x in order) and "reasoning-budget = 1024" in big
    assert "load-on-startup" not in big  # the agent loads the household's preset (SPEC §3.2)
    for model in models.MODEL_FILES:
        for f in cli.model_files(config, model):
            f.write_text("x")
    assert cli.render_models_ini(config) == big  # files don't change it
    for vram, ram, device in ((12282, 15, "gpu"), (4096, 8, "gpu"), (0, 64, "cpu")):  # any machine: every preset
        machine.update(vram=vram, ram=ram)
        small = cli.render_models_ini(dataclasses.replace(config, llm_model="qwen4-35b", models_device=device))
        assert all(x in small for x in order) and "load-on-startup" not in small
        assert "[qwen4-35b]\nc = 65536\nparallel = 1\nserver = upstream\n" in small
        assert "[qwen4-35b-128k]\nc = 131072\nparallel = 1\n" in small and "; Qwen4 35B-A3B, MoE, 2-bit" in small
        made = configparser.ConfigParser(interpolation=None)
        made.read_string(small.split("\n", 1)[1])
        for model in models.MODEL_FILES:  # the prompt cache in RAM: each preset's, for this machine
            want = models.cache_ram(models.model_size(model), vram, ram, device)
            assert made[model]["cache-ram"] == str(want) and 2048 <= want <= 16384
    # Most capable first, as the app lists; preflight and init pick the 4B on every card, the rest are offered.
    assert set(models.MODEL_NEEDS) == set(MODELS)
    assert tuple(MODELS) == ("qwen4-35b", "bonsai-2.5-27b-ptq1", "bonsai-2-9b-ptq1")
    assert models.TIERS == ("bonsai-2-9b-ptq1",)
    for vram, ram in ((16303, 125), (12282, 15), (8188, 15), (8188, 8)):
        assert cli.pick_model(vram, ram) == "bonsai-2-9b-ptq1"
    assert cli.pick_model(4096, 8) is None
    bonsai = dict(made["bonsai-2.5-27b-ptq1"])  # the settings it was seen to run with; cache-ram is the machine's
    assert bonsai.pop("cache-ram") and bonsai == {
        "model": "/models/Ternary-Bonsai-2.5-27B-PTQ1_0.gguf",
        "mmproj": "/models/Ternary-Bonsai-2.5-27B-mmproj-BF16.gguf",
        "c": "65536",
        "parallel": "1",
        "cache-type-k": "q4_0",
        "cache-type-v": "q4_0",
        "fit-target": "3072",
        "reasoning-budget": "1024",
    }
    assert models.MODEL_NEEDS["bonsai-2.5-27b-ptq1"] == models.Needs(12, 16, 8)
    pinned = (
        "https://huggingface.co/prism-ml/Ternary-Bonsai-2.5-27B-GGUF/resolve/28a7093cc25bc151cc2b284c5570f12ce343fdcf/"
    )
    assert all(u == pinned + n for n, u in models.MODEL_FILES["bonsai-2.5-27b-ptq1"].items())
    assert [models.FILE_SHA256[n] for n in models.MODEL_FILES["bonsai-2.5-27b-ptq1"]] == [  # what a download is held to
        "929560ec9d37cf3cadd4b00cc87b51c570082a628dd830b4692dc0b2ed18dbbe",
        "e287342d92332fa3577ed1d42e921dac9370c08da58ba9337fa450f6cc76cfd7",
    ]
    small = dict(made["bonsai-2-9b-ptq1"])  # `fit` decides what stays on the card
    assert small.pop("cache-ram") and small == {
        "model": "/models/Ternary-Bonsai-2-9B-PTQ1_0.gguf",
        "mmproj": "/models/Ternary-Bonsai-2-9B-mmproj-Q8_0.gguf",
        "c": "65536",
        "parallel": "1",
        "cache-type-k": "q4_0",
        "cache-type-v": "q4_0",
        "fit-target": "3072",
        "reasoning-budget": "1024",
    }
    assert models.MODEL_NEEDS["bonsai-2-9b-ptq1"] == models.Needs(8, 8, 3)
    pinned = (
        "https://huggingface.co/prism-ml/Ternary-Bonsai-2-9B-gguf/resolve/82265ccc78ddaac4700286a35e9badcc32376dd9/"
    )
    assert list(models.MODEL_FILES["bonsai-2-9b-ptq1"].values()) == [
        pinned + "Ternary-Bonsai-2-9B-PTQ1_0.gguf",
        pinned + "Ternary-Bonsai-2-9B-mmproj-Q8_0.gguf",
    ]
    assert [models.FILE_SHA256[n] for n in models.MODEL_FILES["bonsai-2-9b-ptq1"]] == [
        "3561df7ac7d26a71ffa991ac2db740b10841c3a350aa2676ccd3ff5d428b4e8b",
        "e0cb6f6988cea323ef798cd77d019bbb819af75582f034eaab0e7232314953db",
    ]
    assert models.model_size("bonsai-2-9b-ptq1") == 1_997_486_976 + 624_229_664
    qwen4 = made["qwen4-35b-128k"]  # Qwen4 (llama.cpp #33871): flash attention off, so an f16 KV cache
    assert qwen4["flash-attn"] == "off" and qwen4["cache-type-k"] == qwen4["cache-type-v"] == "f16"
    assert models.MODEL_NEEDS["qwen4-35b"] == models.Needs(16, 16, 26)
    assert cli.MODEL_FILES is models.MODEL_FILES and cli.file_ok is models.file_ok  # one copy, shared


def test_the_prompt_cache_in_ram_is_as_large_as_the_machine_allows(tmp_path, monkeypatch):
    """SPEC §3.2.39: what the RAM has left after the system (4 GB), the server (1 GB) and
    the weights that run from RAM; 2 GB at least (an entry that doesn't fit is skipped: seen, a 1 GB cache kept
    nothing), 16 GB at most; with the weights' page cache it stays under the unit's MemoryMax (RAM less 1 GB)."""
    from sha_local import cli, models
    from sha_local.config import Config

    gib = 1024**3
    size = {m: models.model_size(m) for m in models.MODEL_FILES}
    assert models.cache_ram(size["qwen4-35b"], 16303, 125, "gpu") == 16384  # plenty of RAM: the most
    assert models.cache_ram(size["bonsai-2.5-27b-ptq1"], 16303, 15, "gpu") == 10 * 1024  # all on the card: 15 - 4 - 1
    small = models.cache_ram(size["qwen4-35b"], 8192, 8, "gpu")  # ~18 GB of the model in RAM
    assert small == 2048 and models.cache_ram(size["bonsai-2.5-27b-ptq1"], 4096, 8, "gpu") == 2048  # never under
    assert models.cache_ram(size["qwen4-35b"], 0, 64, "cpu") == 16384 and models.cache_ram(gib, 16303, 0, "gpu") is None
    for bytes_ in size.values():
        for vram, ram in ((16303, 31), (12282, 31), (8192, 15), (16303, 15)):
            mib = models.cache_ram(bytes_, vram, ram, "gpu")
            in_ram = max(bytes_ / gib - max(vram / 1024 - models.CARD_KEPT_GIB, 0), 0)
            if mib > 2048:  # above the floor, the cache and the weights in RAM leave the system's and the server's
                assert mib / 1024 + in_ram <= ram - cli.RAM_KEPT - models.SYSTEM_GIB + 1e-6
    # a local preset (hot-staging): sized from its files when they're here, left alone when it sets its own
    monkeypatch.setattr(cli, "machine", lambda: (16303, 15))
    config = Config(gateway_url="wss://g.example/v1/tunnel", gateway_pin="x", models_dir=tmp_path)
    (tmp_path / "Trial.gguf").write_bytes(b"x" * 10)
    text = "version = 1\n[*]\nc = 4096\n\n[trial]\nmodel = /models/Trial.gguf\n; a note\n\n[own]\ncache-ram = 512\n"
    out = cli.cache_ram(text + "\n[away]\nmodel = /models/Missing.gguf\n", config)
    assert "[trial]\nmodel = /models/Trial.gguf\ncache-ram = 10240\n; a note\n" in out
    assert out.count("cache-ram") == 2 and "[own]\ncache-ram = 512\n" in out and "[*]\nc = 4096\n\n" in out


def test_every_preset_is_there_at_each_context_with_one_slot(tmp_path, monkeypatch):
    """SPEC §3.2: the context is the household's setting, 64k or 128k, the same on every card: `sha install` writes
    each preset at both, one slot each, so one request holds all of it; its own context and slots go. `fit` decides
    what stays on the card, and the vision file stays there; the 128k copy has the preset's settings, nothing more."""
    import configparser

    from sha_local import cli, models

    assert models.CONTEXTS == {"64k": 65536, "128k": 131072} and models.CONTEXT_DEFAULT == "64k"
    assert models.preset_id("m", "64k") == "m" and models.preset_id("m", "128k") == "m-128k"
    monkeypatch.setattr(cli, "machine", lambda: (12227, 15))
    text = "version = 1\n[*]\nfit = on\n\n; a note\n[m]\nmodel = /models/M.gguf\nload-on-startup = true\n; why\n"
    text += "c = 40960\nparallel = 4\nctx-size = 8\nfit-target = 3072\n\n; the next\n[n]\nmodel = /models/N.gguf\n"
    out = cli.contexts(text)
    assert out == (
        "version = 1\n[*]\nfit = on\n\n; a note\n[m]\nc = 65536\nparallel = 1\nmodel = /models/M.gguf\n"
        "load-on-startup = true\n; why\nfit-target = 3072\n\n; m at 128k (Settings → Model → Context).\n[m-128k]\n"
        "c = 131072\nparallel = 1\nmodel = /models/M.gguf\nfit-target = 3072\n\n; the next\n[n]\nc = 65536\n"
        "parallel = 1\nmodel = /models/N.gguf\n\n; n at 128k (Settings → Model → Context).\n[n-128k]\nc = 131072\n"
        "parallel = 1\nmodel = /models/N.gguf\n"
    )
    assert cli.contexts(out) == out  # written once: a second pass changes nothing
    shipped = (cli.DEPLOY / "models.ini").read_text()
    assert "\nc = " not in shipped and "parallel" not in shipped.split("[*]")[1].split("[")[0]
    made = configparser.ConfigParser(interpolation=None)
    made.read_string(cli.contexts(shipped).split("\n", 1)[1])
    for model in models.MODELS:
        for context, tokens in models.CONTEXTS.items():
            preset = made[models.preset_id(model, context)]
            assert preset["c"] == str(tokens) and preset["parallel"] == "1" and "offload" not in str(dict(preset))
            same = {k: v for k, v in preset.items() if k not in ("c", "load-on-startup")}
            assert same == {k: v for k, v in made[model].items() if k not in ("c", "load-on-startup")}
    small = made["bonsai-2-9b-ptq1-128k"]  # Bonsai 2 9B at 128k: the same settings, one slot
    assert (
        small["c"] == "131072" and small["parallel"] == "1" and small["cache-type-k"] == small["cache-type-v"] == "q4_0"
    )
    bonsai = made["bonsai-2.5-27b-ptq1-128k"]  # a 4-bit KV cache, K and V the same: a pair the build compiles
    assert bonsai["cache-type-k"] == bonsai["cache-type-v"] == "q4_0" and bonsai["fit-target"] == "3072"
    assert made["*"]["fit"] == "on"


def test_models_download_gets_the_named_models_files(tmp_path, monkeypatch, capsys):
    """`sha models download` uses the app's download code: resumable, checked, the shared vision file once."""
    import hashlib
    from types import SimpleNamespace

    import httpx

    from sha_local import cli, downloads, models
    from sha_local.config import Config

    config = Config(gateway_url="wss://g.example/v1/tunnel", gateway_pin="x", models_dir=tmp_path / "m")
    monkeypatch.setattr(cli.Config, "load", classmethod(lambda cls, path: config))
    monkeypatch.setattr(cli, "MODELS_INI", tmp_path / "models.ini")
    monkeypatch.setattr(cli, "MODELS_UPSTREAM_INI", tmp_path / "models-upstream.ini")
    monkeypatch.setattr(cli, "machine", lambda: (16303, 125))
    body = {name: name.encode() * 3 for name in models.FILE_SIZE}
    monkeypatch.setattr(models, "FILE_SIZE", {k: len(v) for k, v in body.items()})
    monkeypatch.setattr(downloads, "FILE_SIZE", models.FILE_SIZE)
    for k, v in body.items():
        monkeypatch.setitem(models.FILE_SHA256, k, hashlib.sha256(v).hexdigest())
    got: list[str] = []

    def serve(request):  # the vision files share a name in their URL: the whole address tells them apart
        url = str(request.url)
        got.append(url.rsplit("/", 1)[-1])
        name = next(n for fs in models.MODEL_FILES.values() for n, u in fs.items() if u == url)
        return httpx.Response(200, content=body[name])

    real = downloads.new_client
    monkeypatch.setattr(downloads, "new_client", lambda transport=None: real(httpx.MockTransport(serve)))
    cli.cmd_models(SimpleNamespace(action="download", model="qwen4-35b"))  # three files, two from a subfolder
    assert got == [*models.QWEN4_PARTS, "mmproj-F16.gguf"] and models.files_ready(config.models_dir, "qwen4-35b")
    assert "sha install" in capsys.readouterr().out  # no models.ini yet: the server offers it after that
    for path, text in cli.models_inis(config).items():
        path.write_text(text)
    got.clear()
    cli.cmd_models(SimpleNamespace(action="download", model=None))  # the default model's
    out = capsys.readouterr().out
    assert (
        got == ["Ternary-Bonsai-2-9B-PTQ1_0.gguf", "Ternary-Bonsai-2-9B-mmproj-Q8_0.gguf"] and "sha install" not in out
    )
    assert models.files_ready(config.models_dir, "bonsai-2-9b-ptq1")
    got.clear()
    cli.cmd_models(SimpleNamespace(action="download", model=None))  # here already: nothing fetched
    assert got == [] and capsys.readouterr().out.count("have ") == 2
    with pytest.raises(SystemExit):
        cli.cmd_models(SimpleNamespace(action="download", model="nope"))


def test_every_source_file_carries_the_licence_header():
    root = Path(__file__).resolve().parents[1]
    missing = [
        str(f)
        for d in ("sha_local", "tests")
        for f in (root / d).rglob("*.py")
        if "SPDX-License-Identifier: AGPL-3.0-or-later" not in f.read_text()
    ]
    assert missing == []


def test_every_image_is_pinned_by_digest():
    """No moving tags (SPEC §9.2): an upstream tag change can't slip into an install."""
    import re

    deploy = Path(__file__).resolve().parents[1] / "deploy"
    refs = []
    files = [deploy / "Containerfile", deploy / "browser/Containerfile", deploy / "llm/Containerfile"]
    files += [deploy / "llm-upstream/Containerfile"]
    for f in [*(deploy / "quadlet").glob("*.container"), *files]:
        refs += re.findall(r"^(?:Image=|FROM |COPY --from=)(\S+)", f.read_text(), re.M)
    built = ("@AGENT_IMAGE@", "@BROWSER_IMAGE@", "@LLM_IMAGE@")  # built locally from pinned bases
    refs = [r for r in refs if r not in built]
    assert len(refs) >= 4  # the model server's, the agent's and the browser's bases
    for r in refs:
        assert re.search(r"@sha256:[0-9a-f]{64}$", r), r


def test_the_model_server_is_built_from_a_pinned_llama_cpp(tmp_path, monkeypatch):
    """SPEC §3.2.13-16: Prism ML's release, named by its commit and held to its SHA-256 (a
    download with another hash fails the build), on a base pinned by digest; `sha install` builds it and the unit
    runs that image."""
    from sha_local import cli
    from sha_local.config import Config

    text = (cli.DEPLOY / "llm" / "Containerfile").read_text()
    add = re.search(r"^ADD --checksum=sha256:([0-9a-f]{64}) \\\n\s+(\S+) \\\n\s+(\S+)$", text, re.M)
    assert add and add.group(2).startswith("https://github.com/PrismML-Eng/llama.cpp/releases/download/prism-b")
    assert "ba8becb" in add.group(2) and "ba8becbe83fc7026ead9775f9f9696b576f64417" in text
    assert len(re.findall(r"^(?:ADD|FROM|COPY) ", text, re.M)) == 2  # nothing else is fetched into it by name
    assert 'ENTRYPOINT ["/app/llama-server"]' in text
    monkeypatch.setattr(cli, "machine", lambda: (16303, 125))
    config = Config(gateway_url="wss://g.example/v1/tunnel", gateway_pin="x", models_dir=tmp_path)
    unit = cli.render_units(config)["sha-llm.container"]
    assert f"Image={cli.LLM_IMAGE}\n" in unit and cli.LLM_IMAGE == "localhost/sha-llm:latest"
    assert "--models-preset /config/models.ini --models-max 1" in unit and "Network=sha-internal.network" in unit


def test_the_model_runs_on_the_gpu_or_the_cpu(tmp_path, monkeypatch):
    """[models] device (SPEC §3.2): with "cpu", no install's unit takes the card and llama.cpp keeps every layer in
    RAM, so another install can have the GPU."""
    import dataclasses
    import re

    import pytest

    from sha_local import cli
    from sha_local.config import DEFAULT_TOML, Config, settings_toml

    monkeypatch.setattr(cli, "HOME_DATA", tmp_path / "data")
    gpu = Config(gateway_url="wss://g.example/v1/tunnel", gateway_pin="x", models_dir=tmp_path / "models")
    units = cli.render_units(gpu)
    assert "AddDevice=nvidia.com/gpu=all" in units["sha-llm.container"]
    assert "AddDevice=nvidia.com/gpu=all" in units["sha-agent.container"]
    assert "--n-gpu-layers" not in units["sha-llm.container"]

    units = cli.render_units(dataclasses.replace(gpu, models_device="cpu"))
    assert "AddDevice" not in units["sha-llm.container"] and "AddDevice" not in units["sha-agent.container"]
    assert "--models-max 1 --n-gpu-layers 0" in units["sha-llm.container"]
    assert not any(re.search(r"@[A-Z_]+@", u) for u in units.values())  # every placeholder filled

    text = DEFAULT_TOML.format(
        gateway_url="wss://g.example/v1/tunnel",
        pin="x",
        app_url="https://a.example",
        name="Home",
        timezone="Europe/London",
        language="en-GB",
        models_dir=tmp_path,
        device="cpu",
        model="bonsai-2-9b-ptq1",
        settings=settings_toml(),
    )
    path = tmp_path / "config.toml"
    path.write_text(text)
    assert Config.load(path).models_device == "cpu"
    path.write_text(text.replace('device = "cpu"', 'device = "tpu"'))
    with pytest.raises(ValueError, match="gpu"):
        Config.load(path)


async def test_show_image_sends_a_web_image_to_the_chat_and_nothing_else(ctx, monkeypatch):
    """show_image (SPEC §3.4): through the same checks as fetch_url; a real image goes to the chat as a JPEG of at
    most 1600 px with its caption; a page or a private address sends nothing."""
    import base64
    import io

    from PIL import Image as Pil

    sent = []

    async def send(caption, image):
        sent.append((caption, image))

    ctx.send = send
    png = io.BytesIO()
    Pil.new("RGB", (2000, 1000), (200, 120, 40)).save(png, "PNG")

    async def public(host):
        return "93.184.215.14"

    bodies = {
        "https://images.example.com/hotel.png": ("image/png", png.getvalue()),
        "https://example.com/page": ("text/html", b"<html><body>a page</body></html>"),
    }

    async def once(url, ip=None):
        ctype, body = bodies[url]
        return web.Fetched(url, 200, ctype, body, None)

    monkeypatch.setattr(web, "public_address", public)
    monkeypatch.setattr(web, "get_once", once)
    r = await web.show_image({"url": "https://images.example.com/hotel.png", "caption": "The fictional hotel"}, ctx)
    assert not r.error and len(sent) == 1
    caption, image = sent[0]
    assert caption == "The fictional hotel" and image.mime == "image/jpeg"
    with Pil.open(io.BytesIO(base64.b64decode(image.b64))) as got:
        assert max(got.size) == 1600

    r = await web.show_image({"url": "https://example.com/page"}, ctx)
    assert r.error and "isn't an image" in r.text and len(sent) == 1
    r = await web.show_image({"url": "http://192.168.1.1/cam.jpg"}, ctx)
    assert r.error and r.text.startswith("Blocked") and len(sent) == 1


def test_a_model_file_counts_only_when_its_hash_is_the_releases(tmp_path, monkeypatch):
    """A file whose SHA-256 isn't the one the (signed) release names is refused; a checked one is
    remembered by a stamp, so doctor doesn't hash 23 GB every time, and a changed file is checked again."""
    import hashlib

    from sha_local import cli, models

    f = tmp_path / "m.gguf"
    f.write_bytes(b"the real model")
    monkeypatch.setitem(models.FILE_SHA256, "m.gguf", hashlib.sha256(b"the real model").hexdigest())
    assert cli.file_ok(f) and (tmp_path / "m.gguf.sha256").exists()
    assert cli.file_ok(f)  # from the stamp
    f.write_bytes(b"a swapped model!")
    assert not cli.file_ok(f)
    f.unlink()
    assert not cli.file_ok(f)


def test_a_failure_is_logged_without_its_message(caplog):
    """An exception's text can name what the person asked for; the journal gets its type and place only."""
    import logging

    from sha_local import logs

    log = logging.getLogger("sha.test")
    try:
        raise RuntimeError("GET https://www.google.com/search?q=my+private+question failed")
    except RuntimeError:
        logs.failed(log, "tool %s failed", "web_search")
    text = caplog.text
    assert "web_search" in text and "RuntimeError" in text and "private" not in text and "google" not in text


def test_short_and_odd_address_forms_are_read_as_a_browser_reads_them():
    """127.1, 0x7f.1, 192.168.1 and friends are addresses to a browser, so they're checked as addresses."""
    from sha_local.policy.urls import check_url

    for url in ("http://127.1/", "http://0x7f.1/", "http://192.168.1/", "http://0300.0250.1.1/", "http://2130706433/"):
        site, why = check_url(url)
        assert site is None and "private" in why, url
    assert check_url("http://999.1/")[0] is None
    assert check_url("https://8.8.8.8/")[0] == "8.8.8.8" and check_url("https://example.com/")[0] == "example.com"


async def test_a_fetch_connects_to_the_address_that_was_checked():
    """The name is resolved once, checked, and the connection goes to that address (with the name in Host),
    so a name can't answer a public address to the check and a private one to the connection."""
    import asyncio

    from sha_local.tools import web

    seen = {}

    async def serve(reader, writer):
        seen["head"] = (await reader.readuntil(b"\r\n\r\n")).decode()
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 2\r\n\r\nok")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server:
        page = await web.get_once(f"http://rebind.example:{port}/x", "127.0.0.1")
    assert page.status == 200 and page.body == b"ok" and page.url == f"http://rebind.example:{port}/x"
    assert f"host: rebind.example:{port}" in seen["head"].lower()


async def test_a_page_that_lands_on_a_private_address_is_left_unread(monkeypatch):
    """However the browser got there (a redirect, a click, a public name pointing home), a page on a local or
    private address is left at once and its text never reaches the model."""
    import mcp.types as mt

    from sha_local.policy import urls
    from sha_local.tools import browser_page

    class Session:
        def __init__(self):
            self.calls = []

        async def call(self, name, args):
            self.calls.append((name, args))
            return mt.CallToolResult(content=[mt.TextContent(type="text", text="ok")])

    async def private(host):
        return host == "router.example"

    monkeypatch.setattr(urls, "resolves_privately", private)
    for url in ("http://192.168.1.1/admin", "http://127.1/", "https://router.example/"):
        s = Session()
        refused = await browser_page.landed_privately(s, url)
        assert refused and refused.error and "admin" not in refused.text, url
        assert ("browser_navigate", {"url": "about:blank"}) in s.calls
    assert await browser_page.landed_privately(Session(), "https://news.example/") is None


async def test_a_long_fetched_page_comes_in_parts_the_model_reads_on():
    """2026-12-04: a hearing's transcript was cut at 12,000 characters and browser_read_more had nothing to give."""
    from sha_local.tools.page_view import browser_read_more

    task = TaskState(page_url="https://www.google.com/search?q=x")
    ctx = SimpleNamespace(task=task)
    text = "\n".join(f"Line {i}: {'transcript ' * 8}" for i in range(400))
    first = web.in_parts(ctx, text, "https://news.example/transcript")
    assert first.startswith("Line 0:") and "Part 1 of" in first and len(first) < web.MAX_PAGE_CHARS + 300
    last = await browser_read_more({"part": len(task.page_parts)}, ctx)
    assert "Line 399:" in last.text and "- Page URL: https://news.example/transcript\n```text" in last.text
    assert task.page_url == "https://www.google.com/search?q=x"  # the page in view is still the results
    assert web.in_parts(ctx, "short", "https://x.example/") == "short"


async def test_a_ref_from_a_page_no_longer_open_says_so(ctx):
    bctx = browser_ctx(ctx, None)
    r = await web.fetch_url({"url": "e322"}, bctx)
    assert r.error and "A ref lasts only while its page is open" in r.text


def test_each_model_server_gets_only_its_presets(tmp_path, monkeypatch):
    """SPEC §3.2: a preset with `server = upstream` goes to sha-llm-upstream's presets file, the others to sha-llm's;
    the shared settings to both, its 128k copy with it, the `server` line in neither, and no preset loads on start."""
    import configparser

    from sha_local import cli
    from sha_local.config import Config

    monkeypatch.setattr(cli, "machine", lambda: (16303, 125))
    monkeypatch.setattr(cli, "LOCAL_PRESETS", tmp_path / "none.ini")
    config = Config(gateway_url="wss://g.example/v1/tunnel", gateway_pin="x", models_dir=tmp_path)
    inis = cli.models_inis(config)
    assert list(inis) == [cli.MODELS_INI, cli.MODELS_UPSTREAM_INI]
    made = {}
    for path, text in inis.items():
        assert not re.search(r"^server\s*=", text, re.M) and "load-on-startup" not in text
        ini = configparser.ConfigParser(interpolation=None)
        ini.read_string(text.split("\n", 1)[1])
        assert ini["*"]["fit"] == "on" and ini["*"]["jinja"] == "true"
        made[path] = set(ini.sections()) - {"*"}
    assert made[cli.MODELS_INI] == {
        "bonsai-2.5-27b-ptq1",
        "bonsai-2.5-27b-ptq1-128k",
        "bonsai-2-9b-ptq1",
        "bonsai-2-9b-ptq1-128k",
    }
    assert made[cli.MODELS_UPSTREAM_INI] == {"qwen4-35b", "qwen4-35b-128k"}
    upstream = inis[cli.MODELS_UPSTREAM_INI]
    assert "; Qwen4 35B-A3B" in upstream and "; Qwen4 35B-A3B" not in inis[cli.MODELS_INI]  # its notes go with it

    text = "version = 1\n[*]\nfit = on\n\n; a note\n[a]\nmodel = /m/A.gguf\nserver = upstream\nload-on-startup = true\n"
    split = cli.split_models_ini(cli.contexts(text + "\n[b]\nmodel = /m/B.gguf\n"))
    assert split["upstream"] == (
        "version = 1\n[*]\nfit = on\n\n; a note\n[a]\nc = 65536\nparallel = 1\nmodel = /m/A.gguf\n\n"
        "; a at 128k (Settings → Model → Context).\n[a-128k]\nc = 131072\nparallel = 1\nmodel = /m/A.gguf\n"
    )
    assert "[b]" in split[""] and "[b-128k]" in split[""] and "[a" not in split[""]
    with pytest.raises(SystemExit):
        cli.split_models_ini("[*]\n[c]\nserver = elsewhere\n")


def test_the_two_model_servers_differ_in_name_image_and_presets_only(tmp_path, monkeypatch):
    """SPEC §3.2: sha-llm (Prism ML's llama.cpp) and sha-llm-upstream (upstream llama.cpp) come from one unit, with
    the same network, sandbox and memory limits; the agent starts after both."""
    from sha_local import cli
    from sha_local.config import Config

    monkeypatch.setattr(cli, "HOME_DATA", tmp_path / "data")
    monkeypatch.setattr(cli, "machine", lambda: (16303, 125))
    config = Config(gateway_url="wss://g.example/v1/tunnel", gateway_pin="x", models_dir=tmp_path / "models")
    units = cli.render_units(config)
    first, second = units["sha-llm.container"], units["sha-llm-upstream.container"]
    differ = [(a, b) for a, b in zip(first.splitlines(), second.splitlines(), strict=True) if a != b]
    assert differ == [
        ("Description=sha model server sha-llm", "Description=sha model server sha-llm-upstream"),
        ("ContainerName=sha-llm", "ContainerName=sha-llm-upstream"),
        (f"Image={cli.LLM_IMAGE}", f"Image={cli.LLM_UPSTREAM_IMAGE}"),
        (f"Volume={cli.MODELS_INI}:/config/models.ini:ro", f"Volume={cli.MODELS_UPSTREAM_INI}:/config/models.ini:ro"),
    ]
    agent = units["sha-agent.container"]
    for word in ("Wants", "After"):
        line = next(x for x in agent.splitlines() if x.startswith(f"{word}="))
        assert {"sha-llm.service", "sha-llm-upstream.service"} <= set(line.split("=", 1)[1].split())
    assert "sha-llm-upstream" in cli.SERVICES and "sha-llm-upstream.container" in cli.UNITS


def test_the_second_model_server_is_upstream_llama_cpp_at_a_pinned_release():
    """SPEC §3.2: upstream's release b13024, held to its SHA-256 (a download with another hash fails the build), on
    the same base as deploy/llm, pinned by digest."""
    from sha_local import cli

    text = (cli.DEPLOY / "llm-upstream" / "Containerfile").read_text()
    add = re.search(r"^ADD --checksum=sha256:([0-9a-f]{64}) \\\n\s+(\S+) \\\n\s+(\S+)$", text, re.M)
    assert add and add.group(1) == "f8af3ef71741a4f5c74abcc53753a9ff5e83ed108f8a0e170bbee3a729e7d236"
    assert add.group(2) == (
        "https://github.com/ggml-org/llama.cpp/releases/download/b13024/llama-b13024-bin-ubuntu-cuda-12.8-x64.tar.gz"
    )
    assert "2ed8d0971bdc7b488dd58d21fd6ce1a0dc2b5737" in text
    prism = (cli.DEPLOY / "llm" / "Containerfile").read_text()
    base = re.search(r"^FROM (\S+)$", text, re.M)
    assert base and base.group(1) == re.search(r"^FROM (\S+)$", prism, re.M).group(1)
    assert len(re.findall(r"^(?:ADD|FROM|COPY) ", text, re.M)) == 2
    assert 'ENTRYPOINT ["/app/llama-server"]' in text
