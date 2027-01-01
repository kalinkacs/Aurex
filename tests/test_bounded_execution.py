import io
import json
import unittest
import urllib.error
from email.message import Message
from unittest.mock import patch
from experiments.retry_guard import select_with_history
from experiments.execute_next_action import ENDPOINT, execute

RECEIPT_KEYS = ("stage", "status_class", "content_type", "response_bytes_read", "error_category")


class FakeResponse:
    def __init__(self, status, content_type, body):
        self.status = status
        self.headers = {"Content-Type": content_type}
        self.body = body

    def read(self, limit):
        return self.body[:limit]

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

class BoundedExecutionTests(unittest.TestCase):
    def test_escalation_does_not_call_network(self):
        candidate = {"decision": "diagnose_model_endpoint"}
        decision, ledger = select_with_history(candidate, {"attempts": {"diagnose_model_endpoint": 2}})
        with patch("urllib.request.urlopen", side_effect=AssertionError("Network must not be called")):
            with patch.dict("os.environ", {"GITHUB_TOKEN": "fake"}, clear=False):
                result = execute(decision)
        self.assertEqual(result["status"], "not_applicable")
        self.assertEqual(decision["decision"], "escalate_blocker")
        self.assertEqual(ledger["attempts"]["diagnose_model_endpoint"], 3)

    def test_missing_token_blocks_diagnostic(self):
        with patch.dict("os.environ", {}, clear=True):
            result = execute({"decision": "diagnose_model_endpoint"})
        self.assertEqual(result["status"], "blocked")


class ExecutionReceiptLawTests(unittest.TestCase):
    def run_with(self, outcome):
        with patch.dict("os.environ", {"GITHUB_TOKEN": "fake"}, clear=False):
            with patch("urllib.request.urlopen", side_effect=outcome):
                return execute({"decision": "diagnose_model_endpoint"})

    def test_non_json_200_carries_all_five_fields(self):
        with patch.dict("os.environ", {"GITHUB_TOKEN": "fake"}, clear=False):
            with patch("urllib.request.urlopen", return_value=FakeResponse(200, "text/plain", b"OK")):
                result = execute({"decision": "diagnose_model_endpoint"})
        for key in RECEIPT_KEYS:
            self.assertIn(key, result)
        self.assertEqual(result["status"], "invalid_model_response")
        self.assertEqual(result["stage"], "model")
        self.assertEqual(result["status_class"], "2xx")
        self.assertEqual(result["content_type"], "text/plain")
        self.assertEqual(result["response_bytes_read"], 2)
        self.assertIsNone(result["error_category"])
        self.assertFalse(result["response_body_recorded"])

    def test_http_403_html_carries_all_five_fields_without_body(self):
        marker = b"<html>denied SECRET-MARKER</html>"
        headers = Message()
        headers["Content-Type"] = "text/html"
        error = urllib.error.HTTPError(ENDPOINT, 403, "Forbidden", headers, io.BytesIO(marker))
        result = self.run_with(error)
        for key in RECEIPT_KEYS:
            self.assertIn(key, result)
        self.assertEqual(result["status"], "http_error")
        self.assertEqual(result["status_class"], "4xx")
        self.assertEqual(result["content_type"], "text/html")
        self.assertEqual(result["response_bytes_read"], len(marker))
        self.assertEqual(result["error_category"], "HTTPError")
        self.assertNotIn("SECRET-MARKER", json.dumps(result))

    def test_timeout_carries_all_five_fields_and_redacts_the_message(self):
        result = self.run_with(TimeoutError("timed out talking to https://private/path"))
        for key in RECEIPT_KEYS:
            self.assertIn(key, result)
        self.assertEqual(result["status"], "transport_error")
        self.assertEqual(result["status_class"], "no_response")
        self.assertEqual(result["content_type"], "")
        self.assertEqual(result["response_bytes_read"], 0)
        self.assertEqual(result["error_category"], "TimeoutError")
        self.assertNotIn("private/path", json.dumps(result))

if __name__ == "__main__":
    unittest.main()
