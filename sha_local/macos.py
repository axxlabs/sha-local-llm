# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""The host side on a Mac with Apple silicon.

The model servers run on the Mac (Metal) under launchd; the agent, the browser and the Privatemode proxy run in
a Podman machine with the same images and Quadlet units as on Linux. The rest of the CLI is shared.
"""

from __future__ import annotations

import hashlib
import os
import platform
import plistlib
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from pathlib import Path

from . import cli
from .config import HOME_CONFIG, HOME_DATA, Config

MACHINE = "sha"
CONFIG_DIR = HOME_CONFIG.parent
LAUNCHD_DIR = CONFIG_DIR / "launchd"
LLAMA_DIR = CONFIG_DIR / "llama"
LLM_KEY = CONFIG_DIR / "llm-key"
VM_UNITS = [
    "sha-internal.network",
    "sha-egress.network",
    "sha-browser.container",
    "sha-agent.container",
    "sha-privatemode.container",
]
LLAMA = {
    "sha-llm": (
        "https://github.com/PrismML-Eng/llama.cpp/releases/download/prism-b12303-ba8becb/"
        "llama-prism-b12303-ba8becb-bin-macos-arm64.tar.gz",
        "fa97f26d996db4753cd1851147109f1841083b847c05d6eaa19c010850b73c96",
        8081,
    ),
    "sha-llm-upstream": (
        "https://github.com/ggml-org/llama.cpp/releases/download/b13024/llama-b13024-bin-macos-arm64.tar.gz",
        "275b536fe986487c7f69520e4f1e7296069da98a462576ff74ea340c4ab42ad1",
        8082,
    ),
}
PATH = "/opt/podman/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
MIN_MACOS = 14
SLOTS_FOR_MEMORY = ((32, 8), (24, 6), (0, 3))


def label(job: str) -> str:
    return f"ai.axxlabs.{job}"


def domain() -> str:
    return f"user/{os.getuid()}"


def run_dir() -> Path:
    return cli.KEY_RUN / "run"


def log_dir(server: str) -> Path:
    return run_dir() / "logs" / server


def vm(*command: str) -> list[str]:
    return ["podman", "machine", "ssh", MACHINE, shlex.join(command)]


def podman(*args: str) -> list[str]:
    return ["podman", "--connection", MACHINE, *args]


def quiet(command: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(command, capture_output=True, text=True)


def memory_gib() -> int:
    out = quiet(["sysctl", "-n", "hw.memsize"]).stdout.strip()
    return int(out) // 1024**3 if out.isdigit() else 0


def machine_memory_gib(memory: int) -> int:
    return 6 if memory < 24 else 8


def machine() -> tuple[int, int]:
    memory = memory_gib()
    return 0, max(memory - machine_memory_gib(memory), 0)


def slots_for(memory: int) -> int:
    return next(slots for least, slots in SLOTS_FOR_MEMORY if memory >= least)


def macos_major() -> int:
    version = platform.mac_ver()[0]
    return int(version.split(".")[0]) if version else 0


def podman_major() -> int:
    found = re.search(r"(\d+)\.\d+", quiet(["podman", "--version"]).stdout) if shutil.which("podman") else None
    return int(found[1]) if found else 0


def filevault_on() -> bool:
    return quiet(["fdesetup", "isactive"]).stdout.strip() == "true"


def exposure_warnings() -> list[tuple[str, str]]:
    if filevault_on():
        return []
    return [("FileVault is off", "sha encrypts its own files, not the model files; System Settings → FileVault")]


def preflight_checks(models: Path, device: str = "gpu") -> list[tuple[str, bool, str, bool]]:
    from .models import MODEL_NEEDS, TIERS

    model = TIERS[0]
    memory = memory_gib()
    slots = slots_for(memory)
    where = cli.existing(models)
    free = shutil.disk_usage(where).free // 1024**3
    need = MODEL_NEEDS[model]
    uv = os.path.realpath(shutil.which("uv") or "") if shutil.which("uv") else ""
    out = [
        ("Apple silicon", platform.machine() == "arm64", "sha needs a Mac with Apple silicon", True),
        (f"macOS {MIN_MACOS} or later", macos_major() >= MIN_MACOS, "update macOS", True),
        (f"model {model}", True, "", True),
        (f"{need.ram} GB of memory, found {memory} GB", memory >= need.ram, "the model may not load", False),
        (
            f"{slots} requests at once fit this Mac",
            slots >= 8,
            f"set Requests at once to {slots} in the app's Settings → Model after pairing",
            False,
        ),
        ("Podman 5 or later", podman_major() >= 5, "install Podman from https://podman.io", True),
        (
            "Xcode command line tools",
            quiet(["xcode-select", "-p"]).returncode == 0,
            "xcode-select --install  (builds the key helper)",
            True,
        ),
        (
            "uv, installed for all users (sha runs as its own user)",
            bool(uv) and cli.usable_by_all(uv),
            f"found {uv or 'none'}; brew install uv",
            True,
        ),
        (f"{need.disk} GB free for the models in {where}, found {free} GB", free >= need.disk, "free disk space", True),
    ]
    for tool in ("ssh-keygen", "git", "curl"):
        out.append((tool, bool(shutil.which(tool)), "xcode-select --install", True))
    return out


def machine_state() -> str:
    r = quiet(["podman", "machine", "inspect", MACHINE, "--format", "{{.State}}"])
    return r.stdout.strip() if r.returncode == 0 else "absent"


def ensure_machine(config: Config) -> None:
    if machine_state() == "absent":
        memory = memory_gib()
        shares = [Path.home(), *(p for p in (config.models_dir, cli.KEY_RUN) if not p.is_relative_to(Path.home()))]
        volumes = [arg for share in shares for arg in ("-v", f"{share}:{share}")]
        subprocess.run(
            [
                "podman",
                "machine",
                "init",
                MACHINE,
                "--cpus",
                str(max((os.cpu_count() or 4) // 2, 2)),
                "--memory",
                str(machine_memory_gib(memory) * 1024),
                "--disk-size",
                "60",
                *volumes,
            ],
            check=True,
        )
    if machine_state() != "running":
        subprocess.run(["podman", "machine", "start", MACHINE], check=True)


def fetch_llama() -> None:
    for server, (url, digest, _) in LLAMA.items():
        target = LLAMA_DIR / server
        mark = target / ".sha256"
        if mark.exists() and mark.read_text().strip() == digest:
            continue
        print(f"Downloading the model server ({server})…", flush=True)
        LLAMA_DIR.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=LLAMA_DIR) as tmp:
            archive = Path(tmp) / "llama.tar.gz"
            urllib.request.urlretrieve(url, archive)
            if hashlib.sha256(archive.read_bytes()).hexdigest() != digest:
                cli.die(f"The model server {url} isn't the build this release names (its SHA-256 differs).")
            with tarfile.open(archive) as tar:
                tar.extractall(Path(tmp) / "build", filter="data")
            (Path(tmp) / "build" / ".sha256").write_text(digest + "\n")
            shutil.rmtree(target, ignore_errors=True)
            (Path(tmp) / "build").rename(target)


def llama_server(server: str) -> Path:
    url = LLAMA[server][0]
    return LLAMA_DIR / server / Path(url).name.removesuffix("-bin-macos-arm64.tar.gz") / "llama-server"


def llama_ok(server: str) -> bool:
    mark = LLAMA_DIR / server / ".sha256"
    return mark.exists() and mark.read_text().strip() == LLAMA[server][1] and llama_server(server).exists()


def ensure_llm_key() -> None:
    if not LLM_KEY.exists():
        fd = os.open(LLM_KEY, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_urlsafe(32))


def presets_files(config: Config, split: dict[str, str]) -> dict[Path, str]:
    out = {}
    for name, (_, _, ini, server) in cli.llm_servers().items():
        text = split[server].replace("/models/", f"{config.models_dir}/").replace("/logs/", f"{log_dir(name)}/")
        out[ini] = text
    return out


AGENT_ADDED = """\
Environment=SHA_LLM_URL=http://host.containers.internal:{llm}/v1
Environment=SHA_LLM_UPSTREAM_URL=http://host.containers.internal:{upstream}/v1
Volume={key}:/run/sha/llm-key:ro"""


def render_vm_units(config: Config) -> dict[str, str]:
    units = cli.render_units(config)
    out = {
        name: units[name].replace("AddDevice=nvidia.com/gpu=all", "# no GPU in the Podman machine") for name in VM_UNITS
    }
    agent = out["sha-agent.container"]
    for server in LLAMA:
        agent = agent.replace(f"Volume={server}-log.volume:", f"Volume={log_dir(server)}:")
    added = AGENT_ADDED.format(llm=LLAMA["sha-llm"][2], upstream=LLAMA["sha-llm-upstream"][2], key=LLM_KEY)
    out["sha-agent.container"] = agent.replace("\n\n[Service]", f"\n{added}\n\n[Service]", 1)
    out["sha-privatemode.container"] = re.sub(
        r"^ExecCondition=.*$",
        f"ExecCondition=/usr/bin/test -s {cli.PRIVATEMODE_KEY}",
        out["sha-privatemode.container"],
        flags=re.M,
    )
    return out


def sha_command() -> str:
    return str(Path(sys.executable).with_name("sha"))


def job(name: str, arguments: list[str], **more) -> dict:
    return {
        "Label": label(name),
        "ProgramArguments": arguments,
        "EnvironmentVariables": {"PATH": PATH, "HOME": str(Path.home())},
        "LimitLoadToSessionType": "Background",
        "StandardOutPath": str(run_dir() / "logs" / f"{name}.log"),
        "StandardErrorPath": str(run_dir() / "logs" / f"{name}.log"),
        **more,
    }


def jobs(config: Config) -> dict[str, dict]:
    from . import RELEASE_NUMBER
    from .models import CACHE_FILE
    from .remote import KEYS_FILE
    from .update import REQUEST_FILE

    sha = sha_command()
    out = {}
    for server, (_, _, port) in LLAMA.items():
        ini = cli.llm_servers()[server][2]
        serve = [str(llama_server(server)), "--host", "127.0.0.1", "--port", str(port), "--models-preset", str(ini)]
        serve += ["--models-max", "1", "--api-key-file", str(LLM_KEY)]
        serve += ["--n-gpu-layers", "0"] if config.models_device == "cpu" else []
        start = f"mkdir -p {shlex.quote(str(log_dir(server)))} && exec {shlex.join(serve)}"
        out[server] = job(server, ["/bin/sh", "-c", start], KeepAlive=True, RunAtLoad=True, ThrottleInterval=5)
    out["sha-start"] = job("sha-start", [sha, "start"], RunAtLoad=True)
    out["sha-presets"] = job("sha-presets", [sha, "presets"], WatchPaths=[str(HOME_DATA / CACHE_FILE)])
    restart_proxy = shlex.join(vm("systemctl", "--user", "restart", "sha-privatemode.service"))
    out["sha-privatemode"] = job(
        "sha-privatemode",
        ["/bin/sh", "-c", f"{shlex.quote(sha)} privatemode-key; {restart_proxy}"],
        WatchPaths=[str(HOME_DATA / KEYS_FILE)],
    )
    if RELEASE_NUMBER is not None:
        update = str(Path.home() / "releases" / "current" / ".venv" / "bin" / "sha")
        out["sha-update"] = job(
            "sha-update", [update, "update", "--requested"], WatchPaths=[str(HOME_DATA / REQUEST_FILE)]
        )
    return out


WATCH_JOBS = ("sha-presets", "sha-privatemode", "sha-update")


def plist(name: str) -> Path:
    return LAUNCHD_DIR / f"{label(name)}.plist"


def loaded(name: str) -> bool:
    return quiet(["launchctl", "print", f"{domain()}/{label(name)}"]).returncode == 0


def load(name: str) -> None:
    if plist(name).exists() and not loaded(name):
        subprocess.run(["launchctl", "bootstrap", domain(), str(plist(name))], check=True)


def unload(name: str) -> None:
    if loaded(name):
        quiet(["launchctl", "bootout", f"{domain()}/{label(name)}"])


def install(config: Config) -> None:
    if not shutil.which("podman"):
        cli.die("Podman is needed: https://podman.io")
    ensure_machine(config)
    print("Building the agent image…")
    build = podman("build", "-q", "-t", cli.AGENT_IMAGE, "-f", str(cli.DEPLOY / "Containerfile"), str(cli.REPO))
    subprocess.run(build, check=True)
    print("Building the browser image…")
    browser = cli.DEPLOY / "browser"
    subprocess.run(
        podman("build", "-q", "-t", cli.BROWSER_IMAGE, "-f", str(browser / "Containerfile"), str(cli.DEPLOY)),
        check=True,
    )
    fetch_llama()
    ensure_llm_key()
    cli.ensure_profiles()
    cli.QUADLET_DIR.mkdir(parents=True, exist_ok=True)
    for name, text in render_vm_units(config).items():
        cli.write_changed(cli.QUADLET_DIR / name, text)
    cli.write_changed(cli.BROWSER_CONFIG, cli.render_browser_config(config))
    for path, text in cli.models_inis(config).items():
        cli.write_changed(path, text)
    LAUNCHD_DIR.mkdir(parents=True, exist_ok=True)
    for name, data in jobs(config).items():
        cli.write_changed(plist(name), plistlib.dumps(data).decode())
    for name in WATCH_JOBS:
        unload(name)
        load(name)
    units = Path("~/.config/containers/systemd")
    link = f"mkdir -p ~/.config/containers && ln -sfn {shlex.quote(str(cli.QUADLET_DIR))} {units}"
    subprocess.run(vm("sh", "-c", f"{link} && systemctl --user daemon-reload"), check=True)
    print(
        f"Installed {len(VM_UNITS)} units in {cli.QUADLET_DIR} and the jobs in {LAUNCHD_DIR}. Start with `sha start`."
    )


def uninstall() -> None:
    for name in jobs(Config.load(HOME_CONFIG)):
        unload(name)
        plist(name).unlink(missing_ok=True)
    if machine_state() == "running":
        quiet(vm("systemctl", "--user", "stop", "sha-agent.service", "sha-browser.service", "sha-privatemode.service"))
    for unit in VM_UNITS:
        (cli.QUADLET_DIR / unit).unlink(missing_ok=True)
    if machine_state() == "running":
        quiet(vm("systemctl", "--user", "daemon-reload"))
    print(f"Removed the units and the jobs. Your data stays in {HOME_DATA}. The Podman machine `{MACHINE}` stays.")


def native(name: str) -> bool:
    return name in LLAMA


def service_action(action: str, names: list[str]) -> None:
    if action in ("start", "restart"):
        quiet([sha_command(), "privatemode-key"])
        if machine_state() != "running":
            subprocess.run(["podman", "machine", "start", MACHINE], check=True)
    for name in filter(native, names):
        if action in ("stop", "restart"):
            unload(name)
        if action in ("start", "restart"):
            load(name)
    proxy = ["sha-privatemode"] if action in ("start", "restart") and "sha-agent" in names else []
    if units := [f"{name}.service" for name in [*names, *proxy] if not native(name)]:
        subprocess.run(vm("systemctl", "--user", action, *units), check=True)


def service_state(name: str) -> str:
    if native(name):
        shown = quiet(["launchctl", "print", f"{domain()}/{label(name)}"])
        return "active" if re.search(r"^\s*state = running$", shown.stdout, re.M) else "inactive"
    if machine_state() != "running":
        return "inactive"
    return quiet(vm("systemctl", "--user", "is-active", f"{name}.service")).stdout.strip()


def service_started(name: str) -> int | None:
    if native(name):
        pid = re.search(r"^\s*pid = (\d+)$", quiet(["launchctl", "print", f"{domain()}/{label(name)}"]).stdout, re.M)
        when = quiet(["ps", "-o", "lstart=", "-p", pid[1]]).stdout.strip() if pid else ""
        return int(time.mktime(time.strptime(when, "%a %b %d %H:%M:%S %Y"))) if when else None
    shown = quiet(
        vm("systemctl", "--user", "show", f"{name}.service", "-p", "ActiveEnterTimestamp", "--timestamp=unix")
    )
    started = shown.stdout.strip().partition("=@")[2]
    return int(started) if started.isdigit() else None


def stale_services() -> list[str]:
    out = []
    for name in [*LLAMA, "sha-browser"]:
        started = service_started(name)
        if started is None:
            continue
        if native(name):
            inputs = [plist(name), cli.llm_servers()[name][2]]
            created = 0.0
        else:
            unit = cli.QUADLET_DIR / f"{name}.container"
            text = unit.read_text()
            mounted = [Path(v.split(":")[0]) for v in re.findall(r"^Volume=(.+)$", text, re.M)]
            inputs = [unit, *(f for f in mounted if f.is_file())]
            image = re.search(r"^Image=(.+)$", text, re.M)
            shown = quiet(podman("image", "inspect", image[1] if image else "", "--format", "{{.Created.Unix}}"))
            created = float(shown.stdout.strip() or 0)
        if max([*(f.stat().st_mtime for f in inputs if f.exists()), created]) > started:
            out.append(name)
    return out


def logs(service: str) -> None:
    name = f"sha-{service}"
    if native(name):
        os.execvp("tail", ["tail", "-n", "100", "-f", str(run_dir() / "logs" / f"{name}.log")])
    os.execvp("podman", vm("journalctl", "--user", "-u", f"{name}.service", "-n", "100", "-f"))


def doctor_checks(check, config: Config) -> None:
    check("Podman", bool(shutil.which("podman")), "install Podman from https://podman.io")
    check(f"Podman machine {MACHINE} running", machine_state() == "running", "sha install, then sha start")
    check("key helper installed", cli.KEY_HELPER.exists(), f"sudo {cli.DEPLOY / 'macos' / 'setup-key.sh'}")
    check("git and curl", bool(shutil.which("git") and shutil.which("curl")), "xcode-select --install")
    for server in LLAMA:
        check(f"model server {server}", llama_ok(server), "sha install (missing, or not the build this release names)")
    check("model server key", LLM_KEY.exists(), "sha install")
    check("jobs installed", all(plist(name).exists() for name in jobs(config)), "sha install")
    if config.models_device == "cpu":
        print("ok   the model runs on the CPU ([models] device = cpu): slower replies")
