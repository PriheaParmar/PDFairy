#!/usr/bin/env python3
"""Regression tests for the v2.1 conversion fixes. Start server.py (development mode) before running."""
import io
import json
import sys
import zipfile
from urllib.error import HTTPError

import pymupdf as fitz
from PIL import Image
from reportlab.pdfgen import canvas

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from test_api import BASE, post, sample_pdf  # noqa: E402


def attempt(path, files, fields=None):
    try:
        return 200, post(path, files, fields)
    except HTTPError as exc:
        return exc.code, exc.read()


def check(name, fn):
    try:
        fn(); print("PASS", name); return True
    except Exception as exc:  # noqa: BLE001
        print("FAIL", name, "-", repr(exc)[:200]); return False


def body(result):
    """post() returns (bytes, headers); attempt() passes HTTP errors through as raw bytes."""
    return result[0] if isinstance(result, tuple) else result


def png_named_jpg():
    out = io.BytesIO(); Image.new("RGB", (80, 60), "green").save(out, "PNG"); return out.getvalue()


def photo_pdf():
    import random
    random.seed(3)
    doc = fitz.open()
    for _ in range(2):
        img = Image.effect_noise((900, 1200), 80).convert("RGB")
        buf = io.BytesIO(); img.save(buf, "JPEG", quality=92)
        page = doc.new_page(); page.insert_image(page.rect, stream=buf.getvalue())
        page.insert_text((72, 72), "Selectable heading", fontsize=20)
    return doc.tobytes()


def scanned_pdf():
    buf = io.BytesIO(); Image.new("RGB", (600, 800), "white").save(buf, "PNG")
    doc = fitz.open(); page = doc.new_page(); page.insert_image(page.rect, stream=buf.getvalue()); return doc.tobytes()


def main():
    tests = []

    def mismatched_extension():
        status, data = attempt("/api/convert", [("shot.jpg", png_named_jpg(), "image/jpeg")], {"format": "pdf"})
        assert status == 200 and body(data)[:5] == b"%PDF-", status

    def several_images():
        files = [(f"{i}.png", png_named_jpg(), "image/png") for i in range(3)]
        status, data = attempt("/api/convert", files, {"format": "pdf"})
        assert status == 200 and len(fitz.open(stream=body(data), filetype="pdf")) == 3

    def unicode_text():
        text = "Hello नमस्ते ગુજરાતી café — “quotes”\n".encode("utf-8")
        status, data = attempt("/api/convert", [("u.txt", text, "text/plain")], {"format": "pdf"})
        assert status == 200, body(data)[:200]
        pdf = body(data)
        assert len(pdf) < 400_000, f"fonts should be subset, got {len(pdf)} bytes"
        assert "café" in fitz.open(stream=pdf, filetype="pdf")[0].get_text()

    def legacy_text_encoding():
        status, data = attempt("/api/convert", [("l.txt", "café".encode("cp1252"), "text/plain")], {"format": "pdf"})
        assert status == 200

    def scanned_has_clear_message():
        status, data = attempt("/api/convert", [("s.pdf", scanned_pdf(), "application/pdf")], {"format": "docx"})
        assert status == 400 and b"scan" in body(data).lower()

    def compression_keeps_text():
        status, data = attempt("/api/compress", [("p.pdf", photo_pdf(), "application/pdf")], {"quality": ".4", "preserve": "true"})
        assert status == 200
        assert "Selectable" in fitz.open(stream=body(data), filetype="pdf")[0].get_text()

    def word_export_keeps_structure():
        out = io.BytesIO(); c = canvas.Canvas(out)
        c.setFont("Helvetica-Bold", 24); c.drawString(72, 760, "Big Title")
        c.setFont("Helvetica", 11)
        for i, line in enumerate(["This is one paragraph", "that wraps over lines."]):
            c.drawString(72, 700 - i * 14, line)
        c.save()
        status, data = attempt("/api/convert", [("w.pdf", out.getvalue(), "application/pdf")], {"format": "docx"})
        assert status == 200
        from docx import Document
        doc = Document(io.BytesIO(body(data)))
        texts = [p.text for p in doc.paragraphs if p.text.strip()]
        assert texts[0] == "Big Title" and any("one paragraph that wraps" in t for t in texts), texts

    for name, fn in [
        ("image with wrong extension is accepted by content", mismatched_extension),
        ("several images become one PDF", several_images),
        ("Hindi/Gujarati/accented text renders with subset fonts", unicode_text),
        ("Windows-1252 text file is accepted", legacy_text_encoding),
        ("scanned PDF explains itself", scanned_has_clear_message),
        ("compression keeps selectable text", compression_keeps_text),
        ("Word export keeps headings and paragraphs", word_export_keeps_structure),
    ]:
        tests.append(check(name, fn))
    print(f"\n{sum(tests)}/{len(tests)} v2.1 checks passed")
    return 0 if all(tests) else 1


if __name__ == "__main__":
    sys.exit(main())
