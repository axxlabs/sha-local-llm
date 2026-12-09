# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""Configuration (SPEC §3.7)."""

from pathlib import Path


def test_every_setting_has_one_default_the_template_the_loader_and_config_agree(tmp_path):
    """Review: defaults were written three times (template, loader, dataclass); now only in SETTINGS."""
    from sha_local.config import DEFAULT_TOML, SETTINGS, Config, settings_toml

    text = DEFAULT_TOML.format(
        gateway_url="wss://g/v1/computer",
        pin="p",
        app_url="https://a",
        name="Home",
        timezone="Europe/London",
        language="en-GB",
        models_dir="/m",
        device="gpu",
        model="bonsai-2-9b-ptq1",
        settings=settings_toml(),
    )
    path = tmp_path / "config.toml"
    path.write_text(text)
    loaded, built = Config.load(path), Config(gateway_url="x", gateway_pin="y")
    for s in SETTINGS:
        assert f"{s.key} = " in text, s.key
        assert getattr(loaded, s.field) == getattr(built, s.field), s.key
    path.write_text(text.replace("max_model_calls_per_task = 40", "max_model_calls_per_task = 15"))
    assert Config.load(path).max_model_calls == 15


def test_install_when_idle_waits_for_quiet_and_only_one_waits(tmp_path, monkeypatch, capsys):
    """Review: deploy waiters stacked up and an old one restarted the agent later; now one, building at the end."""
    import fcntl
    from types import SimpleNamespace

    from sha_local import cli

    monkeypatch.setattr(cli, "HOME_DATA", tmp_path)
    monkeypatch.setattr(cli, "IDLE_POLL", 0)
    states = iter(
        [
            {"running": 1, "cards": 0, "idle": 999},  # a task running
            {"running": 0, "cards": 1, "idle": 999},  # a card waiting
            {"running": 0, "cards": 0, "idle": 10},  # just used
            {"running": 0, "cards": 0, "idle": 200},  # quiet: build
            {"running": 0, "cards": 0, "idle": 210},  # still quiet after the build: restart
        ]
    )
    built, restarted = [], []
    monkeypatch.setattr(cli, "admin", lambda req: next(states))
    monkeypatch.setattr(cli, "install", lambda: built.append(1))
    monkeypatch.setattr(cli.subprocess, "run", lambda cmd, check=True: restarted.append(cmd))
    cli.cmd_install(SimpleNamespace(when_idle=3))
    assert built == [1] and restarted == [["systemctl", "--user", "restart", "sha-agent.service"]]

    with open(tmp_path / "install.lock", "w") as held:  # another waiter holds the lock
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        cli.cmd_install(SimpleNamespace(when_idle=3))
    assert "already waiting" in capsys.readouterr().out and built == [1]


FAKE_CREDS = """
import sys
cmd, *args = sys.argv[1:]
name = next(a.split("=", 1)[1] for a in args if a.startswith("--name="))
src, dst = args[-2], args[-1]
if cmd == "encrypt":
    data = sys.stdin.buffer.read() if src == "-" else open(src, "rb").read()
    open(dst, "wb").write(name.encode() + b"\\n" + data)
    sys.exit(0)
head, _, data = open(src, "rb").read().partition(b"\\n")
if head != name.encode():
    sys.exit(1)
open(dst, "wb").write(data)
"""


def fake_creds(bin_dir: Path, tpm: bool = False) -> None:
    """A systemd-creds that "seals" by prefixing the name (so a wrong name fails), and a systemd-analyze."""
    import sys

    bin_dir.mkdir()
    (bin_dir / "systemd-creds").write_text(f"#!{sys.executable}\n{FAKE_CREDS}")
    (bin_dir / "systemd-analyze").write_text(f"#!/bin/sh\nexit {0 if tpm else 1}\n")
    for f in bin_dir.iterdir():
        f.chmod(0o755)


def run_helper(tmp_path: Path, *args: str, stdin: bytes = b"", tpm: bool = False, owners=("alice",)):
    import os
    import subprocess

    if not (tmp_path / "bin").exists():
        fake_creds(tmp_path / "bin", tpm)
    env = {
        **os.environ,
        "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
        "SHA_KEY_DIR": str(tmp_path / "etc"),
        "SHA_KEY_RUN": str(tmp_path / "run"),
    }
    (tmp_path / "etc" / "owners").mkdir(parents=True, exist_ok=True)
    for owner in owners:
        (tmp_path / "etc" / "owners" / owner).touch()
    helper = Path(__file__).parents[1] / "deploy" / "sha-key"
    return subprocess.run([str(helper), *args], input=stdin, env=env, capture_output=True)


def test_the_key_helper_seals_checks_and_publishes(tmp_path):
    """SPEC §3.8.17-31: sealed by root in /etc/sha/<account>, published only in memory (/run/sha/<account>), 0400."""
    key = bytes(range(32))  # binary, a NUL included
    r = run_helper(tmp_path, "seal", "alice", "data-key", stdin=key, tpm=True)
    assert r.returncode == 0, r.stderr
    assert r.stdout.decode().strip() == "host+tpm2"
    published = tmp_path / "run" / "alice" / "data-key"
    assert published.read_bytes() == key and (published.stat().st_mode & 0o777) == 0o400
    assert (tmp_path / "etc" / "alice" / "data-key.cred").read_bytes() != key
    assert not list((tmp_path / "run").glob(".work.*"))  # no plaintext left behind
    published.unlink()
    assert run_helper(tmp_path, "load").returncode == 0  # at boot
    assert published.read_bytes() == key


def test_two_accounts_on_one_computer_keep_their_own_keys(tmp_path):
    """A release install (`sha`) and the developer's own hot-staging install can share a computer."""
    both = ("sha", "dev")
    assert run_helper(tmp_path, "seal", "sha", "data-key", stdin=b"a" * 32, owners=both).returncode == 0
    assert run_helper(tmp_path, "seal", "dev", "data-key", stdin=b"b" * 32, owners=both).returncode == 0
    assert (tmp_path / "run" / "sha" / "data-key").read_bytes() == b"a" * 32
    assert (tmp_path / "run" / "dev" / "data-key").read_bytes() == b"b" * 32
    for f in (tmp_path / "run").glob("*/data-key"):
        f.unlink()
    assert run_helper(tmp_path, "load", owners=both).returncode == 0  # at boot: every registered account
    assert (tmp_path / "run" / "sha" / "data-key").read_bytes() == b"a" * 32
    assert (tmp_path / "run" / "dev" / "data-key").read_bytes() == b"b" * 32


def test_the_key_helper_refuses_other_names_accounts_and_a_bad_seal(tmp_path):
    assert run_helper(tmp_path, "seal", "alice", "../../etc/passwd", stdin=b"x").returncode != 0
    assert run_helper(tmp_path, "seal", "alice", "data-key", stdin=b"").returncode != 0
    assert run_helper(tmp_path, "seal", "mallory", "data-key", stdin=b"x").returncode != 0  # not registered
    assert run_helper(tmp_path, "seal", "../alice", "data-key", stdin=b"x").returncode != 0
    # a cred sealed under another name doesn't unseal as this one: load fails, nothing is published
    (tmp_path / "etc" / "alice").mkdir(parents=True)
    (tmp_path / "etc" / "alice" / "data-key.cred").write_bytes(b"profiles-key\nsecret")
    r = run_helper(tmp_path, "load")
    assert r.returncode == 1 and b"can't unseal alice's data-key" in r.stderr
    assert not (tmp_path / "run" / "alice" / "data-key").exists()


def test_older_installs_keys_move_to_root_sealing(tmp_path, monkeypatch):
    """Keys sealed with `systemd-creds --user` (before release 4) are sealed again by root, then deleted."""
    from types import SimpleNamespace

    from sha_local import cli

    key = b"k" * 32
    user, run = tmp_path / "user", tmp_path / "run"
    user.mkdir()
    (user / "data-key.cred").write_bytes(b"old")
    (user / "profiles-key.cred").write_bytes(b"old")
    sealed = {}

    def fake(cmd, input=None, capture_output=False, check=False):
        if "--user" in cmd:
            return SimpleNamespace(returncode=0, stdout=key, stderr=b"")
        name = cmd[-1]
        sealed[name] = input
        run.mkdir(exist_ok=True)
        (run / name).write_bytes(input)
        return SimpleNamespace(returncode=0, stdout=b"host\n", stderr=b"")

    monkeypatch.setattr(cli, "USER_CREDS", user)
    monkeypatch.setattr(cli, "KEY_RUN", run)
    monkeypatch.setattr(cli, "DATA_KEY_CRED", tmp_path / "etc" / "data-key.cred")
    monkeypatch.setattr(cli, "PROFILES_ENC", tmp_path / "profiles.enc")
    monkeypatch.setattr(cli, "KEY_HELPER", tmp_path / "helper")
    (tmp_path / "helper").touch()
    monkeypatch.setattr(cli.subprocess, "run", fake)
    cli.move_user_creds()
    assert sealed == {"data-key": key, "profiles-key": cli.profiles_password(key).encode()}
    assert not list(user.iterdir())


def test_the_models_the_household_starts_on_comes_from_the_config(tmp_path, monkeypatch):
    """SPEC §3.2: `[models] model` (`sha init --model`), else the default: the small model can be the only one."""
    from sha_local import cli
    from sha_local.config import DEFAULT_TOML, Config, settings_toml

    monkeypatch.delenv("SHA_LLM_MODEL", raising=False)

    def load(model: str) -> Config:
        text = DEFAULT_TOML.format(
            gateway_url="wss://g/v1/tunnel",
            pin="p",
            app_url="https://a",
            name="Home",
            timezone="Europe/London",
            language="en-GB",
            models_dir="/m",
            device="gpu",
            model=model,
            settings=settings_toml(),
        )
        (tmp_path / "config.toml").write_text(text)
        return Config.load(tmp_path / "config.toml")

    assert load("qwen4-35b").llm_model == "qwen4-35b"
    for gone in ("qwen3.6-35b", "qwen3.6-35b-8gb", "qwen3.6-35b-12gb", "qwen3.6-35b-128k", "qwen3.6-35b-8gb-128k"):
        assert load(gone).llm_model == "bonsai-2-9b-ptq1", gone  # removed: no step on update
    for gone in ("qwen3.8-27b", "qwen3.8-27b-128k"):  # removed for Qwen4
        assert load(gone).llm_model == "bonsai-2-9b-ptq1", gone
    for gone in ("qwen3.5-4b", "qwen3.5-4b-128k"):  # Bonsai 2 9B in its place
        assert load(gone).llm_model == "bonsai-2-9b-ptq1", gone
    small = load("bonsai-2-9b-ptq1")
    assert small.llm_model == "bonsai-2-9b-ptq1"
    assert [f.name for f in cli.model_files(small)] == list(cli.MODEL_FILES["bonsai-2-9b-ptq1"])  # install, doctor
    assert Config(gateway_url="g", gateway_pin="p").llm_model == "bonsai-2-9b-ptq1"  # no `[models] model`: the default


def test_preflight_picks_the_model_by_card_and_ram(tmp_path, monkeypatch):
    """SPEC §3.9: Bonsai 2 9B when the card and RAM allow it; a named model is checked as named."""
    from sha_local import cli

    machine = {"vram": 8188, "ram": 15}  # what an 8 GB card and 16 GB of RAM report
    monkeypatch.setattr(cli, "machine", lambda: (machine["vram"], machine["ram"]))
    for vram, ram, want in (
        (24564, 125, "bonsai-2-9b-ptq1"),  # a bigger card too: another is chosen in Settings
        (16303, 15, "bonsai-2-9b-ptq1"),
        (12282, 15, "bonsai-2-9b-ptq1"),
        (8188, 15, "bonsai-2-9b-ptq1"),
        (8188, 7, "bonsai-2-9b-ptq1"),
        (6144, 64, None),
        (8188, 5, None),
    ):
        assert cli.pick_model(vram, ram) == want, (vram, ram)

    def check(model=None, device="gpu") -> dict[str, tuple[bool, bool]]:
        return {label.split(",")[0]: (ok, hard) for label, ok, _, hard in cli.preflight_checks(tmp_path, model, device)}

    got = check()
    assert got["model bonsai-2-9b-ptq1"][0] and got["NVIDIA GPU with 8 GB"][0] and got["8 GB of RAM"][0]
    got = check("qwen4-35b")  # named: its card and RAM only warn (it's tried, and falls back)
    assert got["NVIDIA GPU with 16 GB"] == (False, False) and got["16 GB of RAM"] == (True, False)
    machine.update(vram=4096, ram=8)  # below the smallest: blocks unless a model is named
    got = check()
    assert got["a model that fits"] == (False, True) and got["NVIDIA GPU with 8 GB"] == (False, False)
    got = check("bonsai-2.5-27b-ptq1")
    assert got["model bonsai-2.5-27b-ptq1"] == (True, True) and got["16 GB of RAM"] == (False, False)
    machine.update(vram=0, ram=64)  # no NVIDIA card blocks, unless it runs on the CPU
    assert check("bonsai-2-9b-ptq1")["NVIDIA GPU"] == (False, True)
    cpu = check("bonsai-2-9b-ptq1", "cpu")
    assert "NVIDIA GPU" not in cpu and "GPU for containers (CDI)" not in cpu
    disk = next(v for k, v in check().items() if "GB free for the models" in k)
    assert disk[1]  # free disk space blocks


def test_each_model_is_labelled_for_the_machine_never_blocked():
    """SPEC §3.2: fits, may be slow (a smaller card, or the CPU), or probably won't fit (too little RAM, or files
    bigger than card and RAM together): a label in Settings → Model only."""
    from sha_local.models import fit

    for vram, ram, device, want in (
        (16303, 125, "gpu", {"qwen4-35b": "fits"}),
        (12282, 15, "gpu", {"qwen4-35b": "slow"}),
        (8188, 7, "gpu", {"qwen4-35b": "wont_fit"}),
        (0, 64, "cpu", {"qwen4-35b": "slow"}),
        (0, 15, "cpu", {"qwen4-35b": "wont_fit"}),
        (16303, 125, "gpu", {"bonsai-2.5-27b-ptq1": "fits"}),  # 12 GB VRAM + 16 GB RAM
        (12282, 15, "gpu", {"bonsai-2.5-27b-ptq1": "fits"}),
        (8188, 15, "gpu", {"bonsai-2.5-27b-ptq1": "slow"}),
        (12282, 7, "gpu", {"bonsai-2.5-27b-ptq1": "wont_fit"}),
        (0, 64, "cpu", {"bonsai-2.5-27b-ptq1": "slow"}),
        (8188, 15, "gpu", {"bonsai-2-9b-ptq1": "fits"}),  # 8 GB VRAM + 8 GB RAM
        (8188, 7, "gpu", {"bonsai-2-9b-ptq1": "fits"}),
        (6144, 15, "gpu", {"bonsai-2-9b-ptq1": "slow"}),
        (8188, 5, "gpu", {"bonsai-2-9b-ptq1": "wont_fit"}),
        (0, 15, "cpu", {"bonsai-2-9b-ptq1": "slow"}),
    ):
        assert {m: fit(m, vram, ram, device) for m in want} == want, (vram, ram, device)


def test_preflight_uv_checks_access_not_location(tmp_path, monkeypatch):
    """SPEC §3.9: uv passes when every user can run it, wherever it is and however PATH spells it."""
    import os

    from sha_local import cli

    monkeypatch.setattr(cli, "machine", lambda: (16303, 125))
    public, private = tmp_path / "bin", tmp_path / "private"
    for d in (public, private):
        d.mkdir()
        (d / "uv").write_text("#!/bin/sh\n")
        (d / "uv").chmod(0o755)
    private.chmod(0o700)
    (tmp_path / "sbin").symlink_to(public)
    (tmp_path / "link").mkdir()
    (tmp_path / "link" / "uv").symlink_to(private / "uv")
    tmp_path.chmod(0o755)

    real_stat = os.stat

    def stat(path, *args, **kwargs):  # pytest's own folders above tmp_path count as open to all
        st = real_stat(path, *args, **kwargs)
        if str(tmp_path).startswith(str(path)) and str(path) != str(tmp_path):
            return os.stat_result((st.st_mode | 0o755, *tuple(st)[1:]))
        return st

    monkeypatch.setattr(cli.os, "stat", stat)

    def uv_check(found):
        monkeypatch.setattr(cli.shutil, "which", lambda name: found if name == "uv" else None)
        return next((ok, fix) for label, ok, fix, _ in cli.preflight_checks(tmp_path) if label.startswith("uv,"))

    assert uv_check(str(tmp_path / "sbin" / "uv"))[0]  # through a symlinked folder, like /usr/sbin -> bin
    assert not uv_check(str(private / "uv"))[0]
    assert not uv_check(str(tmp_path / "link" / "uv"))[0]  # a symlink into a private folder
    ok, fix = uv_check(None)
    assert not ok and "found none" in fix
