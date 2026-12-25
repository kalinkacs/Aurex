import contextlib
import io
import json
import os
import unittest
import urllib.error
from email.message import Message
from unittest.mock import patch
import model_probe

class FakeResponse:
    def __enter__(self):
        return self
    def __exit__(self, *args):
        return False
    def read(self):
        return b""

class ProbeTests(unittest.TestCase):
    def test_missing_key_fails_without_network(self):
        with patch.dict(os.environ, {}, clear=True):
            with patch("model_probe.urlopen") as network:
                self.assertEqual(model_probe.main(), 2)
                network.assert_not_called()

    def test_valid_response(self):
        payload = {"id":"test","output":[{"content":[{"type":"output_text","text":"AUREX_API_OK"}]}],"usage":{"total_tokens":3}}
        with patch.dict(os.environ, {"OPENAI_API_KEY":"test-placeholder"}, clear=True):
            with patch("model_probe.urlopen") as network:
                network.return_value.__enter__.return_value = FakeJsonResponse(payload)
                self.assertEqual(model_probe.main(), 0)
                req = network.call_args.args[0]
                self.assertEqual(req.full_url, "https://api.openai.com/v1/responses")
                self.assertIn(b'"store": false', req.data)
                self.assertEqual(req.get_header("Authorization"), "Bearer test-placeholder")

class FakeJsonResponse:
    status = 200
    headers = {"Content-Type": "application/json"}
    def __init__(self, payload):
        self.payload = payload
    def __enter__(self):
        return self
    def __exit__(self, *args):
        return False
    def read(self, *args):
        return json.dumps(self.payload).encode()

class ProbeReceiptLawTests(unittest.TestCase):
    RECEIPT_KEYS = ("stage", "status_class", "content_type", "response_bytes_read", "error_category")

    def probe_output(self, **patch_kwargs):
        out = io.StringIO()
        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-placeholder"}, clear=True):
            with patch("model_probe.urlopen", **patch_kwargs):
                with contextlib.redirect_stdout(out):
                    code = model_probe.main()
        return code, out.getvalue()

    def receipt_from(self, stdout):
        lines = [line for line in stdout.splitlines() if line.startswith("{")]
        self.assertEqual(len(lines), 1, stdout)
        return json.loads(lines[0])

    def test_http_error_receipt_carries_five_fields_without_body_or_key(self):
        marker = b'{"error":"SECRET-MARKER-429"}'
        headers = Message()
        headers["Content-Type"] = "application/json; charset=utf-8"
        error = urllib.error.HTTPError(
            "https://api.openai.com/v1/responses", 429, "Too Many Requests",
            headers, io.BytesIO(marker))
        code, stdout = self.probe_output(side_effect=error)
        self.assertEqual(code, 1)
        receipt = self.receipt_from(stdout)
        for key in self.RECEIPT_KEYS:
            self.assertIn(key, receipt)
        self.assertEqual(receipt["status"], "http_error")
        self.assertEqual(receipt["stage"], "model")
        self.assertEqual(receipt["status_class"], "4xx")
        self.assertEqual(receipt["content_type"], "application/json")
        self.assertEqual(receipt["response_bytes_read"], len(marker))
        self.assertEqual(receipt["error_category"], "HTTPError")
        self.assertFalse(receipt["response_body_recorded"])
        self.assertNotIn("SECRET-MARKER", stdout)
        self.assertNotIn("test-placeholder", stdout)

    def test_timeout_receipt_redacts_message(self):
        code, stdout = self.probe_output(
            side_effect=TimeoutError("timed out talking to https://private/host"))
        self.assertEqual(code, 1)
        receipt = self.receipt_from(stdout)
        for key in self.RECEIPT_KEYS:
            self.assertIn(key, receipt)
        self.assertEqual(receipt["status"], "transport_error")
        self.assertEqual(receipt["status_class"], "no_response")
        self.assertEqual(receipt["content_type"], "")
        self.assertEqual(receipt["response_bytes_read"], 0)
        self.assertEqual(receipt["error_category"], "TimeoutError")
        self.assertNotIn("private/host", stdout)

    def test_non_json_200_receipt_counts_bytes_without_recording_body(self):
        body = b"STUB-MARKER-OK"
        class TextResponse:
            status = 200
            headers = {"Content-Type": "text/plain; charset=utf-8"}
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def read(self, *args):
                return body
        code, stdout = self.probe_output(return_value=TextResponse())
        self.assertEqual(code, 1)
        receipt = self.receipt_from(stdout)
        for key in self.RECEIPT_KEYS:
            self.assertIn(key, receipt)
        self.assertEqual(receipt["status"], "invalid_model_response")
        self.assertEqual(receipt["status_class"], "2xx")
        self.assertEqual(receipt["content_type"], "text/plain")
        self.assertEqual(receipt["response_bytes_read"], len(body))
        self.assertEqual(receipt["error_category"], "JSONDecodeError")
        self.assertNotIn("STUB-MARKER", stdout)

    def test_success_receipt_carries_five_fields(self):
        payload = {"id":"test","output":[{"content":[{"type":"output_text","text":"AUREX_API_OK"}]}],"usage":{"total_tokens":3}}
        body = json.dumps(payload).encode()
        class JsonResponse:
            status = 200
            headers = {"Content-Type": "application/json"}
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def read(self, *args):
                return body
        code, stdout = self.probe_output(return_value=JsonResponse())
        self.assertEqual(code, 0)
        receipt = self.receipt_from(stdout)
        for key in self.RECEIPT_KEYS:
            self.assertIn(key, receipt)
        self.assertEqual(receipt["status"], "valid_model_response")
        self.assertEqual(receipt["stage"], "model")
        self.assertEqual(receipt["status_class"], "2xx")
        self.assertEqual(receipt["content_type"], "application/json")
        self.assertEqual(receipt["response_bytes_read"], len(body))
        self.assertIsNone(receipt["error_category"])
        self.assertTrue(receipt["test_passed"])

if __name__ == "__main__":
    unittest.main()
