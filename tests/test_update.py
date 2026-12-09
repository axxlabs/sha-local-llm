# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""Release updates (SPEC §3.9 `sha update`, §10.2): a computer matches its gateway's release, never an older one;
only a signed, matching release is installed, and a release that doesn't start is put back, data included."""

from __future__ import annotations

import itertools
import json
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

from sha_local import update

pytestmark = pytest.mark.skipif(not shutil.which("ssh-keygen"), reason="needs OpenSSH's ssh-keygen")


def make_key(tmp: Path, name: str = "key") -> tuple[Path, Path]:
    key = tmp / name
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", update.SIGNER, "-f", str(key)], check=True)
    signers = tmp / f"{name}-signers"
    pub = (tmp / f"{name}.pub").read_text().split()
    signers.write_text(f'{update.SIGNER} namespaces="{update.NAMESPACE}" {pub[0]} {pub[1]}\n')
    return key, signers


def sign(key: Path, manifest: Path) -> None:
    manifest.with_name(manifest.name + ".sig").unlink(missing_ok=True)  # ssh-keygen won't replace one
    subprocess.run(
        ["ssh-keygen", "-q", "-Y", "sign", "-f", str(key), "-n", update.NAMESPACE, str(manifest)], check=True
    )


def make_release(
    tmp: Path, key: Path, n: int, storage: int = 17, tamper: bool = False, root: int = 0, says: int | None = None
):
    """A release as `scripts/release.sh` publishes it, served from files: returns where release `n`'s files are
    (as `update.file_url`). `says`: the release its signed manifest names, when not `n`."""
    src = tmp / f"src-{n}" / f"sha-local-llm-release-{n}"
    (src / "deploy").mkdir(parents=True)
    (src / "RELEASE").write_text(f"{n} abc{n}\n")
    archive = tmp / f"sha-local-llm-release-{n}.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(src, arcname=src.name)
    manifest = tmp / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "release": n if says is None else says,
                "archive": {"name": archive.name, "sha256": update.sha256(archive)},
                "storage": storage,
                "root": root,
            }
        )
    )
    sign(key, manifest)
    if tamper:
        archive.write_bytes(archive.read_bytes() + b"x")
    return lambda release, name: (tmp / name if release == n else tmp / "unpublished" / name).as_uri()


def test_only_a_release_signed_by_the_release_key_is_accepted(tmp_path):
    key, signers = make_key(tmp_path)
    other, _ = make_key(tmp_path, "other")
    files = make_release(tmp_path, key, 2)
    into = tmp_path / "in"
    into.mkdir()
    manifest, archive = update.fetch_release(2, into, signers, files)
    assert manifest["release"] == 2 and archive.exists()

    sign(other, tmp_path / "manifest.json")  # signed by someone else
    with pytest.raises(update.Unavailable, match="signature"):
        update.fetch_release(2, into, signers, files)


def test_an_archive_that_doesnt_match_the_manifest_is_refused(tmp_path):
    key, signers = make_key(tmp_path)
    files = make_release(tmp_path, key, 2, tamper=True)
    into = tmp_path / "in"
    into.mkdir()
    with pytest.raises(update.Unavailable, match="doesn't match"):
        update.fetch_release(2, into, signers, files)


def test_a_release_is_asked_for_by_its_number_at_the_computers_own_source():
    """Nothing is polled: one release's files, at the address built into this release (SPEC §3.9)."""
    assert (
        update.file_url(9, "manifest.json")
        == "https://github.com/axxlabs/sha-local-llm/releases/download/release-9/manifest.json"
    )
    for gone in ("fetch_latest", "parse_latest", "API", "RateLimited"):
        assert not hasattr(update, gone)


def test_a_release_that_isnt_published_yet_is_unavailable(tmp_path):
    key, signers = make_key(tmp_path)
    files = make_release(tmp_path, key, 2)
    into = tmp_path / "in"
    into.mkdir()
    with pytest.raises(update.Unavailable, match=r"manifest\.json"):
        update.fetch_release(3, into, signers, files)


def test_a_genuine_release_under_another_number_is_refused(tmp_path):
    """The number picks the release, the signed manifest says what it is: release 2's files served as release 5
    (a gateway naming a number, a source answering with another) are not installed."""
    key, signers = make_key(tmp_path)
    make_release(tmp_path, key, 2)
    into = tmp_path / "in"
    into.mkdir()
    with pytest.raises(update.Unavailable, match="for release 2, not 5"):
        update.fetch_release(5, into, signers, lambda release, name: (tmp_path / name).as_uri())


def test_a_manifest_cant_name_a_file_outside_the_release(tmp_path):
    key, signers = make_key(tmp_path)
    make_release(tmp_path, key, 2)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"release": 2, "archive": {"name": "../x.tar.gz", "sha256": "00"}}))
    sign(key, manifest)
    into = tmp_path / "in"
    into.mkdir()
    with pytest.raises(update.Unavailable, match="names no archive"):
        update.fetch_release(2, into, signers, lambda release, name: (tmp_path / name).as_uri())


def rig(tmp_path, monkeypatch, healthy: bool, storage: int, root: int = 0, root_installed: int = 0, fetch_models=None):
    """A release-1 install in a fake home; release 2 is published. `fetch_models(release_dir)` gets the new
    release's model files (nothing to get by default)."""
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(update.Path, "home", classmethod(lambda cls: home))
    key, signers = make_key(tmp_path)
    one = home / "releases" / "1"
    (one / "deploy").mkdir(parents=True)
    shutil.copy(signers, one / "deploy" / "release-signers")
    (home / "releases" / "current").symlink_to("1")
    monkeypatch.setattr(update, "SOURCE", one)
    monkeypatch.setattr(update, "RELEASE_NUMBER", 1)
    monkeypatch.setattr(update, "prepare", lambda target: None)
    monkeypatch.setattr(update, "state_file", lambda: home / "update.json")
    monkeypatch.setattr(update, "file_url", make_release(tmp_path, key, 2, storage=storage, root=root))
    data = home / "data"
    data.mkdir()
    (data / "format.json").write_text(json.dumps({"rest": 1, "version": 17}))
    (data / "memory.json").write_text("before")
    installed: list[str] = []

    def install(release_dir: Path) -> None:
        installed.append(release_dir.name)
        if release_dir.name == "2":  # the new release migrates the data
            (data / "memory.json").write_text("migrated")

    def run(release: int = 2):
        return update.run(
            release,
            healthy=lambda s: healthy,
            idle=lambda: True,
            install_and_restart=install,
            fetch_models=fetch_models or (lambda d: None),
            stop=lambda: None,
            data=data,
            log=lambda *a: None,
            root_installed=lambda: root_installed,
        )

    return home, data, installed, run


def test_a_healthy_release_stays(tmp_path, monkeypatch):
    home, _, installed, run = rig(tmp_path, monkeypatch, healthy=True, storage=18)
    assert run() == 2
    assert installed == ["2"] and (home / "releases" / "current").resolve().name == "2"
    assert (home / "releases" / "2" / "RELEASE").read_text().startswith("2 ")
    assert (home / "backups" / "before-release-2.tar").exists()  # it migrates: a copy first


def test_a_release_that_doesnt_start_is_put_back_with_its_data(tmp_path, monkeypatch):
    home, data, installed, run = rig(tmp_path, monkeypatch, healthy=False, storage=18)
    assert run() == 1
    assert installed == ["2", "1"] and (home / "releases" / "current").resolve().name == "1"
    assert (data / "memory.json").read_text() == "before"  # the migration is undone
    assert "didn't start" in json.loads((home / "update.json").read_text())["error"]


def test_no_copy_when_the_release_doesnt_migrate(tmp_path, monkeypatch):
    home, _, _, run = rig(tmp_path, monkeypatch, healthy=True, storage=17)
    assert run() == 2
    assert not (home / "backups").exists()


def test_a_release_needing_a_newer_root_setup_changes_nothing(tmp_path, monkeypatch):
    """SPEC §3.9: the updater can't change root's files; it stops before the copy and the switch."""
    home, data, installed, run = rig(tmp_path, monkeypatch, healthy=True, storage=18, root=2, root_installed=1)
    with pytest.raises(update.UpdateError, match=r"setup-key\.sh --owner sha") as e:
        run()
    assert str(home / "releases" / "2" / "deploy" / "setup-key.sh") in str(e.value)
    assert installed == [] and (home / "releases" / "current").resolve().name == "1"
    assert not (home / "backups").exists() and (data / "memory.json").read_text() == "before"
    assert json.loads((home / "update.json").read_text())["blocked"] == {"release": 2, "root": 2}


def test_a_blocked_release_isnt_downloaded_again_until_root_setup_is_enough(tmp_path, monkeypatch):
    state = {"root": 0}
    home, _, installed, _run = rig(tmp_path, monkeypatch, healthy=True, storage=18, root=1)
    real_fetch = update.fetch_release
    fetched: list[int] = []
    monkeypatch.setattr(update, "fetch_release", lambda *a: fetched.append(1) or real_fetch(*a))

    def attempt():
        return update.run(
            2,
            healthy=lambda s: True,
            idle=lambda: True,
            install_and_restart=lambda d: installed.append(d.name),
            fetch_models=lambda d: None,
            stop=lambda: None,
            data=home / "data",
            log=lambda *a: None,
            root_installed=lambda: state["root"],
        )

    for _ in range(2):  # the second day: no download
        with pytest.raises(update.UpdateError, match="root setup"):
            attempt()
    assert fetched == [1]
    state["root"] = 1  # root ran the setup: the same release now installs
    assert attempt() == 2 and installed == ["2"]
    assert json.loads((home / "update.json").read_text())["blocked"] is None


def test_the_new_releases_model_files_are_got_before_anything_stops(tmp_path, monkeypatch):
    """SPEC §3.9: the new release's own code gets the files its `sha install` needs, while the old one runs."""
    events: list[str] = []

    def fetch_models(release_dir):  # release 1 still current, nothing installed or copied yet
        events.append(f"models {release_dir.name} with {update.current().resolve().name} current")

    _, _, installed, run = rig(tmp_path, monkeypatch, healthy=True, storage=18, fetch_models=fetch_models)
    real_backup = update.backup
    monkeypatch.setattr(update, "backup", lambda *a: events.append(f"backup, installed {installed}") or real_backup(*a))
    assert run() == 2
    assert events == ["models 2 with 1 current", "backup, installed []"] and installed == ["2"]


def test_a_model_download_that_fails_leaves_the_old_release_running_and_is_tried_again(tmp_path, monkeypatch):
    def fails(release_dir):
        raise update.Unavailable("the model files weren't downloaded: Not enough disk space")

    home, data, installed, _ = rig(tmp_path, monkeypatch, healthy=True, storage=18, fetch_models=fails)
    stopped: list[int] = []
    clock = Clock()
    tries: list[int] = []

    def attempt(release):
        tries.append(release)
        return update.run(
            release,
            healthy=lambda s: True,
            idle=lambda: True,
            install_and_restart=installed.append,
            fetch_models=fails,
            stop=lambda: stopped.append(1),
            data=data,
            log=lambda *a: None,
        )

    assert update.follow(lambda: 2, attempt, sleep=clock.sleep, now=clock.now, log=lambda *a: None) is None
    assert installed == [] and stopped == [] and (home / "releases" / "current").resolve().name == "1"
    assert not (home / "backups").exists() and (data / "memory.json").read_text() == "before"
    assert len(tries) == len(update.RETRY_AFTER) + 1  # the retry schedule of a release not there yet
    assert "Not enough disk space" in update.read_state()["error"]


def test_the_cli_gets_the_model_files_with_the_new_releases_own_command(tmp_path, monkeypatch):
    from sha_local import cli

    calls = []

    def fake(cmd, **k):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 1, stderr="Not enough disk space in /m: 9 GB needed\n")

    monkeypatch.setattr(cli.subprocess, "run", fake)
    with pytest.raises(update.Unavailable, match="Not enough disk space"):
        cli.fetch_release_models(tmp_path / "releases" / "2")
    assert calls == [[str(tmp_path / "releases" / "2" / ".venv" / "bin" / "sha"), "models", "download"]]
    monkeypatch.setattr(cli.subprocess, "run", lambda cmd, **k: subprocess.CompletedProcess(cmd, 0))
    cli.fetch_release_models(tmp_path / "releases" / "2")


def test_the_helpers_version_is_the_one_the_manifest_asks_for():
    import subprocess

    helper = Path(__file__).parents[1] / "deploy" / "sha-key"
    out = subprocess.run([str(helper), "version"], capture_output=True, text=True)
    assert out.returncode == 0 and int(out.stdout) == update.ROOT_SETUP


def test_a_hot_staging_install_isnt_updated(monkeypatch):
    monkeypatch.setattr(update, "RELEASE_NUMBER", None)
    with pytest.raises(update.UpdateError, match="hot-staging"):
        update.run(9, None, None, None, None, None, Path("."))


def test_init_writes_the_update_choice(tmp_path):
    import tomllib

    from sha_local import cli
    from sha_local.config import settings_toml

    assert tomllib.loads(settings_toml(cli.UPDATES["off"]))["update"] == {"auto": False}
    assert tomllib.loads(settings_toml())["update"] == {"auto": True}  # the default: match the gateway
    assert sorted(cli.UPDATES) == ["auto", "off"]


def test_a_config_from_before_still_loads(tmp_path):
    """`[update] check` (the hourly look at GitHub) is gone; a config.toml that still has it reads as before."""
    from sha_local.config import Config

    path = tmp_path / "config.toml"
    path.write_text('[gateway]\nurl = "wss://g.example"\npin = "p"\n[update]\nauto = false\ncheck = true\n')
    config = Config.load(path)
    assert config.update_auto is False and not hasattr(config, "update_check")


def test_putting_data_back_never_puts_a_ratchet_back(tmp_path):
    """A restore keeps every device's file as it is now (its ratchet), so no message key is used twice;
    a device paired since stays, one removed since stays removed; everything else is the backup's."""
    from sha_local import update

    data = tmp_path / "data"
    dev = data / "accounts" / "a1" / "devices"
    dev.mkdir(parents=True)
    (data / "accounts" / "a1" / "memory.json").write_text("before")
    (dev / "phone.json").write_text("ratchet at 5")
    (dev / "removed-later.json").write_text("old")
    import tarfile

    archive = tmp_path / "b.tar"
    with tarfile.open(archive, "w") as tar:
        tar.add(data, arcname="data")
    (data / "accounts" / "a1" / "memory.json").write_text("after")
    (dev / "phone.json").write_text("ratchet at 9")
    (dev / "removed-later.json").unlink()
    (dev / "new-tablet.json").write_text("paired after")
    update.restore(data, archive)
    assert (data / "accounts" / "a1" / "memory.json").read_text() == "before"
    assert sorted(p.name for p in dev.iterdir()) == ["new-tablet.json", "phone.json"]
    assert (dev / "phone.json").read_text() == "ratchet at 9"


# ---- matching the gateway (SPEC §3.9): the same release as the gateway's, never an older one


def test_a_release_older_than_the_one_running_is_never_installed(tmp_path, monkeypatch):
    """Storage migrations only go forward: an older build would refuse the data folder."""
    home, _, installed, run = rig(tmp_path, monkeypatch, healthy=True, storage=18)
    monkeypatch.setattr(update, "RELEASE_NUMBER", 3)
    monkeypatch.setattr(update, "fetch_release", lambda *a: pytest.fail("fetched"))
    with pytest.raises(update.UpdateError, match="doesn't go back"):
        run(2)
    assert run(3) is None  # the same: nothing to do
    assert installed == [] and (home / "releases" / "current").resolve().name == "1"


@pytest.mark.parametrize(
    ("version", "number"),
    [
        ("release 9 (abc1234)", 9),
        ("release 9", 9),
        ("release 12 (unknown)", 12),
        ("hot-staging (abc1234)", None),
        ("hot-staging", None),
        ("", None),
        (None, None),
        ("release nine", None),
        ("release 9.1", None),
        ("release -9", None),
        ("v9", None),
        ("9", None),
        ("release 9 extra", None),
        ("Release 9", None),
        ("release 9999999999", None),
    ],
)
def test_only_a_numbered_release_is_a_number(version, number):
    assert update.release_number(version) == number


def follower(tmp_path, release: int | None = 8, auto: bool = True, **k) -> update.Follower:
    return update.Follower(tmp_path, auto, release=release, **k)


def test_a_newer_gateway_is_matched_at_once(tmp_path):
    """SPEC 3.9.16: the request is written while the gateway's release is handled, with no wait."""
    f = follower(tmp_path)
    assert f.said("release 9 (abc1234)")
    assert (tmp_path / update.REQUEST_FILE).read_text() == "9\n" and f.gateway == "release 9 (abc1234)"


@pytest.mark.parametrize(
    "version", ["release 8 (abc1234)", "release 7 (abc1234)", "hot-staging (abc1234)", "release nine", "v10", "10"]
)
def test_the_same_an_older_or_an_unnumbered_gateway_asks_for_nothing(tmp_path, version):
    f = follower(tmp_path)
    assert not f.said(version)
    assert not list(tmp_path.iterdir()) and f.gateway == version  # `sha status` still shows what it said


def test_an_older_gateway_is_logged_not_followed(tmp_path, caplog):
    f = follower(tmp_path)
    assert not f.said("release 7 (abc1234)")
    assert "gateway on release 7, computer on release 8: sha doesn't go back" in caplog.text


def test_with_automatic_updates_off_nothing_is_asked(tmp_path, caplog):
    caplog.set_level("INFO", logger="sha.update")
    f = follower(tmp_path, auto=False)
    assert not f.said("release 9 (abc1234)")
    assert not list(tmp_path.iterdir())
    assert "gateway on release 9, computer on release 8; `sha update` installs it" in caplog.text


def test_on_hot_staging_the_gateways_release_is_only_logged(tmp_path, caplog):
    caplog.set_level("INFO", logger="sha.update")
    f = follower(tmp_path, release=None)
    assert not f.said("release 9 (abc1234)")
    assert not list(tmp_path.iterdir())
    assert "gateway on release 9, computer on hot-staging" in caplog.text
    assert not f.said("hot-staging (abc1234)") and f.gateway == "hot-staging (abc1234)"


def test_at_most_one_request_in_ten_minutes_and_a_reconnection_asks_again(tmp_path):
    """A computer that was offline hears the gateway's release when it reconnects and asks then; a tunnel that
    flaps, or a gateway that says its version all day, gets one request per ten minutes. The first is not held."""
    clock = [1000.0]
    f = follower(tmp_path, clock=lambda: clock[0])
    file = tmp_path / update.REQUEST_FILE
    assert f.said("release 9")  # announced before the restart
    assert file.read_text() == "9\n"
    file.unlink()
    assert not f.said("release 9 (abc1234)")  # the reconnection right after
    clock[0] += update.REQUEST_EVERY - 1
    assert not f.said("release 10 (abc1234)") and update.REQUEST_EVERY == 600
    assert not file.exists()
    clock[0] += 1
    assert f.said("release 10 (abc1234)")  # a later reconnection, still behind
    assert file.read_text() == "10\n"


def test_a_data_folder_that_cant_be_written_only_logs(tmp_path, caplog):
    f = follower(tmp_path / "missing")
    assert f.said("release 9")
    assert "couldn't ask for the update" in caplog.text


def test_the_request_file_holds_a_number_or_nothing(tmp_path):
    assert update.requested(tmp_path) is None
    for text, number in (("9\n", 9), ("", None), ("latest\n", None), ("9 https://example.com\n", None), ("-1", None)):
        (tmp_path / update.REQUEST_FILE).write_text(text)
        assert update.requested(tmp_path) == number


# ---- the host's part: a release that isn't there yet is tried again a few times, once per number


class Clock:
    def __init__(self) -> None:
        self.t = 1_000_000.0
        self.slept: list[float] = []

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.t += seconds


def following(tmp_path, monkeypatch, ours: int = 8):
    monkeypatch.setattr(update, "RELEASE_NUMBER", ours)
    monkeypatch.setattr(update, "state_file", lambda: tmp_path / "update.json")
    clock, tries = Clock(), []

    def go(target, outcome):
        def attempt(release: int):
            tries.append((release, int(clock.t)))
            return outcome(release)

        target_fn = target if callable(target) else (lambda: target)
        return update.follow(target_fn, attempt, sleep=clock.sleep, now=clock.now, log=lambda *a: None)

    return clock, tries, go


def unavailable(release: int):
    raise update.Unavailable("manifest.json isn't published")


def test_a_release_that_is_there_is_installed_at_the_first_try(tmp_path, monkeypatch):
    clock, tries, go = following(tmp_path, monkeypatch)
    assert go(9, lambda release: release) == 9
    assert tries == [(9, 1_000_000)] and clock.slept == [] and update.read_state()["follow"] is None


def test_a_release_not_published_yet_is_tried_again_with_longer_waits_then_left_alone(tmp_path, monkeypatch):
    """The gateway can be ahead of what is published. Seven tries over about 16 hours, then nothing more for
    that number: asking again (every reconnection does) fetches nothing."""
    _clock, tries, go = following(tmp_path, monkeypatch)
    assert go(9, unavailable) is None
    waits = [b[1] - a[1] for a, b in itertools.pairwise(tries)]
    assert waits == list(update.RETRY_AFTER) == [600, 1800, 3600, 7200, 14400, 28800]
    state = update.read_state()
    assert state["follow"]["stopped"] and "couldn't be fetched in 7 tries" in state["error"]
    for _ in range(3):  # the agent asks again at each reconnection
        assert go(9, unavailable) is None
    assert len(tries) == 7
    assert go(10, lambda release: release) == 10  # the gateway's next release starts afresh
    assert update.read_state()["error"] is None


def test_a_release_published_meanwhile_is_installed_at_the_next_try(tmp_path, monkeypatch):
    _clock, tries, go = following(tmp_path, monkeypatch)
    assert go(9, lambda release: unavailable(release) if len(tries) < 3 else release) == 9
    assert len(tries) == 3 and update.read_state()["follow"] is None


def test_the_wait_is_kept_across_a_restart(tmp_path, monkeypatch):
    """The waits live in update.json: a computer restarted between tries doesn't start over, or try at once."""
    clock, tries, go = following(tmp_path, monkeypatch)

    class Reboot(Exception):
        pass

    def sleep(seconds):
        raise Reboot

    with pytest.raises(Reboot):
        update.follow(lambda: 9, lambda r: tries.append(r) or unavailable(r), sleep=sleep, now=clock.now)
    assert tries == [9] and update.read_state()["follow"]["tries"] == 1
    clock.t += 100  # back up, asked again: it waits out the rest first
    assert go(9, lambda release: release) == 9
    assert clock.slept and sum(clock.slept) == 500


def test_another_release_named_while_waiting_is_the_one_tried(tmp_path, monkeypatch):
    clock, tries, go = following(tmp_path, monkeypatch)
    target = lambda: 9 if clock.t < 1_000_000 + 120 else 10  # noqa: E731
    assert go(target, lambda release: unavailable(release) if release == 9 else release) == 10
    assert [t[0] for t in tries] == [9, 10] and tries[1][1] - tries[0][1] <= 180


def test_a_release_that_was_put_back_isnt_tried_again_by_itself(tmp_path, monkeypatch):
    _clock, tries, go = following(tmp_path, monkeypatch)
    assert go(9, lambda release: 8) == 8  # didn't start: release 8 is back
    assert go(9, lambda release: 9) is None and len(tries) == 1


def test_root_setup_needed_is_asked_again_and_other_failures_arent(tmp_path, monkeypatch):
    _clock, tries, go = following(tmp_path, monkeypatch)

    def blocked(release):
        raise update.Blocked("needs sha's root setup updated")

    def broken(release):
        raise update.UpdateError("preparing the release failed")

    for _ in range(2):
        with pytest.raises(update.Blocked):
            go(9, blocked)
    assert len(tries) == 2
    with pytest.raises(update.UpdateError):
        go(9, broken)
    assert go(9, lambda release: release) is None and len(tries) == 3


def test_the_gateways_older_or_same_release_is_never_attempted(tmp_path, monkeypatch):
    _clock, _tries, go = following(tmp_path, monkeypatch)
    for target in (8, 7, None):
        assert go(target, lambda release: pytest.fail("attempted")) is None
    monkeypatch.setattr(update, "RELEASE_NUMBER", None)  # hot-staging
    assert go(9, lambda release: pytest.fail("attempted")) is None


def test_following_the_gateway_installs_a_real_signed_release(tmp_path, monkeypatch):
    home, _, installed, run = rig(tmp_path, monkeypatch, healthy=True, storage=18)
    assert update.follow(lambda: 2, run, sleep=lambda s: pytest.fail("waited"), log=lambda *a: None) == 2
    assert installed == ["2"] and (home / "releases" / "current").resolve().name == "2"


def test_a_gateway_naming_a_release_that_doesnt_exist_installs_nothing(tmp_path, monkeypatch):
    """A self-hosted or hostile gateway can name any number: the computer's own source has no such release, so
    it waits, tries again and gives up; nothing is installed and release 1 keeps running."""
    home, _, installed, run = rig(tmp_path, monkeypatch, healthy=True, storage=18)
    clock = Clock()
    assert update.follow(lambda: 777, run, sleep=clock.sleep, now=clock.now, log=lambda *a: None) is None
    assert installed == [] and (home / "releases" / "current").resolve().name == "1"
    assert update.read_state()["follow"]["stopped"]


# ---- what `sha status` says


def test_status_says_where_the_computer_stands_against_its_gateway(tmp_path, monkeypatch):
    monkeypatch.setattr(update, "state_file", lambda: tmp_path / "update.json")
    monkeypatch.setattr(update, "RELEASE_NUMBER", 8)
    line = update.status_line
    assert line("release 8 (abc1234)", True) == "update   matches the gateway (release 8)"
    assert line("release 9 (abc1234)", True) == "update   release 9 (the gateway's) installs when sha is idle"
    assert line("release 9 (abc1234)", False) == "update   the gateway is on release 9 (`sha update` installs it)"
    assert "older than this computer's: sha doesn't go back" in line("release 7 (abc1234)", True)
    assert line("hot-staging (abc1234)", True) == "update   nothing to match: the gateway is on hot-staging (abc1234)"
    assert line("", True) == line(None, True) == "update   gateway's release not known"
    update.write_state(follow={"release": 9, "tries": 2, "next": 0, "stopped": False})
    assert "wasn't there yet: next try after" in line("release 9 (abc1234)", True)
    update.write_state(error="release 9 didn't start; release 8 is back")
    assert line("release 9 (abc1234)", True) == "update   failed: release 9 didn't start; release 8 is back"
    assert line("release 8 (abc1234)", True) == "update   matches the gateway (release 8)"  # an old failure
    monkeypatch.setattr(update, "RELEASE_NUMBER", None)
    assert line("release 9 (abc1234)", True) is None  # hot-staging: the version line says both


# ---- the units `sha install` writes


def test_install_writes_the_path_unit_and_removes_the_hourly_timer(tmp_path, monkeypatch):
    """`sha install` on a release: sha-update.path starts the update the agent asks for. The hourly timer an
    earlier release installed is stopped and deleted, drop-ins too; hot-staging gets no units."""
    import sha_local
    from sha_local import cli

    calls = []
    monkeypatch.setattr(cli, "USER_UNITS", tmp_path)
    monkeypatch.setattr(cli, "UPDATE_TIMER", tmp_path / "sha-update.timer")
    monkeypatch.setattr(cli, "UPDATE_PATH", tmp_path / "sha-update.path")
    monkeypatch.setattr(cli, "HOME_DATA", tmp_path / "data")
    monkeypatch.setattr(cli.subprocess, "run", lambda cmd, **k: calls.append(cmd))
    monkeypatch.setattr(sha_local, "RELEASE_NUMBER", None)
    cli.remove_update_timer()
    cli.install_update_units()
    assert not list(tmp_path.iterdir()) and calls == []

    (tmp_path / "sha-update.timer").write_text("[Timer]\nOnUnitActiveSec=1h\n")  # as release 8 left it
    (tmp_path / "sha-update.timer.d").mkdir()
    (tmp_path / "sha-update.timer.d" / "interval.conf").write_text("[Timer]\nOnUnitActiveSec=10min\n")
    monkeypatch.setattr(sha_local, "RELEASE_NUMBER", 9)
    cli.remove_update_timer()
    cli.install_update_units()
    assert calls == [["systemctl", "--user", "disable", "--now", "sha-update.timer"]]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["sha-update.path", "sha-update.service"]
    unit = (tmp_path / "sha-update.path").read_text()
    assert f"PathChanged={tmp_path}/data/{update.REQUEST_FILE}\n" in unit and "Unit=sha-update.service\n" in unit
    assert "sha update --requested\n" in (tmp_path / "sha-update.service").read_text()
    assert "Timer" not in cli.UPDATE_SERVICE + cli.UPDATE_PATH_UNIT and not hasattr(cli, "UPDATE_TIMER_UNIT")
    cli.remove_update_timer()  # again: nothing left to remove
    assert len(calls) == 1


# ---- `sha update` and `sha status` (SPEC §3.9)


STATUS = {
    "gateway": "wss://g.example/v1/tunnel",
    "gateway_version": "release 9 (abc1234)",
    "tunnel": "connected",
    "accounts": 1,
    "devices": 1,
    "online": 0,
    "tools": 3,
    "running": 0,
    "version": "release 8 (def5678)",
}


def cli_rig(tmp_path, monkeypatch, ours: int | None = 8, status: dict | None = STATUS, config: str = ""):
    """The CLI on a release-`ours` install with the agent answering `status` (None: stopped); returns the
    releases an update was attempted to."""
    import sha_local
    from sha_local import cli

    attempted: list[int] = []
    monkeypatch.setattr(sha_local, "RELEASE_NUMBER", ours)
    monkeypatch.setattr(update, "RELEASE_NUMBER", ours)
    monkeypatch.setattr(update, "state_file", lambda: tmp_path / "update.json")
    monkeypatch.setattr(update, "run", lambda release, **k: attempted.append(release) or release)
    monkeypatch.setattr(cli, "HOME_DATA", tmp_path)
    monkeypatch.setattr(cli, "HOME_CONFIG", tmp_path / "config.toml")
    if config:
        (tmp_path / "config.toml").write_text('[gateway]\nurl = "wss://g.example"\npin = "p"\n' + config)

    def admin(request, timeout=30):
        if status is None:
            raise cli.NotRunning
        return status

    monkeypatch.setattr(cli, "admin", admin)
    monkeypatch.setattr(cli.subprocess, "run", lambda cmd, **k: subprocess.CompletedProcess(cmd, 0, "active\n", ""))
    return cli, attempted


def test_sha_update_matches_the_gateway_or_installs_the_release_named(tmp_path, monkeypatch, capsys):
    cli, attempted = cli_rig(tmp_path, monkeypatch)
    update.write_state(follow={"release": 9, "tries": 7, "next": 0, "stopped": True}, error="couldn't be fetched")
    cli.main(["update"])
    assert attempted == [9]  # the gateway's, and by hand starts afresh
    assert update.read_state()["follow"] is None and update.read_state()["error"] is None
    cli.main(["update", "11"])
    assert attempted == [9, 11]
    cli.main(["update", "--check"])
    assert "Release 9 is asked; this is release 8." in capsys.readouterr().out and attempted == [9, 11]


@pytest.mark.parametrize("said", ["hot-staging (abc1234)", "", None])
def test_sha_update_with_no_release_to_match_asks_for_a_number(tmp_path, monkeypatch, capsys, said):
    status = None if said is None else {**STATUS, "gateway_version": said}
    cli, attempted = cli_rig(tmp_path, monkeypatch, status=status)
    with pytest.raises(SystemExit):
        cli.main(["update"])
    assert "sha update <N>" in capsys.readouterr().err and attempted == []


def test_the_automatic_update_follows_the_request_only_with_auto_on(tmp_path, monkeypatch):
    cli, attempted = cli_rig(tmp_path, monkeypatch, config="[update]\nauto = false\n")
    (tmp_path / update.REQUEST_FILE).write_text("9\n")
    cli.main(["update", "--requested"])
    assert attempted == []
    (tmp_path / "config.toml").write_text('[gateway]\nurl = "wss://g.example"\npin = "p"\n')  # the default: on
    cli.main(["update", "--requested"])
    assert attempted == [9]
    (tmp_path / update.REQUEST_FILE).write_text("7\n")  # an older gateway: nothing, whoever wrote the file
    cli.main(["update", "--requested"])
    assert attempted == [9]


def test_sha_update_on_hot_staging_says_how_it_is_updated(tmp_path, monkeypatch, capsys):
    cli, attempted = cli_rig(tmp_path, monkeypatch, ours=None)
    with pytest.raises(SystemExit):
        cli.main(["update"])
    assert "hot-staging install" in capsys.readouterr().err and attempted == []


def test_status_shows_the_gateways_release_beside_the_computers(tmp_path, monkeypatch, capsys):
    cli, _ = cli_rig(tmp_path, monkeypatch)
    cli.main(["status"])
    out = capsys.readouterr().out
    assert "version  release 8 (def5678) · gateway: release 9 (abc1234)\n" in out
    assert "update   release 9 (the gateway's) installs when sha is idle\n" in out
    cli, _ = cli_rig(tmp_path, monkeypatch, ours=None, status={**STATUS, "gateway_version": ""})
    cli.main(["status"])
    out = capsys.readouterr().out
    assert "· gateway: not said\n" in out and "update " not in out  # a gateway from before it; hot-staging


# ---- wrong-version mode (SPEC §3.9)


@pytest.mark.parametrize(
    "mine, gateway, mode",
    [
        (8, "release 9 (abc1234)", (8, 9)),  # behind
        (9, "release 8 (abc1234)", (9, 8)),  # ahead: never goes back, still the mode
        (8, "release 8 (abc1234)", None),
        (8, "release 9", (8, 9)),  # the release a gateway is about to restart onto
        (None, "release 9 (abc1234)", None),  # a hot-staging computer is never locked out
        (8, "hot-staging (abc1234)", None),  # nor the computer of a hot-staging gateway
        (8, "v2.1 of a fork", None),
        (8, "", None),  # a gateway that hasn't said
        (8, None, None),
    ],
)
def test_the_mode_is_two_numbered_releases_that_differ(mine, gateway, mode):
    assert update.mismatch(mine, gateway) == mode


def test_how_the_update_stands_for_the_app():
    progress = update.progress
    assert progress({}, 9, False, 100) == {"update": "off"}
    assert progress({}, 9, True, 100) == {"update": "asked"}
    for what in ("fetching", "waiting", "installing"):
        assert progress({"step": {"release": 9, "what": what}}, 9, True, 100) == {"update": what}
    assert progress({"step": {"release": 8, "what": "waiting"}}, 9, True, 100) == {"update": "asked"}  # an older one
    waits = {"follow": {"release": 9, "tries": 2, "next": 500, "stopped": False}}
    assert progress(waits, 9, True, 100) == {"update": "retrying", "next": 500}
    assert progress(waits, 9, True, 600) == {"update": "asked"}  # the wait is over: the next try starts
    assert progress(waits, 10, True, 100) == {"update": "asked"}  # the gateway moved on: afresh
    assert progress({"follow": {"release": 9, "tries": 7, "stopped": True}}, 9, True, 100) == {"update": "failed"}
    assert progress({"error": "release 9 didn't start; release 8 is back"}, 9, True, 100) == {"update": "failed"}
    assert progress({"error": "x"}, 9, False, 100) == {"update": "off"}  # off: nothing was tried


def test_the_agent_enters_and_leaves_the_mode_as_the_gateway_says_its_version(tmp_path):
    f = follower(tmp_path, release=8)
    assert f.wrong_version() is None  # nothing said yet
    f.said("release 9 (abc1234)")
    assert f.wrong_version() == {"computer": 8, "gateway": 9, "update": "asked"}
    (tmp_path / update.STATE_FILE).write_text(json.dumps({"step": {"release": 9, "what": "waiting"}}))
    assert f.wrong_version() == {"computer": 8, "gateway": 9, "update": "waiting"}  # the host's record, read live
    f.said("")  # a gateway that doesn't say its version
    assert f.wrong_version() is None and f.gateway == ""
    f.said("release 7 (abc1234)")
    assert f.wrong_version() == {"computer": 8, "gateway": 7}  # ahead: nothing to update here
    f.said("release 8 (abc1234)")
    assert f.wrong_version() is None
    off = follower(tmp_path, release=8, auto=False)
    off.said("release 9 (abc1234)")
    assert off.wrong_version() == {"computer": 8, "gateway": 9, "update": "off"}
    hot = follower(tmp_path, release=None)
    hot.said("release 9 (abc1234)")
    assert hot.wrong_version() is None


def test_after_the_update_the_new_release_isnt_in_the_mode(tmp_path):
    """Leaving the mode needs no step: the release that starts after the update hears the same gateway."""
    before, after = follower(tmp_path, release=8), follower(tmp_path, release=9)
    assert update.mismatch(before.release, "release 9 (abc1234)") == (8, 9)
    assert update.mismatch(after.release, "release 9 (abc1234)") is None


def test_an_update_says_which_step_it_is_at_and_clears_it(tmp_path, monkeypatch):
    *_, run = rig(tmp_path, monkeypatch, healthy=True, storage=17)
    seen: list = []
    write = update.write_state

    def spy(**values):
        if "step" in values:
            seen.append(values["step"] and values["step"]["what"])
        write(**values)

    monkeypatch.setattr(update, "write_state", spy)
    assert run() == 2
    assert seen == ["fetching", "waiting", "installing", None]
    assert update.read_state().get("step") is None


def test_the_updates_record_moves_to_the_data_folder_once(tmp_path, monkeypatch):
    from sha_local import config

    old, new = tmp_path / "config" / "update.json", tmp_path / "data" / "update.json"
    old.parent.mkdir()
    old.write_text('{"installed": 8}')
    monkeypatch.setattr(config, "HOME_CONFIG", old.parent / "config.toml")
    monkeypatch.setattr(config, "HOME_DATA", new.parent)
    update.move_state()
    assert not old.exists() and update.read_state() == {"installed": 8}
    old.write_text('{"installed": 1}')
    update.move_state()  # the one in the data folder stays
    assert update.read_state() == {"installed": 8}


def test_status_says_the_mode_and_why(tmp_path, monkeypatch, capsys):
    behind = {"computer": 8, "gateway": 9, "update": "waiting"}
    cli, _ = cli_rig(tmp_path, monkeypatch, status={**STATUS, "mode": behind})
    cli.main(["status"])
    out = capsys.readouterr().out
    assert "mode     wrong version: computer on release 8, gateway on release 9." in out
    assert "sha serves nothing until they match: `sha update` installs the gateway's release\n" in out
    assert "update   release 9 (the gateway's) installs when sha is idle\n" in out
    ahead = update.mode_line({"computer": 9, "gateway": 8})
    assert "computer on release 9, gateway on release 8" in ahead and "the gateway needs updating" in ahead
    assert update.mode_line(None) is None
    cli, _ = cli_rig(tmp_path, monkeypatch, status={**STATUS, "mode": None})
    cli.main(["status"])
    assert "mode " not in capsys.readouterr().out
