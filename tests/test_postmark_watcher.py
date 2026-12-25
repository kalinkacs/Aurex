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
from postmark_watcher import inspect

import postmark_watcher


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


class WatcherTests(unittest.TestCase):
    def test_first_observation_is_not_an_event(self):
        result = inspect(b"# Doorstep\nhello", {}, "2026-11-04T00:00:00Z")
        self.assertFalse(result["changed"])
        self.assertEqual(result["checks"], 1)

    def test_repeat_is_not_a_change(self):
        first = inspect(b"# Doorstep\nhello", {}, "t1")
        second = inspect(b"# Doorstep\nhello", first, "t2")
        self.assertFalse(second["changed"])
        self.assertEqual(second["changes_observed"], 0)

    def test_change_is_recorded_once(self):
        first = inspect(b"# Doorstep\nhello", {}, "t1")
        second = inspect(b"# Doorstep\nnew", first, "t2")
        third = inspect(b"# Doorstep\nnew", second, "t3")
        self.assertTrue(second["changed"])
        self.assertFalse(third["changed"])
        self.assertEqual(third["changes_observed"], 1)

    def test_unexpected_format_rejected(self):
        with self.assertRaises(ValueError):
            inspect(b"wrong", {}, "t1")


class WatcherReceiptTests(unittest.TestCase):
    RECEIPT_KEYS = ("stage", "status_class", "content_type", "response_bytes_read", "error_category")

    def run_watcher(self, prior=None, **patch_kwargs):
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "postmark_watch.json"
            if prior is not None:
                state_path.write_text(json.dumps(prior), encoding="utf-8")
            out = io.StringIO()
            code = 0
            with patch.object(postmark_watcher, "STATE", state_path):
                with patch("postmark_watcher.urlopen", **patch_kwargs):
                    with contextlib.redirect_stdout(out):
                        try:
                            postmark_watcher.main()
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
        body = b"# Doorstep\n`fetched`: 2026-12-20T18:00:00Z\n"
        code, stdout, state, _ = self.run_watcher(return_value=FakeResponse(body))
        self.assertEqual(code, 0)
        printed = self.printed(stdout)
        self.assertEqual(printed, state)
        self.assertEqual(state["status"], "ok")
        self.assertEqual(state["checks"], 1)
        self.assertEqual(state["last_sha256"], hashlib.sha256(body).hexdigest())
        self.assertEqual(state["last_bytes"], len(body))
        self.assertNotIn("error_category", state)
        receipt_row = state["receipt"]
        self.assert_five_fields(receipt_row)
        self.assertEqual(receipt_row["status"], "ok")
        self.assertEqual(receipt_row["stage"], "postmark")
        self.assertEqual(receipt_row["http_status"], 200)
        self.assertEqual(receipt_row["status_class"], "2xx")
        self.assertEqual(receipt_row["content_type"], "text/markdown")
        self.assertEqual(receipt_row["response_bytes_read"], len(body))
        self.assertIsNone(receipt_row["error_category"])

    def test_changed_digest_is_receipted(self):
        prior = {"checks": 3, "last_sha256": "old-digest", "changes_observed": 1,
                 "last_changed_at_utc": "2026-12-19T00:00:00Z"}
        body = b"# Doorstep\nnew content\n"
        code, _, state, _ = self.run_watcher(prior=prior, return_value=FakeResponse(body))
        self.assertEqual(code, 0)
        self.assertTrue(state["changed"])
        self.assertEqual(state["checks"], 4)
        self.assertEqual(state["changes_observed"], 2)
        self.assertEqual(state["last_sha256"], hashlib.sha256(body).hexdigest())
        self.assert_five_fields(state["receipt"])
        self.assertEqual(state["receipt"]["http_status"], 200)

    def test_http_error_receipt_counts_error_body_without_recording_it(self):
        marker = b'{"error":"SECRET-MARKER-429"}'
        headers = Message()
        headers["Content-Type"] = "application/json; charset=utf-8"
        error = urllib.error.HTTPError(
            postmark_watcher.SOURCE, 429, "Too Many Requests", headers, io.BytesIO(marker))
        code, stdout, state, state_text = self.run_watcher(side_effect=error)
        self.assertEqual(code, "Postmark watcher failed")
        self.assertNotIn("SECRET-MARKER", stdout)
        self.assertNotIn("SECRET-MARKER", state_text)
        self.assertEqual(state["status"], "error")
        self.assertEqual(state["error_category"], "HTTPError")
        self.assertEqual(state["checks"], 1)
        receipt_row = state["receipt"]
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
        code, stdout, state, state_text = self.run_watcher(side_effect=error)
        self.assertEqual(code, "Postmark watcher failed")
        self.assertNotIn("private/host", stdout)
        self.assertNotIn("private/host", state_text)
        receipt_row = state["receipt"]
        self.assert_five_fields(receipt_row)
        self.assertEqual(receipt_row["status"], "transport_error")
        self.assertEqual(receipt_row["status_class"], "no_response")
        self.assertEqual(receipt_row["content_type"], "")
        self.assertEqual(receipt_row["response_bytes_read"], 0)
        self.assertEqual(receipt_row["error_category"], "TimeoutError")
        self.assertEqual(state["error_category"], "TimeoutError")

    def test_html_200_is_unexpected_format_receipt(self):
        body = b"<html>STUB-MARKER-OK</html>"
        response = FakeResponse(body, status=200, content_type="text/html; charset=utf-8")
        code, stdout, state, state_text = self.run_watcher(return_value=response)
        self.assertEqual(code, "Postmark watcher failed")
        self.assertNotIn("STUB-MARKER", stdout)
        self.assertNotIn("STUB-MARKER", state_text)
        receipt_row = state["receipt"]
        self.assert_five_fields(receipt_row)
        self.assertEqual(receipt_row["status"], "invalid_postmark_page")
        self.assertEqual(receipt_row["status_class"], "2xx")
        self.assertEqual(receipt_row["content_type"], "text/html")
        self.assertEqual(receipt_row["response_bytes_read"], len(body))
        self.assertEqual(receipt_row["error_category"], "UnexpectedDoorstepFormat")
        self.assertEqual(state["error_category"], "UnexpectedDoorstepFormat")

    def test_oversize_response_is_receipted(self):
        body = b"# Doorstep\n" + b"x" * 100
        with patch.object(postmark_watcher, "MAX_BYTES", 16):
            code, stdout, state, _ = self.run_watcher(return_value=FakeResponse(body))
        self.assertEqual(code, "Postmark watcher failed")
        receipt_row = state["receipt"]
        self.assert_five_fields(receipt_row)
        self.assertEqual(receipt_row["status"], "oversize_response")
        self.assertEqual(receipt_row["response_bytes_read"], 17)
        self.assertEqual(receipt_row["error_category"], "OversizeDoorstep")
        self.assertNotIn("xxxx", stdout)

    def test_invalid_utf8_is_receipted(self):
        body = b"# Doorstep\n\xff\xfe\xfd"
        code, stdout, state, _ = self.run_watcher(return_value=FakeResponse(body))
        self.assertEqual(code, "Postmark watcher failed")
        receipt_row = state["receipt"]
        self.assert_five_fields(receipt_row)
        self.assertEqual(receipt_row["status"], "invalid_postmark_page")
        self.assertEqual(receipt_row["response_bytes_read"], len(body))
        self.assertEqual(receipt_row["error_category"], "UnicodeDecodeError")

    def test_failure_preserves_prior_digest_and_counters(self):
        prior = {"checks": 7, "last_sha256": "keep-this-digest", "last_bytes": 123,
                 "changes_observed": 4, "last_changed_at_utc": "2026-12-19T00:00:00Z"}
        error = TimeoutError("timed out")
        code, _, state, _ = self.run_watcher(prior=prior, side_effect=error)
        self.assertEqual(code, "Postmark watcher failed")
        self.assertEqual(state["checks"], 8)
        self.assertEqual(state["last_sha256"], "keep-this-digest")
        self.assertEqual(state["last_bytes"], 123)
        self.assertEqual(state["changes_observed"], 4)
        self.assertEqual(state["last_changed_at_utc"], "2026-12-19T00:00:00Z")
        self.assertFalse(state["changed"])
        self.assertEqual(state["status"], "error")


if __name__ == "__main__":
    unittest.main()
