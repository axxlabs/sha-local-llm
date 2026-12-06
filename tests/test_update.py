# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""Release updates (SPEC §3.9 `sha update`, §10.2): only a signed, matching release is installed, and a release
that doesn't start is put back, data included."""

from __future__ import annotations

import asyncio
import email.message
import io
import json
import shutil
import subprocess
import tarfile
import urllib.error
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


def make_release(tmp: Path, key: Path, n: int, storage: int = 17, tamper: bool = False, root: int = 0) -> update.Latest:
    """A release as `scripts/release.sh` publishes it, served from files."""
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
                "release": n,
                "archive": {"name": archive.name, "sha256": update.sha256(archive)},
                "storage": storage,
                "root": root,
            }
        )
    )
    sign(key, manifest)
    if tamper:
        archive.write_bytes(archive.read_bytes() + b"x")
    return update.Latest(
        n,
        {
            "manifest.json": manifest.as_uri(),
            "manifest.json.sig": (tmp / "manifest.json.sig").as_uri(),
            archive.name: archive.as_uri(),
        },
    )


def test_the_latest_release_is_read_from_githubs_answer():
    body = {
        "tag_name": "release-4",
        "assets": [{"name": "manifest.json", "browser_download_url": "https://example.invalid/m"}],
    }
    assert update.parse_latest(body) == update.Latest(4, {"manifest.json": "https://example.invalid/m"})
    assert update.parse_latest({"tag_name": "v4"}) is None


class GitHub:
    """GitHub's latest-release endpoint: answers in order, and records the headers it was sent."""

    def __init__(self, monkeypatch, tmp_path, *answers):
        self.answers, self.sent = list(answers), []
        monkeypatch.setattr(update, "state_file", lambda: tmp_path / "update.json")
        monkeypatch.setattr(update.urllib.request, "urlopen", self.urlopen)

    def urlopen(self, req, timeout):
        self.sent.append({k.lower(): v for k, v in req.header_items()})
        code, headers, body = self.answers.pop(0)
        if code != 200:
            raise urllib.error.HTTPError(req.full_url, code, "", headers, None)
        r = io.BytesIO(json.dumps(body).encode())
        r.headers = headers
        return r


RELEASE_4 = {"tag_name": "release-4", "assets": [{"name": "m", "browser_download_url": "https://example.invalid/m"}]}


def headers(**h) -> email.message.Message:
    m = email.message.Message()
    for k, v in h.items():
        m[k.replace("_", "-")] = v
    return m


def test_a_200_answer_is_read_and_its_etag_kept(monkeypatch, tmp_path):
    gh = GitHub(monkeypatch, tmp_path, (200, headers(ETag='"a"', Last_Modified="Sat, 05 Dec 2026"), RELEASE_4))
    assert update.fetch_latest() == update.Latest(4, {"m": "https://example.invalid/m"})
    assert "if-none-match" not in gh.sent[0]
    assert update.read_state()["github"]["etag"] == '"a"'


def test_the_etag_is_sent_and_a_304_keeps_the_last_release(monkeypatch, tmp_path):
    gh = GitHub(
        monkeypatch,
        tmp_path,
        (200, headers(ETag='"a"', Last_Modified="Sat, 05 Dec 2026"), RELEASE_4),
        (304, headers(), None),
    )
    first = update.fetch_latest()
    assert update.fetch_latest() == first
    assert gh.sent[1]["if-none-match"] == '"a"' and gh.sent[1]["if-modified-since"] == "Sat, 05 Dec 2026"


def test_a_304_downloads_nothing_and_isnt_an_error(monkeypatch, tmp_path):
    GitHub(monkeypatch, tmp_path, (200, headers(ETag='"a"'), RELEASE_4), (304, headers(), None))
    monkeypatch.setattr(update, "RELEASE_NUMBER", 4)
    monkeypatch.setattr(update, "has_key", lambda: True)
    monkeypatch.setattr(update, "fetch_release", lambda *a: pytest.fail("downloaded"))
    lines: list[str] = []
    for _ in range(2):
        assert update.run(False, None, None, None, None, tmp_path, log=lines.append) is None
    assert lines == ["Up to date (release 4)."] * 2 and update.read_state()["error"] is None


def test_a_rate_limit_is_waited_out_until_its_reset(monkeypatch, tmp_path):
    gh = GitHub(
        monkeypatch,
        tmp_path,
        (403, headers(X_RateLimit_Remaining="0", X_RateLimit_Reset="5000"), None),
        (200, headers(ETag='"b"'), RELEASE_4),
    )
    with pytest.raises(update.RateLimited) as e:
        update.fetch_latest(now=lambda: 1000)
    assert e.value.until == 5000
    with pytest.raises(update.RateLimited):  # before the reset: GitHub isn't asked
        update.fetch_latest(now=lambda: 4999)
    assert len(gh.sent) == 1
    assert update.fetch_latest(now=lambda: 5001).release == 4  # after it: asked again
    assert "wait_until" not in update.read_state()["github"]


def test_a_retry_after_429_is_one_log_line_not_a_failure(monkeypatch, tmp_path):
    GitHub(monkeypatch, tmp_path, (429, headers(Retry_After="120"), None))
    monkeypatch.setattr(update, "RELEASE_NUMBER", 4)
    monkeypatch.setattr(update, "has_key", lambda: True)
    lines: list[str] = []
    assert update.run(False, None, None, None, None, tmp_path, log=lines.append) is None
    assert len(lines) == 1 and lines[0].startswith("GitHub's rate limit: next check after")
    assert not update.read_state().get("error")


def test_a_403_that_isnt_a_rate_limit_still_fails(monkeypatch, tmp_path):
    GitHub(monkeypatch, tmp_path, (403, headers(X_RateLimit_Remaining="12"), None))
    with pytest.raises(update.UpdateError, match="GitHub answered 403"):
        update.fetch_latest()


def test_only_a_release_signed_by_the_release_key_is_accepted(tmp_path):
    key, signers = make_key(tmp_path)
    other, _ = make_key(tmp_path, "other")
    latest = make_release(tmp_path, key, 2)
    into = tmp_path / "in"
    into.mkdir()
    manifest, archive = update.fetch_release(latest, into, signers)
    assert manifest["release"] == 2 and archive.exists()

    sign(other, tmp_path / "manifest.json")  # signed by someone else
    with pytest.raises(update.UpdateError, match="signature"):
        update.fetch_release(latest, into, signers)


def test_an_archive_that_doesnt_match_the_manifest_is_refused(tmp_path):
    key, signers = make_key(tmp_path)
    latest = make_release(tmp_path, key, 2, tamper=True)
    into = tmp_path / "in"
    into.mkdir()
    with pytest.raises(update.UpdateError, match="doesn't match"):
        update.fetch_release(latest, into, signers)


def rig(tmp_path, monkeypatch, healthy: bool, storage: int, root: int = 0, root_installed: int = 0):
    """A release-1 install in a fake home, offered release 2."""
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
    latest = make_release(tmp_path, key, 2, storage=storage, root=root)
    monkeypatch.setattr(update, "fetch_latest", lambda: latest)
    data = home / "data"
    data.mkdir()
    (data / "format.json").write_text(json.dumps({"rest": 1, "version": 17}))
    (data / "memory.json").write_text("before")
    installed: list[str] = []

    def install(release_dir: Path) -> None:
        installed.append(release_dir.name)
        if release_dir.name == "2":  # the new release migrates the data
            (data / "memory.json").write_text("migrated")

    def run():
        return update.run(
            False,
            healthy=lambda s: healthy,
            idle=lambda: True,
            install_and_restart=install,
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
            False,
            healthy=lambda s: True,
            idle=lambda: True,
            install_and_restart=lambda d: installed.append(d.name),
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


def test_the_helpers_version_is_the_one_the_manifest_asks_for():
    import subprocess

    helper = Path(__file__).parents[1] / "deploy" / "sha-key"
    out = subprocess.run([str(helper), "version"], capture_output=True, text=True)
    assert out.returncode == 0 and int(out.stdout) == update.ROOT_SETUP


def test_a_hot_staging_install_isnt_updated(monkeypatch):
    monkeypatch.setattr(update, "RELEASE_NUMBER", None)
    with pytest.raises(update.UpdateError, match="hot-staging"):
        update.run(False, None, None, None, None, Path("."))


def test_init_writes_the_update_choice(tmp_path):
    import tomllib

    from sha_local import cli
    from sha_local.config import settings_toml

    raw = tomllib.loads(settings_toml(cli.UPDATES["notify"]))
    assert raw["update"] == {"auto": False, "check": True}
    assert tomllib.loads(settings_toml())["update"] == {"auto": True, "check": True}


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


# ---- the gateway's hint (SPEC §3.9): it makes this computer's own check run now, and nothing more


async def settle(hints: update.Hints) -> None:
    while hints._task is not None:
        await asyncio.sleep(0.01)


async def test_a_hint_asks_the_host_for_a_check_after_a_random_wait(tmp_path, monkeypatch):
    waits = []
    monkeypatch.setattr(update.random, "uniform", lambda a, b: waits.append((a, b)) or 0.05)
    hints = update.Hints(tmp_path, release=8)
    assert hints.hint()
    assert not (tmp_path / update.HINT_FILE).exists()  # not at once
    await settle(hints)
    assert waits == [(0, update.HINT_DELAY)] and update.HINT_DELAY == 600
    assert (tmp_path / update.HINT_FILE).read_text().strip().isdigit()


async def test_hints_are_followed_at_most_once_in_ten_minutes(tmp_path):
    clock = [1000.0]
    hints = update.Hints(tmp_path, release=8, delay=0, clock=lambda: clock[0])
    file = tmp_path / update.HINT_FILE
    assert hints.hint()
    assert not hints.hint()  # one waiting already
    await settle(hints)
    file.unlink()
    clock[0] += update.HINT_EVERY - 1
    assert not hints.hint() and update.HINT_EVERY == 600
    await asyncio.sleep(0.02)
    assert not file.exists()  # a gateway that keeps hinting gets nothing more
    clock[0] += 1
    assert hints.hint()
    await settle(hints)
    assert file.exists()


async def test_on_hot_staging_a_hint_is_only_logged(tmp_path, caplog):
    caplog.set_level("INFO", logger="sha.update")
    hints = update.Hints(tmp_path, release=None, delay=0)
    assert not hints.hint() and not hints.hint()
    await asyncio.sleep(0.02)
    assert not list(tmp_path.iterdir())
    assert caplog.text.count("hot-staging is updated by its developer") == 1  # and not once per hint


async def test_a_data_folder_that_cant_be_written_only_logs(tmp_path, caplog):
    hints = update.Hints(tmp_path / "missing", release=8, delay=0)
    assert hints.hint()
    await settle(hints)
    assert "the hourly one still runs" in caplog.text


def test_the_host_watches_the_file_the_agent_writes(tmp_path, monkeypatch):
    """`sha install` on a release: sha-update.path starts the timer's own check; hot-staging gets no units."""
    import sha_local
    from sha_local import cli

    monkeypatch.setattr(cli, "USER_UNITS", tmp_path)
    monkeypatch.setattr(cli, "UPDATE_TIMER", tmp_path / "sha-update.timer")
    monkeypatch.setattr(cli, "HOME_DATA", tmp_path / "data")
    monkeypatch.setattr(sha_local, "RELEASE_NUMBER", None)
    cli.install_update_timer()
    assert not list(tmp_path.iterdir())
    monkeypatch.setattr(sha_local, "RELEASE_NUMBER", 8)
    cli.install_update_timer()
    unit = (tmp_path / "sha-update.path").read_text()
    assert f"PathChanged={tmp_path}/data/{update.HINT_FILE}\n" in unit and "Unit=sha-update.service\n" in unit
    assert "sha update --timer" in (tmp_path / "sha-update.service").read_text()  # [update] and idle still decide
