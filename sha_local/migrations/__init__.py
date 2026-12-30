# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""The data folder's versions, like a database's migrations.

Every folder starts at BASELINE. Every change to what's stored after it is one numbered script here,
`mNNNN_<what>.py`, with:
  - `needed(vault)`: whether this folder still has the old shape (so a folder that never had it skips the work);
  - `run(vault)`: change it, idempotent, so a crash halfway is finished at the next start.

The folder's version, the number of the last script applied, is in `format.json` (unencrypted, next to the
`rest` marker). At each start, before anything reads the folder, the scripts above that number run in order and
the version moves on after each one. A folder from a newer build (a higher version than the last script here) is
refused rather than read wrong. The code reads only today's shape: anything older is a script's job, never a
fallback in the code that reads it.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from . import (
    m0013_mail_connections,
    m0014_topics_seen,
    m0015_saved_logins_deleted,
    m0016_trusted_sites_to_security,
    m0017_security_by_destination,
    m0018_role_sha,
    m0019_no_welcome_item,
    m0020_connection_scopes,
    m0021_no_new_device_note,
    m0022_cards_closed,
    m0023_scheduled_not_a_state,
    m0024_topic_grants,
    m0025_grants_dropped,
    m0027_memory_dropped,
    m0028_browser_notes_dropped,
    m0029_about_to_knowledge,
    m0030_knowledge_tags,
    m0031_results_dropped,
    m0032_topic_logs,
    m0033_sub_task_logs_dropped,
    m0034_watch_web_tool_names,
    m0035_one_model_line,
    m0036_model_json_slots_only,
    m0037_log_compressions,
    m0038_transcript_by_topic,
    m0039_steps_out_of_topics,
    m0040_only_topic_logs,
    m0041_grants_name_their_thing,
    m0042_browser_profiles_split,
)

if TYPE_CHECKING:
    from ..vault import Vault

log = logging.getLogger("sha.migrations")

FORMAT_FILE = "format.json"


@dataclass(frozen=True)
class Migration:
    number: int
    name: str
    needed: Callable[[Vault], bool]
    run: Callable[[Vault], None]


def _of(module) -> Migration:
    stem = module.__name__.rsplit(".", 1)[-1]  # mNNNN_<what>
    return Migration(int(stem[1:5]), stem[6:], module.needed, module.run)


# Storage version 12 is where every data folder starts (2026-11-29: the scripts 1–12 squashed before the first
# release; they only upgraded development folders, all at 12). A new script is m0013_<what>.py, listed here.
BASELINE = 12
MIGRATIONS: tuple[Migration, ...] = tuple(
    _of(m)
    for m in (
        m0013_mail_connections,
        m0014_topics_seen,
        m0015_saved_logins_deleted,
        m0016_trusted_sites_to_security,
        m0017_security_by_destination,
        m0018_role_sha,
        m0019_no_welcome_item,
        m0020_connection_scopes,
        m0021_no_new_device_note,
        m0022_cards_closed,
        m0023_scheduled_not_a_state,
        m0024_topic_grants,
        m0025_grants_dropped,
        m0027_memory_dropped,
        m0028_browser_notes_dropped,
        m0029_about_to_knowledge,
        m0030_knowledge_tags,
        m0031_results_dropped,
        m0032_topic_logs,
        m0033_sub_task_logs_dropped,
        m0034_watch_web_tool_names,
        m0035_one_model_line,
        m0036_model_json_slots_only,
        m0037_log_compressions,
        m0038_transcript_by_topic,
        m0039_steps_out_of_topics,
        m0040_only_topic_logs,
        m0041_grants_name_their_thing,
        m0042_browser_profiles_split,
    )
)
LATEST = MIGRATIONS[-1].number if MIGRATIONS else BASELINE


class NewerData(Exception):
    """The data folder was written by a newer build than this one."""


class OlderData(Exception):
    """The data folder was written by a development build from before the baseline (storage version 12)."""


def version(root: Path) -> int:
    marker = root / FORMAT_FILE
    return int(json.loads(marker.read_text()).get("version", 0)) if marker.exists() else 0


def _set_version(root: Path, number: int) -> None:
    marker = root / FORMAT_FILE
    data = json.loads(marker.read_text()) if marker.exists() else {}
    tmp = marker.with_name(FORMAT_FILE + ".tmp")
    tmp.write_text(json.dumps({**data, "rest": 1, "version": number}) + "\n")
    tmp.replace(marker)


def start(root: Path) -> None:
    """A data folder is born at today's version, by whoever makes it (`sha init`, or the agent finding none): other
    parts write into it before the agent first opens it (`sha install` makes the browser profiles' folder), and an
    unmarked folder that isn't empty reads as old data (seen 2026-12-01: release 1 refused its own new install)."""
    root.mkdir(parents=True, exist_ok=True)
    if not (root / FORMAT_FILE).exists() and not any(root.iterdir()):
        _set_version(root, LATEST)


def upgrade(vault: Vault) -> list[str]:
    """Bring the folder to LATEST. Returns the names of the scripts that changed something."""
    start(vault.root)
    at = version(vault.root)
    if at > LATEST:
        raise NewerData(f"the data folder is at storage version {at}; this build of sha knows up to {LATEST}")
    if at < BASELINE:
        raise OlderData(
            f"the data folder is at storage version {at}, from a development build before {BASELINE}; "
            "this build reads only folders from version 12 on"
        )
    ran = []
    for m in MIGRATIONS:
        if m.number <= at:
            continue
        if m.needed(vault):
            log.info("storage migration %04d (%s)", m.number, m.name)
            m.run(vault)
            ran.append(m.name)
        _set_version(vault.root, m.number)
    return ran
