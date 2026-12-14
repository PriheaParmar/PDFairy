# Changelog

## 2.1

### Conversion fixes
- **Word / PowerPoint / Excel to PDF** now works out of the box in local development (auto-enabled when LibreOffice is found). Production stays opt-in: build with `WITH_OFFICE=true` and set `PDFAIRY_ENABLE_OFFICE=true` (needs more than the Render Free 512 MB).
- **Text to PDF** now embeds real Unicode fonts (Hindi, Gujarati, Bengali, Tamil, Telugu, Kannada, Malayalam, Punjabi, Odia, Arabic, Hebrew, Thai, accented Latin). Before, non-Latin text turned into rows of "I" characters. Long words/URLs wrap, tabs are kept, blank lines are kept, and very long text is capped by the page limit. Fonts are subset (about 45 KB instead of about 4 MB).
- **Text encodings**: UTF-8 with/without BOM, UTF-16 and Windows-1252 files are accepted (previously only strict UTF-8).
- **Images**: files are identified by their content, so a PNG saved as `.jpg` (common from WhatsApp/screenshots) works. Phone-photo EXIF rotation is applied. Image-to-PDF fits pages to A4 instead of producing huge pages. **Several images can be combined into one PDF** and reordered.
- **PDF to Word** keeps paragraphs, headings, bold/italic and images instead of one paragraph per line.
- **Scanned PDFs** to TXT/Word now give a clear explanation instead of an empty file or a vague error (optional OCR via `PDFAIRY_ENABLE_OCR=true`).
- **Compress** recompresses embedded images and keeps text selectable. Before, "Balanced" and "Maximum" converted every page to a picture. Pages are only rasterised as a last resort for an explicit size target, and the result says so.
- **Safari/WebP**: a browser that cannot encode WebP no longer silently downloads a PNG named `.webp`.

### Reliability
- The upload parser makes one copy of each file instead of about five. A rejected 54 MB upload peaked at about 880 MB of RAM before and about 186 MB now; it is also 10x faster to reject.
- The browser retries automatically on 502/503/504 (a sleeping free-tier server or a busy worker) and shows a "waking up" hint on slow requests.
- Editor text lands where you click (it was drawn above the click point).

### Copy
- Removed "local server" / "local-first" wording, which was wrong for a hosted site.

### Design polish
- Looser heading tracking (letters no longer touch) and balanced headline wrapping.
- Drop zone has a dashed edge that highlights on hover/drag.
- Tool cards get a hover/focus accent and arrow; buttons have hover and pressed states; consistent focus ring; selection colour.

## 3.0 — Enchanted Atelier redesign
- New storybook typography (Fraunces + Outfit, self-hosted in `fonts/`), starry night-sky hero, glowing animated "magic border" drop zone, tilted colour-coded spell-card tools, fairy-dust cursor sparkles, scalloped footer, restyled workspace. Respects reduced-motion; tilt/stagger disabled on small screens.

## 3.1 — conversion quality
- PDF to Word is layout-aware: real Word tables, diagrams/charts/lines kept exactly (as images, labels included), side-by-side columns kept side by side, indents, tab-aligned columns, fonts, colours, alignment. Long files (150+ pages, or slow servers after 35 s) switch to a lighter mode automatically; any failure falls back to the simple converter.
- Compression also subsets fonts, drops metadata/thumbnails and uses object streams (lossless: text, links and rendering unchanged; typically 30-50% smaller on ordinary documents).
- Merge/split use PyMuPDF: links, forms, annotations and bookmarks survive; merged files get a bookmark per source file; password-protected PDFs give a clear message.
- Removed the side note card on tool pages.

## 3.2 — cleanup
- Removed unused code: 5 unused imports, `pdf_has_text`, and CSS rules for elements that no longer exist (verified with a before/after pixel comparison of 34 screens).
- `pypdf` and `reportlab` are no longer runtime dependencies (merge/split moved to PyMuPDF). They are only needed for the tests and now live in `requirements-dev.txt`, so the production image is smaller and starts with less memory.
- Deleted the stale `QA_RESOLUTION.md` note.

## 3.3 — calmer, faster design
- Removed gradients, glow, glass blur, tilted cards, animated borders, twinkling stars and the cursor sparkle/spotlight/parallax scripts (decorative and a source of lag). Flat plum + pink palette, smaller corner radii.
- Tools are a numbered list instead of a card grid.
- Plain-language copy replaces the flowery headlines and subtitles.

## 3.4 — poster style
- Style comes from typography and colour blocking instead of effects: cream paper, lilac hero block, huge serif headline with a marker highlight, chunky 2px outlines with offset (hard) shadows, a colour-block grid of tools, a big footer wordmark. Still no gradients, blur, glow or animation, so it stays fast.

## 3.5 — dark & sleek
- New look: near-black plum background, hairline borders, a single pink accent and one typeface (Inter, self-hosted; Fraunces/Outfit removed). Large type, an even grid of quiet tool tiles, minimal footer. No gradients, glow, blur, shadows or animation.
- Custom slider track so the compression slider reads correctly on dark.
