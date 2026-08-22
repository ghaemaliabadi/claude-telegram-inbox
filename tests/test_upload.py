"""Tests for the multipart encoder used to upload files back to Telegram."""
import logging
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

logging.disable(logging.CRITICAL)

from telegram_api import encode_multipart  # noqa: E402


class TestEncodeMultipart(unittest.TestCase):
    def encode(self, fields=None, filename="shot.png", blob=b"PNGDATA", field="document"):
        return encode_multipart(fields or {}, field, filename, blob)

    def test_content_type_announces_the_boundary(self):
        body, content_type = self.encode()
        boundary = content_type.split("boundary=")[1]
        self.assertIn(boundary.encode(), body)

    def test_plain_fields_are_included(self):
        body, _ = self.encode({"chat_id": 42, "caption": "سلام"})
        self.assertIn(b'name="chat_id"', body)
        self.assertIn(b"42", body)
        self.assertIn("سلام".encode(), body)

    def test_the_file_part_carries_its_name_and_bytes(self):
        body, _ = self.encode(filename="report.pdf", blob=b"%PDF-1.7")
        self.assertIn(b'name="document"; filename="report.pdf"', body)
        self.assertIn(b"%PDF-1.7", body)

    def test_the_body_is_terminated_by_the_closing_boundary(self):
        body, content_type = self.encode()
        boundary = content_type.split("boundary=")[1]
        self.assertTrue(body.rstrip().endswith(f"--{boundary}--".encode()))

    def test_binary_content_survives_untouched(self):
        blob = bytes(range(256))
        body, _ = self.encode(blob=blob)
        self.assertIn(blob, body)

    def test_a_unicode_filename_is_kept(self):
        body, _ = self.encode(filename="طرح نهایی.pdf")
        self.assertIn('filename="طرح نهایی.pdf"'.encode(), body)


if __name__ == "__main__":
    unittest.main()
