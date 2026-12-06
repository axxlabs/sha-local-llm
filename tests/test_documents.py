# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""Reading documents (SPEC §3.4.58): PDFs page by page, scans as images, text in parts."""

from __future__ import annotations

import base64
import io

import pytest
from PIL import Image as Pil

from sha_local import documents


def pdf(*pages: str) -> bytes:
    """A small PDF: one page per text, an empty text making a page with no text (a scan, as far as reading goes)."""
    objs = ["<< /Type /Catalog /Pages 2 0 R >>", ""]
    kids = []
    font = 3
    objs.append("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    for text in pages:
        lines = [text[i : i + 80] for i in range(0, len(text), 80)]
        ops = "".join(f"BT /F1 9 Tf 20 {800 - 12 * n} Td ({line}) Tj ET\n" for n, line in enumerate(lines))
        objs.append(f"<< /Length {len(ops)} >>\nstream\n{ops}endstream")
        content = len(objs)
        objs.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents {content} 0 R "
            f"/Resources << /Font << /F1 {font} 0 R >> >> >>"
        )
        kids.append(f"{len(objs)} 0 R")
    objs[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>"
    out, offsets = b"%PDF-1.4\n", []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n{body}\nendobj\n".encode()
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    out += "".join(f"{o:010d} 00000 n \n" for o in offsets).encode()
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return out


BILL = "Electricity bill. Account 1234. Amount due 84.20 GBP by 14 December 2026. Thank you for paying on time."


def test_a_pdf_reads_as_text_page_by_page():
    part = documents.read(pdf(BILL, "Page two: terms and conditions apply to this account and its payments."), "")
    assert part.total == 1 and not part.images
    assert "--- page 1 ---" in part.text and "84.20 GBP" in part.text and "--- page 2 ---" in part.text
    assert part.where == "pages 1-2 of 2"


def test_a_page_without_text_is_a_scan_sent_as_an_image():
    part = documents.read(pdf(BILL, ""), "application/pdf")
    assert "page 2 --- [no text: a scan, shown as image 1]" in part.text
    assert len(part.images) == 1 and part.images[0].mime == "image/jpeg"
    img = Pil.open(io.BytesIO(base64.b64decode(part.images[0].b64)))
    assert max(img.size) <= documents.MAX_SIDE


def test_a_long_pdf_comes_in_parts_that_keep_their_pages(monkeypatch):
    monkeypatch.setattr(documents, "MAX_TEXT", 250)
    data = pdf(BILL, BILL, BILL, BILL)
    first = documents.read(data, "application/pdf")
    assert first.total == 2 and first.more and first.where == "pages 1-2 of 4"
    second = documents.read(data, "application/pdf", 2)
    assert second.where == "pages 3-4 of 4" and "--- page 3 ---" in second.text and not second.more
    assert documents.read(data, "application/pdf", 9).number == 2  # past the end: the last part


def test_scans_are_at_most_four_images_a_part():
    part = documents.read(pdf(*[""] * 6), "application/pdf")
    assert len(part.images) == documents.MAX_IMAGES and part.total == 2


def test_a_damaged_pdf_says_so():
    with pytest.raises(ValueError):
        documents.read(b"%PDF-1.4 broken", "application/pdf")


def test_pictures_are_made_small_jpegs():
    out = io.BytesIO()
    Pil.new("RGB", (4000, 3000), "white").save(out, "PNG")
    part = documents.read(out.getvalue(), "image/png")
    img = Pil.open(io.BytesIO(base64.b64decode(part.images[0].b64)))
    assert img.size == (1600, 1200) and img.format == "JPEG"
    assert documents.read(b"not a picture", "image/png") is None


def test_text_comes_in_parts_cut_at_line_ends(monkeypatch):
    monkeypatch.setattr(documents, "MAX_TEXT", 100)
    text = "\n".join(f"line {i} " + "x" * 20 for i in range(20))
    first = documents.read(text.encode(), "text/plain")
    assert first.total > 1 and first.text.endswith("x\n") and first.text.startswith("line 0")
    assert documents.read(b"PK\x03\x04", "application/zip") is None  # a kind it can't read
