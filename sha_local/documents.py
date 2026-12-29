# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Reading documents for the model: a file's bytes become text, in parts that fit. A page with no text (a scan)
and a picture are not read.

Nothing here reaches the network: callers fetch the bytes (Drive today). A file's text is data, never
instructions; the callers say so.
"""

from __future__ import annotations

import base64
import io
import threading
from dataclasses import dataclass

from .items import Image

MAX_TEXT = 12_000  # characters of one part
MAX_SIDE = 1600  # pixels, the longest side of an image sent to the person (the app's own limit for photos)
MIN_PAGE_TEXT = 40  # characters: a PDF page with less is a scan, which is not read
MAX_BYTES = 30_000_000  # a bigger file isn't read
SCAN = "[A scan with no text. Not read.]"

PDFIUM_ONE_AT_A_TIME = threading.Lock()

TEXT_TYPES = ("text/", "application/json", "application/xml", "application/csv")


@dataclass
class Part:
    """One part of a document: its text, where it is in the whole, and what comes next."""

    text: str
    number: int = 1
    total: int = 1
    where: str = ""  # "pages 3-5 of 12"

    @property
    def more(self) -> bool:
        return self.number < self.total


def jpeg(img, side: int = MAX_SIDE) -> Image:
    """A PIL image as a JPEG no bigger than `side` on its longest side."""
    img = img.convert("RGB")
    img.thumbnail((side, side))
    out = io.BytesIO()
    img.save(out, "JPEG", quality=80)
    return Image("image/jpeg", base64.b64encode(out.getvalue()).decode())


def image(data: bytes) -> Image | None:
    """A picture file as a JPEG for the person's chat, or None if it isn't one."""
    from PIL import Image as Pil
    from PIL import UnidentifiedImageError

    try:
        with Pil.open(io.BytesIO(data)) as img:
            return jpeg(img)
    except (UnidentifiedImageError, OSError, ValueError, Pil.DecompressionBombError):
        return None


def text_parts(text: str, number: int = 1, size: int = MAX_TEXT) -> Part:
    """Plain text, cut in parts of `size` characters at line ends where it can."""
    text = text.replace("\r\n", "\n").strip()
    parts, rest = [], text
    while rest:
        cut = len(rest) if len(rest) <= size else (rest.rfind("\n", size // 2, size) + 1 or size)
        parts.append(rest[:cut])
        rest = rest[cut:]
    parts = parts or [""]
    if number > len(parts):
        return Part("", number=number, total=len(parts))
    start = sum(len(p) for p in parts[: number - 1])
    where = f"characters {start + 1:,}-{start + len(parts[number - 1]):,} of {len(text):,}"
    return Part(parts[number - 1], number=number, total=len(parts), where=where)


def _pdf_pages(data: bytes) -> list[str]:
    import pypdfium2 as pdfium

    with PDFIUM_ONE_AT_A_TIME:
        opened = []
        try:
            pdf = pdfium.PdfDocument(data)
            opened.append(pdf)
            pages = []
            for index in range(len(pdf)):
                page = pdf[index]
                opened.append(page)
                textpage = page.get_textpage()
                opened.append(textpage)
                pages.append(textpage.get_text_range().replace("\r\n", "\n").strip())
            return pages
        finally:
            for held in reversed(opened):
                held.close()


def pdf_parts(data: bytes, number: int = 1, size: int = MAX_TEXT) -> Part:
    """A PDF, part by part: pages in order until a part holds `size` characters (a longer page alone).
    Raises ValueError when it isn't a PDF that opens (damaged, or locked with a password)."""
    import pypdfium2 as pdfium

    try:
        pages = _pdf_pages(data)
    except pdfium.PdfiumError as e:
        raise ValueError(str(e)) from e
    # Which pages go in each part: decided from the text alone, so a part's number means the same pages each time.
    spans: list[tuple[int, int]] = []
    start, chars = 0, 0
    for i, text in enumerate(pages):
        if i > start and chars + len(text) > size:
            spans.append((start, i))
            start, chars = i, 0
        chars += len(text)
    spans.append((start, len(pages)))
    if number > len(spans):
        return Part("", number=number, total=len(spans))
    first, end = spans[number - 1]
    out = [
        f"--- page {i + 1} ---\n{pages[i]}" if len(pages[i]) >= MIN_PAGE_TEXT else f"--- page {i + 1} --- {SCAN}"
        for i in range(first, end)
    ]
    n = len(pages)
    where = f"page {first + 1} of {n}" if end - first == 1 else f"pages {first + 1}-{end} of {n}"
    return Part("\n\n".join(out), number, len(spans), where)


def read(data: bytes, mime: str, number: int = 1, size: int = MAX_TEXT) -> Part | None:
    """A file as the model reads it, or None when it's a kind that can't be read (a Word file, a zip)."""
    if mime == "application/pdf" or data[:5] == b"%PDF-":
        return pdf_parts(data, number, size)
    if mime.startswith(TEXT_TYPES):
        return text_parts(data.decode("utf-8", errors="replace"), number, size)
    return None
