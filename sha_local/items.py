# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Small value types shared by tools, approvals and the channel."""

from __future__ import annotations

from dataclasses import dataclass

IMAGE_TYPES = ("image/png", "image/jpeg", "image/webp")  # what the app shows (sha-app main.ts isImage)


@dataclass(frozen=True)
class Image:
    mime: str
    b64: str

    def to_dict(self) -> dict:
        return {"mime": self.mime, "b64": self.b64}
