# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""The `sha` command.

Host side: init, install, start/stop, pairing, accounts, export, doctor. They talk to the running
agent through its Unix socket in the data folder. `sha run` is the agent itself (the container's entrypoint).
"""

from __future__ import annotations

import argparse
import difflib
import fcntl
import getpass
import hashlib
import itertools
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

from . import models
from .config import DEFAULT_TOML, HOME_CONFIG, HOME_DATA, Config, host_language, language_tag, settings_toml
from .models import DOWNLOAD_SPARE, MODELS, READER, file_ok, fit, fits
from .update import ROOT_HELPER

REPO = Path(__file__).resolve().parents[1]
DEPLOY = REPO / "deploy"
QUADLET_DIR = Path.home() / ".config" / "containers" / "systemd"
UNITS = [
    "sha-internal.network",
    "sha-egress.network",
    "sha-browsing.network",
    "sha-remote.network",
    "sha-llm.container",
    "sha-llm-log.volume",
    "sha-browser-lan.volume",
    "sha-browser.container",  # from sha-browser@.container (`render_units`)
    "sha-browser@.container",
    "sha-browser-proxy.container",
    "sha-agent.container",
    "sha-privatemode.container",
    "sha-stt.container",
    "sha-tts.container",
]
SERVICES = ["sha-agent", "sha-browser", "sha-browser-proxy", "sha-llm"]
BROWSERS = "sha-browser@*.service"  # each person's browser, started by its socket at the agent's first connection
PROBE = "probe"  # sha-browser: the browser container of no one's
BROWSER_IMAGE = "localhost/sha-browser:latest"
LLM_IMAGE = "localhost/sha-llm:latest"  # the model server, from deploy/llm/Containerfile
STT_IMAGE = (
    "ghcr.io/ggml-org/whisper.cpp@sha256:c354aa932cdf028e5c4e31f581061b237f5fbe0c1abe09d2f82f0fb8a28e46ce"  # main-cuda
)
TTS_IMAGE = "localhost/sha-tts:latest"  # from deploy/tts/Containerfile
EXTRA_SERVICES = [unit for extra in models.EXTRAS.values() for unit, _ in extra.servers]
# The keys: sealed by root in KEY_DIR, published unsealed for this account in KEY_RUN (memory).
ACCOUNT = getpass.getuser()  # a release install's `sha`, or the developer's own login: both can share a computer
KEY_DIR = Path(os.environ.get("SHA_KEY_DIR", "/etc/sha")) / ACCOUNT
KEY_RUN = Path(os.environ.get("SHA_KEY_RUN", "/run/sha")) / ACCOUNT
KEY_HELPER = ROOT_HELPER
PROFILES_KEY_CRED = KEY_DIR / "profiles-key.cred"
PROFILES = HOME_DATA / "browser-profiles"  # each person's browser profile, in a folder encrypted with its own key
SHARED_PROFILES = HOME_DATA / "browser-profiles.enc"  # earlier releases: every profile in one folder, under one key
AGENT_IMAGE = "localhost/sha-agent:latest"
DATA_KEY_CRED = KEY_DIR / "data-key.cred"
USER_CREDS = HOME_CONFIG.parent  # where installs before release 4 sealed them, with `systemd-creds --user`
MODELS_INI = HOME_CONFIG.parent / "models.ini"  # the model server's presets (`render_models_ini`)
LOCAL_PRESETS = HOME_CONFIG.parent / "models.local.ini"  # hot-staging only: presets added to models.ini
BROWSER_CONFIG = HOME_CONFIG.parent / "browser.json"  # the browser's Playwright MCP configuration
RUN = Path(f"/run/user/{os.getuid()}")
PRIVATEMODE_KEY = RUN / "sha-privatemode-key"
BROWSER_SOCKETS = RUN / "sha-browsers"  # each person's browser socket: the agent's folder, in no browser container
BROWSER_KEYS = RUN / "sha-browser-keys"  # each person's profile key, in that person's browser container only
PERSON = re.compile(r"[a-f0-9]{32}")


def die(message: str, code: int = 1) -> None:
    print(message, file=sys.stderr)
    raise SystemExit(code)


STOPPED = "sha is stopped. Start: sha start"


class NotRunning(Exception):
    """Nothing answers on the agent's socket: sha is stopped (a socket file can outlive its agent)."""


def admin(request: dict, timeout: float = 30) -> dict:
    """The one place that decides whether sha runs: NotRunning when nothing listens on the socket."""
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(timeout)
        try:
            s.connect(str(HOME_DATA / "agent.sock"))
        except (FileNotFoundError, ConnectionRefusedError):
            raise NotRunning from None
        s.sendall((json.dumps(request) + "\n").encode())
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    reply = json.loads(buf or b"{}")
    if not reply.get("ok"):
        die(f"sha: {reply.get('error', 'no reply')}")
    return reply


def fingerprint(key_b64: str) -> str:
    digest = hashlib.sha256(key_b64.encode()).hexdigest()[:20].upper()
    return " ".join(digest[i : i + 4] for i in range(0, 20, 4))


def fetch_pin(url: str) -> str:
    import httpx

    if url.startswith("unix:"):
        transport = httpx.HTTPTransport(uds=url[5:])
        base = "http://localhost"
    else:
        parts = urlsplit(url)
        transport = httpx.HTTPTransport()
        base = f"{'https' if parts.scheme == 'wss' else 'http'}://{parts.netloc}"
    with httpx.Client(transport=transport, timeout=10) as c:
        r = c.get(f"{base}/.well-known/sha-gateway.json")
        r.raise_for_status()
        return r.json()["gateway"]


# ---- the data key: sealed by root through the key helper, never stored in the clear


def seal_data_key(key: bytes, name: str = "data-key") -> str:
    """Seal a key to this computer (host key + TPM, or host key only without a TPM) and publish it for this
    account in KEY_RUN; returns which."""
    if not KEY_HELPER.exists():
        die(f"The key helper isn't installed: run `sudo {DEPLOY / 'setup-key.sh'}`.")
    cmd = [str(KEY_HELPER), "seal", ACCOUNT, name]
    r = subprocess.run(cmd if os.geteuid() == 0 else ["sudo", "-n", *cmd], input=key, capture_output=True)
    if r.returncode != 0:
        die(f"Sealing the {name} failed: {r.stderr.decode(errors='replace').strip()}")
    return r.stdout.decode().strip().splitlines()[-1]


def unseal(name: str) -> bytes | None:
    """The key the helper published for this account (in memory), if it's there."""
    try:
        data = (KEY_RUN / name).read_bytes()
    except OSError:
        return None
    return data or None


def unseal_data_key() -> bytes | None:
    key = unseal("data-key")
    return key if key is not None and len(key) == 32 else None


def move_user_creds() -> None:
    """Installs before release 4 sealed the keys to the user (`systemd-creds --user`, systemd 256+): seal them
    again by root, then delete the old files once the new ones are published."""
    old = USER_CREDS / "data-key.cred"
    if not old.exists() or DATA_KEY_CRED.exists():
        return
    r = subprocess.run(["systemd-creds", "--user", "decrypt", "--name=data-key", str(old), "-"], capture_output=True)
    if r.returncode != 0 or len(r.stdout) != 32:
        die(f"Can't unseal {old} to move it; nothing was changed. `sha restore` with the recovery code seals it anew.")
    key = r.stdout
    with_key = seal_data_key(key, "data-key")
    if unseal_data_key() != key:
        die(f"The data key was sealed again but isn't published in {KEY_RUN}; {old} is kept.")
    ensure_profiles(key, force=True)  # the profiles' key comes from the data key
    for f in ("data-key.cred", "profiles-key.cred"):
        (USER_CREDS / f).unlink(missing_ok=True)
    print(f"Moved the data key to {DATA_KEY_CRED} ({with_key}), sealed by root.")


OWN_TERMINAL = (
    "run `sha recovery-key --show` yourself, in a terminal of your own (not through a coding agent or its `!`), "
    "and write it down or put it in your password manager"
)


def own_terminal() -> bool:
    """Output goes to a terminal the person reads, not into a program's capture: a coding agent doing the setup
    keeps everything a command prints, and sends it to its model."""
    return sys.stdout.isatty()


def show_recovery_code(key: bytes) -> None:
    from .vault import recovery_code

    if not own_terminal():
        print(f"\nThe recovery code for your sha data isn't printed here, where a program reads it: {OWN_TERMINAL}.")
        print("You need it to restore a backup on another computer, or after this computer's TPM is cleared.")
        return
    print("\nRecovery code for your sha data (shown once; `sha recovery-key --show` shows it again):\n")
    print(f"    {recovery_code(key)}\n")
    print("Keep it offline (paper, a password manager). You need it to restore a backup of your data on another")
    print("computer, or after this computer's TPM is cleared. Without it, that data can't be read by anyone.")


def ensure_data_key() -> None:
    move_user_creds()  # an older install's key, before deciding there's none
    if DATA_KEY_CRED.exists():
        return
    key = os.urandom(32)
    with_key = seal_data_key(key, "data-key")
    print(f"Created the data key, sealed to this computer ({with_key}): {DATA_KEY_CRED}")
    if with_key == "host":
        print("No TPM found: this protects copies and backups of the data folder, but not a stolen disk.")
    show_recovery_code(key)


def profiles_password(data_key: bytes) -> str:
    """The browser profiles' gocryptfs password, derived from the data key: its recovery code covers them too."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    return HKDF(hashes.SHA256(), 32, None, b"sha-browser-profiles-v1").derive(data_key).hex()


def ensure_profiles(data_key: bytes | None = None, force: bool = False) -> None:
    """The browser profiles' key: derived from the data key and sealed to this computer like it. Each person's own
    key comes from it (`profile_password`)."""
    if PROFILES_KEY_CRED.exists() and not force:
        return
    key = data_key or unseal_data_key()
    if key is None:
        die(f"No data key in {KEY_RUN} (`sudo systemctl start sha-key`), so the browser profiles' key can't be made.")
    seal_data_key(profiles_password(key).encode(), "profiles-key")


def profile_password(profiles_key: bytes, person: str) -> str:
    """One person's gocryptfs password, derived from the profiles' key: a browser container gets its own person's
    and can't work out another's."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    return HKDF(hashes.SHA256(), 32, None, b"sha-browser-profile-v1:" + person.encode()).derive(profiles_key).hex()


def write_private(path: Path, text: str) -> None:
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write(text)


def cmd_browser_key(a) -> None:
    """Before a person's browser container starts: their key (in memory) and their encrypted folder, which the
    container makes and mounts itself (gocryptfs), so the decrypted files never exist on the host."""
    profiles_key = unseal("profiles-key")
    if profiles_key is None or not (a.person == PROBE or PERSON.fullmatch(a.person)):
        die(f"No key for the browser of {a.person}: no profiles' key in {KEY_RUN} (`sudo systemctl start sha-key`)?")
    (PROFILES / a.person).mkdir(mode=0o700, parents=True, exist_ok=True)
    BROWSER_KEYS.mkdir(mode=0o700, exist_ok=True)
    write_private(BROWSER_KEYS / a.person, profile_password(profiles_key, a.person))


def people() -> list[str]:
    """The id of each person with an account."""
    accounts = HOME_DATA / "accounts"
    return sorted(d.name for d in accounts.iterdir() if PERSON.fullmatch(d.name)) if accounts.is_dir() else []


def browser_sockets() -> None:
    """A socket listens for each person's browser. Someone who left: their socket, their browser and their profile
    go."""
    here = people()
    enabled = (USER_UNITS / "sockets.target.wants").glob("sha-browser@*.socket")
    for person in {link.name[len("sha-browser@") : -len(".socket")] for link in enabled} - set(here):
        subprocess.run(["systemctl", "--user", "disable", "-q", "--now", f"sha-browser@{person}.socket"], check=False)
        subprocess.run(["systemctl", "--user", "stop", f"sha-browser@{person}.service"], check=False)
        shutil.rmtree(PROFILES / person, ignore_errors=True)
        (BROWSER_KEYS / person).unlink(missing_ok=True)
    if here:
        sockets = [f"sha-browser@{person}.socket" for person in here]
        subprocess.run(["systemctl", "--user", "enable", "-q", "--now", *sockets], check=True)


def split_profiles() -> None:
    """Once, on a computer whose release kept every person's profile in one encrypted folder under one key: the
    old browser stops, and each person's profile is copied into a folder of their own under their own key, by a
    container with no network. The old folder is only read; it is deleted when every copy is whole and in place.
    Stopped half-way, the old folder is as it was and the next install copies all of it again."""
    if not SHARED_PROFILES.exists():
        return
    subprocess.run(["systemctl", "--user", "stop", "sha-browser.service"], check=False)
    if not PROFILES.exists() and (SHARED_PROFILES / "gocryptfs.conf").exists():
        print("Giving each person's browser profile a folder and a key of its own…")
        profiles_key = unseal("profiles-key")
        if profiles_key is None:
            die(f"No profiles' key in {KEY_RUN} (`sudo systemctl start sha-key`): the browser profiles are untouched.")
        moving = PROFILES.with_name(PROFILES.name + ".moving")
        shutil.rmtree(moving, ignore_errors=True)
        moving.mkdir(mode=0o700)
        with tempfile.TemporaryDirectory(dir=RUN) as keys:
            for person in people():
                write_private(Path(keys) / person, profile_password(profiles_key, person))
            mounts = [
                f"{SHARED_PROFILES}:/shared.enc:ro",
                f"{KEY_RUN}/profiles-key:/run/sha/profiles-key:ro",
                f"{keys}:/keys:ro",
                f"{moving}:/moving",
                f"{DEPLOY}/browser/split-profiles.sh:/split-profiles.sh:ro",
            ]
            split = subprocess.run(
                ["podman", "run", "--rm", "--network=none", "--security-opt=label=disable", "--device=/dev/fuse"]
                + ["--cap-add=SYS_ADMIN", "--user=root", "--entrypoint=/split-profiles.sh"]
                + [f"--volume={m}" for m in mounts]
                + [BROWSER_IMAGE]
            )
        if split.returncode != 0:
            die(f"The browser profiles weren't copied: {SHARED_PROFILES} is as it was. `sha install` tries again.")
        moving.rename(PROFILES)
    shutil.rmtree(SHARED_PROFILES)


def cmd_recovery_key(a) -> None:
    if not a.show:
        die("This prints the key that decrypts all your sha data. Run `sha recovery-key --show` to see it.")
    if not own_terminal():
        die(f"This prints the key that decrypts all your sha data, so only to a terminal: {OWN_TERMINAL}.")
    key = unseal_data_key()
    if key is None:
        die(f"No data key in {KEY_RUN}: is sha-key.service running (`sudo systemctl start sha-key`)?")
    from .vault import recovery_code

    print(recovery_code(key))


def cmd_restore(a) -> None:
    """Seal a recovery code (read from stdin, never from the command line) to this computer."""
    from .vault import parse_recovery_code

    if DATA_KEY_CRED.exists() and unseal_data_key() is not None and not a.force:
        die(
            f"{DATA_KEY_CRED} already holds a working key; replacing it with --force makes the current data unreadable."
        )
    if sys.stdin.isatty():
        print("Type or paste the recovery code, then Enter:", file=sys.stderr)
    try:
        key = parse_recovery_code(sys.stdin.readline())
    except ValueError as e:
        die(str(e))
    with_key = seal_data_key(key, "data-key")
    if PROFILES_KEY_CRED.exists() or PROFILES.exists():  # the profiles' key comes from the data key: here too
        ensure_profiles(key, force=True)
    print(f"Sealed the recovery key to this computer ({with_key}). Start sha with `sha restart`.")


def existing(path: Path) -> Path:
    """The path, or its nearest folder that exists."""
    while not path.exists() and path != path.parent:
        path = path.parent
    return path


def disk_encrypted(path: Path) -> bool:
    """Whether a file, folder or block device (/dev/…) sits on dm-crypt."""
    if str(path).startswith("/dev/"):
        device = str(path)
    else:
        src = subprocess.run(
            ["findmnt", "-n", "-o", "SOURCE", "--target", str(existing(path))], capture_output=True, text=True
        )
        device = src.stdout.strip().split("[", 1)[0]
    if not device:
        return False
    tree = subprocess.run(["lsblk", "-n", "-s", "-o", "TYPE", device], capture_output=True, text=True)
    return "crypt" in tree.stdout.split()


HOST = Path("/")  # where /proc, /sys and /etc are read from (tests point it elsewhere)
COREDUMP_DIRS = {"external": "/var/lib/systemd/coredump", "journal": "/var/log/journal"}


def read_host(path: str) -> str:
    try:
        return (HOST / path.lstrip("/")).read_text()
    except OSError:
        return ""


def coredump_storage() -> str:
    """systemd-coredump's Storage= (its default: external), the last setting of its config files winning."""
    storage = "external"
    names = ["usr/lib/systemd/coredump.conf", "etc/systemd/coredump.conf"]
    drop_ins = {}
    for d in ("usr/lib", "etc", "run"):
        for f in sorted((HOST / d / "systemd" / "coredump.conf.d").glob("*.conf")):
            drop_ins[f.name] = str(f.relative_to(HOST))
    for name in names + [drop_ins[k] for k in sorted(drop_ins)]:
        for line in read_host(name).splitlines():
            if m := re.match(r"\s*Storage\s*=\s*(\w+)", line):
                storage = m.group(1).lower()
    return storage


def exposure_warnings(data: Path) -> list[tuple[str, str]]:
    """Where memory or data can reach a disk unencrypted: label, what to do. Warnings, never
    failures."""
    out: list[tuple[str, str]] = []
    for line in read_host("/proc/swaps").splitlines()[1:]:
        name = line.split()[0].replace("\\040", " ") if line.split() else ""
        if name and not name.startswith("/dev/zram") and not disk_encrypted(Path(name)):
            out.append((f"swap {name} isn't encrypted", "RAM swapped out stays on disk; use zram or encrypted swap"))
    sleep = read_host("/sys/power/disk").strip()
    resume = re.search(r"(^|\s)resume=", read_host("/proc/cmdline"))
    if (sleep and sleep != "[disabled]") or resume:
        out.append(("hibernation is possible", "it writes RAM to disk; disable it, or encrypt swap"))
    pattern = read_host("/proc/sys/kernel/core_pattern").strip()
    where = None
    if pattern.startswith("|"):
        if "systemd-coredump" in pattern:
            where = COREDUMP_DIRS.get(coredump_storage())
    elif pattern:
        where = str(Path(pattern).parent) if pattern.startswith("/") else str(data)
    if where and not disk_encrypted(Path(where)):
        out.append(
            (
                f"core dumps are kept unencrypted in {where}",
                "a crash writes RAM there; Storage=none in coredump.conf",
            )
        )
    if not disk_encrypted(data):
        out.append(
            (
                "data folder isn't on an encrypted disk",
                "sha encrypts its own files, not model files or freed SSD blocks; full-disk encryption (LUKS) does",
            )
        )
    return out


def print_warnings(warnings: list[tuple[str, str]]) -> None:
    for label, hint in warnings:
        print(f"warn {label}\n     {hint}")


# ---- commands


UPDATES = {  # `sha init --updates`: whether a release install matches its gateway's release by itself
    "auto": {"update.auto": True},
    "off": {"update.auto": False},
}


FIT_WORDS = {"slow": "may be slow on this computer", "wont_fit": "probably won't fit this computer"}


def cmd_init(a) -> None:
    if HOME_CONFIG.exists() and not a.force:
        die(f"{HOME_CONFIG} already exists (use --force to replace it).")
    model = READER
    pin = a.pin or fetch_pin(a.gateway)
    print(f"Gateway key fingerprint: {fingerprint(pin)}")
    print("Check it matches the one your gateway operator publishes. It's pinned now; sha refuses any other key.")
    HOME_CONFIG.parent.mkdir(parents=True, exist_ok=True)
    HOME_CONFIG.write_text(
        DEFAULT_TOML.format(
            gateway_url=a.gateway,
            pin=pin,
            app_url=a.app,
            name=a.name,
            timezone=a.timezone,
            language=language_tag(a.language) if a.language else host_language(),
            models_dir=Path(a.models).expanduser(),
            device=a.device,
            settings=settings_toml(UPDATES[a.updates]),
        )
    )
    HOME_CONFIG.chmod(0o600)
    from .migrations import start

    start(HOME_DATA)  # born at today's storage version
    HOME_DATA.chmod(0o700)
    print(f"Wrote {HOME_CONFIG} (model {model}).")
    if (label := fit(model, *machine(), a.device)) != "fits":
        print(f"warn {model}: {FIT_WORDS[label]}; a smaller card gets fewer Requests at once")
    ensure_data_key()
    print("Next: `sha install`.")


def render_units(config: Config) -> dict[str, str]:
    from . import BUILD, RELEASE_NUMBER

    vram, ram = machine()
    gateway_volume = ""
    if config.gateway_url.startswith("unix:"):
        # Mount the socket's folder, not the socket: a restarted gateway makes a new socket file.
        folder = str(Path(config.gateway_url[5:]).parent)
        gateway_volume = f"Volume={folder}:{folder}"
    values = {
        "@DATA@": str(HOME_DATA),
        "@CONFIG@": str(HOME_CONFIG),
        "@MODELS@": str(config.models_dir),
        "@DEPLOY@": str(DEPLOY),
        "@GATEWAY_VOLUME@": gateway_volume,
        "@AGENT_IMAGE@": AGENT_IMAGE,
        "@KEY_RUN@": str(KEY_RUN),
        "@BROWSER_CONFIG@": str(BROWSER_CONFIG),
        "@BROWSER_IMAGE@": BROWSER_IMAGE,
        "@LLM_IMAGE@": LLM_IMAGE,
        "@STT_IMAGE@": STT_IMAGE,
        "@TTS_IMAGE@": TTS_IMAGE,
        "@STT_MODEL@": models.SPEECH_TO_TEXT,
        "@STT_VAD@": models.SPEECH_DETECTION,
        "@TTS_VOICE@": next(iter(models.VOICES.values())),
        "@MODELS_INI@": str(MODELS_INI),
        "@PROFILES@": str(PROFILES),
        "@BROWSER_KEYS@": str(BROWSER_KEYS),
        "@BROWSER_SOCKETS@": str(BROWSER_SOCKETS),
        "@TIMEZONE@": config.timezone,
        "@LANG@": config.language.replace("-", "_") + ".UTF-8",
        "@GPU@": "AddDevice=nvidia.com/gpu=all" if config.models_device == "gpu" else "# no GPU: [models] device = cpu",
        "@CPU_ARGS@": "" if config.models_device == "gpu" else " --n-gpu-layers 0",
        "@BUILD@": BUILD,
        "@VRAM@": str(vram),
        "@RAM@": str(ram),
        **memory_limits(ram),
        "@RELEASE@": "" if RELEASE_NUMBER is None else str(RELEASE_NUMBER),
        "@PRIVATEMODE_KEY@": str(PRIVATEMODE_KEY),
        "@SHA@": str(Path(sys.executable).with_name("sha")),
        "@HOST_ADDRESSES@": " ".join(host_addresses()),
    }
    out = {}
    for unit in UNITS:
        text = (DEPLOY / "quadlet" / unit.replace("sha-browser.", "sha-browser@.")).read_text()
        if unit == "sha-browser.container":
            text = text.replace("%i", PROBE)
        for k, v in values.items():
            text = text.replace(k, v)
        out[unit] = text
    return out


def host_addresses() -> list[str]:
    """This computer's own addresses, which the browser proxy never opens."""
    shown = subprocess.run(["ip", "-j", "addr", "show", "scope", "global"], capture_output=True, text=True).stdout
    found = [a.get("local", "") for link in json.loads(shown or "[]") for a in link.get("addr_info", [])]
    return [a for a in dict.fromkeys(found) if a]


RAM_KEPT = 1  # GiB below the RAM (MemTotal, rounded down) where the model server's MemoryMax sits


def memory_limits(ram: int) -> dict[str, str]:
    """The model server's MemoryMax, from the RAM (GiB): a last resort, never a throttle.
    The cgroup counts the page cache of the mmapped weights; a cap under weights + server RSS would force constant
    reclaim and re-reads (a 16 GB computer runs ~13 GB of Q4 weights), so there's no MemoryHigh and MemoryMax is
    the RAM less 1 GB: the rest of the computer always holds more than that, so global reclaim comes first and the
    cap only stops a model that would push everything else out. Unknown or small RAM: no limit."""
    if ram < 8:
        return {"@MEMORY_MAX@": "infinity"}
    return {"@MEMORY_MAX@": f"{ram - RAM_KEPT}G"}


def render_models_ini(config: Config) -> str:
    """deploy/models.ini with the preset of the release's reader model only (`reader_preset`), and on a hot-staging
    computer the local presets. Each preset is there one time for each number of requests at once that this
    machine's card holds (`option_presets`, `models.max_slots`), with its prompt cache's size for this machine
    (`cache_ram`). No `load-on-startup`: the model server loads nothing at
    start, and the agent loads the household's preset."""
    lines = reader_preset((DEPLOY / "models.ini").read_text())
    from . import RELEASE_NUMBER, models

    if RELEASE_NUMBER is None and LOCAL_PRESETS.exists():
        lines += ["", *local_presets(LOCAL_PRESETS.read_text())]
    lines = [x for x in lines if not NO_START.match(x.strip())]
    most = models.max_slots(machine()[0], config.models_device)
    return cache_ram(option_presets("\n".join(lines).rstrip("\n") + "\n", most), config)


def noted(parts: list[list[str]]) -> list[list[str]]:
    """The sections with the comments right above a preset moved into it: they are its notes."""
    for before, after in itertools.pairwise(parts):
        end = len(before)
        while end and before[end - 1].lstrip().startswith((";", "#")):
            end -= 1
        if after and PRESET.match(after[0].strip()):
            after[:0], before[end:] = before[end:], []
    return parts


def reader_preset(text: str) -> list[str]:
    """The lines of deploy/models.ini with, of the presets of the model list, only the reader's of this release
    (`models.READER`), and its file from the list: the presets file names no file."""
    out: list[str] = []
    for section in noted(sections(text)):
        head = next((i for i, x in enumerate(section) if x.strip().startswith("[")), None)
        name = PRESET.match(section[head].strip()) if head is not None else None
        if name and name.group(1) in MODELS:
            if name.group(1) != READER:
                continue
            section = [*section[: head + 1], f"model = /models/{MODELS[READER].file}", *section[head + 1 :]]
        out += section
    return out


NO_START = re.compile(r"^load-on-startup\s*=")


def models_ini_current(config: Config) -> bool:
    return MODELS_INI.exists() and MODELS_INI.read_text() == render_models_ini(config)


def local_presets(text: str) -> list[str]:
    """models.local.ini's lines, without the presets a release ships under the same name (the shipped one stays,
    never two of a name) and their comments."""
    out: list[str] = []
    notes: list[str] = []  # comments and blank lines: they go with the line after them
    skip = False
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith((";", "#")):
            notes.append(line)
            continue
        if name := PRESET.match(line.strip()):
            skip = name.group(1) in MODELS
        if not skip:
            out += [*notes, line]
        notes = []
    return out if skip else out + notes


PRESET = re.compile(r"^\[([^*\]]+)\]$")
PRESET_FILE = re.compile(r"^model\s*=\s*(\S+)$")


def sections(text: str) -> list[list[str]]:
    """The lines of a presets file, a list per section (the first: what's above them all)."""
    out: list[list[str]] = [[]]
    for line in text.splitlines():
        if line.strip().startswith("["):
            out.append([])
        out[-1].append(line)
    return out


OPTION_SETTING = re.compile(r"^(?:c|ctx-size|parallel|mmproj|mmproj-url|mmproj-offload|no-mmproj-offload)\s*=")
COPY_TITLE = "; {} with {} (Settings → Model)."
COPY_NOTE = re.compile(r"^; \S+ (?:at \d+k|with .+) \(Settings → Model(?: → Context)?\)\.$")


def option_presets(text: str, most: int) -> str:
    """Each preset of the text with `c` and `parallel` for one request at once, and a copy of it for each number
    from 2 to `most`. A copy that the text already has is written again, not kept."""
    from . import models

    out: list[str] = []
    parts = sections(text)
    names = {m.group(1) for part in parts if part and (m := PRESET.match(part[0].strip()))}
    copies = {n for n in names if models.SLOT_COPY.sub("", n) in names - {n}}
    for section in parts:
        name = PRESET.match(section[0].strip()) if section else None
        if not name:
            out += section
            continue
        body = [x for x in section[1:] if not OPTION_SETTING.match(x.strip())]
        end = len(body)
        while end and (not body[end - 1].strip() or body[end - 1].lstrip().startswith((";", "#"))):
            end -= 1
        own, rest = body[:end], [*body[end:], ""]
        after = [x for x, nxt in itertools.pairwise(rest) if not COPY_NOTE.match(x) and not COPY_NOTE.match(nxt)]
        if name.group(1) in copies:
            out += after
            continue
        out += [f"[{name.group(1)}]", *models.preset_settings(1), *own]
        copy = [x for x in own if x.strip() and not x.lstrip().startswith((";", "#", "load-on-startup"))]
        for slots in range(2, most + 1):
            title = COPY_TITLE.format(name.group(1), f"slots {slots}")
            out += ["", title, f"[{models.preset_id(name.group(1), slots)}]", *models.preset_settings(slots), *copy]
        out += after
    return "\n".join(out).rstrip("\n") + "\n"


def cache_ram(text: str, config: Config) -> str:
    """Each preset's `cache-ram`: the size the household set in Settings, else from this machine's
    card and RAM and the preset's files (`models.cache_ram`), after the preset's last setting. A shipped model's size
    is its pinned files'; a local preset's, its files' on disk, and it's left alone when they aren't here or it sets
    its own."""
    from . import models

    vram, ram = machine()
    household = models.household_cache(HOME_DATA, models.cache_max(vram, ram, config.models_device))
    parts = sections(text)
    for section in parts:
        name = PRESET.match(section[0].strip()) if section else None
        settings = [i for i, x in enumerate(section) if "=" in x and not x.lstrip().startswith((";", "#"))]
        if not name or not settings or any(section[i].strip().startswith("cache-ram") for i in settings):
            continue
        if shipped := models.model_of(name.group(1)):
            size = models.model_size(shipped)
        else:
            files = [config.models_dir / Path(m[1]).name for x in section if (m := PRESET_FILE.match(x.strip()))]
            size = sum(f.stat().st_size for f in files) if files and all(f.is_file() for f in files) else 0
        mib = models.cache_ram(size, vram, ram, config.models_device) if size else None
        mib = household if household is not None else mib
        if mib is not None:
            section.insert(settings[-1] + 1, f"cache-ram = {mib}")
    return "\n".join(x for section in parts for x in section).rstrip("\n") + "\n"


def render_browser_config(config: Config) -> str:
    """The browser's configuration: launch arguments, the household's language and timezone."""
    text = (DEPLOY / "browser" / "config.json").read_text()
    text = text.replace("@LANGUAGE@", config.language).replace("@TIMEZONE@", config.timezone)
    json.loads(text)  # a broken template must fail here, not in the browser
    return text


IDLE_POLL = 15  # seconds between looks at the agent while waiting to install
IDLE_SECONDS = 30  # quiet before a deploy restarts the agent (2026-12-04, the owner: 3 minutes was too long)


def idle_now(quiet_seconds: int) -> bool:
    """Nobody's task is running, no topic is checking on its own, no card waits for anyone, no model, slots or
    prompt cache change loads, and nothing happened
    for `quiet_seconds`. (2026-11-30: a restart cut a topic's check off two seconds before it reported.) Stopped is
    idle."""
    try:
        st = admin({"cmd": "status"})
    except NotRunning:
        return True
    # An agent from before these fields: only whether a task runs is known.
    busy = st["running"] or st.get("checks", 0) or st.get("cards", 0) or st.get("model_change")
    return not busy and st.get("idle", quiet_seconds) >= quiet_seconds


def cmd_install(a) -> None:
    if not getattr(a, "when_idle", None):
        install()
        if stale := stale_services():
            print(f"{', '.join(stale)}: new image, unit or files; `sha restart` applies them.")
        return
    # One waiter at a time: it builds when it installs, so it always installs the latest code (seen: two waiters
    # queued minutes apart, the older one restarting the agent again later for nothing).
    lock = os.fdopen(os.open(HOME_DATA / "install.lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("Another `sha install --when-idle` is already waiting; it will install the latest code.")
        return
    quiet = int(a.when_idle * 60)
    print(f"Waiting until nobody has used sha for {a.when_idle:g} minutes and no card waits…", flush=True)
    while True:
        while not idle_now(quiet):
            time.sleep(IDLE_POLL)
        install()
        if idle_now(quiet):  # still nobody: restart now
            break
        print("Someone started using sha while it was building; waiting again.", flush=True)
    servers = stale_services()
    subprocess.run(["systemctl", "--user", "restart", *[f"{s}.service" for s in [*servers, "sha-agent"]]], check=True)
    print(f"Restarted {', '.join([*servers, 'the agent'])} with the new build.")


def cmd_presets(a) -> None:
    config = Config.load(HOME_CONFIG)
    write_changed(MODELS_INI, render_models_ini(config))
    if "sha-llm" in stale_services():
        subprocess.run(["systemctl", "--user", "restart", "sha-llm.service"], check=True)
        print("Restarted sha-llm.")


def extra_images() -> None:
    """The images of the servers of the extra models, fetched and built only when one is on."""
    if subprocess.run(["podman", "image", "exists", STT_IMAGE]).returncode:
        print("Fetching the speech-to-text image…", flush=True)
        subprocess.run(["podman", "pull", "-q", STT_IMAGE], check=True)
    print("Building the text-to-speech image…", flush=True)
    tts = DEPLOY / "tts"
    subprocess.run(["podman", "build", "-q", "-t", TTS_IMAGE, "-f", str(tts / "Containerfile"), str(tts)], check=True)


def cmd_extras(a) -> None:
    """The servers of each extra model run while its switch is on (`models.EXTRAS_FILE`), and stop when it goes off."""
    on = models.extras_on(HOME_DATA)
    if on:
        extra_images()
    for key, extra in models.EXTRAS.items():
        units = [f"{unit}.service" for unit, _ in extra.servers]
        subprocess.run(["systemctl", "--user", "start" if key in on else "stop", *units], check=False)


def cmd_extra_on(a) -> None:
    config = Config.load(HOME_CONFIG)
    on = a.extra in models.extras_on(HOME_DATA) and models.files_ready(config.models_dir, a.extra, HOME_DATA)
    raise SystemExit(0 if on else 1)


def write_changed(path: Path, text: str) -> None:
    """Written only when it differs, so its time says when it last changed (`stale_services`)."""
    if not (path.exists() and path.read_text() == text):
        path.write_text(text)


def running_browsers() -> list[str]:
    listed = subprocess.run(
        ["systemctl", "--user", "list-units", BROWSERS, "--state=active", "--plain", "--no-legend"],
        capture_output=True,
        text=True,
    ).stdout
    return [line.split()[0].removesuffix(".service") for line in listed.splitlines()]


def stale_services() -> list[str]:
    """The model server, the browsers and the two proxies running since before their image, their unit or a file
    mounted into them last changed: each reads them only when it starts."""
    out = []
    for name in ["sha-llm", *running_browsers(), "sha-browser-proxy", "sha-privatemode", *EXTRA_SERVICES]:
        unit = QUADLET_DIR / (re.sub("@.*", "@", name) + ".container")
        shown = subprocess.run(
            ["systemctl", "--user", "show", f"{name}.service", "-p", "ActiveEnterTimestamp", "--timestamp=unix"],
            capture_output=True,
            text=True,
        ).stdout.strip()
        started = shown.partition("=@")[2]
        if not started.isdigit() or not unit.exists():  # not running: it reads them when it starts
            continue
        text = unit.read_text()
        image = re.search(r"^Image=(.+)$", text, re.M)
        created = subprocess.run(
            ["podman", "image", "inspect", image[1] if image else "", "--format", "{{.Created.Unix}}"],
            capture_output=True,
            text=True,
        ).stdout.strip()
        mounted = [Path(v.split(":")[0]) for v in re.findall(r"^Volume=(.+)$", text, re.M)]
        inputs = [unit, *(f for f in mounted if f.is_file())]
        changed = max([*(f.stat().st_mtime for f in inputs), float(created or 0)])
        if changed > int(started):
            out.append(name)
    return out


def install() -> None:
    config = Config.load(HOME_CONFIG)
    missing = [f for f in model_files(config) if not f.exists()]
    if missing:
        die(f"Model not found: {missing[0]}\nDownload the model with:\n  sha models download")
    if not shutil.which("podman"):
        die("Podman is needed: sudo dnf install podman")
    print("Building the agent image…")
    subprocess.run(
        ["podman", "build", "-q", "-t", AGENT_IMAGE, "-f", str(DEPLOY / "Containerfile"), str(REPO)], check=True
    )
    QUADLET_DIR.mkdir(parents=True, exist_ok=True)
    print("Building the browser image…")
    subprocess.run(
        ["podman", "build", "-q", "-t", BROWSER_IMAGE, "-f", str(DEPLOY / "browser" / "Containerfile"), str(DEPLOY)],
        check=True,
    )
    print("Building the model server image…")
    subprocess.run(
        ["podman", "build", "-q", "-t", LLM_IMAGE, "-f", str(DEPLOY / "llm" / "Containerfile"), str(DEPLOY / "llm")],
        check=True,
    )
    if models.extras_on(HOME_DATA):
        extra_images()
    move_user_creds()
    ensure_profiles()  # each person's browser profile, encrypted
    split_profiles()
    units = render_units(config)
    for name, text in units.items():
        write_changed(QUADLET_DIR / name, text)
    remove_left_units(units)
    USER_UNITS.mkdir(parents=True, exist_ok=True)
    socket_unit = BROWSER_SOCKET.replace("@BROWSER_SOCKETS@", str(BROWSER_SOCKETS))
    write_changed(USER_UNITS / "sha-browser@.socket", socket_unit)
    write_changed(USER_UNITS / "sha-browser.socket", socket_unit.replace("%i", PROBE))
    write_changed(BROWSER_CONFIG, render_browser_config(config))
    write_changed(MODELS_INI, render_models_ini(config))
    remove_update_timer()
    install_update_units()
    install_watch_units()
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    browser_sockets()
    print(f"Installed {len(UNITS)} units in {QUADLET_DIR}. Start with `sha start`.")
    print("To keep sha running when you're logged out: loginctl enable-linger $USER")
    if UPDATE_PATH.exists():
        subprocess.run(["systemctl", "--user", "enable", "--now", "sha-update.path"], check=False)
    watched = ["sha-presets.path", "sha-privatemode.path", "sha-extras.path"]
    subprocess.run(["systemctl", "--user", "enable", "--now", *watched], check=False)


MADE = {".volume": "volume", ".network": "network"}  # what podman keeps for a unit of this kind, as systemd-<unit>
IMAGE = re.compile(r"^Image=(localhost/\S+)$", re.M)
MOUNT = re.compile(r"^Volume=(/[^:\n]+):", re.M)
AFTER_UPDATE = "sha-install-after-update"


def podman_gone(kind: str, name: str) -> bool:
    subprocess.run(["podman", kind, "rm", name], capture_output=True)
    return subprocess.run(["podman", kind, "exists", name]).returncode != 0


def remove_left_units(units: dict[str, str]) -> None:
    """Each unit of sha in the quadlet folder that this release no longer names (`units`: those it does) goes, with
    what it made: its service is stopped, and its volume or network, its image and each file of sha's config folder
    that it mounted are removed, unless a unit of the release uses them. Its file goes last, so what can't go yet
    (a volume that a running container still mounts) is tried again at the next install. While a `sha update` runs
    nothing is removed: the release that updates restarts and checks the services that it knows, so the current
    release's `sha install` runs once more when the update has ended."""
    from . import RELEASE_NUMBER, update

    left = [f for f in QUADLET_DIR.glob("sha-*") if f.is_file() and f.name not in units]
    left.sort(key=lambda f: (f.suffix != ".container", f.name))  # a container first: it holds its volume
    if not left:
        return
    if RELEASE_NUMBER is not None:
        if (held := update.lock()) is None:
            again = ["sh", "-c", 'flock "$0" true && exec "$1" install']
            again += [str(update.releases_dir() / update.LOCK_FILE), str(update.current() / ".venv" / "bin" / "sha")]
            subprocess.run(["systemd-run", "--user", "--collect", "-q", f"--unit={AFTER_UPDATE}", *again], check=False)
            print(f"{', '.join(f.name for f in left)}: no longer used; removed when the update has ended.")
            return
        held.close()
    kept = "\n".join(units.values())
    for unit in left:
        text = unit.read_text()
        kind = MADE.get(unit.suffix)
        service = unit.stem.replace("@", "@*") + (f"-{kind}" if kind else "") + ".service"
        subprocess.run(["systemctl", "--user", "stop", service], check=False)
        made = [(kind, f"systemd-{unit.stem}")] if kind else []
        made += [("image", image) for image in set(IMAGE.findall(text)) - set(IMAGE.findall(kept))]
        if not all([podman_gone(*one) for one in made]):
            print(f"{unit.name}: no longer used; what it made is still in use, so the next `sha install` removes it.")
            continue
        for file in map(Path, set(MOUNT.findall(text)) - set(MOUNT.findall(kept))):
            if file.parent == HOME_CONFIG.parent and file.is_file() and not file.is_symlink():
                file.unlink()
        unit.unlink()
        shutil.rmtree(unit.with_name(f"{unit.name}.d"), ignore_errors=True)
        print(f"{unit.name}: no longer used; removed.")


USER_UNITS = Path.home() / ".config" / "systemd" / "user"
# sha-browser@.socket, for each person (%i: their id): systemd listens, and starts the person's browser container at
# the agent's first connection. And sha-browser.socket, with %i probe, for sha-browser.
BROWSER_SOCKET = """\
[Unit]
Description=sha browser of %i: the agent's way to its container

[Socket]
ListenStream=@BROWSER_SOCKETS@/%i.sock
SocketMode=0600

[Install]
WantedBy=sockets.target
"""
UPDATE_TIMER = USER_UNITS / "sha-update.timer"  # earlier releases looked for a release once an hour; removed
UPDATE_PATH = USER_UNITS / "sha-update.path"
UPDATE_SERVICE = """\
[Unit]
Description=sha: update to the gateway's release
After=network-online.target

[Service]
Type=oneshot
ExecStart=%h/releases/current/.venv/bin/sha update --requested
"""
# The agent (in a container) writes the gateway's release number to the file when it is newer than this
# computer's (`update.Follower`); this starts the update. One already running is left alone.
UPDATE_PATH_UNIT = """\
[Unit]
Description=sha: update when the gateway is on a newer release

[Path]
PathChanged=@DATA@/@FILE@
Unit=sha-update.service

[Install]
WantedBy=default.target
"""


PRESETS_UNITS = {
    "sha-presets.service": """\
[Unit]
Description=sha: write the model server's presets with the prompt cache size from Settings

[Service]
Type=oneshot
ExecStart=@SHA@ presets
""",
    "sha-presets.path": """\
[Unit]
Description=sha: the prompt cache size changed in Settings

[Path]
PathChanged=@DATA@/@FILE@
Unit=sha-presets.service

[Install]
WantedBy=default.target
""",
}


EXTRAS_UNITS = {
    "sha-extras.service": """\
[Unit]
Description=sha: start or stop the servers of the extra models

[Service]
Type=oneshot
TimeoutStartSec=1800
ExecStart=@SHA@ extras
""",
    "sha-extras.path": """\
[Unit]
Description=sha: an extra model was switched in Settings

[Path]
PathChanged=@DATA@/@EXTRAS@
Unit=sha-extras.service

[Install]
WantedBy=default.target
""",
}


PRIVATEMODE_UNITS = {
    "sha-privatemode-key.service": """\
[Unit]
Description=sha: start the Privatemode proxy again with the key from Settings

[Service]
Type=oneshot
ExecStart=systemctl --user restart sha-privatemode.service
""",
    "sha-privatemode.path": """\
[Unit]
Description=sha: the provider keys changed in Settings

[Path]
PathChanged=@DATA@/@KEYS@
Unit=sha-privatemode-key.service

[Install]
WantedBy=default.target
""",
}


def install_watch_units() -> None:
    from .models import CACHE_FILE
    from .remote import KEYS_FILE

    USER_UNITS.mkdir(parents=True, exist_ok=True)
    values = {
        "@SHA@": str(Path(sys.executable).with_name("sha")),
        "@DATA@": str(HOME_DATA),
        "@FILE@": CACHE_FILE,
        "@KEYS@": str(KEYS_FILE),
        "@EXTRAS@": models.EXTRAS_FILE,
    }
    for name, text in {**PRESETS_UNITS, **PRIVATEMODE_UNITS, **EXTRAS_UNITS}.items():
        for k, v in values.items():
            text = text.replace(k, v)
        (USER_UNITS / name).write_text(text)


def remove_update_timer() -> None:
    """A computer no longer looks for releases by itself: the hourly timer an earlier release
    installed is stopped and deleted, with its drop-ins. The service it started is kept: the path unit starts it."""
    if UPDATE_TIMER.exists() or UPDATE_TIMER.is_symlink():
        subprocess.run(["systemctl", "--user", "disable", "--now", UPDATE_TIMER.name], check=False)
        UPDATE_TIMER.unlink(missing_ok=True)
    shutil.rmtree(USER_UNITS / f"{UPDATE_TIMER.name}.d", ignore_errors=True)


def install_update_units() -> None:
    """Release installs only: a hot-staging checkout is updated by its developer."""
    from . import RELEASE_NUMBER

    if RELEASE_NUMBER is None:
        return
    from .update import REQUEST_FILE, move_state

    move_state()  # update.json: the host's record where the agent can't write it
    USER_UNITS.mkdir(parents=True, exist_ok=True)
    (USER_UNITS / "sha-update.service").write_text(UPDATE_SERVICE)
    UPDATE_PATH.write_text(UPDATE_PATH_UNIT.replace("@DATA@", str(HOME_DATA)).replace("@FILE@", REQUEST_FILE))


def cmd_uninstall(a) -> None:
    stopped = [*SERVICES, "sha-privatemode", *EXTRA_SERVICES]
    subprocess.run(["systemctl", "--user", "stop", BROWSERS, *[f"{s}.service" for s in stopped]], check=False)
    watch_units = [*PRESETS_UNITS, *PRIVATEMODE_UNITS, *EXTRAS_UNITS]
    update_units = ["sha-update.timer", "sha-update.path", "sha-update.service", *watch_units]
    sockets = [link.name for link in (USER_UNITS / "sockets.target.wants").glob("sha-browser@*.socket")]
    subprocess.run(["systemctl", "--user", "disable", "--now", *update_units, *sockets], check=False)
    for unit in UNITS:
        (QUADLET_DIR / unit).unlink(missing_ok=True)
    for unit in [*update_units, "sha-browser@.socket", "sha-browser.socket"]:
        (USER_UNITS / unit).unlink(missing_ok=True)
        shutil.rmtree(USER_UNITS / f"{unit}.d", ignore_errors=True)
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
    print(f"Removed the units. Your data stays in {HOME_DATA}.")


def systemctl(action: str) -> None:
    """People's browsers that run stop or restart with the rest; none is started here: each starts at its first
    use."""
    browsers = [] if action == "start" else [BROWSERS]
    subprocess.run(["systemctl", "--user", action, *[f"{s}.service" for s in SERVICES], *browsers], check=True)
    if action != "restart":
        subprocess.run(["systemctl", "--user", action, *[f"{s}.service" for s in EXTRA_SERVICES]], check=False)


def cmd_status(a) -> None:
    for s in reversed(SERVICES):
        state = subprocess.run(
            ["systemctl", "--user", "is-active", f"{s}.service"], capture_output=True, text=True
        ).stdout.strip()
        print(f"{s:17} {state}")
    print(f"{'sha-browser@':17} {len(running_browsers())} running (one for each person, started at its first use)")
    try:
        st = admin({"cmd": "status"})
    except NotRunning:
        st = None
        print(f"\n{STOPPED}")
    else:
        # `gateway_version`: what the gateway said it runs when the tunnel came up (absent: an agent from before it)
        said = st.get("gateway_version") or ("not said" if st["tunnel"].startswith("connected") else "not known")
        print(
            f"\ngateway  {st['gateway']}\ntunnel   {st['tunnel']}\naccounts {st['accounts']}"
            f"\ndevices  {st['devices']} ({st['online']} online)"
            f"\ntools    {st['tools']}\nrunning  {st['running']} task(s)"
            f"\nversion  {st['version']} · gateway: {said}"
            f"\ncomputer {st.get('fingerprint', '?')}  (fingerprint: compare with the app's Settings)"
        )
        if cache := st.get("cache"):  # the model server's cache hits since the agent started
            order = ["request first", "request step", "scheduled first", "scheduled step"]
            order += ["wakeup first", "wakeup step", "item first", "item step", "web first", "web step"]
            order += ["title", "notes"]  # the harness's questions
            got = [(k, v) for k in order if (v := cache.get(k))]
            parts = [f"{k} {v['rate']}% {v.get('read_ms', 0) / 1000:.1f}s ({v['calls']})" for k, v in got]
            print("cache    " + " · ".join(parts) + "  (cached share, average prompt reading time, calls; since start)")
    from .update import mode_line, status_line

    if line := mode_line((st or {}).get("mode")):
        print("".join(c for c in line if c.isprintable()))
    config = Config.load(HOME_CONFIG) if HOME_CONFIG.exists() else None
    if line := status_line((st or {}).get("gateway_version"), config is None or config.update_auto):
        print("".join(c for c in line if c.isprintable()))


def cmd_privatemode_key(a) -> None:
    from .remote import KEYS_FILE, PRIVATEMODE
    from .vault import RestError, Vault

    data_key = unseal_data_key()
    try:
        keys = Vault(HOME_DATA, data_key).read_json(HOME_DATA / KEYS_FILE, None) if data_key else None
    except (RestError, ValueError):
        keys = None
    key = (keys or {}).get(PRIVATEMODE)
    if not isinstance(key, str) or not key:
        PRIVATEMODE_KEY.unlink(missing_ok=True)
        raise SystemExit(1)
    fd = os.open(PRIVATEMODE_KEY, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(key)


def cmd_logs(a) -> None:
    units = [f"sha-{a.service}.service", *([BROWSERS] if a.service == "browser" else [])]
    os.execvp("journalctl", ["journalctl", "--user", *[f"--unit={u}" for u in units], "-n", "100", "-f"])


def print_qr(link: str) -> None:
    import qrcode

    qr = qrcode.QRCode(border=2, error_correction=qrcode.constants.ERROR_CORRECT_L)
    qr.add_data(link)
    qr.make(fit=True)
    qr.print_ascii(invert=True)


def cmd_pair(a) -> None:
    if not own_terminal():
        die(
            "The pairing link opens the person's account, so it shows only on a terminal: run `sha pair` yourself, "
            "in a terminal of your own (not through a coding agent or its `!`)."
        )
    reply = admin({"cmd": "pair", "name": a.name})
    browser_sockets()  # a new person's browser
    print(f"\n  Scan this with {a.name}'s phone (or open the link on their device) to pair it:\n")
    if not a.no_qr:
        print_qr(reply["link"])
    print(f"\n  {reply['link']}\n\n  Valid for 10 minutes, for one device. Keep it private: it is the pairing key.\n")
    try:
        name = admin({"cmd": "wait_paired", "code": reply["code"], "timeout": 600}, timeout=610)["name"]
        print(f"Paired a device for {name}.")
    except (TimeoutError, OSError):
        print("No device paired; the link expires 10 minutes after it was made.")


def cmd_accounts(a) -> None:
    accounts = admin({"cmd": "accounts"})["accounts"]
    if not accounts:
        print("No accounts yet. Pair someone's phone with `sha pair <name>`.")
    for x in accounts:
        print(f"{x['id'][:8]}  {x['name'] or '-':20} {x['devices']} device(s)")


def cmd_devices(a) -> None:
    import time as _t

    for d in admin({"cmd": "devices", "account": a.account})["devices"]:
        seen = _t.strftime("%Y-%m-%d %H:%M", _t.localtime(d["last_seen"])) if d["last_seen"] else "never"
        state = "online" if d["online"] else "offline"
        print(f"{d['id'][:10]}  {d['name']:24} {state:8} last seen {seen}{'  push' if d['push'] else ''}")


def cmd_revoke(a) -> None:
    admin({"cmd": "revoke", "account": a.account, "device": a.device})
    print("Revoked: that device can no longer talk to sha. Its keys on this computer are deleted.")


def cmd_rename(a) -> None:
    admin({"cmd": "rename", "account": a.account, "name": a.name})


# ---- mail


# What a sign-in that didn't connect says (tools/google_connect.py); the app has its own words.
SIGN_IN_ERRORS = {
    "no_client": "No Google OAuth client yet: run `sha mail setup --client <file>` first.",
    "denied": "Google's page was cancelled. Nothing was saved.",
    "state": "That isn't the address Google sent you back to (no code, or from another sign-in).",
    "refused": "Google refused the sign-in. Try `sha mail connect` again.",
    "no_scopes": "No permission was given on Google's page (every box was left unticked). Nothing was saved.",
    "no_refresh": "Google didn't return a long-lived token. Remove the app at https://myaccount.google.com/permissions "
    "and connect again.",
}


def google_sign_in(client: dict, services: list[str], login_hint: str = ""):
    """`sha mail connect`: the shared sign-in (tools/google_connect.py), caught on the loopback or pasted back."""
    import asyncio
    import select
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from .tools import google_connect

    caught: list[str] = []

    class Catch(BaseHTTPRequestHandler):
        def do_GET(self):
            caught.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"Done. You can close this tab and go back to the terminal.")

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Catch)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        flow = google_connect.begin(client, services, server.server_port, login_hint)
        print("Open this link and sign in with the Google account to connect:\n")
        print(f"  {flow.url}\n")
        print("On this computer, the page says Done when it's finished. On another device the last page won't load:")
        print("copy its address (it starts with http://127.0.0.1) and paste it here, then Enter.")
        watch = [sys.stdin]
        while not caught:
            ready, _, _ = select.select(watch, [], [], 0.5)
            if ready:
                line = sys.stdin.readline()
                if not line:
                    watch = []  # no terminal (stdin closed): wait for the browser alone
                elif line.strip():
                    caught.append(line.strip())
        return asyncio.run(google_connect.finish(flow, google_connect.code_from(flow, caught[0])))
    except google_connect.SignInError as e:
        die(SIGN_IN_ERRORS.get(e.code, e.code))
    finally:
        server.shutdown()


def cmd_mail(a) -> None:
    if a.action == "setup":
        if not a.client:
            die("Give the OAuth client file you downloaded from Google Cloud: sha mail setup --client <file>")
        raw = json.loads(Path(a.client).expanduser().read_text())
        info = raw.get("installed") or {}
        if not info:
            die('That file isn\'t a Desktop app client (it has no "installed" section). See `sha mail --help`.')
        admin(
            {
                "cmd": "mail_setup",
                "client_id": info.get("client_id", ""),
                "client_secret": info.get("client_secret", ""),
            }
        )
        print("Saved the Google OAuth client (encrypted on this computer). You can delete the downloaded file.")
        print("Next: each person taps Add in the app (Settings → Accounts), or: sha mail connect <person>")
        return
    if a.action == "status":
        for row in admin({"cmd": "mail_status"})["accounts"]:
            conns = row.get("connections") or []
            shown = "; ".join(f"{c['email']} ({', '.join(c['services']) or 'nothing'})" for c in conns)
            print(f"{row['name']:<20} {shown or '(not connected)'}")
        return
    if not a.account:
        die(f"Whose mail? sha mail {a.action} <person>")
    if a.action == "disconnect":
        reply = admin({"cmd": "mail_disconnect", "account": a.account, "email": a.email or ""})
        print(
            "Disconnected."
            + (
                ""
                if reply.get("revoked")
                else " (Google didn't confirm the revocation; "
                "remove access at https://myaccount.google.com/permissions to be sure.)"
            )
        )
        return
    from .tools import google

    chosen = [x.strip().lower() for x in (a.services or "gmail,calendar,drive").split(",") if x.strip()]
    if not chosen or any(x not in google.SERVICES for x in chosen):
        die(f"--services is a comma-separated choice of: {', '.join(google.SERVICES)}")
    signed = google_sign_in(admin({"cmd": "mail_client"}), chosen, a.email or "")
    email, granted = signed.email, signed.scopes
    done = admin(
        {
            "cmd": "mail_connect",
            "account": a.account,
            "email": email,
            "refresh_token": signed.refresh_token,
            "scopes": granted,
        }
    )
    if len(done.get("emails") or []) > 1:
        print(f"{a.account} now has {len(done['emails'])} accounts connected: {', '.join(done['emails'])}.")
    given = [google.SCOPE_WORDS[s] for s in google.SCOPES if s in granted]
    missing = [google.SCOPE_WORDS[s] for s in google.SCOPES if s not in granted]
    print(f"Connected {email} for {a.account}. sha may: {'; '.join(given)}.")
    if missing:
        print(f"Not given: {'; '.join(missing)}. sha says so if asked for one; connect again to add it.")
    print("Every email sent, event changed or file written still needs their approval, each time.")


def cmd_export(a) -> None:
    name = admin({"cmd": "export", "account": a.account})["file"]
    print(f"Exported to {HOME_DATA / 'exports' / name}. It is deleted after a day.")


def cmd_delete(a) -> None:
    if (
        not a.yes
        and input(f"Delete everything sha keeps for {a.account}, and unpair its devices? Type 'delete': ") != "delete"
    ):
        die("Not deleted.")
    admin({"cmd": "delete", "account": a.account})
    browser_sockets()  # their browser's container and profile folder go with them
    print("Deleted.")


def services_healthy(seconds: int) -> bool:
    """Every service active and the tunnel connected within `seconds`."""
    deadline = time.time() + seconds
    while time.time() < deadline:
        active = all(
            subprocess.run(["systemctl", "--user", "is-active", "-q", f"{s}.service"]).returncode == 0 for s in SERVICES
        )
        if active:
            try:
                if admin({"cmd": "status"}, timeout=10)["tunnel"].startswith("connected"):
                    return True
            except (NotRunning, OSError, SystemExit, ValueError, KeyError):
                pass
        time.sleep(10)
    return False


def install_release(release_dir: Path) -> None:
    subprocess.run([str(release_dir / ".venv" / "bin" / "sha"), "install"], check=True)
    systemctl("restart")
    subprocess.run(["systemctl", "--user", "try-restart", "sha-privatemode.service"], check=False)


def fetch_release_models(release_dir: Path) -> None:
    """The model files the new release's `sha install` needs, by its own `sha models download`: its code knows its
    presets and the household's model. A download that fails or doesn't check is Unavailable: tried again later."""
    from .update import Unavailable

    r = subprocess.run(
        [str(release_dir / ".venv" / "bin" / "sha"), "models", "download"], stderr=subprocess.PIPE, text=True
    )
    if r.returncode != 0:
        why = (r.stderr or "").strip().splitlines()
        raise Unavailable(
            f"the model files weren't downloaded: {why[0] if why else f'exit {r.returncode}'}",
            MODELS_REASON.get(r.returncode, "model_download_failed"),
        )


def gateway_release() -> int:
    """The release the gateway said it runs, as the running agent heard it: what `sha update` matches."""
    from .update import release_number

    try:
        said = admin({"cmd": "status"}).get("gateway_version", "")
    except NotRunning:
        die("sha update: sha is stopped, so the gateway's release isn't known. Start it, or name one: sha update <N>")
    if (number := release_number(said)) is None:
        on = f"is on {said}" if said else "hasn't said its release"
        die(f"sha update: the gateway {on}: nothing to match. Name a release: sha update <N>")
    return number


def cmd_update(a) -> None:
    """`sha update`: match the gateway's release, or install the one named. `--requested` is the
    automatic one: the release the agent asked for, only with `[update] auto`, tried again while it isn't there."""
    from . import RELEASE_NUMBER, update

    def attempt(release: int) -> int | None:
        return update.run(
            release,
            healthy=services_healthy,
            idle=lambda: idle_now(IDLE_SECONDS),
            install_and_restart=install_release,
            fetch_models=fetch_release_models,
            stop=lambda: systemctl("stop"),
            data=HOME_DATA,
        )

    try:
        if a.requested:
            config = Config.load(HOME_CONFIG) if HOME_CONFIG.exists() else None
            if config is None or config.update_auto:
                update.follow(lambda: update.requested(HOME_DATA), attempt)
            return
        if RELEASE_NUMBER is None:
            raise update.UpdateError("this is a hot-staging install: pull, then `sha install --when-idle`")
        release = a.release if a.release is not None else gateway_release()
        if a.check:
            if release == RELEASE_NUMBER:
                print(f"Release {RELEASE_NUMBER} is running: the same as asked.")
            elif release < RELEASE_NUMBER:
                print(f"Release {release} is older than the one running ({RELEASE_NUMBER}): sha doesn't go back.")
            else:
                print(f"Release {release} is asked; this is release {RELEASE_NUMBER}. `sha update` installs it.")
            return
        held = update.lock()
        if held is None:
            die(f"sha update: {update.running_line(update.read_state())}", 3)
        with held:
            update.write_state(follow=None, error=None, reason=None)  # by hand: whatever was tried before, try now
            attempt(release)
    except update.UpdateError as e:
        if a.requested:
            update.write_state(error=str(e), reason=e.reason)
        die(f"sha update: {e}")


def machine() -> tuple[int, int]:
    """This computer's graphics memory (MiB, the biggest card; 0 without nvidia-smi) and RAM (whole GiB)."""
    vram = 0
    if shutil.which("nvidia-smi"):
        q = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader,nounits"], capture_output=True, text=True
        )
        vram = max((int(x) for x in q.stdout.split() if x.isdigit()), default=0)
    ram = 0
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                ram = int(line.split()[1]) // (1024 * 1024)
    except OSError:
        pass
    return vram, ram


def usable_by_all(path: str) -> bool:
    """Whether any user can run the file: it is readable and executable by others, and every folder above it
    can be entered by others."""
    try:
        if os.stat(path).st_mode & 0o005 != 0o005:
            return False
        parent = os.path.dirname(path)
        while True:
            if not os.stat(parent).st_mode & 0o001:
                return False
            if parent == os.path.dirname(parent):
                return True
            parent = os.path.dirname(parent)
    except OSError:
        return False


def preflight_checks(models: Path, device: str = "gpu") -> list[tuple[str, bool, str, bool]]:
    """What the machine needs before sha is installed: label, ok, how to fix, and
    whether it blocks. The card's and the RAM's size only warn: fewer requests at once fit a smaller card.
    No NVIDIA card blocks, unless the model runs on the CPU."""
    out: list[tuple[str, bool, str, bool]] = []
    out.append(("systemd-creds", bool(shutil.which("systemd-creds")), "a Linux with systemd 255 or later", True))
    rootless = (
        subprocess.run(["podman", "info", "--format", "{{.Host.Security.Rootless}}"], capture_output=True, text=True)
        if shutil.which("podman")
        else None
    )
    out.append(
        (
            "rootless Podman",
            bool(rootless and rootless.stdout.strip() == "true"),
            "sudo dnf install podman  (Debian/Ubuntu: sudo apt install podman)",
            True,
        )
    )
    vram, ram = machine()
    model = READER
    out.append((f"model {model}", True, "", True))
    need = MODELS[model]
    card_ok, ram_ok = fits(model, vram, ram)
    if device == "gpu":
        out.append(
            (
                "NVIDIA GPU",
                vram > 0,
                "an NVIDIA GPU and its driver (nvidia-smi); or --device cpu, much slower",
                True,
            )
        )
        if vram > 0:
            out.append(
                (
                    f"NVIDIA GPU with {need.vram} GB, found {round(vram / 1024)} GB",
                    card_ok,
                    f"{model} may be slow or not load on this card; it falls back if it doesn't",
                    False,
                )
            )
        cdi = (
            subprocess.run(["nvidia-ctk", "cdi", "list"], capture_output=True, text=True)
            if shutil.which("nvidia-ctk")
            else None
        )
        out.append(
            (
                "GPU for containers (CDI)",
                bool(cdi and "nvidia.com/gpu=all" in cdi.stdout),
                "install the NVIDIA Container Toolkit, then sudo nvidia-ctk cdi generate --output=/etc/cdi/nvidia.yaml",
                True,
            )
        )
    out.append(
        (
            f"{need.ram} GB of RAM, found {ram} GB",
            ram_ok,
            f"{model} may be slow or not load with this RAM; it falls back if it doesn't",
            False,
        )
    )
    where = existing(models)
    free, want = shutil.disk_usage(where).free, need.size + DOWNLOAD_SPARE
    out.append(
        (
            f"{-(-want // 10**9)} GB free for the models in {where}, found {free // 10**9} GB",
            free >= want,
            "free some disk space, or --models",
            True,
        )
    )
    uv = shutil.which("uv")
    uv = os.path.realpath(uv) if uv else ""
    out.append(
        (
            "uv, installed for all users (sha runs as its own user)",
            bool(uv) and usable_by_all(uv),
            f"found {uv or 'none'}; Fedora: sudo dnf install uv, elsewhere UV_INSTALL_DIR=/usr/local/bin with the "
            "installer from https://docs.astral.sh/uv/",
            True,
        )
    )
    for tool, fix in (
        ("ssh-keygen", "sudo dnf install openssh  (checks the release signature)"),
        ("setfacl", "sudo dnf install acl  (shares folders with sha)"),
        ("git", "sudo dnf install git"),
        ("curl", "sudo dnf install curl"),
    ):
        out.append((tool, bool(shutil.which(tool)), fix, True))
    return out


def cmd_preflight(a) -> None:
    checks = preflight_checks(Path(a.models).expanduser(), getattr(a, "device", "gpu"))
    for label, ok, fix, hard in checks:
        print(f"{'ok  ' if ok else 'FAIL' if hard else 'warn'} {label}" + (f"\n     {fix}" if not ok else ""))
    tpm = subprocess.run(["systemd-analyze", "has-tpm2", "-q"], capture_output=True).returncode == 0
    hint = "" if tpm else "\n     without one, the data key is sealed to the disk only"
    print(f"{'ok  ' if tpm else 'warn'} TPM{hint}")
    print_warnings(exposure_warnings(HOME_DATA))
    raise SystemExit(0 if all(ok or not hard for _, ok, _, hard in checks) else 1)


def cmd_doctor(a) -> None:
    checks = []

    def check(label: str, ok: bool, hint: str = "") -> None:
        checks.append(ok)
        print(f"{'ok  ' if ok else 'FAIL'} {label}" + (f"\n     {hint}" if hint and not ok else ""))

    check("config", HOME_CONFIG.exists(), "run `sha init`")
    if not HOME_CONFIG.exists():
        raise SystemExit(1)
    config = Config.load(HOME_CONFIG)
    check("podman", bool(shutil.which("podman")), "sudo dnf install podman  (Debian/Ubuntu: sudo apt install podman)")
    check("key helper installed", KEY_HELPER.exists(), f"sudo {DEPLOY / 'setup-key.sh'}")
    check("git and curl", bool(shutil.which("git") and shutil.which("curl")), "sudo dnf install git curl")
    cdi = (
        subprocess.run(["nvidia-ctk", "cdi", "list"], capture_output=True, text=True)
        if shutil.which("nvidia-ctk")
        else None
    )
    if config.models_device == "gpu":
        check(
            "NVIDIA GPU for containers (CDI)",
            bool(cdi and "nvidia.com/gpu=all" in cdi.stdout),
            "sudo nvidia-ctk cdi generate --output=/etc/cdi/nvidia.yaml",
        )
    else:
        print("ok   the model runs on the CPU ([models] device = cpu): slower replies")
    for part in model_files(config):
        check(
            f"model {part.name}",
            file_ok(part, HOME_DATA),
            "sha models download (missing, or not the file this release names)",
        )
    check("units installed", all((QUADLET_DIR / u).exists() for u in UNITS), "sha install")
    sockets = [f"sha-browser@{p}.socket" for p in people()]
    listening = subprocess.run(["systemctl", "--user", "is-active", *sockets], capture_output=True, text=True)
    check(
        "a socket listens for each person's browser",
        listening.stdout.split() == ["active"] * len(sockets),
        "sha install",
    )
    check("each browser profile in a folder of its own", not SHARED_PROFILES.exists(), "sha install")
    installed = BROWSER_CONFIG.read_text() if BROWSER_CONFIG.exists() else ""
    check(
        "browser configuration up to date",
        installed == render_browser_config(config),
        "sha install, then sha restart (it has the household's language and timezone)",
    )
    check(
        "model presets up to date",
        models_ini_current(config),
        "sha install, then sha restart (the model server offers the presets this machine runs)",
    )
    check(
        "data key sealed to this computer",
        DATA_KEY_CRED.exists() and unseal_data_key() is not None,
        "sha install creates it; `sudo systemctl status sha-key` says why it isn't unsealed; after a TPM reset or a"
        " move, `sha restore` with your recovery code",
    )
    print_warnings(exposure_warnings(HOME_DATA))
    try:
        st = admin({"cmd": "status"})
    except NotRunning:
        print(f"--   {STOPPED}")
    else:
        check(
            f"agent running, tunnel {st['tunnel']}",
            st["tunnel"].startswith("connected"),
            "check the gateway address in the config and `sha logs agent`",
        )
        if mode := st.get("mode"):  # wrong-version mode
            behind = mode["gateway"] > mode["computer"]
            check(
                f"computer on release {mode['computer']}, gateway on release {mode['gateway']}: "
                "wrong-version mode, sha serves nothing until they match",
                False,
                "sha update  (installs the gateway's release; `sha status` says how the automatic update stands)"
                if behind
                else "the gateway needs updating: the official one updates itself within minutes, a self-hosted"
                " one is updated by its operator",
            )
    raise SystemExit(0 if all(checks) else 1)


def model_files(config: Config) -> dict[Path, str]:
    """Where each file that this computer uses is kept → its address: the file of the release's reader model, and
    the files of each extra model that is on."""
    used = [READER, *sorted(models.extras_on(HOME_DATA))]
    return {config.models_dir / name: url for key in used for name, url in models.MODEL_FILES[key].items()}


MODELS_EXIT = {"download_busy": 3, "no_space": 4, "bad_file": 5}  # `sha models download`'s exit, read by an update
MODELS_REASON = {3: "model_busy", 4: "no_space", 5: "model_bad_file"}


def cmd_models(a) -> None:
    import asyncio

    from . import downloads

    config = Config.load(HOME_CONFIG)
    config.models_dir.mkdir(parents=True, exist_ok=True)
    targets = model_files(config)

    async def get() -> None:
        async with downloads.new_client() as client:
            for target, url in targets.items():
                if not target.exists():
                    print(f"downloading {target.name}…", flush=True)

                async def checking(name=target.name) -> None:
                    print(f"checking {name}…", flush=True)

                await downloads.get_file(
                    client, config.models_dir, HOME_DATA, target.name, url, lambda n: None, checking
                )
                print(f"have {target.name}")

    try:
        held = downloads.lock(config.models_dir)
        try:
            used = [READER, *sorted(models.extras_on(HOME_DATA))]
            left = sum(downloads.remaining(config.models_dir, key, HOME_DATA) for key in used)
            downloads.check_space(config.models_dir, left)
            asyncio.run(get())
        finally:
            held.close()
    except downloads.DownloadError as e:
        die(
            {
                "download_busy": "Another model download is running (the app's, or another `sha models download`).",
                "no_space": f"Not enough disk space in {config.models_dir}: "
                f"{e.extra.get('need', 0) / 1e9:.0f} GB needed, {e.extra.get('free', 0) / 1e9:.0f} GB free.",
                "bad_file": "A downloaded file isn't the one this release names (its SHA-256 differs); deleted.",
            }.get(e.code, "The download failed; run this again to resume it."),
            MODELS_EXIT.get(e.code, 1),
        )
    if not models_ini_current(config):
        print("Then `sha install` and `sha restart`: the model server offers it after that.")


def cmd_run(a) -> None:
    from .service import main

    main()


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="sha", description="sha, a self-hosted assistant, on your own computer.")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("init", help="create the configuration and pin the gateway's key")
    s.add_argument("--gateway", default="wss://gateway.sha.axxlabs.ai/v1/tunnel")
    s.add_argument("--pin", help="the gateway's public key, if you have it")
    s.add_argument("--name", default="Home", help="what your household is called in chats")
    s.add_argument("--timezone", default="Europe/London")
    s.add_argument("--language", help="the browser's language, e.g. en-GB (default: this computer's)")
    s.add_argument("--models", default="~/sha-models")
    s.add_argument(
        "--device", choices=["gpu", "cpu"], default="gpu", help="where the model runs: the GPU, or RAM (slower)"
    )
    s.add_argument("--app", default="https://app.sha.axxlabs.ai", help="where pairing links open the sha app")
    s.add_argument(
        "--updates",
        choices=list(UPDATES),
        default="auto",
        help="release installs: match the gateway's release by itself when idle (auto), or only by `sha update` (off)",
    )
    s.add_argument("--force", action="store_true")
    s.set_defaults(fn=cmd_init)
    inst = sub.add_parser("install", help="build the agent and install the systemd units")
    inst.add_argument(
        "--when-idle",
        type=float,
        nargs="?",
        const=IDLE_SECONDS / 60,
        metavar="MINUTES",
        help="wait until nobody has used sha for this long (default 0.5) and no card waits, then build, install "
        "and restart the agent; one waiter at a time",
    )
    inst.set_defaults(fn=cmd_install)
    sub.add_parser("uninstall", help="remove the systemd units (keeps your data)").set_defaults(fn=cmd_uninstall)
    sub.add_parser("presets", help="write the model server's presets again; restart it when they changed").set_defaults(
        fn=cmd_presets
    )
    sub.add_parser("extras", help="start or stop the servers of the extra models, by their switches").set_defaults(
        fn=cmd_extras
    )
    s = sub.add_parser("extra-on", help="succeeds while an extra model is on and its files are here")
    s.add_argument("extra", choices=sorted(models.EXTRAS))
    s.set_defaults(fn=cmd_extra_on)
    sub.add_parser(
        "privatemode-key", help="write the Privatemode key for its proxy; fails while no key is set"
    ).set_defaults(fn=cmd_privatemode_key)
    s = sub.add_parser("browser-key", help="write a person's browser profile key for their browser container")
    s.add_argument("person")
    s.set_defaults(fn=cmd_browser_key)
    for action in ("start", "stop", "restart"):
        sub.add_parser(action, help=f"{action} sha").set_defaults(fn=lambda a, x=action: systemctl(x))
    sub.add_parser("status", help="what's running").set_defaults(fn=cmd_status)
    s = sub.add_parser("logs", help="follow a service's log")
    s.add_argument(
        "service", nargs="?", default="agent", choices=["agent", "llm", "browser", "privatemode", "stt", "tts"]
    )
    s.set_defaults(fn=cmd_logs)
    s = sub.add_parser("pair", help="pair a person's device: shows a QR code to scan")
    s.add_argument("name", help="the person, e.g. Ana (a new name creates their account)")
    s.add_argument("--no-qr", action="store_true", help="print only the link")
    s.set_defaults(fn=cmd_pair)
    sub.add_parser("accounts", help="list accounts").set_defaults(fn=cmd_accounts)
    s = sub.add_parser("devices", help="list a person's devices")
    s.add_argument("account", help="name or id (see `sha accounts`)")
    s.set_defaults(fn=cmd_devices)
    s = sub.add_parser("revoke", help="unpair one device")
    s.add_argument("account")
    s.add_argument("device", help="device id prefix or name (see `sha devices`)")
    s.set_defaults(fn=cmd_revoke)
    for name, fn in (("export", cmd_export), ("delete", cmd_delete)):
        s = sub.add_parser(name, help=f"{name} an account")
        s.add_argument("account", help="name or id (see `sha accounts`)")
        if name == "delete":
            s.add_argument("--yes", action="store_true", help="don't ask for confirmation")
        s.set_defaults(fn=fn)
    s = sub.add_parser("rename", help="set an account's display name")
    s.add_argument("account")
    s.add_argument("name")
    s.set_defaults(fn=cmd_rename)
    s = sub.add_parser("preflight", help="check this computer before installing sha")
    s.add_argument("--models", default="~/sha-models", help="where the model files will go")
    s.add_argument("--device", choices=["gpu", "cpu"], default="gpu", help="where the model will run")
    s.set_defaults(fn=cmd_preflight)
    s = sub.add_parser("update", help="update to the gateway's release, or the one named (release installs)")
    s.add_argument("release", nargs="?", type=int, help="a release number (default: the one the gateway runs)")
    s.add_argument("--check", action="store_true", help="only say how this computer's release compares")
    s.add_argument("--requested", action="store_true", help=argparse.SUPPRESS)  # from sha-update.path
    s.set_defaults(fn=cmd_update)
    s = sub.add_parser("doctor", help="check the setup")
    s.set_defaults(fn=cmd_doctor)
    s = sub.add_parser(
        "mail",
        help="connect a person's Gmail, Google Calendar and Drive",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="""Gmail, per person. Once per household, make a Google OAuth client:
  1. https://console.cloud.google.com: create a project, enable the Gmail, Google Calendar, Google Drive,
     Google Docs and Google Sheets APIs.
  2. Google Auth Platform: Branding (app name "sha"), Audience "External", then Publish app
     ("In production"; it stays unverified, which is fine for your household: Google shows a warning).
  3. (Optional) Data access: the scopes gmail.readonly, gmail.compose, gmail.modify, calendar.events,
     calendar.calendarlist.readonly and drive.
  4. Clients: create an OAuth client of type "Desktop app" and download its JSON.
  5. sha mail setup --client <that file>
Then each person: Settings → Accounts → Add in the app, or sha mail connect <person> here.""",
    )
    s.add_argument("action", choices=["setup", "connect", "disconnect", "status"])
    s.add_argument("account", nargs="?", help="the person (for connect and disconnect)")
    s.add_argument("--client", help="for setup: the OAuth client JSON downloaded from Google Cloud")
    s.add_argument(
        "--services",
        help="for connect: what this person lets sha use, comma-separated from gmail, calendar, drive (default: all "
        "three); they can still untick any box on Google's page",
    )
    s.add_argument(
        "--email",
        help="for connect: suggest this Google account on the sign-in page; for disconnect: only this address "
        "(without it, every connected account of the person)",
    )
    s.set_defaults(fn=cmd_mail)
    s = sub.add_parser("recovery-key", help="show the recovery code for your data key")
    s.add_argument("--show", action="store_true", help="really print it")
    s.set_defaults(fn=cmd_recovery_key)
    s = sub.add_parser("restore", help="seal a recovery code (from stdin) to this computer")
    s.add_argument("--force", action="store_true", help="replace a working key")
    s.set_defaults(fn=cmd_restore)
    s = sub.add_parser("models", help="download the files of the local model")
    s.add_argument("action", choices=["download"])
    s.set_defaults(fn=cmd_models)
    sub.add_parser("run", help="run the agent (used inside its container)").set_defaults(fn=cmd_run)

    args = sys.argv[1:] if argv is None else argv
    if args and not args[0].startswith("-") and args[0] not in sub.choices:
        unknown_command(args[0], list(sub.choices), p.format_usage())
    a = p.parse_args(argv)
    try:
        a.fn(a)
    except NotRunning:
        die(STOPPED)


SYNONYMS = {"remove": "uninstall"}  # words people try for a command that has another name


def unknown_command(word: str, commands: list[str], usage: str) -> None:
    close = difflib.get_close_matches(word, commands + list(SYNONYMS), n=1)
    hint = f" Did you mean {SYNONYMS.get(close[0], close[0])}?" if close else ""
    print(f"Unknown command: {word}.{hint}\n{usage}", end="", file=sys.stderr)
    raise SystemExit(2)


if __name__ == "__main__":
    main()
