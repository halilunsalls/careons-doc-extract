import base64
import io
import os
import importlib.util
import shutil
import unittest
import zipfile
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from normalization import (resolve_format, normalize_document, validate_source,
                           image_resource, InvalidDocument)
from pipeline import Gateway
from app import app
from test_gateway import FakeVLM, sample_pdf, MODEL


def docx_bytes(external=False):
    try:
        from docx import Document
    except ImportError:
        # Minimal package for validating its shape, not a rendering fixture.
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as z:
            z.writestr("[Content_Types].xml", "<Types/>")
            z.writestr("word/document.xml", "<document/>")
        return out.getvalue()
    d = Document()
    d.add_heading("Synthetic rental agreement", 0)
    d.add_paragraph("Client: Test Person")
    out = io.BytesIO()
    d.save(out)
    return out.getvalue()


class FormatTests(unittest.TestCase):
    def test_routing(self):
        self.assertEqual(resolve_format("application/pdf"), ".pdf")
        self.assertEqual(resolve_format("application/msword"), ".doc")
        self.assertEqual(resolve_format("application/vnd.openxmlformats-officedocument.wordprocessingml.document"), ".docx")
        self.assertEqual(resolve_format("text/markdown; charset=utf-8"), ".md")
        self.assertEqual(resolve_format("application/octet-stream", "test.DOCX"), ".docx")
        self.assertEqual(resolve_format("text/plain", "test.md"), ".md")
        for mime, name in [("application/pdf", "x.docx"), ("image/png", "x.md"), ("text/plain", None)]:
            with self.assertRaises(InvalidDocument):
                resolve_format(mime, name)

    def test_pdf_normalization(self):
        data = sample_pdf(2)
        result, info = normalize_document(data, ".pdf")
        self.assertEqual(result, data)
        self.assertEqual(info["normalized_pages"], 2)
        self.assertFalse(info["conversion_required"])

    def test_docx_and_invalid_payloads(self):
        validate_source(docx_bytes(), ".docx")
        for data, ext in [(b"fake pdf", ".pdf"), (b"fake doc", ".doc"), (b"fake zip", ".docx"), (b"\xff", ".md")]:
            with self.assertRaises(InvalidDocument):
                validate_source(data, ext)

    def test_external_docx_relation_blocked(self):
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as z:
            z.writestr("[Content_Types].xml", "<Types/>")
            z.writestr("word/document.xml", "<document/>")
            z.writestr("word/_rels/document.xml.rels", '<Relationships><Relationship TargetMode="External" Type="image" Target="https://example.test/image.png"/></Relationships>')
        with self.assertRaises(InvalidDocument):
            validate_source(out.getvalue(), ".docx")

    def test_markdown_resource_blocks_external(self):
        for uri in ("https://example.test/image.png", "file:///etc/passwd", "data:image/svg+xml;base64,PHN2Zz4="):
            with self.assertRaises(InvalidDocument):
                image_resource(uri)

    def test_all_formats_api_mocked_converters(self):
        key = "synthetic-test-secret-123456789"
        fake = FakeVLM()
        with httpx.Client(transport=httpx.MockTransport(fake)) as upstream:
            with patch.dict(os.environ, {"DOC_EXTRACT_API_KEY": key}):
                with patch("app.Gateway", return_value=Gateway(client=upstream)), \
                     patch("normalization.office_to_pdf", return_value=sample_pdf(1)), \
                     patch("normalization.markdown_to_pdf", return_value=sample_pdf(1)):
                    with TestClient(app) as test:
                        for mime, data, fmt in [
                            ("application/pdf",sample_pdf(1),"pdf"),
                            ("application/msword",bytes.fromhex("D0CF11E0A1B11AE1")+b"mock","doc"),
                            ("application/vnd.openxmlformats-officedocument.wordprocessingml.document",docx_bytes(),"docx"),
                            ("text/markdown",b"# Synthetic","md")]:
                            r=test.post("/v1/chat/completions",headers={"Authorization":"Bearer "+key},json={
                                "model":MODEL,"messages":[{"role":"system","content":"First instruction"}],
                                "document":{"file_name":"example."+fmt,"content_type":mime,"content":base64.b64encode(data).decode()},
                                "response_format":{"type":"json_object"}})
                            self.assertEqual(r.status_code,200,r.text)
                            self.assertEqual(r.json()["document_processing"]["source_format"],fmt)
                            self.assertEqual(r.json()["document_processing"]["status"],"completed")

    @unittest.skipUnless(shutil.which("libreoffice") and importlib.util.find_spec("docx"), "LibreOffice or python-docx unavailable")
    def test_real_docx_conversion(self):
        pdf, info = normalize_document(docx_bytes(), ".docx")
        self.assertTrue(pdf.startswith(b"%PDF"))
        self.assertGreater(info["normalized_pages"], 0)

    @unittest.skipUnless(importlib.util.find_spec("weasyprint") and importlib.util.find_spec("markdown_it"), "Markdown renderer unavailable")
    def test_real_markdown_conversion(self):
        pdf, info = normalize_document(b"# Synthetic test\n\nClient: Example.", ".md")
        self.assertTrue(pdf.startswith(b"%PDF"))
        self.assertEqual(info["normalized_pages"],1)

if __name__ == "__main__":
    unittest.main()
