"""Invariant: a cycle that raises still produces one receipt and exits non-zero.

The agent-cycle workflow only commits state/agent when the runner changed a
file. A runner that dies before writing state/agent/last_run.json leaves the
previous run's receipt in place, so the failure has no receipt at all. These
tests pin that every death inside the cycle yields a five-field failure receipt
(stage, status class, content type, byte count, redacted exception category)
with no exception text and no payload bytes in it.
"""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import aurex_runner


class RunnerFailureReceiptTest(unittest.TestCase):
    def _run_failing(self, folder, exc):
        out = io.StringIO()
        with patch.object(aurex_runner, "STATE", Path(folder)):
            with patch.object(aurex_runner, "cycle", side_effect=exc):
                with redirect_stdout(out):
                    with self.assertRaises(SystemExit) as caught:
                        aurex_runner.main()
        return caught.exception, (Path(folder) / "last_run.json").read_text(encoding="utf-8"), out.getvalue()

    def test_cycle_exception_writes_receipt_then_exits_nonzero(self):
        with tempfile.TemporaryDirectory() as folder:
            caught, text, printed = self._run_failing(folder, RuntimeError("cycle exploded"))
            self.assertEqual(caught.code, 1)
            saved = json.loads(text)
            self.assertEqual(saved["status"], "error")
            self.assertEqual(saved["error_category"], "RuntimeError")
            self.assertEqual(saved["outbound_sent"], 0)
            self.assertFalse(saved["verification"]["journal_contains_processed_events"])
            self.assertTrue(saved["verification"]["drafts_only"])
            self.assertEqual(json.loads(printed), saved)

    def test_failure_receipt_carries_all_five_fields(self):
        with tempfile.TemporaryDirectory() as folder:
            _, text, _ = self._run_failing(folder, OSError("disk gone"))
            saved = json.loads(text)
            self.assertEqual(saved["stage"], "cycle")
            self.assertEqual(saved["status_class"], "no_response")
            self.assertEqual(saved["content_type"], "")
            self.assertEqual(saved["response_bytes_read"], 0)
            self.assertEqual(saved["error_category"], "OSError")
            self.assertFalse(saved["response_body_recorded"])

    def test_failure_receipt_records_no_exception_text_or_payload(self):
        secret = "Bearer ghp_do_not_record_this_token_and_body"
        with tempfile.TemporaryDirectory() as folder:
            _, text, printed = self._run_failing(folder, ValueError(secret))
            self.assertNotIn("ghp_do_not_record_this_token_and_body", text)
            self.assertNotIn("ghp_do_not_record_this_token_and_body", printed)
            self.assertIn("ValueError", text)

    def test_malformed_cycle_result_is_receipted_as_failure(self):
        with tempfile.TemporaryDirectory() as folder:
            out = io.StringIO()
            with patch.object(aurex_runner, "STATE", Path(folder)):
                with patch.object(aurex_runner, "cycle", return_value={}):
                    with redirect_stdout(out):
                        with self.assertRaises(SystemExit) as caught:
                            aurex_runner.main()
            self.assertEqual(caught.exception.code, 1)
            saved = json.loads((Path(folder) / "last_run.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["status"], "error")
            self.assertEqual(saved["error_category"], "KeyError")

    def test_successful_cycle_marks_receipt_ok(self):
        with tempfile.TemporaryDirectory() as folder:
            with patch.object(aurex_runner, "STATE", Path(folder)):
                with redirect_stdout(io.StringIO()):
                    aurex_runner.main()
            saved = json.loads((Path(folder) / "last_run.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["status"], "ok")
            self.assertEqual(saved["stage"], "cycle")
            self.assertTrue(saved["verification"]["journal_contains_processed_events"])
            self.assertEqual(saved["outbound_sent"], 0)


if __name__ == "__main__":
    unittest.main()
