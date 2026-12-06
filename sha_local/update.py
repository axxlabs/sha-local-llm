# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""Release updates (SPEC §3.9 `sha update`, §10.2).

A release install lives in `~/releases/<n>` (the `sha` user's home, §3.6) with `current` pointing at the one
running. An update finds the newest GitHub release, verifies its manifest's signature with the running release's
key and the archive's hash, prepares the new release beside the old one, copies the data folder when the new
release migrates it, switches when the household is idle, and puts everything back if the result isn't healthy.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import random
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from . import RELEASE_NUMBER, SOURCE

API = "https://api.github.com/repos/axxlabs/sha-local-llm/releases/latest"
SIGNER = "release@axxlabs.ai"
NAMESPACE = "sha-release"
TAG = re.compile(r"^release-(\d+)$")
# What the root side of an install is (SPEC §3.8.1, §10.2): deploy/sha-key and its unit, installed by
# deploy/setup-key.sh. A release says in its manifest which version it needs; the updater can't change root's
# files, so it refuses to switch to a release that needs a newer one.
ROOT_SETUP = 2
ROOT_HELPER = Path("/usr/local/libexec/sha-key")
HEALTH_SECONDS = 300
KEEP_BACKUPS = 2


class UpdateError(Exception):
    """Something that stops an update; nothing was changed."""


@dataclass(frozen=True)
class Latest:
    release: int
    assets: dict[str, str]  # name → download URL


def releases_dir() -> Path:
    return Path.home() / "releases"


def backups_dir() -> Path:
    return Path.home() / "backups"


def signers_file(source: Path | None = None) -> Path:
    return (source or SOURCE) / "deploy" / "release-signers"


def has_key(source: Path | None = None) -> bool:
    path = signers_file(source)
    return path.exists() and any(
        line.strip() and not line.lstrip().startswith("#") for line in path.read_text().splitlines()
    )


# ---- finding and checking a release


def parse_latest(body: dict) -> Latest | None:
    """GitHub's latest-release answer → the release number and its files; None if it isn't a sha release."""
    m = TAG.match(str(body.get("tag_name", "")))
    if not m:
        return None
    assets = {
        a["name"]: a["browser_download_url"]
        for a in body.get("assets", [])
        if isinstance(a, dict) and a.get("name") and a.get("browser_download_url")
    }
    return Latest(int(m.group(1)), assets)


class RateLimited(UpdateError):
    """GitHub asks to wait: the check is skipped until `until` (seconds since the epoch), not failed."""

    def __init__(self, until: int):
        super().__init__(f"GitHub's rate limit: next check after {time.strftime('%H:%M', time.localtime(until))}")
        self.until = until


def rate_limit_until(headers, now: float) -> int | None:
    """When a 403/429 is a rate limit (Retry-After, or X-RateLimit-Remaining 0), the time it ends."""
    try:
        if (after := headers.get("Retry-After")) is not None:
            return int(now) + max(int(after), 60)
        if headers.get("X-RateLimit-Remaining") == "0" and (reset := headers.get("X-RateLimit-Reset")):
            return max(int(reset), int(now) + 60)
    except ValueError:
        return int(now) + 3600
    return None


def fetch_latest(timeout: float = 30, now=time.time) -> Latest | None:
    """Conditional request: GitHub answers 304 to an unchanged ETag/Last-Modified, which its rate limit doesn't
    count, and the release kept from the last 200 stands. A rate limit is waited out (RateLimited), not retried."""
    github = read_state().get("github") or {}
    if (until := github.get("wait_until")) and now() < until:
        raise RateLimited(until)
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "sha-update"}
    cached = github.get("latest")
    if github.get("etag") and "latest" in github:
        headers["If-None-Match"] = github["etag"]
    if github.get("last_modified") and "latest" in github:
        headers["If-Modified-Since"] = github["last_modified"]
    req = urllib.request.Request(API, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            latest = parse_latest(json.load(r))
            etag, modified = r.headers.get("ETag"), r.headers.get("Last-Modified")
    except urllib.error.HTTPError as e:
        if e.code == 304:  # unchanged since the last answer
            return Latest(cached["release"], cached["assets"]) if cached else None
        if e.code == 404:  # no release yet
            return None
        if e.code in (403, 429) and (until := rate_limit_until(e.headers or {}, now())):
            write_state(github={**github, "wait_until": until})
            raise RateLimited(until) from e
        raise UpdateError(f"GitHub answered {e.code}") from e
    except (OSError, ValueError) as e:
        raise UpdateError(f"couldn't ask GitHub for the latest release: {e}") from e
    kept = {"release": latest.release, "assets": latest.assets} if latest else None
    write_state(github={"etag": etag, "last_modified": modified, "latest": kept})
    return latest


def download(url: str, target: Path, timeout: float = 600) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": "sha-update"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r, target.open("wb") as f:
            shutil.copyfileobj(r, f)
    except OSError as e:
        raise UpdateError(f"couldn't download {target.name}: {e}") from e


def verify_signature(manifest: Path, signature: Path, signers: Path) -> None:
    """The manifest is signed by the release key (OpenSSH signature, namespace sha-release)."""
    with manifest.open("rb") as f:
        r = subprocess.run(
            ["ssh-keygen", "-Y", "verify", "-f", str(signers), "-I", SIGNER, "-n", NAMESPACE, "-s", str(signature)],
            stdin=f,
            capture_output=True,
            text=True,
        )
    if r.returncode != 0:
        raise UpdateError(f"the release's signature doesn't verify: {(r.stderr or r.stdout).strip()}")


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def check_manifest(manifest: dict, release: int, archive: Path) -> None:
    if manifest.get("release") != release:
        raise UpdateError(f"the manifest is for release {manifest.get('release')}, not {release}")
    want = (manifest.get("archive") or {}).get("sha256")
    if not want or sha256(archive) != want:
        raise UpdateError("the archive doesn't match the signed manifest")


def fetch_release(latest: Latest, into: Path, signers: Path) -> tuple[dict, Path]:
    """Download and verify a release's manifest and archive into `into`."""
    for name in ("manifest.json", "manifest.json.sig"):
        if name not in latest.assets:
            raise UpdateError(f"release {latest.release} has no {name}")
    download(latest.assets["manifest.json"], into / "manifest.json")
    download(latest.assets["manifest.json.sig"], into / "manifest.json.sig")
    verify_signature(into / "manifest.json", into / "manifest.json.sig", signers)
    manifest = json.loads((into / "manifest.json").read_text())
    name = str((manifest.get("archive") or {}).get("name", ""))
    if not name or "/" in name or name not in latest.assets:
        raise UpdateError("the manifest names no archive of this release")
    archive = into / name
    download(latest.assets[name], archive)
    check_manifest(manifest, latest.release, archive)
    return manifest, archive


# ---- preparing, switching, putting back


def unpack(archive: Path, target: Path) -> None:
    """The archive's one top folder becomes `target`."""
    tmp = target.with_name(target.name + ".tmp")
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    with tarfile.open(archive) as tar:
        tar.extractall(tmp, filter="data")
    tops = list(tmp.iterdir())
    if len(tops) != 1 or not tops[0].is_dir():
        shutil.rmtree(tmp, ignore_errors=True)
        raise UpdateError("the archive doesn't hold one folder")
    shutil.rmtree(target, ignore_errors=True)
    tops[0].rename(target)
    tmp.rmdir()


def prepare(target: Path) -> None:
    r = subprocess.run(["uv", "sync", "--frozen", "--no-dev"], cwd=target, capture_output=True, text=True)
    if r.returncode != 0:
        raise UpdateError(f"preparing the release failed: {r.stderr.strip()[-500:]}")


def storage_version(data: Path) -> int:
    try:
        return int(json.loads((data / "format.json").read_text()).get("version", 0))
    except (OSError, ValueError):
        return 0


def installed_root_setup() -> int:
    """The version of the helper root installed (0: none, or one from before versions)."""
    try:
        r = subprocess.run([str(ROOT_HELPER), "version"], capture_output=True, text=True, timeout=10)
        return int(r.stdout.strip()) if r.returncode == 0 else 0
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0


def check_root_setup(release: int, needed: int, installed: int, target: Path) -> None:
    if installed < needed:
        write_state(blocked={"release": release, "root": needed})
        raise UpdateError(
            f"release {release} needs sha's root setup updated (version {needed}, installed {installed}); "
            f"nothing was changed and release {RELEASE_NUMBER} keeps running. Run: "
            f"sudo {target / 'deploy' / 'setup-key.sh'} --owner sha"
        )


def needs_backup(manifest: dict, data: Path) -> bool:
    """The new release migrates the data folder past where it is: an older build couldn't read it after."""
    return int(manifest.get("storage", 0)) > storage_version(data)


def backup(data: Path, release: int) -> Path:
    folder = backups_dir()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = folder / f"before-release-{release}.tar"
    tmp = target.with_suffix(".tar.tmp")
    with tarfile.open(tmp, "w") as tar:
        tar.add(data, arcname="data", filter=lambda t: None if t.name.endswith(("agent.sock", "install.lock")) else t)
    tmp.chmod(0o600)
    tmp.rename(target)
    for old in sorted(folder.glob("before-release-*.tar"), key=lambda p: p.stat().st_mtime)[:-KEEP_BACKUPS]:
        old.unlink()
    return target


def restore(data: Path, archive: Path) -> None:
    """Put the data folder back as the backup has it, but each person's devices as they are now: a device's file
    holds its ratchet, and an older ratchet would encrypt again with message keys already used, which the gateway
    saw. Device files have no storage migration of their own, so the current ones still read. A device
    paired since the backup stays paired; one removed since stays removed."""
    aside = data.with_name(data.name + ".failed")
    shutil.rmtree(aside, ignore_errors=True)
    data.rename(aside)
    with tempfile.TemporaryDirectory(dir=data.parent) as tmp, tarfile.open(archive) as tar:
        tar.extractall(tmp, filter="data")
        restored = Path(tmp) / "data"
        for old in restored.rglob("devices"):
            if old.is_dir():
                shutil.rmtree(old)
        for now in aside.rglob("devices"):
            if now.is_dir():
                shutil.copytree(now, restored / now.relative_to(aside), dirs_exist_ok=True)
        restored.rename(data)
    shutil.rmtree(aside, ignore_errors=True)


def current() -> Path:
    return releases_dir() / "current"


def switch(release: str) -> None:
    link = current()
    tmp = link.with_name("current.tmp")
    tmp.unlink(missing_ok=True)
    tmp.symlink_to(release)
    tmp.rename(link)


def sha_in(release_dir: Path) -> str:
    return str(release_dir / ".venv" / "bin" / "sha")


# ---- what `sha status` shows


def state_file() -> Path:
    from .config import HOME_CONFIG

    return HOME_CONFIG.parent / "update.json"


def read_state() -> dict:
    try:
        return json.loads(state_file().read_text())
    except (OSError, ValueError):
        return {}


def write_state(**values) -> None:
    state = {**read_state(), **values, "at": int(time.time())}
    state_file().parent.mkdir(parents=True, exist_ok=True)
    state_file().write_text(json.dumps(state, indent=1) + "\n")


def status_line() -> str | None:
    if RELEASE_NUMBER is None:
        return None
    st = read_state()
    if st.get("error"):
        return f"update   failed: {st['error']}"
    if (latest := st.get("latest")) and latest > RELEASE_NUMBER:
        return f"update   release {latest} is out (`sha update` installs it)"
    return "update   up to date" if st else "update   not checked yet"


# ---- the gateway's hint

HINT_FILE = "update-requested"  # in the data folder; `sha-update.path` on the host watches it (`sha install`)
HINT_DELAY = 600  # a hint is followed after a random wait of up to this, so a gateway's computers don't ask at once
HINT_EVERY = 600  # and at most one is followed in this long

log = logging.getLogger("sha.update")


class Hints:
    """The gateway's `release` frame (SPEC §3.9): "a release may be out". It carries nothing and is believed for
    nothing: all it does is make this computer's own check (`sha update`, from the host's `sha-update.service`)
    run now rather than at its next hour. That check asks the same source, verifies with the same keys, honours
    `[update]` and waits for idle, exactly as the timer's does. The agent runs in a container and can't start a
    unit, so it writes a file the host watches. A gateway that sends hints all day gets one check per
    `HINT_EVERY`; the rest are dropped. Hot-staging has no updater: the hint is logged, nothing else."""

    def __init__(
        self, data: Path, release: int | None = RELEASE_NUMBER, delay: float = HINT_DELAY, clock=time.monotonic
    ) -> None:
        self.clock = clock
        self.file = data / HINT_FILE
        self.release = release
        self.delay = delay
        self.every: float = HINT_EVERY
        self._task: asyncio.Task | None = None
        self._next = 0.0  # the clock's time before which hints are dropped

    def hint(self) -> bool:
        """A `release` frame came (called in the agent's loop). Whether a check was scheduled."""
        if self._task is not None or self.clock() < self._next:
            return False
        if self.release is None:
            self._next = self.clock() + self.every
            log.info("the gateway says a release may be out; hot-staging is updated by its developer")
            return False
        self._task = asyncio.create_task(self._later(random.uniform(0, self.delay)))
        return True

    async def _later(self, wait: float) -> None:
        log.info("the gateway says a release may be out; checking in %.0f s", wait)
        try:
            await asyncio.sleep(wait)
            self.file.write_text(f"{int(time.time())}\n")
        except OSError as e:
            log.warning("couldn't ask for an update check (%s); the hourly one still runs", type(e).__name__)
        finally:
            self._next = self.clock() + self.every
            self._task = None


# ---- one update


def run(
    check_only: bool,
    healthy,
    idle,
    install_and_restart,
    stop,
    data: Path,
    log=print,
    root_installed=installed_root_setup,
) -> int | None:
    """Update to the newest release; returns the release now running, or None when nothing changed.
    `healthy(seconds)`, `idle()`, `install_and_restart(release_dir)`, `stop()` and `root_installed()` come from the
    CLI (tests replace them)."""
    if RELEASE_NUMBER is None:
        raise UpdateError("this is a hot-staging install: pull, then `sha install --when-idle`")
    if not has_key():
        raise UpdateError("this release has no release key to check updates with")
    try:
        latest = fetch_latest()
    except RateLimited as e:  # one line, no failure: the next run after the reset asks again
        log(f"{e}.")
        return None
    write_state(latest=latest.release if latest else None, error=None)
    if latest is None or latest.release <= RELEASE_NUMBER:
        log(f"Up to date (release {RELEASE_NUMBER}).")
        return None
    if check_only:
        log(f"Release {latest.release} is out; this is release {RELEASE_NUMBER}.")
        return None
    target = releases_dir() / str(latest.release)
    blocked = read_state().get("blocked") or {}
    if blocked.get("release") == latest.release and root_installed() < blocked.get("root", 0):
        check_root_setup(latest.release, blocked["root"], root_installed(), target)  # asked already: don't fetch again
    log(f"Updating from release {RELEASE_NUMBER} to {latest.release}…")
    with tempfile.TemporaryDirectory() as tmp:
        manifest, archive = fetch_release(latest, Path(tmp), signers_file())
        unpack(archive, target)
    # Before anything else changes (no copy, no switch): root's side must be new enough for this release.
    check_root_setup(latest.release, int(manifest.get("root", 0)), root_installed(), target)
    prepare(target)
    previous = current().resolve()
    log("Waiting until the household is idle…")
    while not idle():
        time.sleep(15)
    saved = backup(data, latest.release) if needs_backup(manifest, data) else None
    switch(str(latest.release))
    try:
        install_and_restart(target)
        ok = healthy(HEALTH_SECONDS)
    except Exception as e:
        log(f"Installing release {latest.release} failed: {e}")
        ok = False
    if ok:
        write_state(installed=latest.release, error=None, blocked=None)
        log(f"Release {latest.release} is running.")
        return latest.release
    log(f"Release {latest.release} isn't healthy; putting release {RELEASE_NUMBER} back.")
    stop()
    if saved:
        restore(data, saved)
    switch(previous.name)
    install_and_restart(previous)
    write_state(error=f"release {latest.release} didn't start; release {RELEASE_NUMBER} is back")
    return RELEASE_NUMBER
