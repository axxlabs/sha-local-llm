# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""`sha` on the computer."""

from __future__ import annotations

import contextlib
import socket
import tempfile
from pathlib import Path

import pytest


def test_install_when_idle_waits_for_a_topic_checking_on_its_own(monkeypatch):
    """2026-11-30: a restart cut a topic's check off two seconds before it reported."""
    from sha_local import cli

    status = {"running": 0, "checks": 1, "cards": 0, "idle": 900}
    monkeypatch.setattr(cli, "admin", lambda req: status)
    assert not cli.idle_now(300)
    status["checks"] = 0
    assert cli.idle_now(300)
    status["cards"] = 1
    assert not cli.idle_now(300)


def fake_host(root, swaps="", disk="[disabled]", cmdline="ro quiet", core="core", coredump=None):
    files = {
        "proc/swaps": "Filename\tType\tSize\tUsed\tPriority\n" + swaps,
        "sys/power/disk": disk + "\n",
        "proc/cmdline": cmdline + "\n",
        "proc/sys/kernel/core_pattern": core + "\n",
    }
    files.update(coredump or {})
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)


def test_exposure_warnings_name_what_reaches_a_disk_unencrypted(tmp_path, monkeypatch):
    """SPEC §3.8.17-31: swap, hibernation, core dumps and the data folder on a plain disk are warnings."""
    from pathlib import Path

    from sha_local import cli

    encrypted = {"/dev/dm-1", "/secure"}
    monkeypatch.setattr(cli, "disk_encrypted", lambda p: any(str(p).startswith(e) for e in encrypted))
    monkeypatch.setattr(cli, "HOST", tmp_path)

    def labels(**kw):
        fake_host(tmp_path, **kw)
        return [label for label, _ in cli.exposure_warnings(Path("/secure/data"))]

    assert labels(swaps="/dev/zram0 partition 8 0 100\n/dev/dm-1 partition 8 0 -2\n") == []
    assert labels(swaps="/swap\\040file file 8 0 -2\n") == ["swap /swap file isn't encrypted"]
    assert labels(disk="[platform] shutdown reboot suspend") == ["hibernation is possible"]
    assert labels(cmdline="ro resume=UUID=1234 quiet") == ["hibernation is possible"]
    assert labels(cmdline="ro noresume=1") == []

    pipe = "|/usr/lib/systemd/systemd-coredump %P %u"
    assert labels(core=pipe) == ["core dumps are kept unencrypted in /var/lib/systemd/coredump"]
    conf = {"etc/systemd/coredump.conf.d/50-sha.conf": "[Coredump]\nStorage=none\n"}
    assert labels(core=pipe, coredump=conf) == []
    (tmp_path / "etc/systemd/coredump.conf.d/50-sha.conf").unlink()
    conf = {"usr/lib/systemd/coredump.conf": "[Coredump]\n#Storage=external\nStorage=journal\n"}
    assert labels(core=pipe, coredump=conf) == ["core dumps are kept unencrypted in /var/log/journal"]
    (tmp_path / "usr/lib/systemd/coredump.conf").unlink()
    assert labels(core="|/usr/share/apport/apport %p") == []  # another handler: not known where it keeps them
    assert labels(core="/var/crash/core.%e") == ["core dumps are kept unencrypted in /var/crash"]
    assert labels(core="/secure/cores/core.%e") == []
    assert labels(core="core") == []  # the crashing program's own folder: the data folder's disk

    encrypted.clear()
    assert labels() == ["core dumps are kept unencrypted in /secure/data", "data folder isn't on an encrypted disk"]


def test_preflight_and_doctor_print_the_exposure_warnings(tmp_path, monkeypatch, capsys):
    """Warnings, not failures: preflight's exit depends on its checks alone."""
    import pytest

    from sha_local import cli

    monkeypatch.setattr(
        cli, "preflight_checks", lambda models, model, device: [("podman", True, "", True), ("RAM", False, "x", False)]
    )
    monkeypatch.setattr(cli, "exposure_warnings", lambda data: [("hibernation is possible", "disable it")])
    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **kw: type("R", (), {"returncode": 0})())

    class Args:
        models = str(tmp_path)
        model = None
        device = "gpu"

    with pytest.raises(SystemExit) as e:
        cli.cmd_preflight(Args())
    assert e.value.code == 0  # a warning about the model's size doesn't fail it
    out = capsys.readouterr().out
    assert "warn hibernation is possible\n     disable it" in out and "warn RAM\n     x" in out


# ---- sha stopped: a socket file left behind, or none, is "stopped", never a traceback

ADMIN_COMMANDS = [
    ["status"],
    ["pair", "Ana", "--no-qr"],
    ["accounts"],
    ["devices", "Ana"],
    ["revoke", "Ana", "phone"],
    ["rename", "Ana", "Ann"],
    ["mail", "status"],
    ["mail", "disconnect", "Ana"],
    ["memory", "list", "Ana"],
    ["export", "Ana"],
    ["delete", "Ana", "--yes"],
    ["models", "use", "qwen4-35b"],
]


@pytest.fixture(params=["stale socket", "no socket"])
def stopped(request, monkeypatch):
    from sha_local import cli

    with tempfile.TemporaryDirectory(dir="/tmp") as d:  # short: a Unix socket's path has a length limit
        data = Path(d)
        if request.param == "stale socket":
            with socket.socket(socket.AF_UNIX) as s:
                s.bind(str(data / "agent.sock"))  # closed without listening: what a killed agent leaves
        monkeypatch.setattr(cli, "HOME_DATA", data)
        monkeypatch.setattr(cli.subprocess, "run", lambda *a, **k: cli.subprocess.CompletedProcess(a, 3, "inactive"))
        yield data


@pytest.mark.parametrize("argv", ADMIN_COMMANDS, ids=" ".join)
def test_a_command_says_sha_is_stopped(stopped, argv, capsys):
    from sha_local import cli

    if argv == ["status"]:
        cli.main(argv)
        assert cli.STOPPED in capsys.readouterr().out
        return
    with pytest.raises(SystemExit) as e:
        cli.main(argv)
    assert e.value.code == 1
    assert capsys.readouterr().err.strip() == cli.STOPPED


def test_idle_now_when_stopped(stopped):
    from sha_local import cli

    assert cli.idle_now(30)


def test_doctor_says_stopped_and_finishes(stopped, monkeypatch, capsys):
    import base64

    from sha_local import cli
    from sha_local.config import DEFAULT_TOML

    config = stopped / "config.toml"
    config.write_text(
        DEFAULT_TOML.format(
            gateway_url="wss://gateway.example/v1/tunnel",
            pin=base64.b64encode(bytes(32)).decode(),
            app_url="https://app.example",
            name="Home",
            timezone="Europe/London",
            language="en-GB",
            models_dir=stopped / "models",
            device="cpu",
            model=next(iter(cli.MODEL_FILES)),
            settings="",
        )
    )
    monkeypatch.setattr(cli, "HOME_CONFIG", config)
    monkeypatch.setattr(cli, "unseal_data_key", lambda: None)
    monkeypatch.setattr(cli, "exposure_warnings", lambda data: [])
    with pytest.raises(SystemExit):
        cli.main(["doctor"])
    out = capsys.readouterr().out
    assert "data key sealed" in out
    assert out.strip().endswith(cli.STOPPED)


@pytest.mark.parametrize(
    "mode, label, hint",
    [
        ({"computer": 8, "gateway": 9, "update": "asked"}, "computer on release 8, gateway on release 9", "sha update"),
        ({"computer": 9, "gateway": 8}, "computer on release 9, gateway on release 8", "the gateway needs updating"),
    ],
)
def test_doctor_fails_in_wrong_version_mode_and_says_why(tmp_path, monkeypatch, capsys, mode, label, hint):
    import base64

    from sha_local import cli
    from sha_local.config import DEFAULT_TOML

    config = tmp_path / "config.toml"
    config.write_text(
        DEFAULT_TOML.format(
            gateway_url="wss://gateway.example/v1/tunnel",
            pin=base64.b64encode(bytes(32)).decode(),
            app_url="https://app.example",
            name="Home",
            timezone="Europe/London",
            language="en-GB",
            models_dir=tmp_path / "models",
            device="cpu",
            model=next(iter(cli.MODEL_FILES)),
            settings="",
        )
    )
    monkeypatch.setattr(cli, "HOME_CONFIG", config)
    monkeypatch.setattr(cli, "HOME_DATA", tmp_path)
    monkeypatch.setattr(cli, "unseal_data_key", lambda: None)
    monkeypatch.setattr(cli, "exposure_warnings", lambda data: [])
    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **k: cli.subprocess.CompletedProcess(a, 3, "inactive"))
    monkeypatch.setattr(cli, "admin", lambda request, timeout=30: {"tunnel": "connected", "mode": mode})
    with pytest.raises(SystemExit) as e:
        cli.main(["doctor"])
    out = capsys.readouterr().out
    assert e.value.code == 1
    assert f"FAIL {label}: wrong-version mode, sha serves nothing until they match\n     {hint}" in out


def test_uninstall_disables_and_removes_the_update_timer(tmp_path, monkeypatch):
    from sha_local import cli

    units, quadlets = tmp_path / "units", tmp_path / "quadlets"
    for name in ("sha-update.timer", "sha-update.path", "sha-update.service", "sha-update.timer.d/interval.conf"):
        (units / name).parent.mkdir(parents=True, exist_ok=True)
        (units / name).write_text("x")
    quadlets.mkdir()
    for unit in cli.UNITS:
        (quadlets / unit).write_text("x")
    calls = []
    monkeypatch.setattr(cli, "USER_UNITS", units)
    monkeypatch.setattr(cli, "QUADLET_DIR", quadlets)
    monkeypatch.setattr(cli.subprocess, "run", lambda cmd, **k: calls.append(cmd))
    cli.main(["uninstall"])
    assert [
        "systemctl",
        "--user",
        "disable",
        "--now",
        "sha-update.timer",
        "sha-update.path",
        "sha-update.service",
    ] in calls
    assert calls[-1] == ["systemctl", "--user", "daemon-reload"]
    assert not list(units.iterdir()) and not list(quadlets.iterdir())


@pytest.mark.parametrize(("typed", "meant"), [("unistall", "uninstall"), ("remoe", "uninstall"), ("stauts", "status")])
def test_a_mistyped_command_gets_a_suggestion(typed, meant, capsys):
    from sha_local import cli

    with pytest.raises(SystemExit) as e:
        cli.main([typed])
    assert e.value.code == 2
    err = capsys.readouterr().err
    assert err.startswith(f"Unknown command: {typed}. Did you mean {meant}?\nusage: sha")


def test_an_unknown_command_with_nothing_close(capsys):
    from sha_local import cli

    with contextlib.suppress(SystemExit):
        cli.main(["xyzzy"])
    assert capsys.readouterr().err.startswith("Unknown command: xyzzy.\nusage: sha")


def household(tmp_path, monkeypatch, saved: str | None, files: str):
    """A host whose config names Bonsai 2 9B, with the household's saved choice (model.json, encrypted) and the
    files of one model in its models folder."""
    from sha_local import cli
    from sha_local.config import DEFAULT_TOML, settings_toml
    from sha_local.models import MODEL_FILES
    from sha_local.vault import Vault

    monkeypatch.delenv("SHA_LLM_MODEL", raising=False)
    monkeypatch.delenv("SHA_MODELS_DIR", raising=False)
    models, data, run = tmp_path / "m", tmp_path / "data", tmp_path / "run"
    for d in (models, data, run):
        d.mkdir()
    config = tmp_path / "config.toml"
    config.write_text(
        DEFAULT_TOML.format(
            gateway_url="wss://g/v1/tunnel",
            pin="p",
            app_url="https://a",
            name="Home",
            timezone="Europe/London",
            language="en-GB",
            models_dir=str(models),
            device="gpu",
            model="bonsai-2-9b-ptq1",
            settings=settings_toml(),
        )
    )
    key = bytes(range(32))
    (run / "data-key").write_bytes(key)
    if saved:
        Vault(data, key).write_json(data / "model.json", {"model": saved, "context": "64k"})
    for name in MODEL_FILES[files]:
        (models / name).write_bytes(b"")
    monkeypatch.setattr(cli, "HOME_CONFIG", config)
    monkeypatch.setattr(cli, "HOME_DATA", data)
    monkeypatch.setattr(cli, "KEY_RUN", run)
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)  # stops `install` right after the model check
    return cli


def install_says(cli, capsys) -> str:
    with pytest.raises(SystemExit):
        cli.install()
    return capsys.readouterr().err


def test_install_needs_the_files_of_the_model_the_household_chose(tmp_path, monkeypatch, capsys):
    """SPEC §3.9: the saved choice (Settings → Model), not the config's default; only its files are here."""
    cli = household(tmp_path, monkeypatch, saved="bonsai-2.5-27b-ptq1", files="bonsai-2.5-27b-ptq1")
    assert cli.household_model(cli.Config.load(cli.HOME_CONFIG)) == "bonsai-2.5-27b-ptq1"
    assert "Model not found" not in install_says(cli, capsys)


def test_install_without_the_chosen_models_files_says_which(tmp_path, monkeypatch, capsys):
    cli = household(tmp_path, monkeypatch, saved="bonsai-2.5-27b-ptq1", files="bonsai-2-9b-ptq1")
    said = install_says(cli, capsys)
    assert "Model not found" in said and "Ternary-Bonsai-2.5-27B" in said and "sha models download" in said


def test_without_a_saved_choice_or_with_a_renamed_one_install_needs_the_configs_model(tmp_path, monkeypatch, capsys):
    cli = household(tmp_path, monkeypatch, saved=None, files="bonsai-2-9b-ptq1")
    assert "Model not found" not in install_says(cli, capsys)
    from sha_local.vault import Vault

    Vault(tmp_path / "data", bytes(range(32))).write_json(tmp_path / "data" / "model.json", {"model": "qwen3.5-4b"})
    assert cli.household_model(cli.Config.load(cli.HOME_CONFIG)) == "bonsai-2-9b-ptq1"  # renamed
    assert "Model not found" not in install_says(cli, capsys)


def test_the_agent_and_install_resolve_the_model_alike(tmp_path, monkeypatch):
    """One resolution (`models.household_model`): the agent's ModelChoice and `sha install` agree."""
    from types import SimpleNamespace

    from sha_local.models import ModelChoice
    from sha_local.vault import Vault

    cli = household(tmp_path, monkeypatch, saved="bonsai-2.5-27b-ptq1", files="bonsai-2.5-27b-ptq1")
    llm = SimpleNamespace(model=None, preset=None)
    ModelChoice(Vault(tmp_path / "data", bytes(range(32))), tmp_path / "data", llm, "bonsai-2-9b-ptq1")
    assert llm.model == cli.household_model(cli.Config.load(cli.HOME_CONFIG)) == "bonsai-2.5-27b-ptq1"
