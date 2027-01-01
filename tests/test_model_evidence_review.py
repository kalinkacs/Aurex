"""Receipt law on experiments/model_evidence_review.py (#6).

One dispatch produces one receipt carrying stage, HTTP status class, content
type, response byte count and a redacted exception category. Payload bytes
and exception text never reach the receipt, the file, or stderr.
"""
import contextlib
import io
import json
import os
import tempfile
import unittest
import urllib.error
from email.message import Message
from pathlib import Path
from unittest.mock import patch

from experiments import model_evidence_review as review

RECEIPT_KEYS = ("stage", "status_class", "content_type", "response_bytes_read", "error_category")
JOBS = {"jobs": [{"name": "analyze", "conclusion": "skipped"},
                 {"name": "healthcheck", "conclusion": "success"}]}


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


def http_error(code, content_type, body):
    headers = Message()
    headers["Content-Type"] = content_type
    return urllib.error.HTTPError(
        "https://models.github.ai/inference/chat/completions", code, "error",
        headers, io.BytesIO(body))


def model_body(answer):
    return json.dumps({"choices": [{"message": {"content": json.dumps(answer)}}]}).encode("utf-8")


class ReceiptLawTests(unittest.TestCase):
    def assert_receipt(self, row, status):
        for key in RECEIPT_KEYS:
            self.assertIn(key, row)
        self.assertEqual(row["status"], status)
        self.assertFalse(row["response_body_recorded"])

    def test_valid_json_returns_data_and_receipt(self):
        body = b'{"jobs": []}'
        with patch("experiments.model_evidence_review.urllib.request.urlopen",
                   return_value=FakeResponse(200, "application/json; charset=utf-8", body)):
            parsed, row = review.call_json("https://api.github.com/x", "t", stage="github")
        self.assertEqual(parsed, {"jobs": []})
        self.assert_receipt(row, "valid_model_response")
        self.assertEqual(row["stage"], "github")
        self.assertEqual(row["status_class"], "2xx")
        self.assertEqual(row["content_type"], "application/json")
        self.assertEqual(row["response_bytes_read"], len(body))

    def test_http_error_receipt_counts_bytes_but_hides_body(self):
        secret = b'{"error": "secret-payload-token"}'
        with patch("experiments.model_evidence_review.urllib.request.urlopen",
                   side_effect=http_error(500, "application/json", secret)):
            with self.assertRaises(review.CallFailed) as caught:
                review.call_json(review.MODELS, "t", {"model": "m"}, stage="model")
        row = caught.exception.receipt
        self.assert_receipt(row, "http_error")
        self.assertEqual(row["stage"], "model")
        self.assertEqual(row["http_status"], 500)
        self.assertEqual(row["status_class"], "5xx")
        self.assertEqual(row["content_type"], "application/json")
        self.assertEqual(row["response_bytes_read"], len(secret))
        self.assertEqual(row["error_category"], "HTTPError")
        self.assertNotIn("secret-payload-token", str(caught.exception))

    def test_transport_error_receipt_has_five_fields(self):
        with patch("experiments.model_evidence_review.urllib.request.urlopen",
                   side_effect=urllib.error.URLError("connect failed to secret-host")):
            with self.assertRaises(review.CallFailed) as caught:
                review.call_json(review.MODELS, "t", {"model": "m"}, stage="model")
        row = caught.exception.receipt
        self.assert_receipt(row, "transport_error")
        self.assertEqual(row["stage"], "model")
        self.assertIsNone(row["http_status"])
        self.assertEqual(row["status_class"], "no_response")
        self.assertEqual(row["error_category"], "URLError")
        self.assertNotIn("secret-host", str(caught.exception))

    def test_non_json_200_is_invalid_model_response_receipt(self):
        body = b"<html>sign in to continue</html>"
        with patch("experiments.model_evidence_review.urllib.request.urlopen",
                   return_value=FakeResponse(200, "text/html; charset=utf-8", body)):
            with self.assertRaises(review.CallFailed) as caught:
                review.call_json(review.MODELS, "t", {"model": "m"}, stage="model")
        row = caught.exception.receipt
        self.assert_receipt(row, "invalid_model_response")
        self.assertEqual(row["stage"], "model")
        self.assertEqual(row["status_class"], "2xx")
        self.assertEqual(row["content_type"], "text/html")
        self.assertEqual(row["response_bytes_read"], len(body))
        self.assertEqual(row["error_category"], "JSONDecodeError")

    def test_github_stage_non_json_is_invalid_api_response(self):
        body = b"not json"
        with patch("experiments.model_evidence_review.urllib.request.urlopen",
                   return_value=FakeResponse(200, "text/plain", body)):
            with self.assertRaises(review.CallFailed) as caught:
                review.call_json("https://api.github.com/x", "t", stage="github")
        row = caught.exception.receipt
        self.assert_receipt(row, "invalid_api_response")
        self.assertEqual(row["stage"], "github")
        self.assertEqual(row["response_bytes_read"], len(body))


class InvestigateReceiptTests(unittest.TestCase):
    def run_investigate(self, responses):
        with patch.dict(os.environ, {"GITHUB_TOKEN": "test-token", "AUREX_MODEL": "test-model"}):
            with patch("experiments.model_evidence_review.urllib.request.urlopen",
                       side_effect=responses):
                return review.investigate()

    def test_missing_token_is_configuration_receipt(self):
        env = {key: value for key, value in os.environ.items() if key != "GITHUB_TOKEN"}
        with patch.dict(os.environ, env, clear=True):
            with self.assertRaises(review.CallFailed) as caught:
                review.investigate()
        row = caught.exception.receipt
        for key in RECEIPT_KEYS:
            self.assertIn(key, row)
        self.assertEqual(row["stage"], "config")
        self.assertEqual(row["status"], "configuration_error")
        self.assertEqual(row["error_category"], "MissingGitHubToken")
        self.assertEqual(row["status_class"], "no_response")

    def test_verdict_not_boolean_carries_model_receipt(self):
        model = fake_json(model_body({"model_executed": "yes", "cited_jobs": ["analyze"]}))
        with self.assertRaises(review.CallFailed) as caught:
            self.run_investigate([fake_json(JOBS), model])
        row = caught.exception.receipt
        for key in RECEIPT_KEYS:
            self.assertIn(key, row)
        self.assertEqual(row["stage"], "model")
        self.assertEqual(row["status"], "invalid_model_response")
        self.assertEqual(row["error_category"], "VerdictNotBoolean")
        self.assertEqual(row["status_class"], "2xx")
        self.assertEqual(row["content_type"], "application/json")
        self.assertGreater(row["response_bytes_read"], 0)

    def test_unparseable_model_content_carries_receipt(self):
        body = json.dumps({"choices": [{"message": {"content": "the model wrote prose"}}]}).encode("utf-8")
        with self.assertRaises(review.CallFailed) as caught:
            self.run_investigate([fake_json(JOBS), fake_json(body)])
        row = caught.exception.receipt
        self.assertEqual(row["status"], "invalid_model_response")
        self.assertEqual(row["error_category"], "JSONDecodeError")
        self.assertEqual(row["stage"], "model")
        self.assertEqual(row["response_bytes_read"], len(body))

    def test_verdict_contradicts_metadata_carries_receipt(self):
        answer = {"model_executed": False, "cited_jobs": ["analyze"]}
        jobs = {"jobs": [{"name": "analyze", "conclusion": "success"},
                         {"name": "healthcheck", "conclusion": "success"}]}
        with self.assertRaises(review.CallFailed) as caught:
            self.run_investigate([fake_json(jobs), fake_json(model_body(answer))])
        self.assertEqual(caught.exception.receipt["error_category"], "VerdictContradictsMetadata")

    def test_agreed_verdict_returns_record_with_five_fields(self):
        answer = {"model_executed": False, "cited_jobs": ["analyze"], "reason": "skipped"}
        record = self.run_investigate([fake_json(JOBS), fake_json(model_body(answer))])
        for key in RECEIPT_KEYS:
            self.assertIn(key, record)
        self.assertEqual(record["status"], "valid_model_response")
        self.assertEqual(record["stage"], "model")
        self.assertEqual(record["status_class"], "2xx")
        self.assertTrue(record["model_invoked"])
        self.assertEqual(record["independent_job_check"], "pass")
        self.assertFalse(record["verified_model_job_executed"])
        self.assertFalse(record["response_body_recorded"])


def fake_json(payload):
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
    return FakeResponse(200, "application/json", body)


class RunCliTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def run_capture(self, stdout):
        with contextlib.redirect_stdout(stdout):
            return review.run_cli()

    def test_model_http_error_prints_one_receipt_and_hides_body(self):
        secret = b'{"error": "secret-payload-token"}'
        responses = [fake_json(JOBS), http_error(401, "application/json", secret)]
        stdout = io.StringIO()
        with patch.dict(os.environ, {"GITHUB_TOKEN": "test-token", "AUREX_MODEL": "test-model"}):
            with patch("experiments.model_evidence_review.Path",
                       side_effect=lambda value: Path(self.tmp) / value):
                with patch("experiments.model_evidence_review.urllib.request.urlopen",
                           side_effect=responses):
                    code = self.run_capture(stdout)
        lines = [line for line in stdout.getvalue().splitlines() if line.strip()]
        self.assertEqual(code, 1)
        self.assertEqual(len(lines), 1)
        row = json.loads(lines[0])
        self.assertEqual(row["status"], "http_error")
        self.assertEqual(row["stage"], "model")
        self.assertEqual(row["status_class"], "4xx")
        self.assertEqual(row["response_bytes_read"], len(secret))
        self.assertEqual(row["error_category"], "HTTPError")
        self.assertNotIn("secret-payload-token", stdout.getvalue())
        saved = json.loads((Path(self.tmp) / "receipts" / "model-evidence-review.json").read_text())
        self.assertEqual(saved["experiment"], "model-evidence-review")
        self.assertEqual(saved["status"], "failed")
        self.assertEqual(saved["error_type"], "HTTPError")
        self.assertEqual(saved["stage"], "model")
        self.assertEqual(saved["status_class"], "4xx")
        self.assertEqual(saved["content_type"], "application/json")
        self.assertEqual(saved["response_bytes_read"], len(secret))
        self.assertNotIn("secret-payload-token", json.dumps(saved))
        self.assertNotIn("error", saved)

    def test_unexpected_error_prints_redacted_receipt(self):
        stdout = io.StringIO()
        with patch("experiments.model_evidence_review.Path",
                   side_effect=lambda value: Path(self.tmp) / value):
            with patch("experiments.model_evidence_review.investigate",
                       side_effect=RuntimeError("secret detail string")):
                code = self.run_capture(stdout)
        lines = [line for line in stdout.getvalue().splitlines() if line.strip()]
        self.assertEqual(code, 1)
        self.assertEqual(len(lines), 1)
        row = json.loads(lines[0])
        self.assertEqual(row["status"], "unexpected_error")
        self.assertEqual(row["stage"], "runtime")
        self.assertEqual(row["error_category"], "RuntimeError")
        self.assertEqual(row["status_class"], "no_response")
        self.assertNotIn("secret detail string", stdout.getvalue())
        saved = json.loads((Path(self.tmp) / "receipts" / "model-evidence-review.json").read_text())
        self.assertNotIn("secret detail string", json.dumps(saved))

    def test_success_writes_receipt_and_prints_pass_line(self):
        stdout = io.StringIO()
        answer = {"model_executed": False, "cited_jobs": ["analyze"], "reason": "skipped"}
        responses = [fake_json(JOBS), fake_json(model_body(answer))]
        with patch.dict(os.environ, {"GITHUB_TOKEN": "test-token", "AUREX_MODEL": "test-model"}):
            with patch("experiments.model_evidence_review.Path",
                       side_effect=lambda value: Path(self.tmp) / value):
                with patch("experiments.model_evidence_review.urllib.request.urlopen",
                           side_effect=responses):
                    code = self.run_capture(stdout)
        text = stdout.getvalue()
        self.assertEqual(code, 0)
        self.assertTrue(text.startswith("MODEL_EVIDENCE_REVIEW_PASS "))
        saved = json.loads((Path(self.tmp) / "receipts" / "model-evidence-review.json").read_text())
        self.assertEqual(saved["status"], "valid_model_response")
        self.assertEqual(saved["stage"], "model")
        self.assertEqual(saved["status_class"], "2xx")
        self.assertEqual(saved["error_category"], None)
        self.assertFalse(saved["response_body_recorded"])


if __name__ == "__main__":
    unittest.main()
