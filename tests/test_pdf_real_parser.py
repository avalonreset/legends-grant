"""Real-parser PDF tests: exercise the isolated pypdf worker with generated fixtures.

The mocked tests in test_documents.py prove status plumbing; these prove the
installed pypdf release still honours the worker's
three-call contract: PdfReader(strict=False), is_encrypted, pages/extract_text.
They are skipped when the optional `pdf` extra is not installed.
"""
import base64
import importlib.util
import io
import json
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from grant_engine.documents import FetchResponse, collect_document, verify_bundle


ROOT = Path(__file__).resolve().parent.parent
HAS_PYPDF = importlib.util.find_spec("pypdf") is not None
URL = "https://example.gov/notices/2026.pdf"


def public_dns(*args, **kwargs):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))]


def _escape(text):
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _build_pdf(objects):
    out = io.BytesIO()
    out.write(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n")
    offsets = {}
    for number in sorted(objects):
        offsets[number] = out.tell()
        out.write(b"%d 0 obj\n" % number + objects[number] + b"\nendobj\n")
    xref = out.tell()
    size = max(objects) + 1
    out.write(b"xref\n0 %d\n0000000000 65535 f \n" % size)
    for number in range(1, size):
        out.write(b"%010d 00000 n \n" % offsets[number])
    out.write(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (size, xref))
    return out.getvalue()


def text_pdf(*page_texts):
    """Build a minimal, xref-correct PDF with one Helvetica text line per page."""
    objects = {
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        3: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    }
    kids, next_id = [], 4
    for text in page_texts:
        stream = ("BT /F1 12 Tf 72 720 Td (%s) Tj ET" % _escape(text)).encode("latin-1")
        content_id, page_id = next_id, next_id + 1
        next_id += 2
        objects[content_id] = b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream"
        objects[page_id] = (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 3 0 R >> >> /Contents %d 0 R >>" % content_id
        )
        kids.append(page_id)
    objects[2] = b"<< /Type /Pages /Kids [%s] /Count %d >>" % (
        b" ".join(b"%d 0 R" % kid for kid in kids),
        len(kids),
    )
    return _build_pdf(objects)


def ascii85_text_pdf(text):
    """Build a minimal PDF whose content stream uses /Filter /ASCII85Decode."""
    raw_stream = ("BT /F1 12 Tf 72 720 Td (%s) Tj ET" % _escape(text)).encode("latin-1")
    encoded = base64.a85encode(raw_stream, adobe=True)
    # PDF ASCII85Decode expects no leading '<~', ending with '~>'.
    if encoded.startswith(b"<~"):
        encoded = encoded[2:]
    objects = {
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        2: b"<< /Type /Pages /Kids [5 0 R] /Count 1 >>",
        3: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        4: b"<< /Length %d /Filter /ASCII85Decode >>\nstream\n" % len(encoded) + encoded + b"\nendstream",
        5: (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 3 0 R >> >> /Contents 4 0 R >>"
        ),
    }
    return _build_pdf(objects)


def blank_pdf(pages):
    from pypdf import PdfWriter

    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=612, height=792)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def encrypted_pdf():
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    # RC4-128 uses pypdf's built-in fallback provider, so no crypto extra is needed.
    writer.encrypt(user_password="fixture-user", owner_password="fixture-owner", algorithm="RC4-128")
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def run_worker(body):
    """Run the production worker exactly as documents._extract does."""
    result = subprocess.run(
        [sys.executable, "-m", "grant_engine.documents"],
        input=body,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=60,
        cwd=str(ROOT),
        check=True,
    )
    return json.loads(result.stdout)


@unittest.skipUnless(HAS_PYPDF, "optional pdf extra (pypdf) not installed")
class RealPdfParserTests(unittest.TestCase):
    def test_text_pdf_extracts_with_real_parser(self):
        value = run_worker(
            text_pdf(
                "Notice of Funding Opportunity FY2027",
                "Apply at https://example.gov/apply/nofo-2027",
            )
        )
        self.assertEqual(value["status"], "extracted")
        self.assertIn("Notice of Funding Opportunity FY2027", value["text"])
        self.assertIn("https://example.gov/apply/nofo-2027", value["text"])

    def test_ascii85_stream_pdf_extracts_with_real_parser(self):
        value = run_worker(ascii85_text_pdf("ASCII85 FY2027 Notice https://example.gov/a85"))
        self.assertEqual(value["status"], "extracted")
        self.assertIn("ASCII85 FY2027 Notice", value["text"])
        self.assertIn("https://example.gov/a85", value["text"])

    def test_blank_pdf_requires_ocr_not_success(self):
        self.assertEqual(run_worker(blank_pdf(1)), {"text": "", "status": "blocked_scan_requires_ocr"})

    def test_encrypted_pdf_is_refused_not_decrypted(self):
        self.assertEqual(run_worker(encrypted_pdf()), {"text": "", "status": "blocked_encrypted_pdf"})

    def test_page_limit_is_enforced(self):
        self.assertEqual(run_worker(blank_pdf(201)), {"text": "", "status": "blocked_pdf_page_limit"})

    def test_two_hundred_pages_is_still_parsed(self):
        self.assertEqual(run_worker(blank_pdf(200))["status"], "blocked_scan_requires_ocr")

    def test_text_limit_is_enforced(self):
        chunk = "A" * 700_000
        self.assertEqual(
            run_worker(text_pdf(chunk, chunk, chunk)),
            {"text": "", "status": "blocked_pdf_text_limit"},
        )

    def test_garbage_and_truncated_pdfs_are_parse_failures(self):
        good = text_pdf("Truncated notice")
        for body in (b"%PDF-1.7\nfixture", b"%PDF-1.7\n" + b"\x00\xff" * 512, good[: len(good) // 3]):
            with self.subTest(size=len(body)):
                self.assertEqual(run_worker(body), {"text": "", "status": "blocked_pdf_parse"})

    def test_collect_document_end_to_end_with_real_parser(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        body = text_pdf("Eligible applicants: nonprofits", "Details https://example.gov/nofo/details")
        result = collect_document(
            URL,
            root,
            resolver=public_dns,
            transport=lambda *args: FetchResponse(200, {"content-type": "application/pdf"}, body),
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["document"]["extraction_status"], "extracted")
        self.assertIn("https://example.gov/nofo/details", result["document"]["links"])
        self.assertTrue(verify_bundle(root)["ok"])


if __name__ == "__main__":
    unittest.main()
