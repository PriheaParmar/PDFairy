#!/usr/bin/env python3
"""v2.2 quality tests: Word layout fidelity, merge bookmarks, safe compression. Start server.py (dev mode) first."""
import io, sys
from urllib.error import HTTPError
import pymupdf as fitz
sys.path.insert(0, __file__.rsplit("/", 1)[0])
from test_api import post  # noqa: E402

def call(path, files, fields=None):
    try: return 200, post(path, files, fields)[0]
    except HTTPError as e: return e.code, e.read()

def layout_pdf():
    d = fitz.open(); p = d.new_page()
    p.insert_text((50, 60), "Report", fontsize=24); p.draw_line((50, 72), (545, 72), width=2)
    for r in range(3):
        for c in range(3):
            rect = fitz.Rect(50 + c * 150, 100 + r * 26, 200 + c * 150, 126 + r * 26); p.draw_rect(rect, width=.8); p.insert_text((rect.x0 + 6, rect.y0 + 17), f"r{r}c{c}", fontsize=10)
    p.draw_circle((100, 300), 35, fill=(1, .8, .9)); p.insert_text((85, 304), "Start", fontsize=10)
    return d.tobytes()

def titled_pdf(label, pages=2):
    d = fitz.open()
    for i in range(pages): d.new_page().insert_text((72, 72), f"{label} page {i+1}", fontsize=14)
    d.set_toc([[1, f"{label} chapter", 1]]); return d.tobytes()

def main():
    ok = []
    def check(name, fn):
        try: fn(); print("PASS", name); ok.append(True)
        except Exception as e: print("FAIL", name, "-", repr(e)[:200]); ok.append(False)
    def word_keeps_layout():
        st, data = call("/api/convert", [("l.pdf", layout_pdf(), "application/pdf")], {"format": "docx"}); assert st == 200
        from docx import Document
        doc = Document(io.BytesIO(data))
        assert len(doc.tables) >= 1 and doc.tables[0].cell(1, 2).text.strip() == "r1c2", "table lost"
        assert len(doc.inline_shapes) >= 2, "diagram or rule not kept as picture"
    def merge_keeps_bookmarks():
        st, data = call("/api/merge", [("a.pdf", titled_pdf("Alpha"), "application/pdf"), ("b.pdf", titled_pdf("Beta"), "application/pdf")])
        assert st == 200; m = fitz.open(stream=data, filetype="pdf"); titles = [t[1] for t in m.get_toc()]
        assert len(m) == 4 and "a" in titles and "Beta chapter" in titles, titles
    def split_pages():
        st, data = call("/api/split", [("a.pdf", titled_pdf("Alpha", 3), "application/pdf")], {"mode": "extract", "pages": "3,1"})
        assert st == 200; s = fitz.open(stream=data, filetype="pdf"); assert len(s) == 2 and "page 3" in s[0].get_text()
    def compress_safe():
        st, data = call("/api/compress", [("l.pdf", layout_pdf(), "application/pdf")], {"quality": ".4", "preserve": "true"})
        assert st == 200; c = fitz.open(stream=data, filetype="pdf"); assert "Report" in c[0].get_text() and len(c) == 1
    for n, f in [("Word keeps tables, diagrams and rules", word_keeps_layout), ("merge keeps bookmarks", merge_keeps_bookmarks), ("split keeps requested order", split_pages), ("compress keeps text", compress_safe)]: check(n, f)
    print(f"\n{sum(ok)}/{len(ok)} v2.2 checks passed"); return 0 if all(ok) else 1

if __name__ == "__main__": sys.exit(main())
