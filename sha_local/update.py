# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Release updates.

A release install lives in `~/releases/<n>` (the `sha` user's home) with `current` pointing at the one
running. A computer matches its gateway: the gateway says which release it runs, and an update fetches exactly
that release from the computer's own source, verifies its manifest's signature with the running release's key and
the archive's hash, prepares the new release beside the old one, copies the data folder when the new release
migrates it, switches when the household is idle, and puts everything back if the result isn't healthy. The
gateway's number only picks the release; it never goes back to an older one.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path

from . import RELEASE_NUMBER, SOURCE

# Where a release's files are: the ones `scripts/release.sh` attaches to the tag release-N. Asked for by number,
# only when the gateway's release differs from this one: nothing is polled.
FILES = "https://github.com/axxlabs/sha-local-llm/releases/download/release-{release}/{name}"
SIGNER = "release@axxlabs.ai"
NAMESPACE = "sha-release"
ARCHIVE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,100}$")
# What the root side of an install is: deploy/sha-key and its unit, installed by
# deploy/setup-key.sh. A release says in its manifest which version it needs; the updater can't change root's
# files, so it refuses to switch to a release that needs a newer one.
ROOT_SETUP = 2
ROOT_HELPER = Path("/usr/local/libexec/sha-key")
HEALTH_SECONDS = 300
KEEP_BACKUPS = 2
LEFT_OUT_OF_BACKUP = ("agent.sock", "install.lock", "data/exports")


# Why a try at a release didn't complete, as the app is told it (`progress`): one word per cause, written beside
# the words `sha status` prints, in the same write.
REASONS = frozenset(
    {
        "not_published",
        "download_failed",
        "bad_signature",
        "bad_file",
        "model_download_failed",
        "model_bad_file",
        "model_busy",
        "no_space",
        "root_setup",
        "put_back",
    }
)


class UpdateError(Exception):
    """Something that stops an update; nothing was changed. `reason`: one of REASONS, or "other"."""

    def __init__(self, text: str, reason: str = "other") -> None:
        super().__init__(text)
        self.reason = reason


class Unavailable(UpdateError):
    """The release can't be had now: not published yet, a file missing, or one that doesn't verify (its model files
    too). Nothing was changed, and it may be there later."""


class Blocked(UpdateError):
    """The release needs root's side updated first; the person is told how."""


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


# ---- fetching and checking a release


def file_url(release: int, name: str) -> str:
    return FILES.format(release=release, name=name)


def download(url: str, target: Path, timeout: float = 600) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": "sha-update"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r, target.open("wb") as f:
            shutil.copyfileobj(r, f)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise Unavailable(f"{target.name} isn't published", "not_published") from e
        raise Unavailable(f"{target.name} wasn't served ({e.code})", "download_failed") from e
    except OSError as e:
        reason = "no_space" if e.errno == errno.ENOSPC else "download_failed"
        raise Unavailable(f"couldn't download {target.name}: {e}", reason) from e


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
        raise Unavailable(f"the release's signature doesn't verify: {(r.stderr or r.stdout).strip()}", "bad_signature")


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def check_archive(manifest: dict, archive: Path) -> None:
    want = (manifest.get("archive") or {}).get("sha256")
    if not want or sha256(archive) != want:
        raise Unavailable("the archive doesn't match the signed manifest", "bad_file")


def fetch_release(
    release: int, into: Path, signers: Path, url: Callable[[int, str], str] = file_url
) -> tuple[dict, Path]:
    """Download and verify release `release`'s manifest and archive into `into`. The manifest must be signed by a
    key this running release trusts and be for that very release; the archive must have the hash it names."""
    download(url(release, "manifest.json"), into / "manifest.json")
    download(url(release, "manifest.json.sig"), into / "manifest.json.sig")
    verify_signature(into / "manifest.json", into / "manifest.json.sig", signers)
    try:
        manifest = json.loads((into / "manifest.json").read_text())
    except ValueError as e:
        raise Unavailable("the manifest isn't JSON", "bad_file") from e
    if not isinstance(manifest, dict) or manifest.get("release") != release:
        got = manifest.get("release") if isinstance(manifest, dict) else None
        raise Unavailable(f"the manifest is for release {got}, not {release}", "bad_file")
    name = str((manifest.get("archive") or {}).get("name", ""))
    if not ARCHIVE_NAME.match(name):
        raise Unavailable("the manifest names no archive of this release", "bad_file")
    archive = into / name
    download(url(release, name), archive)
    check_archive(manifest, archive)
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
        raise UpdateError("the archive doesn't hold one folder", "bad_file")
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
        raise Blocked(
            f"release {release} needs sha's root setup updated (version {needed}, installed {installed}); "
            f"nothing was changed and release {RELEASE_NUMBER} keeps running. Run: "
            f"sudo {target / 'deploy' / 'setup-key.sh'} --owner sha, then `sha update`",
            "root_setup",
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
        tar.add(data, arcname="data", filter=lambda t: None if t.name.endswith(LEFT_OUT_OF_BACKUP) else t)
    tmp.chmod(0o600)
    tmp.rename(target)
    for old in sorted(folder.glob("before-release-*.tar"), key=lambda p: p.stat().st_mtime)[:-KEEP_BACKUPS]:
        old.unlink()
    return target


def restore(data: Path, archive: Path) -> None:
    """Put the data folder back as the backup has it, but each person's devices as they are now: a device's file
    holds its ratchet, and an older ratchet would encrypt again with message keys already used, which the gateway
    saw. Device files have no storage migration of their own, so the current ones still read. A device
    paired since the backup stays paired; one removed since stays removed, and so does an account."""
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
        if (aside / "accounts").is_dir() and (restored / "accounts").is_dir():
            for account in (restored / "accounts").iterdir():
                if not (aside / "accounts" / account.name).exists():
                    shutil.rmtree(account)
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


# ---- one update at a time

LOCK_FILE = "update.lock"  # beside the releases: nothing replaces that folder, as a put-back replaces the data folder


def lock():
    """The install's update lock, or None while another `sha update` of this install holds it: by hand or the
    automatic one, they are the same user's. Held on an open file, so it ends with the process, however that
    ends; the file itself says nothing."""
    f = open(releases_dir() / LOCK_FILE, "a")  # noqa: SIM115 (held until closed)
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.close()
        return None
    return f


STEP_WORDS = {
    "fetching": "is being downloaded",
    "waiting": "is downloaded and installs when sha is idle",
    "installing": "is being installed",
}


def running_line(state: dict) -> str:
    """What the update holding the lock is doing, for a `sha update` that found it."""
    step = state.get("step") or {}
    if step.get("what") in STEP_WORDS:
        return f"release {step.get('release')} {STEP_WORDS[step['what']]}; nothing was changed"
    return "another update is running; nothing was changed"


# ---- what `sha status` shows


STATE_FILE = "update.json"  # the host's record in the releases folder; a copy in the data folder for the agent


def state_file() -> Path:
    return releases_dir() / STATE_FILE


def shown_state_file() -> Path:
    from .config import HOME_DATA

    return HOME_DATA / STATE_FILE


def move_state() -> None:
    """The record was in the data folder, and before that beside the config: kept where the agent can't write it."""
    from .config import HOME_CONFIG

    if state_file().exists():
        return
    for old in (shown_state_file(), HOME_CONFIG.parent / STATE_FILE):
        if old.is_file() and not old.is_symlink():
            replace_file(state_file(), old.read_text())
            return


def read_state(file: Path | None = None) -> dict:
    try:
        state = json.loads((file or state_file()).read_text())
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def replace_file(path: Path, text: str) -> None:
    """Written beside and renamed over: a link planted at the path is replaced, never followed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}")
    temporary.unlink(missing_ok=True)
    with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644), "w") as f:
        f.write(text)
    os.replace(temporary, path)


def write_state(**values) -> None:
    state = {**read_state(), **values, "at": int(time.time())}
    text = json.dumps(state, indent=1) + "\n"
    for path in (state_file(), shown_state_file()):
        replace_file(path, text)


# ---- matching the gateway

VERSION = re.compile(r"release (\d{1,9})(?: \(.{0,40}\))?")


def release_number(version: str | None) -> int | None:
    """The number in a version text ("release 9 (abc1234)" → 9). None for hot-staging, a fork's own naming or
    anything else: there is nothing to match then."""
    m = VERSION.fullmatch(version or "")
    return int(m.group(1)) if m else None


def status_line(gateway: str | None, auto: bool) -> str | None:
    """`sha status` on a release install: where this computer stands against its gateway. `gateway` is the version
    the gateway last said (None: sha is stopped or the gateway never said)."""
    if RELEASE_NUMBER is None:
        return None
    st = read_state()
    theirs = release_number(gateway)
    if theirs is None:
        return (
            f"update   nothing to match: the gateway is on {gateway}"
            if gateway
            else "update   gateway's release not known"
        )
    if theirs == RELEASE_NUMBER:
        return f"update   matches the gateway (release {theirs})"
    if theirs < RELEASE_NUMBER:
        return f"update   the gateway is on release {theirs}, older than this computer's: sha doesn't go back"
    if st.get("error"):
        return f"update   failed: {st['error']}"
    if not auto:
        return f"update   the gateway is on release {theirs} (`sha update` installs it)"
    how = progress(st, theirs, auto, time.time())
    if how["update"] == "failed":
        return f"update   release {theirs} (the gateway's) was tried and left alone; `sha update` tries again"
    if how["update"] == "retrying":
        when = time.strftime("%H:%M", time.localtime(how["next"]))
        why = st["follow"].get("why") or "it wasn't there yet"
        return f"update   release {theirs} (the gateway's) isn't installed: {why}; next try after {when}"
    if how["update"] in STEP_WORDS:
        return f"update   release {theirs} (the gateway's) {STEP_WORDS[how['update']]}"
    return f"update   release {theirs} (the gateway's) installs when sha is idle"


def mismatch(mine: int | None, gateway: str | None) -> tuple[int, int] | None:
    """Wrong-version mode: this computer's release and its gateway's, when both are numbered and
    differ. None otherwise: the same release, or either side without a number (hot-staging, a fork's naming, a
    gateway that hasn't said), which is never locked out."""
    theirs = release_number(gateway)
    if mine is None or theirs is None or theirs == mine:
        return None
    return mine, theirs


def progress(state: dict, release: int, auto: bool, now: float) -> dict:
    """How the update to the gateway's `release` stands, for the app's wrong-version screen: `update` is `off`
    (no automatic updates), `failed` (left alone: `sha update` tries again), `retrying` (a try didn't complete;
    `next` is the next try's time), `fetching`, `waiting` (for an idle household), `installing`, or `asked` (it
    starts within minutes). With `failed` and `retrying`, `reason` is why (one of REASONS), when that is known."""
    if not auto:
        return {"update": "off"}
    follow = state.get("follow") or {}
    ours = follow.get("release") == release
    if state.get("error") or (ours and follow.get("stopped")):
        return {"update": "failed", **why(state.get("reason") if state.get("error") else None)}
    step = state.get("step") or {}
    if step.get("release") == release and step.get("what") in STEP_WORDS:
        return {"update": step["what"]}
    if ours and follow.get("tries") and follow.get("next", 0) > now:
        return {"update": "retrying", "next": int(follow["next"]), **why(follow.get("reason"))}
    return {"update": "asked"}


def why(reason) -> dict:
    return {"reason": reason} if reason in REASONS else {}


def mode_line(mode: dict | None) -> str | None:
    """`sha status`: wrong-version mode and why (the `update` line says how the update stands)."""
    if not mode:
        return None
    mine, theirs = mode["computer"], mode["gateway"]
    why = (
        "`sha update` installs the gateway's release"
        if theirs > mine
        else "the gateway needs updating (the official one updates itself within minutes)"
    )
    return (
        f"mode     wrong version: computer on release {mine}, gateway on release {theirs}."
        f" sha serves nothing until they match: {why}"
    )


REQUEST_FILE = "update-requested"  # in the data folder; `sha-update.path` on the host watches it (`sha install`)
REQUEST_EVERY = 600  # at most one request is made in this long

log = logging.getLogger("sha.update")


class Follower:
    """The agent's part of matching the gateway. The gateway says its version on every connection and
    before a release restart (`gateway_release`). When its release is newer than this one and `[update] auto` is
    on, the agent asks the host at once to update to that number: it runs in a container and can't start a unit, so it
    writes the number to a file the host watches (`sha-update.path` → `sha update --requested`). The number is all
    that is taken from the gateway: the host fetches that release from its own source and checks it with its own
    keys. An older gateway is never followed (storage migrations only go forward). A gateway that says versions
    all day gets one request per `REQUEST_EVERY`. Hot-staging has no updater: it only logs."""

    def __init__(
        self,
        data: Path,
        auto: bool,
        release: int | None = RELEASE_NUMBER,
        clock=time.monotonic,
    ) -> None:
        self.clock = clock
        self.file = data / REQUEST_FILE
        self.state = data / STATE_FILE  # the host's record of the update (`write_state`)
        self.auto = auto
        self.release = release
        self.every: float = REQUEST_EVERY
        self.gateway = ""  # the version the gateway last said, for `sha status`
        self._next = 0.0  # the clock's time before which no new request is made

    def said(self, version: str) -> bool:
        """The gateway said its version (called in the agent's loop). Whether an update was asked for."""
        self.gateway = version
        if not version:  # a gateway that doesn't say (`Tunnel`): what an earlier one said is forgotten
            return False
        theirs = release_number(version)
        if theirs is None:
            log.info("gateway on %s: no numbered release to match", version)
            return False
        if self.release is None:
            log.info("gateway on release %d, computer on hot-staging", theirs)
            return False
        if theirs == self.release:
            return False
        if theirs < self.release:
            log.warning("gateway on release %d, computer on release %d: sha doesn't go back", theirs, self.release)
            return False
        if not self.auto:
            log.info("gateway on release %d, computer on release %d; `sha update` installs it", theirs, self.release)
            return False
        if self.clock() < self._next:
            return False
        self._next = self.clock() + self.every
        log.info("gateway on release %d, computer on release %d: asking for the update", theirs, self.release)
        try:
            self.file.write_text(f"{theirs}\n")
        except OSError as e:
            log.warning("couldn't ask for the update (%s); asked again at the next connection", type(e).__name__)
        return True

    def mismatch(self) -> tuple[int, int] | None:
        return mismatch(self.release, self.gateway)

    def wrong_version(self) -> dict | None:
        """Wrong-version mode as the app and `sha status` are told it: both releases and, when
        this computer is the one behind, how its update stands. None: not in the mode."""
        found = self.mismatch()
        if found is None:
            return None
        mine, theirs = found
        state = progress(read_state(self.state), theirs, self.auto, time.time()) if theirs > mine else {}
        return {"computer": mine, "gateway": theirs, **state}


def requested(data: Path) -> int | None:
    """The release the agent asked for, if the file holds one."""
    try:
        text = (data / REQUEST_FILE).read_text().strip()
    except OSError:
        return None
    return int(text) if text.isdigit() and len(text) <= 9 else None


RETRY_AFTER = (600, 1800, 3600, 7200, 14400, 28800)  # waits between tries at a release that isn't there yet
RETRY_LOOK = 60  # while waiting, how often to look whether the gateway named another release


def follow(
    target: Callable[[], int | None],
    attempt: Callable[[int], int | None],
    sleep=time.sleep,
    now=time.time,
    log=print,
    lock=lock,
) -> int | None:
    """The host's part of matching the gateway (`sha update --requested`): update to the release `target()` names,
    by `attempt(release)` (one `run`). A release that isn't published or doesn't verify yet is tried again after
    each of RETRY_AFTER, then left alone: what was tried is kept per release number in update.json, so asking
    again for the same number (every reconnection does) starts nothing new. Anything else that fails is left
    alone at once, except root's setup, which the person fixes. `sha update` by hand starts afresh. Each look
    and try holds the update lock, not the waits between: while a `sha update` by hand holds it, this looks
    again later, and finds what that one did."""
    while True:
        release = target()
        if RELEASE_NUMBER is None or release is None or release <= RELEASE_NUMBER:
            return None
        held = lock()
        if held is None:
            sleep(RETRY_LOOK)
            continue
        with held:
            state = read_state()
            if state.get("installed") == release:
                return None
            st = state.get("follow") or {}
            if st.get("release") != release:
                st = {"release": release, "tries": 0, "next": 0, "stopped": False}
                write_state(follow=st, error=None, reason=None)  # what an earlier release's try said no longer applies
            if st.get("stopped"):
                log(f"Release {release} was tried already and left alone; `sha update` tries again.")
                return None
            wait = st.get("next", 0) - now()
            if wait <= 0:
                try:
                    got = attempt(release)
                except Unavailable as e:
                    st["tries"] += 1
                    if st["tries"] > len(RETRY_AFTER):
                        st["stopped"] = True
                        write_state(
                            follow=st,
                            error=f"release {release} couldn't be fetched in {st['tries']} tries ({e});"
                            " `sha update` retries",
                            reason=e.reason,
                        )
                        log(f"Release {release} still can't be fetched ({e}); left alone.")
                        return None
                    wait = RETRY_AFTER[st["tries"] - 1]
                    st["next"], st["why"], st["reason"] = int(now()) + wait, str(e), e.reason
                    write_state(follow=st)
                    log(f"Release {release} can't be fetched yet ({e}); next try in {wait // 60} minutes.")
                    continue
                except Blocked:
                    raise
                except UpdateError:
                    write_state(follow={**st, "stopped": True})
                    raise
                if got == release:
                    write_state(follow=None)
                else:  # put back, or nothing done: not again by itself
                    write_state(follow={**st, "stopped": True})
                return got
        sleep(min(RETRY_LOOK, wait))


# ---- one update


def run(
    release: int,
    healthy,
    idle,
    install_and_restart,
    fetch_models,
    stop,
    data: Path,
    log=print,
    root_installed=installed_root_setup,
) -> int | None:
    """Update to exactly `release`; returns the release now running, or None when nothing changed. It is only ever
    a newer one: an older build refuses a data folder a newer one migrated.
    `healthy(seconds)`, `idle()`, `install_and_restart(release_dir)`, `fetch_models(release_dir)`, `stop()` and
    `root_installed()` come from the CLI (tests replace them)."""
    if RELEASE_NUMBER is None:
        raise UpdateError("this is a hot-staging install: pull, then `sha install --when-idle`")
    if not has_key():
        raise UpdateError("this release has no release key to check updates with")
    if release == RELEASE_NUMBER:
        log(f"Release {RELEASE_NUMBER} is running already.")
        return None
    if release < RELEASE_NUMBER:
        raise UpdateError(f"release {release} is older than the one running ({RELEASE_NUMBER}): sha doesn't go back")
    target = releases_dir() / str(release)
    blocked = read_state().get("blocked") or {}
    if blocked.get("release") == release and root_installed() < blocked.get("root", 0):
        check_root_setup(release, blocked["root"], root_installed(), target)  # asked already: don't fetch again
    log(f"Updating from release {RELEASE_NUMBER} to {release}…")
    try:
        return _run(release, target, healthy, idle, install_and_restart, fetch_models, stop, data, log, root_installed)
    except OSError as e:
        raise UpdateError(f"the update stopped: {e}", "no_space" if e.errno == errno.ENOSPC else "other") from e
    finally:
        write_state(step=None)


def _run(
    release: int, target: Path, healthy, idle, install_and_restart, fetch_models, stop, data: Path, log, root_installed
):
    """`run` from the download on. `step` in update.json says where it is, for the app (`progress`)."""
    write_state(step={"release": release, "what": "fetching"})
    with tempfile.TemporaryDirectory() as tmp:
        manifest, archive = fetch_release(release, Path(tmp), signers_file(), file_url)
        unpack(archive, target)
    # Before anything else changes (no copy, no switch): root's side must be new enough for this release.
    check_root_setup(release, int(manifest.get("root", 0)), root_installed(), target)
    prepare(target)
    # The model files the new release loads, by its own code, while this release still runs: a download that fails
    # changes nothing and is tried again (Unavailable).
    log("Getting the model files the release needs…")
    fetch_models(target)
    previous = current().resolve()
    log("Waiting until the household is idle…")
    write_state(step={"release": release, "what": "waiting"})
    while not idle():
        time.sleep(15)
    write_state(step={"release": release, "what": "installing"})
    saved = None
    if needs_backup(manifest, data):
        stop()
        try:
            saved = backup(data, release)
        except OSError:
            install_and_restart(previous)
            raise
    switch(str(release))
    try:
        install_and_restart(target)
        ok = healthy(HEALTH_SECONDS)
    except Exception as e:
        log(f"Installing release {release} failed: {e}")
        ok = False
    if ok:
        write_state(installed=release, error=None, reason=None, blocked=None)
        log(f"Release {release} is running.")
        return release
    log(f"Release {release} isn't healthy; putting release {RELEASE_NUMBER} back.")
    stop()
    if saved:
        restore(data, saved)
    switch(previous.name)
    install_and_restart(previous)
    write_state(error=f"release {release} didn't start; release {RELEASE_NUMBER} is back", reason="put_back")
    return RELEASE_NUMBER
