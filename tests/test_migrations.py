# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""Storage versions (SPEC §3.8.32-37): every folder starts at the baseline; numbered scripts after it, each run once."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from sha_local import migrations
from sha_local.migrations import BASELINE, LATEST, MIGRATIONS, NewerData, OlderData, upgrade, version
from sha_local.vault import Vault


def vault(tmp_path: Path) -> Vault:
    key = tmp_path.parent / f"{tmp_path.name}-key"
    key.write_bytes(os.urandom(32))
    return Vault.open(tmp_path, key)


def test_the_scripts_follow_the_baseline_and_are_named_by_their_files():
    assert [m.number for m in MIGRATIONS] == list(range(BASELINE + 1, LATEST + 1))
    files = sorted(p.stem for p in Path(migrations.__file__).parent.glob("m[0-9][0-9][0-9][0-9]_*.py"))
    assert files == [f"m{m.number:04d}_{m.name}" for m in MIGRATIONS]  # none forgotten in the list


def test_a_new_folder_is_at_the_latest_version_and_nothing_runs_twice(tmp_path):
    v = vault(tmp_path)
    assert version(tmp_path) == LATEST
    assert upgrade(v) == []


def test_a_folder_from_a_newer_build_is_refused(tmp_path):
    vault(tmp_path)
    (tmp_path / "format.json").write_text(json.dumps({"rest": 1, "version": LATEST + 1}))
    with pytest.raises(NewerData):
        upgrade(Vault(tmp_path, os.urandom(32)))


@pytest.mark.parametrize("marker", [{"rest": 1, "version": BASELINE - 1}, None])
def test_a_folder_from_before_the_baseline_is_refused_not_read_wrong(tmp_path, marker):
    (tmp_path / "accounts").mkdir()
    if marker:
        (tmp_path / "format.json").write_text(json.dumps(marker))
    with pytest.raises(OlderData):
        upgrade(Vault(tmp_path, os.urandom(32)))


def test_a_mail_file_with_one_connection_on_its_own_becomes_the_list(tmp_path):
    """m0013: the shape from before several accounts, moved as it is."""
    from sha_local.accounts import Accounts

    v = vault(tmp_path)
    acct = Accounts(v).create("Ana")
    one = {"provider": "gmail", "email": "ana@example.com", "refresh_token": "rt"}
    v.write_json(acct.dir / "mail.json", one)
    (tmp_path / "format.json").write_text(json.dumps({"rest": 1, "version": BASELINE}))
    assert upgrade(v) == ["mail_connections", "connection_scopes"]  # then m0020 records its permissions
    assert v.read_json(acct.dir / "mail.json")["connections"][0]["email"] == "ana@example.com"
    assert version(tmp_path) == LATEST and upgrade(v) == []


def test_topics_from_before_seen_have_everything_up_to_now_seen(tmp_path):
    """m0014: no old topic shows a dot the day seen comes in; a new topic starts at 0."""
    from sha_local import topics
    from sha_local.accounts import Accounts

    v = vault(tmp_path)
    acct = Accounts(v).create("Ana")
    for _ in range(7):
        acct.next_seq()
    n = topics.new(acct)
    data = v.read_json(acct.dir / "topics.json")
    del data["topics"][str(n)]["seen"]
    v.write_json(acct.dir / "topics.json", data)
    (tmp_path / "format.json").write_text(json.dumps({"rest": 1, "version": 13}))
    assert upgrade(v) == ["topics_seen"]
    assert topics.get(acct, n)["seen"] == 7
    assert topics.get(acct, topics.new(acct))["seen"] == 0


def test_saved_logins_are_deleted(tmp_path):
    """m0015: passwords saved on a login card go; signing in stays the browser's cookies (SPEC §5.8)."""
    from sha_local.accounts import Accounts

    v = vault(tmp_path)
    acct = Accounts(v).create("Ana")
    v.write_json(acct.dir / "logins.json", {"logins": {"waitrose.com": {"username": "a", "password": "p"}}})
    (tmp_path / "format.json").write_text(json.dumps({"rest": 1, "version": 14}))
    assert upgrade(v) == ["saved_logins_deleted"]
    assert not (acct.dir / "logins.json").exists()
    assert upgrade(v) == []  # nothing left to do


def test_trusted_sites_become_trusted_cards_in_security(tmp_path):
    """m0016: a trusted site was trusted to open and to type on; Security keeps both, ticked (SPEC §5.7)."""
    from sha_local.accounts import Accounts
    from sha_local.tools import trust

    v = vault(tmp_path)
    acct = Accounts(v).create("Ana")
    v.write_json(acct.dir / "trusted.json", {"sites": ["waitrose.com"]})
    (tmp_path / "format.json").write_text(json.dumps({"rest": 1, "version": 15}))
    v.write_json(
        acct.dir / "security.json",
        {
            "keys": {
                "message:whatsapp.com:Natalia": {"n": 3, "last": 5, "trusted": True},
                "email:a@x.com,b@x.com": {"n": 2},
            }
        },
    )
    assert upgrade(v) == ["trusted_sites_to_security", "security_by_destination"]
    assert not (acct.dir / "trusted.json").exists()
    got = {e["dest"]: (e["level"], e["count"]) for e in trust.listing(acct)}
    assert got == {
        "site:waitrose.com": ("write", 0),  # trusted to open and type: write
        "chat:whatsapp.com:Natalia": ("message", 3),
        "email:a@x.com": ("ask", 2),
        "email:b@x.com": ("ask", 2),
    }
    assert upgrade(v) == []


def test_the_assistants_messages_say_sha(tmp_path):
    """m0018: the rename to sha; history items with role "aha" become "sha", the person's stay "me"."""
    from sha_local.accounts import Accounts

    v = vault(tmp_path)
    acct = Accounts(v).create("Ana")
    acct.transcript({"kind": "item", "item": {"t": "msg", "role": "me", "text": "hi"}})
    acct.transcript({"kind": "item", "item": {"t": "msg", "role": "aha", "text": "hello"}})
    (tmp_path / "format.json").write_text(json.dumps({"rest": 1, "version": 17}))
    assert upgrade(v) == ["role_sha"]
    assert [e["item"]["role"] for e in acct.read_transcript()] == ["me", "sha"]
    assert upgrade(v) == []


def test_a_folder_started_by_init_stays_new_when_other_parts_write_first(tmp_path):
    """Seen 2026-12-01: `sha install` made the browser profiles' folder inside the data folder before the agent's
    first start, and release 1 refused its own new install as old data. The folder is born versioned."""
    data = tmp_path / "data"
    migrations.start(data)  # what `sha init` does
    (data / "browser-profiles.enc").mkdir()  # what `sha install` does
    (data / "browser-profiles.enc" / "gocryptfs.conf").write_text("{}")
    key = tmp_path / "key"
    key.write_bytes(os.urandom(32))
    v = Vault.open(data, key)  # the agent's first start
    assert version(data) == LATEST and upgrade(v) == []


def test_an_unmarked_folder_with_data_is_still_refused(tmp_path):
    data = tmp_path / "data"
    (data / "accounts").mkdir(parents=True)
    key = tmp_path / "key"
    key.write_bytes(os.urandom(32))
    with pytest.raises(OlderData):
        Vault.open(data, key)


def test_the_welcome_message_is_removed_and_the_history_starts_after_it(tmp_path):
    """m0019: the welcome had no topic and stayed stuck in the app; the app says it now (SPEC §7.4)."""
    from sha_local.accounts import Accounts
    from sha_local.migrations import m0019_no_welcome_item

    v = vault(tmp_path)
    acct = Accounts(v).create("Ana")
    acct.transcript({"kind": "item", "item": {"t": "msg", "role": "sha", "text": m0019_no_welcome_item.TEXT, "seq": 1}})
    acct.transcript({"kind": "item", "item": {"t": "msg", "role": "me", "text": "hi", "seq": 2, "topic": 1}})
    (tmp_path / "format.json").write_text(json.dumps({"rest": 1, "version": 18}))
    assert upgrade(v) == ["no_welcome_item"]
    assert [e["item"]["text"] for e in acct.read_transcript()] == ["hi"]
    assert acct.history_start() == 2  # devices drop what's before it, the cached welcome included
    assert upgrade(v) == []


def test_connections_from_before_the_choice_keep_every_permission_they_had(tmp_path):
    """m0020 (SPEC §3.4.46-48): connecting used to need every box ticked, so an old connection has all six;
    one that already says what it has is left alone."""
    from sha_local.accounts import Accounts
    from sha_local.tools import google

    v = vault(tmp_path)
    acct = Accounts(v).create("Ana")
    old = {"provider": "gmail", "email": "ana@example.com", "refresh_token": "rt"}
    chosen = {"provider": "gmail", "email": "ana.work@example.com", "refresh_token": "rt2", "scopes": [google.DRIVE]}
    v.write_json(acct.dir / "mail.json", {"connections": [old, chosen]})
    (tmp_path / "format.json").write_text(json.dumps({"rest": 1, "version": 19}))
    assert upgrade(v) == ["connection_scopes"]
    conns = google.connections(acct)
    assert conns[0]["scopes"] == list(google.SCOPES) and conns[1]["scopes"] == [google.DRIVE]
    assert upgrade(v) == []


def test_the_topicless_new_device_note_is_removed_and_notes_in_a_topic_stay(tmp_path):
    """m0021: a new device paired is a pop-up now (SPEC §7.4); the old note had no topic and showed as "Untitled"."""
    from sha_local.accounts import Accounts
    from sha_local.migrations import m0021_no_new_device_note

    v = vault(tmp_path)
    acct = Accounts(v).create("Ana")
    text = m0021_no_new_device_note.TEXT
    acct.transcript({"kind": "item", "item": {"t": "msg", "role": "me", "text": "hi", "seq": 1, "topic": 1}})
    acct.transcript({"kind": "item", "item": {"t": "note", "text": text, "seq": 2}})
    acct.transcript({"kind": "item", "item": {"t": "note", "text": text, "seq": 3, "topic": 1}})
    acct.transcript({"kind": "item", "item": {"t": "note", "text": "Something else", "seq": 4}})
    (tmp_path / "format.json").write_text(json.dumps({"rest": 1, "version": 20}))
    assert upgrade(v) == ["no_new_device_note"]
    assert [e["item"]["seq"] for e in acct.read_transcript()] == [1, 3, 4]
    assert upgrade(v) == []


def test_cards_left_without_a_state_are_closed_and_the_topicless_stale_texts_go(tmp_path):
    """m0022 (SPEC §5.3): a card whose task died with it open gets `stopped` in its topic; every card is recorded;
    the topic-less "That approval isn't open any more." messages go."""
    from sha_local import cards
    from sha_local.accounts import Accounts
    from sha_local.migrations import m0022_cards_closed

    v = vault(tmp_path)
    acct = Accounts(v).create("Ana")
    acct.seq = 5
    acct.save()
    stale = m0022_cards_closed.STALE
    acct.transcript({"kind": "item", "item": {"t": "approval", "id": "a1", "title": "Fill?", "seq": 1, "topic": 2}})
    acct.transcript({"kind": "item", "item": {"t": "approval_state", "id": "a1", "state": "approved", "seq": 2}})
    acct.transcript({"kind": "item", "item": {"t": "approval", "id": "a2", "title": "Send?", "seq": 3, "topic": 4}})
    acct.transcript({"kind": "item", "item": {"t": "msg", "role": "sha", "text": stale, "seq": 4}})
    acct.transcript({"kind": "item", "item": {"t": "msg", "role": "sha", "text": stale, "seq": 5, "topic": 4}})
    (tmp_path / "format.json").write_text(json.dumps({"rest": 1, "version": 21}))
    assert upgrade(v) == ["cards_closed"]
    items = [e["item"] for e in Accounts(v).all()[0].read_transcript()]
    assert [i["seq"] for i in items] == [1, 2, 3, 5, 6]
    assert items[-1] == {**items[-1], "t": "approval_state", "id": "a2", "state": "stopped", "topic": 4}
    acct = Accounts(v).all()[0]
    assert acct.seq == 6
    assert cards.get(acct, "a1")["state"] == "approved" and cards.get(acct, "a2")["state"] == "stopped"
    assert cards.open_cards(acct) == []
    assert upgrade(v) == []


def test_a_topic_stored_as_scheduled_is_a_plain_one(tmp_path):
    """m0023 (SPEC §4.1): scheduled isn't a state; a topic wakes on its own by its schedule."""
    from sha_local import topics
    from sha_local.accounts import Accounts

    v = vault(tmp_path)
    acct = Accounts(v).create("Ana")
    a, b, c = topics.new(acct), topics.new(acct), topics.new(acct)
    sched = {"title": "x", "every": 30, "next": 1}
    topics.update(acct, a, lambda e: {**e, "schedule": sched, "state": "scheduled"})
    topics.update(acct, b, lambda e: {**e, "schedule": sched, "state": "waiting", "question": "Which?"})
    topics.update(acct, c, lambda e: {**e, "state": "done"})
    (tmp_path / "format.json").write_text(json.dumps({"rest": 1, "version": 22}))
    assert upgrade(v) == ["scheduled_not_a_state"]
    assert [e["state"] for e in topics.all_topics(acct)] == ["", "waiting", "done"]
    assert topics.get(acct, a)["schedule"] == sched and topics.scheduled(topics.get(acct, a))
    assert upgrade(v) == []


def test_a_topics_allowed_and_its_schedules_links_become_its_grants(tmp_path):
    """m0024 (SPEC §5.3.16-20): they move to grants/<topic>.json, kept; topics.json no longer has them."""
    from sha_local import grants, topics
    from sha_local.accounts import Accounts
    from sha_local.policy import addresses

    v = vault(tmp_path)
    acct = Accounts(v).create("Ana")
    a, b, c = topics.new(acct), topics.new(acct), topics.new(acct)
    link = "https://parcel.example/t/AB123?ref=mail"
    sched = {"title": "x", "every": 30, "next": 1, "links": [link]}
    topics.update(acct, a, lambda e: {**e, "schedule": sched, "allowed": ["search", "open:evri.com"]})
    topics.update(acct, b, lambda e: {**e, "state": "done", "allowed": ["message:whatsapp.com:Sam"]})
    v.write_json(grants.path(acct, b), {"allowed": ["search"], "shown": [], "short": {}, "opened": ["evri.com"]})
    from sha_local.migrations import m0024_topic_grants

    assert m0024_topic_grants.needed(v)
    m0024_topic_grants.run(v)  # alone: m0025 drops what it moved
    assert "allowed" not in topics.get(acct, a) and "links" not in topics.get(acct, a)["schedule"]
    assert topics.get(acct, a)["schedule"]["title"] == "x" and "allowed" not in topics.get(acct, b)
    one, two = grants.load(acct, a), grants.load(acct, b)
    assert one.allowed == {"search", "open:evri.com"} and addresses.key(link) in one.seen_urls
    assert two.allowed == {"search", "message:whatsapp.com:Sam"} and two.opened_hosts == {"evri.com"}  # a done topic's
    assert not grants.path(acct, c).exists()
    assert not m0024_topic_grants.needed(v)


def test_every_topics_grants_go_and_security_trust_stays(tmp_path):
    """m0025 (SPEC 5.3.16): shown addresses, shortened ones, opened hosts and "always allow" keys of every topic of
    every account go; Security's levels stay."""
    from sha_local import grants, topics
    from sha_local.accounts import Accounts
    from sha_local.tools import trust

    v = vault(tmp_path)
    accounts = Accounts(v)
    ana, bo = accounts.create("Ana"), accounts.create("Bo")
    for acct in (ana, bo):
        n = topics.new(acct)
        data = {"allowed": ["search"], "shown": ["https://x.example/a?b=1"], "short": {"a": "b"}, "opened": ["x.ex"]}
        v.write_json(grants.path(acct, n), data)
    trust.set_opens_any(ana, True)
    kept = (ana.dir / trust.FILE).read_bytes()
    (tmp_path / "format.json").write_text(json.dumps({"rest": 1, "version": 24}))
    assert upgrade(v) == ["grants_dropped"]
    for acct in (ana, bo):
        grants._LIVE.clear()
        assert not (acct.dir / grants.DIR).exists()
        g = grants.load(acct, 1)
        assert not g.allowed and not g.seen_urls and not g.short_urls and not g.opened_hosts
    assert (ana.dir / trust.FILE).read_bytes() == kept and trust.opens_any(ana)
    assert upgrade(v) == [] and version(tmp_path) == LATEST
