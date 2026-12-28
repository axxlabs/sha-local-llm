# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Each account's `transcript.jsonl` becomes one transcript per topic, `transcript/<topic>.jsonl` (0: records of no
topic). A record without a topic goes to the topic of its task when a record of that task has one. Each prompt
record keeps the text only of its run's messages, never one that starts with the person's texts.

One record at a time is held: the old file is read twice (the tasks' topics, then the records), each new file is
written under a temporary name and renamed when complete, and `transcript.jsonl` goes last. A run cut off anywhere
starts again from `transcript.jsonl`."""

from __future__ import annotations

import json
import shutil

from ..accounts import TRANSCRIPT, parsed, topic_of

OLD = "transcript.jsonl"
PREFERENCES = "<preferences>"
OPEN_FILES = 64


def _accounts(vault):
    root = vault.root / "accounts"
    return [p for p in sorted(root.iterdir()) if p.is_dir() and (p / OLD).exists()] if root.exists() else []


def _tasks(vault, path) -> dict[str, int]:
    out: dict[str, int] = {}
    for entry in parsed(vault.stream(path)):
        if (task := entry.get("task")) and (n := topic_of(entry)):
            out.setdefault(task, n)
    return out


def _part(section: dict) -> dict:
    text = section.get("text")
    keep = section.get("label") == "This message" and isinstance(text, str) and not text.startswith(PREFERENCES)
    return {**section, "text": text if keep else ""}


def _record(entry: dict) -> dict:
    if entry.get("kind") != "prompt" or not isinstance(entry.get("messages"), list):
        return entry
    return {**entry, "messages": [_part(m) if isinstance(m, dict) else m for m in entry["messages"]]}


class _Files:
    """The new transcripts being written, at most OPEN_FILES of them open at a time."""

    def __init__(self, vault, folder) -> None:
        self.vault, self.folder = vault, folder
        self.writers: dict = {}
        self.recent: dict[int, None] = {}

    def append(self, n: int, data: bytes) -> None:
        if n not in self.writers:
            self.writers[n] = self.vault.writer(self.folder / f"{n}.jsonl")
        self.writers[n].append(data)
        self.recent.pop(n, None)
        self.recent[n] = None
        if len(self.recent) > OPEN_FILES:
            oldest = next(iter(self.recent))
            del self.recent[oldest]
            self.writers[oldest].pause()

    def done(self) -> None:
        for writer in self.writers.values():
            writer.done()


def needed(vault) -> bool:
    return bool(_accounts(vault))


def run(vault) -> None:
    for d in _accounts(vault):
        old, folder = d / OLD, d / TRANSCRIPT
        tasks = _tasks(vault, old)
        shutil.rmtree(folder, ignore_errors=True)
        vault.forget(folder)
        folder.mkdir(mode=0o700)
        files = _Files(vault, folder)
        for entry in parsed(vault.stream(old)):
            n = topic_of(entry) or tasks.get(entry.get("task") or "", 0)
            entry = _record({**entry, "topic": n} if n and not topic_of(entry) else entry)
            files.append(n, json.dumps(entry, ensure_ascii=False).encode())
        files.done()
        old.unlink()
        vault.forget(old)
