# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Each person's browser profile has an encrypted folder and a key of its own (`browser-profiles/<id>`); before,
one folder under one key held them all (`browser-profiles.enc`). `sha install` copies them, in a container of the
browser's image: the agent's has no gocryptfs. This step has the number only: with it an update backs the data
folder up before the copy and puts it back if the release doesn't start, and an older build refuses the folder."""

from __future__ import annotations


def needed(vault) -> bool:
    return False


def run(vault) -> None:
    return None
