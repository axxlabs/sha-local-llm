# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""A topic's log may hold compression records (a gist and the messages kept with it) between its messages. No stored
log has one yet, so nothing changes here: the version moves on, and a build from before refuses the folder."""

from __future__ import annotations


def needed(vault) -> bool:
    return False


def run(vault) -> None:
    return None
