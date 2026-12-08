# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""WhatsApp Web chat rows from tests/fixtures/whatsapp_rows.html, as the page code's row data (tools/whatsapp.py,
`_ROW_DATA`) gives them: the same elements kept, the same left out."""

from __future__ import annotations

import re
from html.parser import HTMLParser
from pathlib import Path

FIXTURE = Path(__file__).parent / "fixtures" / "whatsapp_rows.html"
KEEP = ("role", "aria-label", "data-testid", "data-pre-plain-text", "data-icon", "alt")
BLOCK = re.compile(r"^(div|p|li|ul|ol|table|tbody|thead|tr|td|th|blockquote|h[1-6]|br|img|video|audio)$")
VOID = {"img", "br", "input", "hr", "source", "path"}


class _Parser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = {"tag": "root", "attrs": {}, "kids": []}
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        el = {"tag": tag, "attrs": {k: v or "" for k, v in attrs}, "kids": []}
        self.stack[-1]["kids"].append(el)
        if tag not in VOID:
            self.stack.append(el)

    def handle_startendtag(self, tag, attrs):
        self.stack[-1]["kids"].append({"tag": tag, "attrs": {k: v or "" for k, v in attrs}, "kids": []})

    def handle_endtag(self, tag):
        if tag not in VOID:
            while self.stack[-1]["tag"] != tag:
                self.stack.pop()
            self.stack.pop()

    def handle_data(self, data):
        self.stack[-1]["kids"].append(data)


def _tree(el):
    if isinstance(el, str):
        return re.sub(r"\s+", " ", el)
    a = el["attrs"]
    if el["tag"] == "svg" or a.get("aria-hidden") == "true" or "display:none" in a.get("style", "").replace(" ", ""):
        return None
    kept = {k: a[k] for k in KEEP if a.get(k)}
    if el["tag"] == "img":
        kept["src"] = a.get("src", "").split(":")[0]
    kids: list = []
    for k in el["kids"]:
        n = _tree(k)
        if not n:
            continue
        kids.extend(n["c"]) if isinstance(n, dict) and n.get("flat") else kids.append(n)
    if not kept and not BLOCK.match(el["tag"]):
        return {"flat": True, "c": kids}
    node: dict = {"t": el["tag"]}
    if kept:
        node["a"] = kept
    if kids:
        node["c"] = kids
    return node


def _text(el) -> str:
    return el if isinstance(el, str) else "".join(_text(k) for k in el["kids"])


def _has(el, tags) -> bool:
    return not isinstance(el, str) and (el["tag"] in tags or any(_has(k, tags) for k in el["kids"]))


def _find(el, pred):
    if isinstance(el, str):
        return None
    if pred(el):
        return el
    return next((f for k in el["kids"] if (f := _find(k, pred)) is not None), None)


def _rows() -> dict[str, dict]:
    p = _Parser()
    p.feed(FIXTURE.read_text())
    out = {}
    for el in p.root["kids"]:
        if isinstance(el, str) or el["attrs"].get("role") != "row":
            continue
        d = _find(el, lambda e: "data-id" in e["attrs"])
        rid = d["attrs"]["data-id"] if d else ""
        text = " ".join(_text(el).split())
        out[el["attrs"]["data-fixture"]] = {
            "id": rid,
            "side": el["attrs"].get("data-side", ""),
            "tree": _tree(el),
            "key": rid or "div:" + text[:40],
            "drawn": bool(text) or _has(el, {"img", "video", "audio"}),
        }
    return out


ROWS = _rows()


def rows(*names: str) -> list[dict]:
    """The rows named, in that order, as the page code returns them."""
    return [ROWS[n] for n in names]
