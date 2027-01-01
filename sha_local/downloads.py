# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Model downloads: from the app's Settings → Model, and `sha models download`.

Each file comes from its pinned address into `<name>.part`, resuming with a Range request, and is checked against
its pinned SHA-256 before it takes its name; a file that doesn't match is deleted. One download at a time (a lock
in the models folder, which the CLI takes too). The app's download is kept in `data/download.json`, so a restart
resumes it; a cancel deletes its `.part` files and its state. The model server already lists every preset this
machine runs (`models.ini`), so a model is ready once its files are: no restart.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import fcntl
import logging
import shutil
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

import httpx

from . import logs
from .models import (
    DOWNLOAD_SPARE,
    FILE_SHA256,
    FILE_SIZE,
    MODEL_FILES,
    file_ok,
    sha256_of,
    stamped,
    write_stamp,
)
from .vault import Vault

log = logging.getLogger("sha.downloads")

FILE = "download.json"
LOCK = ".download.lock"
EVERY = 1.0  # seconds between progress messages, at most
TRIES = 5  # attempts at one file before it fails; any progress starts the count again
BACKOFF = (2, 5, 15, 30, 60)
CHUNK = 1 << 20


class DownloadError(Exception):
    def __init__(self, code: str, **extra) -> None:
        super().__init__(code)
        self.code = code
        self.extra = extra


def part_of(path: Path) -> Path:
    return path.with_name(path.name + ".part")


def remaining(models_dir: Path, model: str, data_dir: Path) -> int:
    """Bytes still to fetch for the model: files not checked yet, less what their `.part` files hold."""
    left = 0
    for name in MODEL_FILES[model]:
        if stamped(models_dir / name, data_dir):
            continue
        part = part_of(models_dir / name)
        have = part.stat().st_size if part.exists() else 0
        left += max(FILE_SIZE[name] - have, 0)
    return left


def lock(models_dir: Path):
    """The models folder's download lock, or DownloadError("download_busy") when another holds it."""
    f = open(models_dir / LOCK, "a")  # noqa: SIM115 (held until released)
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.close()
        raise DownloadError("download_busy") from None
    return f


def check_space(models_dir: Path, need: int) -> None:
    free = shutil.disk_usage(models_dir).free
    if free < need + DOWNLOAD_SPARE:
        raise DownloadError("no_space", need=need + DOWNLOAD_SPARE, free=free)


async def fetch(client: httpx.AsyncClient, url: str, part: Path, size: int, on_bytes: Callable[[int], None]) -> None:
    """Fetch `url` into `part` until it holds `size` bytes, resuming what's there; retried a few times."""
    tries = 0
    while True:
        have = part.stat().st_size if part.exists() else 0
        if have > size:
            part.unlink()
            have = 0
        if have == size:
            return
        start = have
        try:
            headers = {"Range": f"bytes={have}-"} if have else {}
            async with client.stream("GET", url, headers=headers) as r:
                if r.status_code == 416:  # the server says it's complete or past the end: start again
                    part.unlink(missing_ok=True)
                    raise httpx.HTTPError("range not satisfiable")
                if r.status_code == 200 and have:  # the server ignored the range: from the start
                    on_bytes(-have)
                    have = start = 0
                elif r.status_code not in (200, 206):
                    raise httpx.HTTPError(f"HTTP {r.status_code}")
                with part.open("ab" if have else "wb") as f:
                    async for chunk in r.aiter_bytes(CHUNK):
                        if have + len(chunk) > size:
                            part.unlink(missing_ok=True)
                            raise DownloadError("bad_file")
                        f.write(chunk)
                        have += len(chunk)
                        on_bytes(len(chunk))
            if have == size:
                return
            raise httpx.HTTPError("ended early")
        except (httpx.HTTPError, httpx.StreamError) as e:
            if have > start:
                tries = 0  # it moved on: a fresh count
            if tries >= TRIES:
                raise DownloadError("download_failed") from e
            await asyncio.sleep(BACKOFF[min(tries, len(BACKOFF) - 1)])
            tries += 1
        except OSError as e:
            raise DownloadError("no_space" if e.errno == errno.ENOSPC else "download_failed") from e


async def get_file(
    client: httpx.AsyncClient,
    models_dir: Path,
    data_dir: Path,
    name: str,
    url: str,
    on_bytes: Callable[[int], None],
    on_checking: Callable[[], Awaitable[None]],
) -> None:
    """One file of a model, fetched and checked; skipped when it's here and checked already. A file that isn't the
    one this release names is deleted."""
    target = models_dir / name
    if stamped(target, data_dir):
        return
    if target.exists():
        await on_checking()
        if await asyncio.to_thread(file_ok, target, data_dir):
            return
        target.unlink()  # not the file this release names
    part = part_of(target)
    await fetch(client, url, part, FILE_SIZE[name], on_bytes)
    await on_checking()
    if await asyncio.to_thread(sha256_of, part) != FILE_SHA256[name]:
        part.unlink(missing_ok=True)
        raise DownloadError("bad_file")
    part.rename(target)
    write_stamp(target, data_dir)


def new_client(transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        follow_redirects=True, timeout=httpx.Timeout(60, connect=30), transport=transport, trust_env=False
    )


class Downloads:
    """The app's model download: one at a time for the household, its progress sent with the `model` listing."""

    def __init__(
        self,
        vault: Vault,
        data_dir: Path,
        models_dir: Path,
        notify: Callable[[], Awaitable[None]],
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.vault = vault
        self.path = data_dir / FILE
        self.data_dir = data_dir
        self.models_dir = models_dir
        self.notify = notify
        self.transport = transport
        self.task: asyncio.Task | None = None
        self.checking: asyncio.Task | None = None  # files here but not checked yet, at start
        saved = vault.read_json(self.path, None) if self.path.exists() else None
        ok = isinstance(saved, dict) and saved.get("model") in MODEL_FILES and isinstance(saved.get("total"), int)
        self.state: dict | None = saved if ok else None
        self._sent = 0.0

    def status(self) -> dict | None:
        if self.state is None:
            return None
        return {
            k: self.state[k] for k in ("model", "done", "total", "state", "code", "need", "free") if k in self.state
        }

    def _stamped(self, name: str) -> bool:
        return stamped(self.models_dir / name, self.data_dir)

    def running(self) -> bool:
        return self.task is not None and not self.task.done()

    def resume(self) -> None:
        """At start: a download the agent's stop interrupted goes on; otherwise model files put here by hand (or
        before stamps) are checked once, so their models can be offered."""
        if self.state is not None and self.state.get("state") in ("downloading", "checking") and not self.running():
            self._begin(self.state["model"], self.state["total"])
        else:
            self.checking = asyncio.create_task(self._check_present())

    async def _check_present(self) -> None:
        unchecked = [p for p in (self.models_dir / n for n in FILE_SIZE) if p.exists() and not self._stamped(p.name)]
        for path in unchecked:
            try:
                await asyncio.to_thread(file_ok, path, self.data_dir)
            except OSError:
                log.info("couldn't check a model file")
        if unchecked:
            await self._send()

    async def start(self, model: str) -> str | None:
        """Start the model's download; an error code when it can't start."""
        if model not in MODEL_FILES:
            return "bad_model"
        if self.running():
            return None if self.state and self.state["model"] == model else "download_busy"
        if all(self._stamped(f) for f in MODEL_FILES[model]):
            return None  # here already
        total = sum(FILE_SIZE[f] for f in MODEL_FILES[model] if not self._stamped(f))
        self._begin(model, total)
        return None

    async def cancel(self) -> str | None:
        """Stop the download and delete what it fetched; the model it was, or None."""
        if self.state is None:
            return None
        model = self.state["model"]
        if self.task is not None:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self.task
        self.task = None
        for name in MODEL_FILES[model]:
            part_of(self.models_dir / name).unlink(missing_ok=True)
        self.path.unlink(missing_ok=True)
        self.state = None
        await self._send()
        return model

    def _begin(self, model: str, total: int) -> None:
        done = max(total - remaining(self.models_dir, model, self.data_dir), 0)
        self.state = {"model": model, "done": done, "total": total, "state": "downloading"}
        self._save()
        self.task = asyncio.create_task(self._run(model))

    def _save(self) -> None:
        self.vault.write_json(self.path, self.state)

    async def _send(self) -> None:
        self._sent = time.monotonic()
        try:
            await self.notify()
        except Exception:
            logs.failed(log, "sending download progress failed")

    def _bytes(self, n: int) -> None:
        if self.state is not None:
            self.state["done"] = max(self.state["done"] + n, 0)

    async def _phase(self, phase: str) -> None:
        if self.state is not None and self.state["state"] != phase:
            self.state["state"] = phase
            self._save()
            await self._send()

    async def _run(self, model: str) -> None:
        held = None
        try:
            held = lock(self.models_dir)
            check_space(self.models_dir, remaining(self.models_dir, model, self.data_dir))
            await self._send()
            async with new_client(self.transport) as client:
                ticker = asyncio.create_task(self._tick())
                try:
                    for name, url in MODEL_FILES[model].items():
                        await self._phase("downloading")
                        await get_file(
                            client,
                            self.models_dir,
                            self.data_dir,
                            name,
                            url,
                            self._bytes,
                            lambda: self._phase("checking"),
                        )
                finally:
                    ticker.cancel()
            log.info("downloaded %s", model)
            self.state = None
            self.path.unlink(missing_ok=True)
            await self._send()  # ready now: every device sees it, nobody's model changes
        except DownloadError as e:
            log.info("download of %s failed: %s", model, e.code)
            if self.state is not None:
                self.state = {**self.state, "state": "error", "code": e.code, **e.extra}
                self._save()
            await self._send()
        except OSError as e:
            log.info("download of %s failed: %s", model, type(e).__name__)
            if self.state is not None:
                code = "no_space" if e.errno == errno.ENOSPC else "download_failed"
                self.state = {**self.state, "state": "error", "code": code}
                self._save()
            await self._send()
        finally:
            if held is not None:
                held.close()

    async def _tick(self) -> None:
        """Progress, at most once a second, while it moves."""
        last = -1
        while True:
            await asyncio.sleep(EVERY)
            if self.state is not None and self.state["done"] != last and time.monotonic() - self._sent >= EVERY:
                last = self.state["done"]
                await self._send()
