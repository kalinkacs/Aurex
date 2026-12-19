import contextlib
import hashlib
import io
import json
import tempfile
import unittest
import urllib.error
from email.message import Message
from pathlib import Path
from unittest.mock import patch

import heartbeat


class FakeResponse:
    def __init__(self, body, status=200, content_type="text/markdown; charset=utf-8"):
        self.body = body
        self.status = status
        self.headers = {"Content-Type": content_type}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, limit=-1):
        if limit is None or limit < 0:
            return self.body
        return self.body[:limit]


class HeartbeatReceiptTests(unittest.TestCase):
    RECEIPT_KEYS = ("stage", "status_class", "content_type", "response_bytes_read", "error_category")

    def run_heartbeat(self, prior=None, **patch_kwargs):
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "heartbeat.json"
            if prior is not None:
                state_path.write_text(json.dumps(prior), encoding="utf-8")
            out = io.StringIO()
            code = 0
            with patch.object(heartbeat, "STATE", state_path):
                with patch("heartbeat.urlopen", **patch_kwargs):
                    with contextlib.redirect_stdout(out):
                        try:
                            heartbeat.main()
                        except SystemExit as exc:
                            code = exc.code
            state_text = state_path.read_text(encoding="utf-8") if state_path.exists() else ""
            state = json.loads(state_text) if state_text else None
            return code, out.getvalue(), state, state_text

    def printed(self, stdout):
        lines = [line for line in stdout.splitlines() if line.startswith("{")]
        self.assertEqual(len(lines), 1, stdout)
        return json.loads(lines[0])

    def assert_five_fields(self, receipt_row):
        for key in self.RECEIPT_KEYS:
            self.assertIn(key, receipt_row)
        self.assertFalse(receipt_row["response_body_recorded"])

    def test_success_writes_and_prints_one_receipt(self):
        body = b"# Doorstep\n`fetched`: 2026-12-19T18:00:00Z\n"
        code, stdout, state, _ = self.run_heartbeat(return_value=FakeResponse(body))
        self.assertEqual(code, 0)
        printed = self.printed(stdout)
        self.assertEqual(printed, state)
        self.assertTrue(state["postmark_connected"])
        self.assertEqual(state["postmark_check_status"], "ok")
        self.assertNotIn("postmark_error", state)
        receipt_row = state["postmark_receipt"]
        self.assert_five_fields(receipt_row)
        self.assertEqual(receipt_row["status"], "ok")
        self.assertEqual(receipt_row["stage"], "postmark")
        self.assertEqual(receipt_row["status_class"], "2xx")
        self.assertEqual(receipt_row["content_type"], "text/markdown")
        self.assertEqual(receipt_row["response_bytes_read"], len(body))
        self.assertIsNone(receipt_row["error_category"])
        self.assertEqual(state["postmark_bytes"], len(body))

    def test_unchanged_digest_increments_runs(self):
        body = b"# Doorstep\n`fetched`: 2026-12-19T18:00:00Z\n"
        prior = {"runs": 7, "postmark_sha256": hashlib.sha256(body).hexdigest()}
        code, _, state, _ = self.run_heartbeat(prior=prior, return_value=FakeResponse(body))
        self.assertEqual(code, 0)
        self.assertEqual(state["runs"], 8)
        self.assertFalse(state["postmark_changed_since_previous_run"])

    def test_http_error_receipt_counts_error_body_without_recording_it(self):
        marker = b'{"error":"SECRET-MARKER-429"}'
        headers = Message()
        headers["Content-Type"] = "application/json; charset=utf-8"
        error = urllib.error.HTTPError(
            heartbeat.SOURCE, 429, "Too Many Requests", headers, io.BytesIO(marker))
        code, stdout, state, state_text = self.run_heartbeat(side_effect=error)
        self.assertEqual(code, "Read-only Postmark check failed")
        self.assertNotIn("SECRET-MARKER", stdout)
        self.assertNotIn("SECRET-MARKER", state_text)
        self.assertEqual(state["postmark_check_status"], "error")
        self.assertEqual(state["postmark_error"], "HTTPError")
        self.assertFalse(state["postmark_connected"])
        receipt_row = state["postmark_receipt"]
        self.assert_five_fields(receipt_row)
        self.assertEqual(receipt_row["status"], "http_error")
        self.assertEqual(receipt_row["stage"], "postmark")
        self.assertEqual(receipt_row["http_status"], 429)
        self.assertEqual(receipt_row["status_class"], "4xx")
        self.assertEqual(receipt_row["content_type"], "application/json")
        self.assertEqual(receipt_row["response_bytes_read"], len(marker))
        self.assertEqual(receipt_row["error_category"], "HTTPError")

    def test_timeout_receipt_redacts_exception_text(self):
        error = TimeoutError("timed out talking to https://private/host")
        code, stdout, state, state_text = self.run_heartbeat(side_effect=error)
        self.assertEqual(code, "Read-only Postmark check failed")
        self.assertNotIn("private/host", stdout)
        self.assertNotIn("private/host", state_text)
        receipt_row = state["postmark_receipt"]
        self.assert_five_fields(receipt_row)
        self.assertEqual(receipt_row["status"], "transport_error")
        self.assertEqual(receipt_row["status_class"], "no_response")
        self.assertEqual(receipt_row["content_type"], "")
        self.assertEqual(receipt_row["response_bytes_read"], 0)
        self.assertEqual(receipt_row["error_category"], "TimeoutError")
        self.assertEqual(state["postmark_error"], "TimeoutError")

    def test_html_200_is_unexpected_format_receipt(self):
        body = b"<html>STUB-MARKER-OK</html>"
        response = FakeResponse(body, status=200, content_type="text/html; charset=utf-8")
        code, stdout, state, state_text = self.run_heartbeat(return_value=response)
        self.assertEqual(code, "Read-only Postmark check failed")
        self.assertNotIn("STUB-MARKER", stdout)
        self.assertNotIn("STUB-MARKER", state_text)
        receipt_row = state["postmark_receipt"]
        self.assert_five_fields(receipt_row)
        self.assertEqual(receipt_row["status"], "invalid_postmark_page")
        self.assertEqual(receipt_row["status_class"], "2xx")
        self.assertEqual(receipt_row["content_type"], "text/html")
        self.assertEqual(receipt_row["response_bytes_read"], len(body))
        self.assertEqual(receipt_row["error_category"], "UnexpectedDoorstepFormat")
        self.assertEqual(state["postmark_error"], "UnexpectedDoorstepFormat")

    def test_oversize_response_is_receipted(self):
        body = b"# Doorstep\n" + b"x" * 100
        with patch.object(heartbeat, "MAX_BYTES", 16):
            code, stdout, state, _ = self.run_heartbeat(
                return_value=FakeResponse(body, content_type="text/markdown"))
        self.assertEqual(code, "Read-only Postmark check failed")
        receipt_row = state["postmark_receipt"]
        self.assert_five_fields(receipt_row)
        self.assertEqual(receipt_row["status"], "oversize_response")
        self.assertEqual(receipt_row["response_bytes_read"], 17)
        self.assertEqual(receipt_row["error_category"], "OversizeDoorstep")
        self.assertNotIn("xxxx", stdout)

    def test_invalid_utf8_is_receipted(self):
        body = b"# Doorstep\n\xff\xfe\xfd"
        code, stdout, state, _ = self.run_heartbeat(
            return_value=FakeResponse(body, content_type="text/markdown"))
        self.assertEqual(code, "Read-only Postmark check failed")
        receipt_row = state["postmark_receipt"]
        self.assert_five_fields(receipt_row)
        self.assertEqual(receipt_row["status"], "invalid_postmark_page")
        self.assertEqual(receipt_row["response_bytes_read"], len(body))
        self.assertEqual(receipt_row["error_category"], "UnicodeDecodeError")


if __name__ == "__main__":
    unittest.main()
