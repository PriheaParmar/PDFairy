#!/usr/bin/env python3
"""PDFairy local processing server. Files live only for the duration of a request."""
from __future__ import annotations

import base64
import io
import json
import logging
import os
import re
import signal
import shutil
import subprocess
import tempfile
import threading
import time
import traceback
import unicodedata
import uuid
import zipfile
from email import policy
from email.parser import BytesParser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, unquote, urlparse
from xml.sax.saxutils import escape as xml_escape

import pymupdf as fitz
from PIL import Image, UnidentifiedImageError

ROOT = Path(__file__).resolve().parent
VERSION = "2.1"
ENVIRONMENT = os.getenv("PDFAIRY_ENV", "development").strip().lower() or "development"
PUBLIC_URL = (os.getenv("PDFAIRY_PUBLIC_URL") or os.getenv("RENDER_EXTERNAL_URL", "")).strip().rstrip("/")
if PUBLIC_URL and (urlparse(PUBLIC_URL).scheme not in {"http", "https"} or not urlparse(PUBLIC_URL).netloc):
    raise RuntimeError("PDFAIRY_PUBLIC_URL must be an absolute http(s) URL.")
MAX_BODY = int(os.getenv("PDFAIRY_MAX_BODY_MB", "80")) * 1024 * 1024
MAX_FILE = int(os.getenv("PDFAIRY_MAX_FILE_MB", "50")) * 1024 * 1024
MAX_OUTPUT = int(os.getenv("PDFAIRY_MAX_OUTPUT_MB", "100")) * 1024 * 1024
MAX_PAGES = int(os.getenv("PDFAIRY_MAX_PAGES", "100"))
MAX_FILES = int(os.getenv("PDFAIRY_MAX_FILES", "20"))
MAX_CONCURRENT = int(os.getenv("PDFAIRY_MAX_CONCURRENT", "2"))
MAX_PIXELS = 80_000_000
REQUEST_TIMEOUT = int(os.getenv("PDFAIRY_REQUEST_TIMEOUT", "120"))
OFFICE_TIMEOUT = int(os.getenv("PDFAIRY_OFFICE_TIMEOUT", "90"))
# Production/staging stay opt-in. If the variable is not set at all, local development switches Office on
# automatically (it still needs LibreOffice installed); setting it to "false" always wins.
OFFICE_ENABLED = os.getenv("PDFAIRY_ENABLE_OFFICE", "false").lower() == "true" or (
    "PDFAIRY_ENABLE_OFFICE" not in os.environ and ENVIRONMENT == "development"
)
OCR_ENABLED = os.getenv("PDFAIRY_ENABLE_OCR", "false").strip().lower() == "true"
OCR_LANGS = os.getenv("PDFAIRY_OCR_LANGS", "eng").strip() or "eng"
FONT_DIRS = [Path(p) for p in filter(None, [os.getenv("PDFAIRY_FONT_DIR", "").strip()])] + [
    Path("/usr/share/fonts/truetype/noto"), Path("/usr/share/fonts/opentype/noto"),
    Path("/usr/share/fonts/truetype/dejavu"), Path("/usr/share/fonts/noto"),
]
LOG_REQUESTS = os.getenv("PDFAIRY_LOG_REQUESTS", "false").lower() == "true"
TRUSTED_PROXIES = {value.strip() for value in os.getenv("PDFAIRY_TRUSTED_PROXIES", "").split(",") if value.strip()}
RENDER_PROXY_MODE = os.getenv("PDFAIRY_PROXY_MODE", "").strip().lower() == "render"
IS_RENDER_WEB = (
    os.getenv("RENDER", "").strip().lower() == "true"
    and os.getenv("RENDER_SERVICE_TYPE", "").strip().lower() == "web"
)
TEMP_ROOT = Path(os.getenv("PDFAIRY_TEMP_DIR") or tempfile.gettempdir()).expanduser().resolve()
TEMP_ROOT.mkdir(parents=True, exist_ok=True)
ACTIVE_PROCESSES: set[subprocess.Popen] = set()
ACTIVE_PROCESSES_LOCK = threading.Lock()
STATIC_FILES = {
    "/": "index.html", "/index.html": "index.html", "/styles.css": "styles.css",
    "/app.js": "app.js", "/favicon.svg": "favicon.svg",
    "/pdfairy-fairy-logo.png": "pdfairy-fairy-logo.png",
    "/pdfairy-favicon.png": "pdfairy-favicon.png", "/robots.txt": "robots.txt",
    "/fonts/fraunces-latin-wght-normal.woff2": "fonts/fraunces-latin-wght-normal.woff2", "/fonts/fraunces-latin-wght-italic.woff2": "fonts/fraunces-latin-wght-italic.woff2", "/fonts/outfit-latin-wght-normal.woff2": "fonts/outfit-latin-wght-normal.woff2",
    "/privacy.html": "privacy.html", "/terms.html": "terms.html",
}
OOXML_MARKERS = {
    ".docx": "word/document.xml", ".pptx": "ppt/presentation.xml", ".xlsx": "xl/workbook.xml",
}
LEGACY_OFFICE = {".doc", ".ppt", ".xls"}
OFFICE_SUFFIXES = set(OOXML_MARKERS) | LEGACY_OFFICE


def office_executable() -> str | None:
    configured = os.getenv("PDFAIRY_LIBREOFFICE_PATH", "").strip()
    if configured:
        path = Path(configured).expanduser()
        return str(path.resolve()) if path.is_file() else None
    return shutil.which("soffice") or shutil.which("libreoffice")


def office_available() -> bool:
    return OFFICE_ENABLED and office_executable() is not None


def log_event(event: str, **fields) -> None:
    if LOG_REQUESTS:
        logging.getLogger("pdfairy").info(json.dumps({"event": event, **fields}, separators=(",", ":")))


class UserError(Exception):
    pass


class Upload:
    def __init__(self, filename: str, data: bytes):
        self.filename = filename
        self.file = io.BytesIO(data)


class MultipartForm(dict):
    def getfirst(self, name, default=""):
        value = self.get(name, default)
        if isinstance(value, list):
            return value[0] if value else default
        return value


def parse_multipart(content_type: str, body: bytes) -> MultipartForm:
    """Memory-lean multipart parser: each part is sliced out once (the stdlib email parser made ~5 copies)."""
    match = re.search(r'boundary=(?:"([^"]+)"|([^;\s]+))', content_type, re.I)
    if not match:
        raise UserError("The multipart upload is invalid.")
    delimiter = b"--" + (match.group(1) or match.group(2)).encode("latin-1", "ignore")
    form = MultipartForm()
    position, parts = body.find(delimiter), 0
    while position != -1:
        start = position + len(delimiter)
        if body[start:start + 2] == b"--":
            break
        if body[start:start + 2] == b"\r\n":
            start += 2
        header_end = body.find(b"\r\n\r\n", start)
        next_delimiter = body.find(b"\r\n" + delimiter, header_end + 4) if header_end != -1 else -1
        if header_end == -1 or next_delimiter == -1:
            raise UserError("The multipart upload is invalid.")
        parts += 1
        if parts > MAX_FILES + 20:
            raise UserError("The upload contains too many fields or files.")
        message = BytesParser(policy=policy.default).parsebytes(body[start:header_end] + b"\r\n\r\n")
        name = message.get_param("name", header="content-disposition")
        if name:
            payload = body[header_end + 4:next_delimiter]
            filename = message.get_filename()
            value = (Upload(clean_filename(filename), payload) if filename is not None
                     else payload.decode(message.get_content_charset() or "utf-8", "replace")[:10_000])
            if name in form:
                if not isinstance(form[name], list):
                    form[name] = [form[name]]
                form[name].append(value)
            else:
                form[name] = value
        position = next_delimiter + 2
    return form


def clean_filename(name: str | None) -> str:
    value = unicodedata.normalize("NFC", (name or "file").replace("\\", "/").rsplit("/", 1)[-1])
    value = "".join(char for char in value if char >= " " and char not in "\x7f")
    value = value.strip(" .") or "file"
    suffix = Path(value).suffix[:16]
    stem_limit = max(1, 180 - len(suffix))
    return f"{Path(value).stem[:stem_limit]}{suffix}"


def safe_stem(name: str) -> str:
    stem = Path(name or "file").stem
    stem = re.sub(r"[^\w.-]+", "-", stem, flags=re.UNICODE).strip("-.")
    return (stem or "file")[:80]


def get_files(form) -> list[tuple[str, bytes]]:
    if "files" not in form:
        raise UserError("No file was received.")
    values = form["files"] if isinstance(form["files"], list) else [form["files"]]
    if len(values) > MAX_FILES:
        raise UserError(f"Choose no more than {MAX_FILES} files at once.")
    result = []
    for item in values:
        if not isinstance(item, Upload):
            raise UserError("The file upload is malformed.")
        name = clean_filename(item.filename)
        data = item.file.getvalue()
        if not data:
            raise UserError(f"{name} is empty.")
        if len(data) > MAX_FILE:
            raise UserError(f"{name} is larger than the 50 MB limit.")
        result.append((name, data))
    return result


def require_extension(name: str, allowed: set[str]) -> str:
    suffix = Path(name).suffix.lower()
    if not suffix or suffix not in allowed:
        readable = ", ".join(sorted(value.lstrip(".").upper() for value in allowed))
        raise UserError(f"Choose a supported file type: {readable}.")
    return suffix


def require_office(name: str, data: bytes) -> str:
    suffix = require_extension(name, set(OOXML_MARKERS) | LEGACY_OFFICE)
    if suffix in OOXML_MARKERS:
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                entries = archive.infolist()
                if len(entries) > 10_000 or sum(item.file_size for item in entries) > 150 * 1024 * 1024:
                    raise UserError("This Office document expands beyond the safe processing limit.")
                names = {item.filename for item in entries}
                if "[Content_Types].xml" not in names or OOXML_MARKERS[suffix] not in names:
                    raise UserError("The Office document does not match its file extension.")
        except (zipfile.BadZipFile, OSError) as exc:
            raise UserError("The Office document is damaged or does not match its extension.") from exc
    elif not data.startswith(bytes.fromhex("D0CF11E0A1B11AE1")):
        raise UserError("The legacy Office document does not match its file extension.")
    return suffix


def get_one_file(form) -> tuple[str, bytes]:
    files = get_files(form)
    if len(files) != 1:
        raise UserError("This tool accepts exactly one file. Use Merge PDF to combine files.")
    return files[0]


IMAGE_FORMATS = {"JPEG", "PNG", "WEBP"}


def open_image(name: str, data: bytes) -> Image.Image:
    """Open an image by its real content (phones and chat apps often save PNG/WebP data as .jpg)."""
    try:
        image = Image.open(io.BytesIO(data))
        if image.format not in IMAGE_FORMATS:
            raise UserError(f"{name} must be a JPG, PNG or WebP image.")
        width, height = image.size
        if width * height > MAX_PIXELS:
            raise UserError(f"{name} exceeds the 80-megapixel image limit.")
        image.load()
        source_format = image.format
        try:
            from PIL import ImageOps
            image = ImageOps.exif_transpose(image) or image
        except Exception:
            pass
        image.info["pdfairy_format"] = source_format
        return image
    except UserError:
        raise
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError) as exc:
        raise UserError(f"{name} is damaged or too large.") from exc


def flatten_to_rgb(image: Image.Image) -> Image.Image:
    if image.mode == "RGB":
        return image
    if image.mode in ("RGBA", "LA", "P", "PA"):
        rgba = image.convert("RGBA")
        background = Image.new("RGB", rgba.size, "white")
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background
    return image.convert("RGB")


def images_to_pdf(items: list[tuple[str, bytes]]) -> bytes:
    """One page per image, fitted on A4 (orientation follows the image) at full resolution."""
    doc = fitz.open()
    try:
        for name, data in items:
            image = flatten_to_rgb(open_image(name, data))
            buffer = io.BytesIO()
            if image.info.get("pdfairy_format") == "PNG":
                image.save(buffer, "PNG", optimize=True)
            else:
                image.save(buffer, "JPEG", quality=92, subsampling=0)
            landscape = image.width > image.height
            page_w, page_h = (842, 595) if landscape else (595, 842)
            page = doc.new_page(width=page_w, height=page_h)
            margin = 24
            box = fitz.Rect(margin, margin, page_w - margin, page_h - margin)
            ratio = min(box.width / image.width, box.height / image.height)
            w, h = image.width * ratio, image.height * ratio
            x, y = (page_w - w) / 2, (page_h - h) / 2
            page.insert_image(fitz.Rect(x, y, x + w, y + h), stream=buffer.getvalue())
        return doc.tobytes(garbage=4, deflate=True)
    finally:
        doc.close()


def text_from_upload(name: str, data: bytes) -> str:
    """Decode a text upload. Handles UTF-8 (with/without BOM), UTF-16 with BOM and legacy Windows-1252 files."""
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return data.decode("utf-16")
        except UnicodeDecodeError as exc:
            raise UserError(f"{name} is not a readable text file.") from exc
    if b"\x00" in data[:65536]:
        raise UserError(f"{name} is not a plain-text file.")
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1", "replace")


def as_int(value: str, label: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise UserError(f"{label} must be a whole number.") from exc


def as_float(value: str, label: str) -> float:
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise UserError(f"{label} must be a number.") from exc


def require_pdf(name: str, data: bytes) -> None:
    require_extension(name, {".pdf"})
    if not data.startswith(b"%PDF-"):
        raise UserError(f"{name} is not a valid PDF file.")
    try:
        doc = fitz.open(stream=data, filetype="pdf")
        if doc.needs_pass:
            raise UserError(f"{name} is password protected. Unlock it before using this tool.")
        if doc.page_count > MAX_PAGES:
            raise UserError(f"{name} has more than the {MAX_PAGES}-page limit.")
        doc.close()
    except UserError:
        raise
    except Exception as exc:
        raise UserError(f"{name} is damaged or unsupported.") from exc


def require_raster_safe(page, scale: float) -> None:
    width = max(1, int(page.rect.width * scale))
    height = max(1, int(page.rect.height * scale))
    if width * height > MAX_PIXELS:
        raise UserError("A PDF page is too large to render safely.")


def cleanup_stale_tempdirs(max_age_seconds: int = 24 * 60 * 60) -> None:
    cutoff = time.time() - max_age_seconds
    for path in TEMP_ROOT.glob("pdfairy-office-*"):
        try:
            if path.is_dir() and path.stat().st_mtime < cutoff:
                shutil.rmtree(path)
        except OSError:
            pass


def terminate_process_tree(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10, check=False,
            )
        else:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        process.kill()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()


def terminate_active_processes() -> None:
    with ACTIVE_PROCESSES_LOCK:
        processes = list(ACTIVE_PROCESSES)
    for process in processes:
        terminate_process_tree(process)


def validate_generated_pdf(data: bytes) -> None:
    if not data or len(data) > MAX_OUTPUT or not data.startswith(b"%PDF-"):
        raise UserError("LibreOffice produced an invalid or oversized PDF.")
    try:
        document = fitz.open(stream=data, filetype="pdf")
        if document.needs_pass or not 1 <= document.page_count <= MAX_PAGES:
            raise UserError("LibreOffice produced an invalid or oversized PDF.")
        document.close()
    except UserError:
        raise
    except Exception as exc:
        raise UserError("LibreOffice produced an invalid PDF.") from exc


def convert_office_document(data: bytes, suffix: str) -> bytes:
    executable = office_executable() if OFFICE_ENABLED else None
    if not executable:
        raise UserError("Office conversion is unavailable on this server. PDF tools remain available.")
    if suffix not in OFFICE_SUFFIXES:
        raise UserError("Choose a supported Office document.")
    process = None
    try:
        with tempfile.TemporaryDirectory(prefix="pdfairy-office-", dir=TEMP_ROOT) as temp:
            work = Path(temp)
            input_dir, output_dir, profile_dir = work / "input", work / "output", work / "profile"
            input_dir.mkdir(); output_dir.mkdir(); profile_dir.mkdir()
            source = input_dir / f"input{suffix}"
            source.write_bytes(data)
            creationflags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
            try:
                process = subprocess.Popen(
                    [
                        executable, f"-env:UserInstallation={profile_dir.resolve().as_uri()}",
                        "--headless", "--nologo", "--nodefault", "--nolockcheck", "--norestore",
                        "--convert-to", "pdf", "--outdir", str(output_dir), str(source),
                    ],
                    cwd=str(work), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    shell=False, start_new_session=os.name != "nt", creationflags=creationflags,
                )
            except OSError as exc:
                raise UserError("Office conversion could not start.") from exc
            with ACTIVE_PROCESSES_LOCK:
                ACTIVE_PROCESSES.add(process)
            try:
                process.communicate(timeout=OFFICE_TIMEOUT)
            except subprocess.TimeoutExpired as exc:
                terminate_process_tree(process)
                raise UserError("Office conversion timed out. Try a smaller document.") from exc
            finally:
                with ACTIVE_PROCESSES_LOCK:
                    ACTIVE_PROCESSES.discard(process)
            if process.returncode:
                raise UserError("LibreOffice could not convert this document.")
            generated = [path for path in output_dir.iterdir() if path.is_file()]
            expected = output_dir / "input.pdf"
            if generated != [expected]:
                raise UserError("LibreOffice produced unexpected output.")
            content = expected.read_bytes()
            validate_generated_pdf(content)
            return content
    finally:
        if process is not None:
            with ACTIVE_PROCESSES_LOCK:
                ACTIVE_PROCESSES.discard(process)
            terminate_process_tree(process)


def parse_pages(spec: str, total: int) -> list[int]:
    if not spec.strip():
        raise UserError("Enter the pages to extract, such as 1, 3-5.")
    pages = []
    for token in spec.replace("–", "-").split(","):
        token = token.strip()
        if re.fullmatch(r"\d+", token):
            pages.append(int(token))
        elif re.fullmatch(r"\d+\s*-\s*\d+", token):
            a, b = map(int, re.split(r"\s*-\s*", token))
            if a > b:
                raise UserError(f"Invalid descending page range: {token}.")
            pages.extend(range(a, b + 1))
        else:
            raise UserError(f"Invalid page value: {token or '(blank)'}.")
    pages = list(dict.fromkeys(pages))
    if any(p < 1 or p > total for p in pages):
        raise UserError(f"Page numbers must be between 1 and {total}.")
    return [p - 1 for p in pages]


def add_page_numbers(data: bytes) -> bytes:
    doc = fitz.open(stream=data, filetype="pdf")
    for i, page in enumerate(doc):
        rect = page.rect
        page.insert_textbox(fitz.Rect(0, rect.height - 28, rect.width, rect.height - 8), str(i + 1), fontsize=9, align=1, color=(0.25, 0.2, 0.22))
    out = doc.tobytes(garbage=4, deflate=True)
    doc.close()
    return out


# (name, first/last code points of the script, font files to try)
SCRIPT_FONTS = [
    ("Latin", None, ["NotoSans-Regular.ttf", "DejaVuSans.ttf"]),
    ("Devanagari (Hindi, Marathi)", (0x0900, 0x097F), ["NotoSansDevanagari-Regular.ttf"]),
    ("Bengali", (0x0980, 0x09FF), ["NotoSansBengali-Regular.ttf"]),
    ("Gurmukhi (Punjabi)", (0x0A00, 0x0A7F), ["NotoSansGurmukhi-Regular.ttf"]),
    ("Gujarati", (0x0A80, 0x0AFF), ["NotoSansGujarati-Regular.ttf"]),
    ("Odia", (0x0B00, 0x0B7F), ["NotoSansOriya-Regular.ttf"]),
    ("Tamil", (0x0B80, 0x0BFF), ["NotoSansTamil-Regular.ttf"]),
    ("Telugu", (0x0C00, 0x0C7F), ["NotoSansTelugu-Regular.ttf"]),
    ("Kannada", (0x0C80, 0x0CFF), ["NotoSansKannada-Regular.ttf"]),
    ("Malayalam", (0x0D00, 0x0D7F), ["NotoSansMalayalam-Regular.ttf"]),
    ("Arabic", (0x0600, 0x06FF), ["NotoSansArabic-Regular.ttf"]),
    ("Hebrew", (0x0590, 0x05FF), ["NotoSansHebrew-Regular.ttf"]),
    ("Thai", (0x0E00, 0x0E7F), ["NotoSansThai-Regular.ttf"]),
]


def find_font(candidates: list[str]) -> tuple[Path, str] | None:
    for directory in FONT_DIRS:
        for filename in candidates:
            path = directory / filename
            if path.is_file():
                return directory, filename
    return None


def text_needs_embedded_fonts(text: str) -> bool:
    try:
        text.encode("cp1252")
        return False
    except UnicodeEncodeError:
        return True


def make_text_pdf(text: str) -> bytes:
    """Real text layout (wrapping, tabs, long words, multi-page) with embedded Unicode fonts when needed."""
    import html as html_lib

    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\t", "    ").replace("\x0c", "\n")
    text = "".join(ch for ch in text if ch == "\n" or ch >= " ")
    css, archives, families = "", [], []
    if text_needs_embedded_fonts(text):
        used, missing = set(), []
        for label, span, _ in SCRIPT_FONTS[1:]:
            if any(span[0] <= ord(ch) <= span[1] for ch in text):
                used.add(label)
        for index, (label, span, files) in enumerate(SCRIPT_FONTS):
            if label != "Latin" and label not in used:
                continue
            found = find_font(files)
            if not found:
                if label != "Latin":
                    missing.append(label.split(" (")[0])
                continue
            directory, filename = found
            family = f"pf{index}"
            css += f"@font-face{{font-family:{family};src:url({filename});}}\n"
            archives.append(directory); families.append(family)
        if missing:
            raise UserError(
                f"This text contains {', '.join(missing)} characters, but this server has no font for "
                "them yet. Convert it to PDF from a Word document, or ask the site owner to install the Noto fonts."
            )
        if not families:
            raise UserError("This text uses characters the server cannot draw. Remove unusual symbols and try again.")
    family_css = ",".join(families + ["sans-serif"])
    css += f"body{{font-family:{family_css};font-size:11pt;line-height:1.35;white-space:pre-wrap;word-wrap:break-word;}}"
    archive = fitz.Archive()
    for directory in dict.fromkeys(archives):
        archive.add(str(directory))
    body = f"<body>{html_lib.escape(text) or ' '}</body>"
    story = fitz.Story(html=body, user_css=css, archive=archive)
    writer_buffer = io.BytesIO()
    writer = fitz.DocumentWriter(writer_buffer)
    mediabox = fitz.paper_rect("a4")
    where = mediabox + (54, 54, -54, -54)
    pages, more = 0, True
    while more:
        pages += 1
        if pages > MAX_PAGES:
            writer.close()
            raise UserError(f"This text would become more than {MAX_PAGES} pages. Split it into smaller files.")
        device = writer.begin_page(mediabox)
        more, _ = story.place(where)
        story.draw(device)
        writer.end_page()
    writer.close()
    result = writer_buffer.getvalue()
    if families:
        try:  # embed only the glyphs that are used (needs fontTools); a 4 MB file becomes ~100 KB
            doc = fitz.open(stream=result, filetype="pdf")
            doc.subset_fonts()
            result = doc.tobytes(garbage=4, deflate=True)
            doc.close()
        except Exception:
            pass
    return result


def pdf_text_pages(doc) -> list[str]:
    """Selectable text per page; falls back to OCR for scanned pages when OCR is enabled and installed."""
    pages = []
    ocr = OCR_ENABLED and shutil.which("tesseract") is not None
    for page in doc:
        text = page.get_text()
        if not text.strip() and ocr:
            try:
                textpage = page.get_textpage_ocr(language=OCR_LANGS, dpi=200, full=True)
                text = page.get_text(textpage=textpage)
            except Exception:
                text = ""
        pages.append(text)
    return pages


NO_TEXT_MESSAGE = (
    "This PDF looks like a scan: it has no selectable text, so there is nothing to copy into a text or Word file. "
    "Use Convert → PNG/JPG pages, or run it through an OCR tool first."
)


def _clean_font(name: str) -> str:
    name = re.sub(r"^[A-Z]{6}\+", "", name or "")
    base = re.split(r"[-,]", name)[0]
    base = re.sub(r"(MT|PS|Regular|Bold|Italic)$", "", base).strip()
    aliases = {"Helvetica": "Arial", "Times": "Times New Roman", "TimesNewRoman": "Times New Roman", "Courier": "Courier New", "Symbol": "Symbol"}
    return aliases.get(base, base) or "Calibri"


def _overlap(a, b) -> float:
    """Share of the smaller rectangle that lies inside the other."""
    x0, y0, x1, y1 = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    if x1 <= x0 or y1 <= y0:
        return 0.0
    small = min((a[2] - a[0]) * (a[3] - a[1]), (b[2] - b[0]) * (b[3] - b[1])) or 1
    return (x1 - x0) * (y1 - y0) / small


def pdf_to_docx(doc) -> bytes:
    """Layout-aware PDF -> Word: real tables, diagrams/lines kept as images, columns kept side by side."""
    from docx import Document
    from docx.enum.section import WD_SECTION
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml.ns import qn
    from docx.shared import Pt, RGBColor

    if not any(page.get_text().strip() for page in doc):
        return pdf_to_docx_simple(doc)  # scans: OCR path or the friendly "scan" message
    document = Document()
    started = time.monotonic()
    for page_index, page in enumerate(doc):
        light = len(doc) > 150 or time.monotonic() - started > 35  # long files / slow servers: skip the costly table + diagram detection
        pw, ph = page.rect.width, page.rect.height
        section = document.sections[0] if page_index == 0 else document.add_section(WD_SECTION.NEW_PAGE)
        section.page_width, section.page_height = Pt(pw), Pt(ph)
        section.left_margin = section.right_margin = section.top_margin = section.bottom_margin = Pt(36)
        content_w = pw - 72
        items = []
        tables = []
        try:
            tables = [] if light else [t for t in page.find_tables().tables if t.row_count >= 2 and t.col_count >= 2]
        except Exception:
            tables = []
        for t in tables:
            items.append({"kind": "table", "bbox": tuple(t.bbox), "rows": t.extract()})
        regions = [i["bbox"] for i in items]
        try:
            clusters = [] if light else [tuple(r) for r in page.cluster_drawings() if r.width > 1 or r.height > 1]
        except Exception:
            clusters = []
        clusters = [c for c in clusters if not any(_overlap(c, r) > .6 for r in regions) and (c[2] - c[0]) * (c[3] - c[1]) < pw * ph * .92]
        if len(clusters) > 40:
            clusters = [(min(c[0] for c in clusters), min(c[1] for c in clusters), max(c[2] for c in clusters), max(c[3] for c in clusters))]
        for c in clusters:
            pad = 2
            rect = fitz.Rect(c[0] - pad, c[1] - pad, c[2] + pad, c[3] + pad) & page.rect
            try:
                png = page.get_pixmap(clip=rect, dpi=170).tobytes("png")
                items.append({"kind": "graphic", "bbox": tuple(rect), "png": png})
            except Exception:
                continue
        regions += [i["bbox"] for i in items if i["kind"] == "graphic"]
        try:  # hairline rules (zero-thickness lines are skipped by cluster_drawings)
            rules = 0
            for drawing in ([] if light else page.get_drawings()):
                r = drawing["rect"]
                if ((r.height <= 1.5 and r.width > 20) or (r.width <= 1.5 and r.height > 20)) and rules < 60:
                    padded = fitz.Rect(r.x0 - 1.5, r.y0 - 1.5, r.x1 + 1.5, r.y1 + 1.5) & page.rect
                    if not any(_overlap(tuple(padded), x) > .6 for x in regions):
                        items.append({"kind": "graphic", "bbox": tuple(padded), "png": page.get_pixmap(clip=padded, dpi=170).tobytes("png")}); rules += 1
        except Exception:
            pass
        for block in page.get_text("dict")["blocks"]:
            bb = tuple(block["bbox"])
            if block.get("type") == 1:
                if not any(_overlap(bb, r) > .6 for r in regions) and block.get("image"):
                    items.append({"kind": "image", "bbox": bb, "png": block["image"]})
            elif block.get("type") == 0 and block.get("lines") and not any(_overlap(bb, r) > .6 for r in regions):
                if any(sp["text"].strip() for ln in block["lines"] for sp in ln["spans"]):
                    items.append({"kind": "text", "bbox": bb, "block": block})
        items.sort(key=lambda i: (i["bbox"][1], i["bbox"][0]))
        bands = []
        for it in items:
            if bands:
                b0, b1 = bands[-1]["y0"], bands[-1]["y1"]
                ov = min(b1, it["bbox"][3]) - max(b0, it["bbox"][1])
                if ov > .4 * min(b1 - b0, it["bbox"][3] - it["bbox"][1]) and it["kind"] != "table" and not any(x["kind"] == "table" for x in bands[-1]["items"]):
                    bands[-1]["items"].append(it); bands[-1]["y1"] = max(b1, it["bbox"][3]); continue
            bands.append({"y0": it["bbox"][1], "y1": it["bbox"][3], "items": [it]})

        def emit(container, it, space_before=0):
            if it["kind"] == "table":
                rows = it["rows"]; cols = max(len(r) for r in rows)
                table = container.add_table(rows=len(rows), cols=cols); table.style = "Table Grid"
                for ri, row in enumerate(rows):
                    for ci in range(cols):
                        cell = table.cell(ri, ci); text = (row[ci] if ci < len(row) else "") or ""
                        cell.text = ""
                        run = cell.paragraphs[0].add_run(text.replace("\n", " ").strip()); run.font.size = Pt(9.5)
                        if ri == 0: run.bold = True
                if container is not document: container.add_paragraph()
                return
            para = container.add_paragraph(); fmt = para.paragraph_format
            fmt.space_before = Pt(max(0, min(space_before, 36))); fmt.space_after = Pt(0)
            if it["kind"] in ("graphic", "image"):
                try:
                    width = min(it["bbox"][2] - it["bbox"][0], content_w)
                    para.add_run().add_picture(io.BytesIO(it["png"]), width=Pt(max(width, 8)))
                except Exception:
                    pass
                return
            block = it["block"]; lines = []
            for ln in sorted(block["lines"], key=lambda l: (round(l["bbox"][1]), l["bbox"][0])):
                if lines and min(lines[-1]["bbox"][3], ln["bbox"][3]) - max(lines[-1]["bbox"][1], ln["bbox"][1]) > .5 * min(lines[-1]["bbox"][3] - lines[-1]["bbox"][1], ln["bbox"][3] - ln["bbox"][1]):
                    lines[-1] = {"spans": lines[-1]["spans"] + ln["spans"], "bbox": (min(lines[-1]["bbox"][0], ln["bbox"][0]), min(lines[-1]["bbox"][1], ln["bbox"][1]), max(lines[-1]["bbox"][2], ln["bbox"][2]), max(lines[-1]["bbox"][3], ln["bbox"][3]))}
                else:
                    lines.append({"spans": list(ln["spans"]), "bbox": tuple(ln["bbox"])})
            widths = [ln["bbox"][2] - ln["bbox"][0] for ln in lines]; longest = max(widths) or 1
            centre = (it["bbox"][0] + it["bbox"][2]) / 2
            if abs(centre - pw / 2) < 14 and (it["bbox"][2] - it["bbox"][0]) < content_w * .85:
                para.alignment = WD_ALIGN_PARAGRAPH.CENTER
            elif it["bbox"][0] > pw * .5 and abs(it["bbox"][2] - (pw - 36)) < 10:
                para.alignment = WD_ALIGN_PARAGRAPH.RIGHT
            fmt.line_spacing = 1.0
            in_cell = container is not document
            if para.alignment is None and not in_cell and it["bbox"][0] - 36 > 6:
                fmt.left_indent = Pt(min(it["bbox"][0] - 36, content_w * .6))
            left_ref = 36 if not in_cell else it["bbox"][0]
            for li, line in enumerate(lines):
                prev_x1 = None
                for sp in line["spans"]:
                    if not sp["text"]:
                        continue
                    if prev_x1 is not None and sp["bbox"][0] - prev_x1 > max(sp["size"] * 1.6, 12):
                        fmt.tab_stops.add_tab_stop(Pt(max(1, sp["bbox"][0] - left_ref)))
                        para.add_run("\t")
                    prev_x1 = sp["bbox"][2]
                    run = para.add_run(sp["text"])
                    run.font.name = _clean_font(sp["font"]); run._element.rPr.rFonts.set(qn("w:eastAsia"), run.font.name)
                    run.font.size = Pt(max(5, min(sp["size"], 96)))
                    run.bold = bool(sp["flags"] & 16) or "bold" in sp["font"].lower()
                    run.italic = bool(sp["flags"] & 2) or "italic" in sp["font"].lower()
                    if sp["color"]: run.font.color.rgb = RGBColor((sp["color"] >> 16) & 255, (sp["color"] >> 8) & 255, sp["color"] & 255)
                if li < len(lines) - 1:
                    text = "".join(sp["text"] for sp in line["spans"]).rstrip()
                    if widths[li] < longest * .82 or text.endswith((":", ".")) and widths[li] < longest * .95:
                        para.add_run().add_break()
                    elif text.endswith("-"):
                        pass
                    else:
                        para.add_run(" ")
        prev_bottom = 36
        for band in bands:
            cols = []
            for it in sorted(band["items"], key=lambda i: (i["bbox"][0], i["bbox"][1])):
                for col in cols:
                    if _overlap((col["x0"], 0, col["x1"], 1), (it["bbox"][0], 0, it["bbox"][2], 1)) > .5:
                        col["items"].append(it); col["x0"] = min(col["x0"], it["bbox"][0]); col["x1"] = max(col["x1"], it["bbox"][2]); break
                else:
                    cols.append({"x0": it["bbox"][0], "x1": it["bbox"][2], "items": [it]})
            cols.sort(key=lambda c: c["x0"])
            gap = band["y0"] - prev_bottom
            prev_bottom = band["y1"]
            if len(cols) == 1:
                last = None
                for it in sorted(cols[0]["items"], key=lambda i: i["bbox"][1]):
                    emit(document, it, (it["bbox"][1] - last) if last is not None else gap)
                    last = it["bbox"][3]
                continue
            table = document.add_table(rows=1, cols=len(cols)); table.autofit = False
            for ci, col in enumerate(cols):
                right = cols[ci + 1]["x0"] if ci + 1 < len(cols) else col["x1"]
                cell = table.rows[0].cells[ci]; cell.width = Pt(max(20, right - col["x0"]))
                last = None
                for it in sorted(col["items"], key=lambda i: i["bbox"][1]):
                    emit(cell, it, (it["bbox"][1] - last) if last is not None else 0)
                    last = it["bbox"][3]
                first = cell.paragraphs[0]
                if len(cell.paragraphs) > 1 and not first.text and not first.runs:
                    first._element.getparent().remove(first._element)
            document.add_paragraph().paragraph_format.space_after = Pt(0)
    out = io.BytesIO(); document.save(out)
    return out.getvalue()


def pdf_to_docx_simple(doc) -> bytes:
    """Keep paragraphs, headings, bold/italic, images and page breaks instead of one paragraph per line."""
    from docx import Document
    from docx.shared import Inches, Pt

    document = Document()
    sizes = []
    layout = []
    for page in doc:
        data = page.get_text("dict", flags=fitz.TEXT_PRESERVE_IMAGES | fitz.TEXT_PRESERVE_LIGATURES)
        layout.append((page, data))
        for block in data["blocks"]:
            if block.get("type") == 0:
                for line in block["lines"]:
                    for span in line["spans"]:
                        if span["text"].strip():
                            sizes.extend([round(span["size"])] * max(1, len(span["text"])))
    sizes.sort()
    body_size = sizes[len(sizes) // 2] if sizes else 11
    has_text = bool(sizes)
    ocr_pages = pdf_text_pages(doc) if not has_text else None
    if not has_text and not any(t.strip() for t in ocr_pages or []):
        raise UserError(NO_TEXT_MESSAGE)
    if not has_text:  # OCR path: plain paragraphs
        for i, text in enumerate(ocr_pages):
            if i:
                document.add_page_break()
            for para in re.split(r"\n\s*\n", text):
                if para.strip():
                    document.add_paragraph(" ".join(para.split()))
        out = io.BytesIO(); document.save(out); return out.getvalue()
    for index, (page, data) in enumerate(layout):
        if index:
            document.add_page_break()
        for block in sorted(data["blocks"], key=lambda b: (round(b["bbox"][1] / 4), b["bbox"][0])):
            if block.get("type") == 1:
                try:
                    width = min(6.2, max(0.6, (block["bbox"][2] - block["bbox"][0]) / 72))
                    document.add_picture(io.BytesIO(block["image"]), width=Inches(width))
                except Exception:
                    pass
                continue
            if block.get("type") != 0 or not block.get("lines"):
                continue
            block_sizes = [s["size"] for l in block["lines"] for s in l["spans"] if s["text"].strip()]
            if not block_sizes:
                continue
            biggest = max(block_sizes)
            bold_block = all(bool(s["flags"] & 16) for l in block["lines"] for s in l["spans"] if s["text"].strip())
            plain = " ".join("".join(s["text"] for s in l["spans"]).strip() for l in block["lines"]).strip()
            if not plain:
                continue
            if biggest >= body_size * 1.5 and len(plain) < 140:
                paragraph = document.add_heading(plain, level=1)
                continue
            if biggest >= body_size * 1.2 and len(plain) < 140:
                paragraph = document.add_heading(plain, level=2)
                continue
            if bold_block and len(plain) < 100:
                paragraph = document.add_paragraph(); run = paragraph.add_run(plain); run.bold = True
                continue
            paragraph = document.add_paragraph()
            for line_index, line in enumerate(block["lines"]):
                for span in line["spans"]:
                    value = span["text"]
                    if not value:
                        continue
                    run = paragraph.add_run(value)
                    run.bold = bool(span["flags"] & 16)
                    run.italic = bool(span["flags"] & 2)
                    run.font.size = Pt(max(6, min(span["size"], 36)))
                paragraph.add_run(" " if line_index < len(block["lines"]) - 1 else "")
    out = io.BytesIO()
    document.save(out)
    return out.getvalue()


def render_archive(data: bytes, fmt: str, stem: str) -> tuple[bytes, str, str]:
    doc = fitz.open(stream=data, filetype="pdf")
    outputs = []
    output_size = 0
    for i, page in enumerate(doc):
        require_raster_safe(page, 1.7)
        pix = page.get_pixmap(matrix=fitz.Matrix(1.7, 1.7), alpha=False)
        img = pix.tobytes("png" if fmt == "png" else "jpeg", jpg_quality=90)
        output_size += len(img)
        if output_size > MAX_OUTPUT:
            doc.close()
            raise UserError("The rendered pages exceed the output limit. Try a smaller PDF.")
        outputs.append((f"{stem}-page-{i+1}.{fmt}", img))
    doc.close()
    if len(outputs) == 1:
        return outputs[0][1], outputs[0][0], f"image/{'jpeg' if fmt == 'jpg' else 'png'}"
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, content in outputs:
            zf.writestr(name, content)
    return out.getvalue(), f"{stem}-pages.zip", "application/zip"


def flatten_pdf(data: bytes, quality: int, scale: float) -> bytes:
    source = fitz.open(stream=data, filetype="pdf")
    target = fitz.open()
    image_bytes = 0
    for page in source:
        require_raster_safe(page, scale)
        pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
        image = pix.tobytes("jpeg", jpg_quality=quality)
        image_bytes += len(image)
        if image_bytes > MAX_OUTPUT:
            source.close(); target.close()
            raise UserError("The compressed output exceeds the output limit.")
        new = target.new_page(width=page.rect.width, height=page.rect.height)
        new.insert_image(new.rect, stream=image)
    out = target.tobytes(garbage=4, deflate=True)
    source.close(); target.close()
    return out


def finalize_pdf(doc) -> bytes:
    """Smallest safe output: subset fonts, drop metadata/thumbnails, object streams. Never touches links, forms or text."""
    try:
        try: doc.subset_fonts()
        except Exception: pass
        try:
            doc.scrub(attached_files=False, clean_pages=False, embedded_files=False, hidden_text=False, javascript=False, metadata=True,
                      redactions=False, remove_links=False, reset_fields=False, reset_responses=False, thumbnails=True, xml_metadata=True)
        except Exception: pass
        return doc.tobytes(garbage=4, deflate=True, deflate_images=True, deflate_fonts=True, clean=True, use_objstms=1)
    except Exception:
        return doc.tobytes(garbage=4, deflate=True, clean=True)


def recompress_images(data: bytes, quality: int, dpi: int) -> bytes:
    """Shrink embedded images only; text stays real, selectable text."""
    doc = fitz.open(stream=data, filetype="pdf")
    try:
        if hasattr(doc, "rewrite_images"):
            if dpi:
                doc.rewrite_images(dpi_threshold=dpi + 30, dpi_target=dpi, quality=quality)
            else:  # keep pixel dimensions, only lower JPEG quality
                doc.rewrite_images(quality=quality)
        return finalize_pdf(doc)
    finally:
        doc.close()


class Handler(SimpleHTTPRequestHandler):
    server_version = "PDFairy/2.0"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    work_slots = threading.BoundedSemaphore(MAX_CONCURRENT)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def setup(self):
        super().setup()
        self.connection.settimeout(REQUEST_TIMEOUT)

    def send_response(self, code, message=None):
        self._response_status = code
        super().send_response(code, message)

    def _secure_request(self) -> bool:
        if callable(getattr(self.connection, "cipher", None)):
            return True
        trusted_peer = self.client_address[0] in TRUSTED_PROXIES
        trusted_render_edge = (
            RENDER_PROXY_MODE
            and IS_RENDER_WEB
            and bool(self.headers.get("CF-Ray"))
            and bool(self.headers.get("CF-Connecting-IP"))
        )
        if trusted_peer or trusted_render_edge:
            return self.headers.get("X-Forwarded-Proto", "").split(",", 1)[0].strip().lower() == "https"
        return False

    def end_headers(self):
        if self.close_connection:
            self.send_header("Connection", "close")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' data: blob:; style-src 'self'; script-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
        if ENVIRONMENT in {"production", "staging"} and self._secure_request():
            self.send_header("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        request_id = getattr(self, "_request_id", None)
        if request_id:
            self.send_header("X-Request-ID", request_id)
        if not any(header.lower().startswith(b"cache-control:") for header in getattr(self, "_headers_buffer", [])):
            path = urlparse(self.path).path
            cache = "no-cache" if path.endswith((".html", ".txt", ".xml")) else "public, max-age=86400"
            self.send_header("Cache-Control", cache)
        super().end_headers()

    def do_GET(self):
        path = unquote(urlparse(self.path).path)
        if path in {"/health", "/api/health"}:
            return self.send_json({
                "status": "ok", "version": VERSION, "environment": ENVIRONMENT,
                "office_enabled": OFFICE_ENABLED, "office_available": office_available(),
                "ocr_available": OCR_ENABLED and shutil.which("tesseract") is not None,
            })
        if path in {"/", "/index.html"}:
            return self.send_index(head_only=False)
        if path == "/robots.txt":
            return self.send_robots(head_only=False)
        if path == "/sitemap.xml":
            return self.send_sitemap(head_only=False)
        if path not in STATIC_FILES:
            return self.send_json({"error": "Not found."}, 404)
        self.path = "/" + STATIC_FILES[path]
        return super().do_GET()

    def do_HEAD(self):
        path = unquote(urlparse(self.path).path)
        if path in {"/health", "/api/health"}:
            return self.send_json({}, head_only=True)
        if path in {"/", "/index.html"}:
            return self.send_index(head_only=True)
        if path == "/robots.txt":
            return self.send_robots(head_only=True)
        if path == "/sitemap.xml":
            return self.send_sitemap(head_only=True)
        if path not in STATIC_FILES:
            return self.send_json({"error": "Not found."}, 404, head_only=True)
        self.path = "/" + STATIC_FILES[path]
        return super().do_HEAD()

    def send_text(self, data: bytes, mime: str, status=200, head_only=False):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        if not head_only:
            self.wfile.write(data)

    def send_index(self, head_only=False):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        if PUBLIC_URL:
            metadata = (
                f'<link rel="canonical" href="{PUBLIC_URL}/">\n'
                f'  <meta property="og:url" content="{PUBLIC_URL}/">\n'
                f'  <meta property="og:image" content="{PUBLIC_URL}/pdfairy-fairy-logo.png">\n'
                f'  <meta name="twitter:card" content="summary_large_image">\n'
                f'  <meta name="twitter:image" content="{PUBLIC_URL}/pdfairy-fairy-logo.png">\n  '
            )
            html = html.replace("</head>", metadata + "</head>")
        self.send_text(html.encode("utf-8"), "text/html; charset=utf-8", head_only=head_only)

    def send_robots(self, head_only=False):
        text = (ROOT / "robots.txt").read_text(encoding="utf-8").rstrip() + "\n"
        if PUBLIC_URL:
            text += f"Sitemap: {PUBLIC_URL}/sitemap.xml\n"
        self.send_text(text.encode("utf-8"), "text/plain; charset=utf-8", head_only=head_only)

    def send_sitemap(self, head_only=False):
        if not PUBLIC_URL:
            return self.send_json({"error": "Sitemap is unavailable until PDFAIRY_PUBLIC_URL is configured."}, 404, head_only)
        pages = ["/", "/privacy.html", "/terms.html"]
        urls = "".join(f"<url><loc>{xml_escape(PUBLIC_URL + page)}</loc></url>" for page in pages)
        content = f'<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{urls}</urlset>'
        self.send_text(content.encode("utf-8"), "application/xml; charset=utf-8", head_only=head_only)

    def do_OPTIONS(self):
        self.close_connection = True
        self.send_json({"error": "Cross-origin requests are not enabled."}, 405)

    def _method_not_allowed(self):
        self.close_connection = True
        self.send_json({"error": "This HTTP method is not supported."}, 405)

    do_PUT = _method_not_allowed
    do_DELETE = _method_not_allowed
    do_PATCH = _method_not_allowed

    def _origin_allowed(self) -> bool:
        origin = self.headers.get("Origin")
        if not origin:
            return True
        configured = {value.strip().rstrip("/") for value in os.getenv("PDFAIRY_ALLOWED_ORIGINS", "").split(",") if value.strip()}
        if PUBLIC_URL:
            configured.add(PUBLIC_URL)
        host = self.headers.get("Host", "")
        local = {f"http://{host}", f"https://{host}"} if host else set()
        return origin.rstrip("/") in configured | local

    def do_POST(self):
        started = time.monotonic()
        body_consumed = False
        self._request_id = uuid.uuid4().hex
        self._response_status = 500
        file_count = total_bytes = 0
        error_category = "none"
        if not self.work_slots.acquire(blocking=False):
            self.close_connection = True
            self.send_json({"error": "PDFairy is busy. Wait a moment and try again."}, 503)
            log_event("request", request_id=self._request_id, endpoint=urlparse(self.path).path, status=503,
                      duration_ms=round((time.monotonic() - started) * 1000), file_count=0,
                      aggregate_bytes=0, error_category="capacity")
            return
        try:
            if not self._origin_allowed():
                return self.send_json({"error": "This upload must come from the PDFairy page."}, 403)
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError as exc:
                raise UserError("The request size is invalid.") from exc
            if length <= 0 or length > MAX_BODY:
                raise UserError(f"Request is empty or exceeds the {MAX_BODY // 1024 // 1024} MB total limit.")
            content_type = self.headers.get("Content-Type", "")
            if "multipart/form-data" not in content_type:
                raise UserError("Expected a multipart file upload.")
            body = self.rfile.read(length)
            body_consumed = True
            form = parse_multipart(content_type, body)
            del body  # parts were sliced out; release the raw request body before processing
            uploads = form.get("files", [])
            uploads = uploads if isinstance(uploads, list) else [uploads]
            file_count = sum(isinstance(item, Upload) for item in uploads)
            total_bytes = sum(len(item.file.getbuffer()) for item in uploads if isinstance(item, Upload))
            routes = {
                "/api/convert": self.convert,
                "/api/compress": self.compress,
                "/api/merge": self.merge,
                "/api/split": self.split,
                "/api/sign": self.sign,
                "/api/render": self.render_pdf,
                "/api/edit": self.edit_pdf,
            }
            path = urlparse(self.path).path
            if path not in routes:
                return self.send_json({"error": "Unknown API route."}, 404)
            routes[path](form)
        except UserError as exc:
            error_category = "validation"
            self.send_json({"error": str(exc)}, 400)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            error_category = "client_disconnect"
        except Exception as exc:
            error_category = "processing"
            # Operational detail only (exception class + code location); never file content or names.
            frame = traceback.extract_tb(exc.__traceback__)[-1] if exc.__traceback__ else None
            where = f"{frame.name}:{frame.lineno}" if frame else "unknown"
            logging.getLogger("pdfairy").error("processing error ref=%s endpoint=%s type=%s at=%s",
                                               self._request_id[:8], urlparse(self.path).path, type(exc).__name__, where)
            self.send_json({"error": f"PDFairy hit an unexpected problem with this file (reference {self._request_id[:8]}). "
                                     "Try another copy of the file or a different output format; if it keeps happening, send this reference to the site owner."}, 422)
        finally:
            if not body_consumed:
                self.close_connection = True
            self.work_slots.release()
            log_event(
                "request", request_id=self._request_id, endpoint=urlparse(self.path).path,
                status=self._response_status, duration_ms=round((time.monotonic() - started) * 1000),
                file_count=file_count, aggregate_bytes=total_bytes, error_category=error_category,
            )

    def field(self, form, name, default=""):
        return form.getfirst(name, default)

    def convert(self, form):
        files = get_files(form)
        fmt = self.field(form, "format").lower()
        image_suffixes = {".jpg", ".jpeg", ".png", ".webp"}
        if len(files) > 1:
            if fmt != "pdf" or any(Path(n).suffix.lower() not in image_suffixes for n, _ in files):
                raise UserError("Several files can only be combined when they are all images being converted to one PDF.")
            return self.send_file(images_to_pdf(files), "images-pdfairy.pdf", "application/pdf")
        name, data = files[0]
        suffix, stem = Path(name).suffix.lower(), safe_stem(name)
        if suffix in image_suffixes and fmt == "pdf":
            return self.send_file(images_to_pdf([(name, data)]), f"{stem}-pdfairy.pdf", "application/pdf")
        if suffix == ".txt" and fmt == "pdf":
            return self.send_file(make_text_pdf(text_from_upload(name, data)), f"{stem}-pdfairy.pdf", "application/pdf")
        if suffix == ".pdf":
            require_pdf(name, data)
            doc = fitz.open(stream=data, filetype="pdf")
            if fmt == "txt":
                try:
                    pages = pdf_text_pages(doc)
                finally:
                    doc.close()
                if not any(page.strip() for page in pages):
                    raise UserError(NO_TEXT_MESSAGE)
                return self.send_file("\n\n".join(pages).encode("utf-8"), f"{stem}-pdfairy.txt", "text/plain; charset=utf-8")
            if fmt == "docx":
                try:
                    try:
                        content = pdf_to_docx(doc)
                    except UserError:
                        raise
                    except Exception:  # never fail a conversion because of one odd page: fall back to the simple converter
                        content = pdf_to_docx_simple(doc)
                finally:
                    doc.close()
                return self.send_file(content, f"{stem}-pdfairy.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
            if fmt in {"png", "jpg"}:
                doc.close(); content, out_name, mime = render_archive(data, fmt, f"{stem}-pdfairy")
                return self.send_file(content, out_name, mime)
            doc.close()
        if suffix in {".doc", ".docx", ".ppt", ".pptx", ".xls", ".xlsx"} and fmt == "pdf":
            require_office(name, data)
            return self.send_file(convert_office_document(data, suffix), f"{stem}-pdfairy.pdf", "application/pdf")
        raise UserError("That input and output format combination is not supported.")

    def compress(self, form):
        name, data = get_one_file(form); require_pdf(name, data)
        target_raw = self.field(form, "target_bytes")
        target = as_int(target_raw, "Target size") if target_raw else None
        if target is not None and target <= 0: raise UserError("Target size must be greater than zero.")
        quality = as_float(self.field(form, "quality", ".65"), "Compression level")
        if not .1 <= quality <= 1:
            raise UserError("Compression level must be between 0.1 and 1.")
        preserve = self.field(form, "preserve", "true") == "true"
        note = ""
        doc = fitz.open(stream=data, filetype="pdf"); optimized = finalize_pdf(doc); doc.close()
        # (JPEG quality, target dpi) from gentle to strong. Text is never rasterised on these steps.
        level = (85, 200) if quality >= .8 else (68, 150) if quality >= .6 else (50, 110)
        steps = [level] + [s for s in [(85, 200), (70, 150), (55, 120), (45, 96), (35, 72)] if s[1] < level[1] or s[0] < level[0]]
        def shrink(q, dpi):
            return recompress_images(data, q, 0 if preserve else dpi)
        if target:
            if len(data) <= target: out = data
            elif len(optimized) <= target: out = optimized
            else:
                out = None
                for q, dpi in steps:
                    candidate = shrink(q, dpi)
                    if len(candidate) <= target:
                        out = candidate; break
                if out is None and not preserve:
                    for scale, q in [(1.2, 60), (.95, 45), (.75, 35), (.55, 28)]:
                        candidate = flatten_pdf(data, q, scale)
                        if len(candidate) <= target:
                            out = candidate; note = "To reach this size every page was turned into an image, so text can no longer be selected."; break
                if out is None:
                    raise UserError("That target is too small for this PDF without turning pages into pictures. Choose a larger target" + (" or turn off dimension protection." if preserve else "."))
        else:
            q, dpi = level
            out = min([optimized, shrink(q, dpi)], key=len)
        if not target and len(out) >= len(data): out = data
        return self.send_file(out, f"{safe_stem(name)}-compressed.pdf", "application/pdf", note=note)

    def merge(self, form):
        files = get_files(form)
        if len(files) < 2: raise UserError("Choose at least two PDFs to merge.")
        out, toc = fitz.open(), []
        try:
            for name, data in files:
                require_pdf(name, data)
                src = fitz.open(stream=data, filetype="pdf")
                if src.needs_pass and not src.authenticate(""):
                    raise UserError(f"{name} is password protected. Remove the password first.")
                start = len(out)
                out.insert_pdf(src, links=True, annots=True)  # keeps links, forms, annotations and bookmarks
                toc.append([1, safe_stem(name), start + 1])
                toc += [[min(lvl + 1, 6), title, max(1, pg + start)] for lvl, title, pg in src.get_toc(simple=True) if pg > 0]
                src.close()
            try: out.set_toc(toc)
            except Exception: pass
            content = out.tobytes(garbage=3, deflate=True)
        finally:
            out.close()
        if self.field(form, "page_numbers") == "true": content = add_page_numbers(content)
        return self.send_file(content, "pdfairy-merged.pdf", "application/pdf")

    def split(self, form):
        name, data = get_one_file(form); require_pdf(name, data); stem = safe_stem(name)
        src = fitz.open(stream=data, filetype="pdf")
        try:
            if src.needs_pass and not src.authenticate(""):
                raise UserError("This PDF is password protected. Remove the password first.")
            if self.field(form, "mode") == "every":
                out = io.BytesIO()
                with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
                    for i in range(len(src)):
                        one = fitz.open(); one.insert_pdf(src, from_page=i, to_page=i); zf.writestr(f"{stem}-page-{i+1}.pdf", one.tobytes(garbage=3, deflate=True)); one.close()
                return self.send_file(out.getvalue(), f"{stem}-split.zip", "application/zip")
            pages = parse_pages(self.field(form, "pages"), len(src)); part = fitz.open()
            for p in pages: part.insert_pdf(src, from_page=p, to_page=p)
            content = part.tobytes(garbage=3, deflate=True); part.close()
            return self.send_file(content, f"{stem}-pages.pdf", "application/pdf")
        finally:
            src.close()

    def sign(self, form):
        name, data = get_one_file(form); require_pdf(name, data); signature = self.field(form, "signature").strip()[:80]
        if not signature: raise UserError("Type your signature first.")
        if not signature.isascii(): raise UserError("Typed signatures currently support Latin characters only. Use a Latin-script signature.")
        doc = fitz.open(stream=data, filetype="pdf"); page_no = as_int(self.field(form, "page", "1"), "Page number") - 1
        if page_no < 0 or page_no >= doc.page_count: raise UserError(f"Page number must be between 1 and {doc.page_count}.")
        page = doc[page_no]; pos = self.field(form, "position", "bottom-right")
        if pos not in {"bottom-right", "bottom-left", "top-right", "top-left"}: raise UserError("Choose a valid signature position.")
        right = pos.endswith("right"); bottom = pos.startswith("bottom")
        x = page.rect.width - 190 if right else 45; y = page.rect.height - 55 if bottom else 65
        if fitz.get_text_length(signature, fontname="tiro", fontsize=22) > 175: raise UserError("This signature is too long to fit. Use 20 characters or fewer.")
        page.insert_text((x, y), signature, fontsize=22, fontname="Times-Italic", color=(.35, .12, .22))
        out = doc.tobytes(garbage=4, deflate=True); doc.close()
        return self.send_file(out, f"{safe_stem(name)}-signed.pdf", "application/pdf")

    def render_pdf(self, form):
        name, data = get_one_file(form); require_pdf(name, data); doc = fitz.open(stream=data, filetype="pdf")
        preview = self.field(form, "preview") == "true"
        matrix = fitz.Matrix(.65, .65) if preview else fitz.Matrix(1.1, 1.1)
        pages = []
        encoded_size = 0
        for page in doc:
            require_raster_safe(page, .65 if preview else 1.1)
            pix = page.get_pixmap(matrix=matrix, alpha=False)
            encoded = base64.b64encode(pix.tobytes("jpeg", jpg_quality=68 if preview else 78)).decode("ascii")
            encoded_size += len(encoded)
            if encoded_size > MAX_OUTPUT:
                doc.close()
                raise UserError("The rendered preview exceeds the output limit. Try a smaller PDF.")
            pages.append({"width": pix.width, "height": pix.height, "image": f"data:image/jpeg;base64,{encoded}"})
        doc.close(); self.send_json({"pages": pages})

    def edit_pdf(self, form):
        name, data = get_one_file(form); require_pdf(name, data)
        try: operations = json.loads(self.field(form, "operations", "[]"))
        except json.JSONDecodeError as exc: raise UserError("The edit data is invalid.") from exc
        if not isinstance(operations, list) or len(operations) > 500: raise UserError("Too many or invalid edits.")
        doc = fitz.open(stream=data, filetype="pdf")
        for op in operations:
            try:
                if not isinstance(op, dict) or op.get("type") not in {"text", "sign", "redact"}: raise UserError("Each edit must be text, sign or redact.")
                page_no = as_int(op["page"], "Edit page")
                if page_no < 0 or page_no >= doc.page_count: raise UserError("Edit page is outside this PDF.")
                page = doc[page_no]; typ = op["type"]
                x = float(op["x"]); y = float(op["y"])
                if not (0 <= x <= 1 and 0 <= y <= 1): raise UserError("Edit coordinates must be inside the page.")
                if typ in {"text", "sign"}:
                    text = str(op.get("text", "")).strip()
                    if not text: raise UserError("Text edits cannot be empty.")
                    if not text.isascii(): raise UserError("Typed editor text currently supports Latin characters only.")
                if typ == "redact":
                    w = float(op["w"]); h = float(op["h"])
                    if not (.002 <= w <= 1-x and .002 <= h <= 1-y): raise UserError("Redaction must stay inside the page.")
                    page.add_redact_annot(fitz.Rect(x*page.rect.width, y*page.rect.height, (x+w)*page.rect.width, (y+h)*page.rect.height), fill=(0,0,0))
            except (KeyError, ValueError, TypeError, IndexError) as exc: raise UserError("One of the edits is invalid.") from exc
        for page in doc: page.apply_redactions()
        for op in operations:
            if op.get("type") in {"text", "sign"}:
                page = doc[int(op["page"])]; x=float(op["x"])*page.rect.width; y=float(op["y"])*page.rect.height + (18 if op["type"]=="sign" else 12)*0.92
                text = str(op.get("text", ""))[:500]
                page.insert_text((x,y),text,fontsize=18 if op["type"]=="sign" else 12,fontname="Times-Italic" if op["type"]=="sign" else "helv",color=(.25,.08,.16) if op["type"]=="sign" else (0,0,0))
        out = doc.tobytes(garbage=4, deflate=True, clean=True); doc.close()
        return self.send_file(out, f"{safe_stem(name)}-edited.pdf", "application/pdf")

    def send_json(self, value, status=200, head_only=False):
        data = json.dumps(value).encode("utf-8"); self.send_response(status); self.send_header("Content-Type", "application/json; charset=utf-8"); self.send_header("Content-Length", str(len(data))); self.send_header("Cache-Control", "no-store"); self.end_headers()
        if not head_only:
            self.wfile.write(data)

    def send_file(self, data: bytes, name: str, mime: str, note: str = ""):
        if not data: raise UserError("Processing produced an empty output.")
        if len(data) > MAX_OUTPUT: raise UserError(f"Processing output exceeds the {MAX_OUTPUT // 1024 // 1024} MB limit.")
        ascii_name = re.sub(r"[^A-Za-z0-9._-]", "-", name) or "pdfairy-output"
        encoded_name = quote(name, safe="")
        self.send_response(200); self.send_header("Content-Type", mime); self.send_header("Content-Length", str(len(data))); self.send_header("Content-Disposition", f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{encoded_name}'); self.send_header("X-Output-Name", ascii_name); self.send_header("X-Output-Name-Encoded", encoded_name)
        if note: self.send_header("X-Pdfairy-Note", quote(note, safe=""))
        self.send_header("Cache-Control", "no-store"); self.end_headers(); self.wfile.write(data)

    def log_message(self, format, *args):
        if LOG_REQUESTS:
            super().log_message(format, *args)


class PDFairyServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 16


def main():
    host = os.getenv("PDFAIRY_HOST", "127.0.0.1")
    port = int(os.getenv("PDFAIRY_PORT") or os.getenv("PORT", "8080"))
    cleanup_stale_tempdirs()
    server = PDFairyServer((host, port), Handler)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    stopping = threading.Event()

    def stop_server(_signum=None, _frame=None):
        if stopping.is_set():
            return
        stopping.set()
        terminate_active_processes()
        threading.Thread(target=server.shutdown, daemon=True).start()

    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, stop_server)
        signal.signal(signal.SIGINT, stop_server)
    shown_url = PUBLIC_URL or f"http://{host}:{port}"
    print(f"PDFairy is ready at {shown_url}")
    print("Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        stop_server()
    finally:
        terminate_active_processes()
        server.server_close()


if __name__ == "__main__": main()
