# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""Model downloads from the app (SPEC §3.2): resumable, checked, one at a time, kept across a restart."""

import asyncio
import hashlib
import os

import httpx
import pytest

from sha_local import downloads, models
from sha_local.vault import Vault

SIZE = 1000


def body(name: str) -> bytes:
    return (name.encode() * SIZE)[:SIZE]


@pytest.fixture
def small(monkeypatch):
    """Every model file 1000 bytes, with the hash of its made-up content; no waiting between tries."""
    for name in models.FILE_SIZE:
        monkeypatch.setitem(models.FILE_SIZE, name, SIZE)
        monkeypatch.setitem(models.FILE_SHA256, name, hashlib.sha256(body(name)).hexdigest())
    monkeypatch.setattr(downloads, "CHUNK", 100)
    monkeypatch.setattr(downloads, "BACKOFF", (0,))
    monkeypatch.setattr(downloads, "EVERY", 0.01)


def name_of(url: str) -> str:
    return next(n for fs in models.MODEL_FILES.values() for n, u in fs.items() if u == url)


class Server:
    """The model host: honours Range, counts requests; `hold` stops it mid-file until released."""

    def __init__(self, wrong: set[str] | None = None, ranges: bool = True) -> None:
        self.asked: list[tuple[str, str]] = []
        self.wrong = wrong or set()
        self.ranges = ranges
        self.hold = None  # an asyncio.Event: the stream waits on it after its first chunk
        self.fail = 0  # requests to fail before answering

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        name = name_of(str(request.url))
        rng = request.headers.get("range", "")
        self.asked.append((name, rng))
        if self.fail:
            self.fail -= 1
            raise httpx.ConnectError("offline")
        data = b"x" * SIZE if name in self.wrong else body(name)
        start = int(rng[6:-1]) if rng and self.ranges else 0
        hold = self.hold

        async def stream():
            yield data[start : start + 100]
            if hold is not None:
                await hold.wait()
            yield data[start + 100 :]

        return httpx.Response(206 if start else 200, content=stream())


def make(tmp_path, server, vault=None):
    vault = vault or Vault(tmp_path / "data", os.urandom(32))
    (tmp_path / "models").mkdir(exist_ok=True)
    sent: list = []

    async def notify():
        sent.append(d.status())

    d = downloads.Downloads(vault, tmp_path / "data", tmp_path / "models", notify, httpx.MockTransport(server))
    d.sent = sent
    return d


async def finish(d):
    while d.running():
        await asyncio.sleep(0.005)


async def test_a_download_resumes_from_its_part_file_and_is_checked(tmp_path, small):
    server = Server()
    d = make(tmp_path, server)
    m = tmp_path / "models"
    big, vision = models.MODEL_FILES["bonsai-2-9b-ptq1"]
    (m / f"{big}.part").write_bytes(body(big)[:400])  # left from before
    assert await d.start("bonsai-2-9b-ptq1") is None
    assert d.status()["total"] == 2 * SIZE and d.status()["done"] == 400
    await finish(d)
    assert server.asked == [(big, "bytes=400-"), (vision, "")]
    assert (m / big).read_bytes() == body(big) and not (m / f"{big}.part").exists()
    assert models.files_ready(m, "bonsai-2-9b-ptq1") and d.status() is None
    assert not (tmp_path / "data" / downloads.FILE).exists()
    assert "checking" in [s and s["state"] for s in d.sent] and d.sent[-1] is None  # done: ready, no state


async def test_a_server_ignoring_the_range_starts_the_file_again(tmp_path, small):
    server = Server(ranges=False)
    d = make(tmp_path, server)
    big, _ = models.MODEL_FILES["bonsai-2-9b-ptq1"]
    (tmp_path / "models" / f"{big}.part").write_bytes(body(big)[:400])
    await d.start("bonsai-2-9b-ptq1")
    await finish(d)
    assert (tmp_path / "models" / big).read_bytes() == body(big)


async def test_a_file_that_isnt_the_releases_is_deleted(tmp_path, small):
    big, _ = models.MODEL_FILES["bonsai-2-9b-ptq1"]
    d = make(tmp_path, Server(wrong={big}))
    await d.start("bonsai-2-9b-ptq1")
    await finish(d)
    assert d.status() == {"model": "bonsai-2-9b-ptq1", "done": SIZE, "total": 2 * SIZE, "state": "error",
                          "code": "bad_file"}  # fmt: skip
    assert not any((tmp_path / "models").glob("*.gguf*"))


async def test_not_enough_space_says_how_much(tmp_path, small, monkeypatch):
    monkeypatch.setattr(downloads.shutil, "disk_usage", lambda p: type("U", (), {"free": 5 * 1024**3})())
    monkeypatch.setitem(models.FILE_SIZE, next(iter(models.MODEL_FILES["bonsai-2.5-27b-ptq1"])), 22 * 1024**3)
    server = Server()
    d = make(tmp_path, server)
    await d.start("bonsai-2.5-27b-ptq1")
    await finish(d)
    st = d.status()
    assert st["state"] == "error" and st["code"] == "no_space" and server.asked == []
    assert st["need"] == 22 * 1024**3 + SIZE + downloads.SPARE and st["free"] == 5 * 1024**3


async def test_one_download_at_a_time_and_cancel_deletes_it(tmp_path, small):
    server = Server()
    server.hold = asyncio.Event()
    d = make(tmp_path, server)
    m = tmp_path / "models"
    big, _ = models.MODEL_FILES["bonsai-2-9b-ptq1"]
    assert await d.start("bonsai-2-9b-ptq1") is None
    while d.status()["done"] < 100:  # mid-file
        await asyncio.sleep(0.005)
    assert await d.start("qwen4-35b") == "download_busy"
    assert await d.start("bonsai-2-9b-ptq1") is None  # the same one: nothing new
    assert (tmp_path / "data" / downloads.FILE).exists()
    assert await d.cancel() == "bonsai-2-9b-ptq1"
    assert not (m / f"{big}.part").exists() and not (tmp_path / "data" / downloads.FILE).exists()
    assert d.status() is None and d.sent[-1] is None
    assert await d.cancel() is None


async def test_another_download_holding_the_folder_is_busy(tmp_path, small):
    (tmp_path / "models").mkdir()
    held = downloads.lock(tmp_path / "models")  # `sha models download` running
    d = make(tmp_path, Server())
    await d.start("bonsai-2-9b-ptq1")
    await finish(d)
    held.close()
    assert d.status()["code"] == "download_busy"


async def test_a_restart_resumes_the_download(tmp_path, small):
    server = Server()
    server.hold = asyncio.Event()
    vault = Vault(tmp_path / "data", os.urandom(32))
    d = make(tmp_path, server, vault=vault)
    m = tmp_path / "models"
    big, _ = models.MODEL_FILES["bonsai-2-9b-ptq1"]
    await d.start("bonsai-2-9b-ptq1")
    while d.status()["done"] < 100:  # mid-file
        await asyncio.sleep(0.005)
    d.task.cancel()  # the agent stops: the part file and the state stay
    with pytest.raises(asyncio.CancelledError):
        await d.task
    assert (m / f"{big}.part").stat().st_size == 100 and (tmp_path / "data" / downloads.FILE).exists()

    server.hold = None
    again = make(tmp_path, server, vault=vault)
    assert again.status()["model"] == "bonsai-2-9b-ptq1"
    again.resume()
    await finish(again)
    assert (big, "bytes=100-") in server.asked and models.files_ready(m, "bonsai-2-9b-ptq1")


async def test_a_vision_file_already_here_is_kept(tmp_path, small):
    server = Server()
    d = make(tmp_path, server)
    m = tmp_path / "models"
    big, vision = models.MODEL_FILES["bonsai-2.5-27b-ptq1"]
    (m / vision).write_bytes(body(vision))  # not stamped yet
    await d.start("bonsai-2.5-27b-ptq1")
    await finish(d)
    assert server.asked == [(big, "")] and models.files_ready(m, "bonsai-2.5-27b-ptq1")
    server.asked.clear()
    assert await d.start("bonsai-2.5-27b-ptq1") is None and not d.running() and server.asked == []  # here already


async def test_any_model_may_be_downloaded_and_only_a_known_one(tmp_path, small):
    """SPEC §3.2: how a model suits the machine is a label, never a refusal: one that probably won't fit is
    downloaded all the same (and tried before it's used); only an unknown one is refused."""
    server = Server()
    d = make(tmp_path, server)
    assert await d.start("nope") == "bad_model" and server.asked == [] and d.status() is None
    assert await d.start("qwen4-35b") is None
    await finish(d)
    assert models.files_ready(tmp_path / "models", "qwen4-35b")


async def test_a_failing_host_is_tried_again_then_fails(tmp_path, small):
    server = Server()
    server.fail = 2
    d = make(tmp_path, server)
    await d.start("bonsai-2-9b-ptq1")
    await finish(d)
    assert d.status() is None  # two failures, then it went on
    server.fail = 100
    d2 = make(tmp_path, server)
    await d2.start("qwen4-35b")
    await finish(d2)
    assert d2.status()["code"] == "download_failed"


async def test_files_put_here_by_hand_are_checked_at_start(tmp_path, small):
    d = make(tmp_path, Server())
    m = tmp_path / "models"
    for name in models.MODEL_FILES["bonsai-2-9b-ptq1"]:
        (m / name).write_bytes(body(name))
    (m / next(iter(models.MODEL_FILES["qwen4-35b"]))).write_bytes(b"not it")
    assert not models.files_ready(m, "bonsai-2-9b-ptq1")
    d.resume()
    await d.checking
    assert models.files_ready(m, "bonsai-2-9b-ptq1") and not models.files_ready(m, "qwen4-35b")
    assert d.sent == [None] and not d.running()
