"""Normalize supported documents to PDF locally. No external conversion API."""
import base64
import io
import os
import shutil
import subprocess
import tempfile
import time
import zipfile
from pathlib import Path
from xml.etree import ElementTree

import pymupdf
from PIL import Image

SUPPORTED = {".pdf", ".doc", ".docx", ".md"}
MIME_TYPES = {
    "application/pdf": ".pdf",
    "application/msword": ".doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "text/markdown": ".md",
    "text/x-markdown": ".md",
}


class InvalidDocument(Exception):
    """A file cannot be safely normalized or parsed."""


class ConversionUnavailable(Exception):
    """A required local converter is not installed."""


def resolve_format(content_type, filename=None):
    mime = content_type.partition(";")[0].strip().lower()
    extension = Path(filename).suffix.lower() if filename else None
    if extension and extension not in SUPPORTED:
        raise InvalidDocument("Unsupported document extension")
    if mime in MIME_TYPES:
        inferred = MIME_TYPES[mime]
        if extension and extension != inferred:
            raise InvalidDocument("Document extension and MIME type do not match")
        return inferred
    if mime == "application/octet-stream" and extension:
        return extension
    if mime == "text/plain" and extension == ".md":
        return extension
    raise InvalidDocument("Unsupported content type; provide supported MIME type or X-Filename")


def validate_source(data, extension):
    if not data:
        raise InvalidDocument("Empty document")
    if extension == ".pdf":
        if b"%PDF-" not in data[:1024]:
            raise InvalidDocument("Invalid PDF header")
    elif extension == ".doc":
        # Legacy binary Word OLE file (not RTF disguised as DOC).
        if not data.startswith(bytes.fromhex("D0CF11E0A1B11AE1")):
            raise InvalidDocument("Invalid or unsupported legacy DOC")
    elif extension == ".docx":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                items = z.infolist()
                names = set(z.namelist())
                if not {"[Content_Types].xml", "word/document.xml"} <= names:
                    raise InvalidDocument("Invalid DOCX structure")
                if len(items) > 10000 or sum(i.file_size for i in items) > 250_000_000:
                    raise InvalidDocument("DOCX exceeds decompressed size limit")
                if any(i.flag_bits & 1 for i in items):
                    raise InvalidDocument("Encrypted DOCX not supported")
                if any("vbaproject" in n.lower() for n in names):
                    raise InvalidDocument("Macro-enabled Word documents not supported")
                for n in names:
                    if not n.endswith(".rels"):
                        continue
                    if z.getinfo(n).file_size > 2_000_000:
                        raise InvalidDocument("DOCX relationship table too large")
                    root = ElementTree.fromstring(z.read(n))
                    for rel in root:
                        if rel.attrib.get("TargetMode", "").lower() == "external":
                            # Ordinary hyperlinks are not embedded content.
                            if not rel.attrib.get("Type", "").endswith("/hyperlink"):
                                raise InvalidDocument("Externally linked DOCX content not supported")
        except (zipfile.BadZipFile, ElementTree.ParseError, KeyError, OSError):
            raise InvalidDocument("Invalid DOCX archive") from None
    elif extension == ".md":
        try:
            data.decode("utf-8-sig")
        except UnicodeError:
            raise InvalidDocument("Markdown must be UTF-8") from None
    else:
        raise InvalidDocument("Unsupported document format")


def office_to_pdf(data, extension, work):
    binary = shutil.which("libreoffice") or shutil.which("soffice")
    if not binary:
        raise ConversionUnavailable("LibreOffice Writer is not installed")
    source = work / ("source" + extension)
    source.write_bytes(data)
    profile = work / "lo-profile"
    out = work / "source.pdf"
    command = [binary, f"-env:UserInstallation={profile.as_uri()}",
               "--headless", "--nologo", "--nodefault", "--norestore",
               "--convert-to", "pdf:writer_pdf_Export", "--outdir", str(work), str(source)]
    try:
        proc = subprocess.run(command, capture_output=True, timeout=180, check=False)
    except subprocess.TimeoutExpired:
        raise InvalidDocument("Office conversion timed out") from None
    if proc.returncode != 0 or not out.is_file():
        raise InvalidDocument("Office to PDF conversion failed")
    if out.stat().st_size > 100_000_000:
        raise InvalidDocument("Converted PDF exceeds size limit")
    return out.read_bytes()


def image_resource(url):
    formats = {"data:image/png;base64,": ("image/png", "PNG"),
               "data:image/jpeg;base64,": ("image/jpeg", "JPEG")}
    for prefix, (mime, expected) in formats.items():
        if url.startswith(prefix):
            encoded = url[len(prefix):]
            if len(encoded) > 14_000_000:
                raise InvalidDocument("Embedded Markdown image too large")
            try:
                data = base64.b64decode(encoded, validate=True)
                with Image.open(io.BytesIO(data)) as image:
                    if image.width * image.height > 8_000_000 or image.format != expected:
                        raise InvalidDocument("Invalid embedded Markdown image")
                    image.verify()
            except (ValueError, OSError, Image.DecompressionBombError):
                raise InvalidDocument("Invalid embedded Markdown image") from None
            return {"string": data, "mime_type": mime}
    raise InvalidDocument("External Markdown images are not supported")


def markdown_to_pdf(data):
    try:
        from markdown_it import MarkdownIt
        from weasyprint import HTML
    except ImportError:
        raise ConversionUnavailable("Markdown conversion dependencies are not installed") from None
    text = data.decode("utf-8-sig")
    renderer = MarkdownIt("commonmark", {"html": False}).enable("table")
    tokens = renderer.parse(text)
    def validate_images(items):
        for token in items:
            if token.type == "image":
                image_resource(token.attrGet("src") or "")
            if token.children:
                validate_images(token.children)
    validate_images(tokens)
    html = """<!DOCTYPE html><html><head><meta charset="utf-8"><style>
    @page {size:A4;margin:18mm}
    body {font-family:"Liberation Sans",sans-serif;font-size:10.5pt;
          line-height:1.5;overflow-wrap:anywhere}
    img {max-width:100%;height:auto}
    table {border-collapse:collapse;width:100%}
    th,td {border:1px solid #aaa;padding:5px}
    pre {white-space:pre-wrap}
    </style></head><body>""" + renderer.render(text) + "</body></html>"
    try:
        return HTML(string=html, url_fetcher=image_resource).write_pdf()
    except Exception:
        raise InvalidDocument("Markdown rendering failed") from None


def normalize_document(data, extension, max_pages=500):
    started = time.monotonic()
    validate_source(data, extension)
    if extension == ".pdf":
        pdf = data
    elif extension in (".doc", ".docx"):
        with tempfile.TemporaryDirectory(prefix="doc-extract-") as directory:
            pdf = office_to_pdf(data, extension, Path(directory).resolve())
    else:
        pdf = markdown_to_pdf(data)
    if len(pdf) > 100_000_000:
        raise InvalidDocument("Normalized PDF exceeds size limit")
    try:
        with pymupdf.open(stream=pdf, filetype="pdf") as doc:
            pages = len(doc)
            if doc.needs_pass or pages == 0 or pages > max_pages:
                raise InvalidDocument("Encrypted, empty or over page limit")
    except InvalidDocument:
        raise
    except Exception:
        raise InvalidDocument("Invalid normalized PDF") from None
    return pdf, {"source_format": extension[1:], "normalized_format": "pdf",
                 "conversion_required": extension != ".pdf",
                 "conversion_seconds": round(time.monotonic() - started, 2),
                 "normalized_pages": pages}
