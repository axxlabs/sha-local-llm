# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""sha-local-llm: sha, a self-hosted assistant, on your own computer."""

import os
import subprocess
from pathlib import Path

# SPEC §10.2: a release build is `release N (<commit>)`; anything built from main is `hot-staging (<commit>)`.
# A release's source archive carries a RELEASE file ("N <commit>"); its image gets SHA_RELEASE and SHA_BUILD.
SOURCE = Path(__file__).resolve().parents[1]


def _release_file() -> tuple[int | None, str]:
    try:
        number, _, commit = (SOURCE / "RELEASE").read_text().strip().partition(" ")
        return int(number), commit.strip()
    except (OSError, ValueError):
        return None, ""


def _release() -> int | None:
    value = os.environ.get("SHA_RELEASE", "").strip()
    if value.isdigit():
        return int(value)
    return _release_file()[0]


def _build() -> str:
    """The commit: from the image build (SHA_BUILD), the release archive, or the source checkout."""
    if build := os.environ.get("SHA_BUILD", "").strip():
        return build[:12]
    if commit := _release_file()[1]:
        return commit[:12]
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=Path(__file__).parent,
            capture_output=True,
            text=True,
            timeout=2,
        )
        return out.stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


RELEASE_NUMBER: int | None = _release()  # None: hot-staging
RELEASE = f"release {RELEASE_NUMBER}" if RELEASE_NUMBER is not None else "hot-staging"
BUILD = _build()
__version__ = f"{RELEASE} ({BUILD})"
