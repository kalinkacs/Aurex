import contextlib
import io
import json
import tempfile
import unittest
import urllib.error
from email.message import Message
from pathlib import Path
from unittest.mock import patch

from experiments import two_agent_exchange as exchange

RECEIPT_KEYS = ("stage", "status_class", "content_type", "response_bytes_read", "error_category")


class FakeResponse:
    def __init__(self, status, content_type, body):
        self.status = status
        self.headers = {"Content-Type": content_type}
        self.body = body

    def read(self, limit=None):
        if limit is None:
            return self.body
        return self.body[:limit]

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


class FakeServer:
    def __init__(self, returncode=None):
        self.returncode = returncode
        self.terminated = False
        self.killed = False

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self.killed = True


def http_error(code, content_type, body):
    headers = Message()
    headers["Content-Type"] = content_type
    return urllib.error.HTTPError(
        "http://127.0.0.1:18081/v1/chat/completions", code, "error",
        headers, io.BytesIO(body))


class ReceiptLawTests(unittest.TestCase):
    def assert_receipt(self, row, status):
        for key in RECEIPT_KEYS:
            self.assertIn(key, row)
        self.assertEqual(row["status"], status)
        self.assertFalse(row["response_body_recorded"])

    def test_valid_json_returns_data_and_receipt(self):
        body = b'{"status": "ok"}'
        with patch("experiments.two_agent_exchange.urllib.request.urlopen",
                   return_value=FakeResponse(200, "application/json; charset=utf-8", body)):
            parsed, row = exchange.request("/health", timeout=2, stage="health")
        self.assertEqual(parsed, {"status": "ok"})
        self.assert_receipt(row, "valid_model_response")
        self.assertEqual(row["stage"], "health")
        self.assertEqual(row["status_class"], "2xx")
        self.assertEqual(row["content_type"], "application/json")
        self.assertEqual(row["response_bytes_read"], len(body))

    def test_http_error_receipt_counts_bytes_but_hides_body(self):
        secret = b'{"error": "secret-payload-token"}'
        with patch("experiments.two_agent_exchange.urllib.request.urlopen",
                   side_effect=http_error(500, "application/json", secret)):
            with self.assertRaises(exchange.CallFailed) as caught:
                exchange.request("/v1/chat/completions", {"model": "local-qwen"}, timeout=5)
        row = caught.exception.receipt
        self.assert_receipt(row, "http_error")
        self.assertEqual(row["stage"], "model")
        self.assertEqual(row["http_status"], 500)
        self.assertEqual(row["status_class"], "5xx")
        self.assertEqual(row["content_type"], "application/json")
        self.assertEqual(row["response_bytes_read"], len(secret))
        self.assertEqual(row["error_category"], "HTTPError")
        self.assertNotIn("secret-payload-token", json.dumps(row))
        self.assertNotIn("secret-payload-token", str(caught.exception))

    def test_transport_error_receipt_has_no_response_class(self):
        with patch("experiments.two_agent_exchange.urllib.request.urlopen",
                   side_effect=urllib.error.URLError("connection refused")):
            with self.assertRaises(exchange.CallFailed) as caught:
                exchange.request("/v1/chat/completions", {"model": "local-qwen"}, timeout=5)
        row = caught.exception.receipt
        self.assert_receipt(row, "transport_error")
        self.assertIsNone(row["http_status"])
        self.assertEqual(row["status_class"], "no_response")
        self.assertEqual(row["error_category"], "URLError")

    def test_non_json_200_receipt_marks_invalid_model_response(self):
        body = b'<html>oops not json</html>'
        with patch("experiments.two_agent_exchange.urllib.request.urlopen",
                   return_value=FakeResponse(200, "text/plain", body)):
            with self.assertRaises(exchange.CallFailed) as caught:
                exchange.request("/v1/chat/completions", {"model": "local-qwen"}, timeout=5)
        row = caught.exception.receipt
        self.assert_receipt(row, "invalid_model_response")
        self.assertEqual(row["status_class"], "2xx")
        self.assertEqual(row["content_type"], "text/plain")
        self.assertEqual(row["response_bytes_read"], len(body))
        self.assertEqual(row["error_category"], "JSONDecodeError")
        self.assertNotIn("oops not json", json.dumps(row))

    def test_malformed_completion_shape_carries_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(exchange, "OUT", Path(tmp)):
                with patch("experiments.two_agent_exchange.urllib.request.urlopen",
                           return_value=FakeResponse(200, "application/json", b'{"choices": []}')):
                    with self.assertRaises(exchange.CallFailed) as caught:
                        exchange.ask("agent-a", "system", "user")
        row = caught.exception.receipt
        self.assert_receipt(row, "invalid_model_response")
        self.assertEqual(row["status_class"], "2xx")
        self.assertEqual(row["error_category"], "IndexError")

    def test_unmeaningful_completion_carries_receipt(self):
        payload = json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode("utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(exchange, "OUT", Path(tmp)):
                with patch("experiments.two_agent_exchange.urllib.request.urlopen",
                           return_value=FakeResponse(200, "application/json", payload)):
                    with self.assertRaises(exchange.CallFailed) as caught:
                        exchange.ask("agent-a", "system", "user")
        row = caught.exception.receipt
        self.assert_receipt(row, "invalid_model_response")
        self.assertEqual(row["error_category"], "UnmeaningfulCompletion")
        self.assertEqual(row["response_bytes_read"], len(payload))

    def test_run_cli_prints_one_receipt_on_model_http_error(self):
        secret = b'{"error": "secret-payload-token"}'
        server = FakeServer()
        outcomes = [FakeResponse(200, "application/json", b'{"status": "ok"}'),
                    http_error(503, "application/json", secret)]
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(exchange, "OUT", Path(tmp)):
                with patch("experiments.two_agent_exchange.subprocess.Popen", return_value=server):
                    with patch("experiments.two_agent_exchange.urllib.request.urlopen",
                               side_effect=outcomes):
                        captured = io.StringIO()
                        with contextlib.redirect_stdout(captured):
                            code = exchange.run_cli()
        self.assertEqual(code, 1)
        self.assertTrue(server.terminated)
        lines = [line for line in captured.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(lines), 1)
        row = json.loads(lines[0])
        self.assert_receipt(row, "http_error")
        self.assertEqual(row["http_status"], 503)
        self.assertEqual(row["status_class"], "5xx")
        self.assertEqual(row["response_bytes_read"], len(secret))
        self.assertEqual(row["error_category"], "HTTPError")
        self.assertNotIn("secret-payload-token", captured.getvalue())

    def test_run_cli_prints_one_receipt_when_server_exits_early(self):
        server = FakeServer(returncode=2)
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(exchange, "OUT", Path(tmp)):
                with patch("experiments.two_agent_exchange.subprocess.Popen", return_value=server):
                    captured = io.StringIO()
                    with contextlib.redirect_stdout(captured):
                        code = exchange.run_cli()
        self.assertEqual(code, 1)
        lines = [line for line in captured.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(lines), 1)
        row = json.loads(lines[0])
        self.assert_receipt(row, "server_exited")
        self.assertEqual(row["stage"], "server")
        self.assertEqual(row["status_class"], "no_response")
        self.assertEqual(row["error_category"], "ServerExitedEarly")


if __name__ == "__main__":
    unittest.main()
