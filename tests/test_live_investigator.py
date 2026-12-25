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

import experiments.live_investigator as live_investigator
from experiments.live_investigator import DispatchStats, investigate


class FakeResponse:
    def __init__(self, body, status=200, content_type="application/json; charset=utf-8"):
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


def json_body(payload):
    return json.dumps(payload).encode("utf-8")


class LiveInvestigatorReceiptTests(unittest.TestCase):
    RECEIPT_KEYS = ("stage", "status_class", "content_type", "response_bytes_read",
                    "error_category")

    def run_investigator(self, response, env=None):
        with tempfile.TemporaryDirectory() as td:
            report_path = Path(td) / "live-investigation.json"
            out = io.StringIO()
            code = 0
            env = env or {}
            if callable(response) or isinstance(response, BaseException):
                urlopen_kwargs = {"side_effect": response}
            else:
                urlopen_kwargs = {"return_value": response}
            with patch.object(live_investigator, "REPORT", report_path):
                with patch.dict(os.environ, env, clear=False):
                    with patch("experiments.live_investigator.urllib.request.urlopen",
                               **urlopen_kwargs):
                        with contextlib.redirect_stdout(out):
                            try:
                                live_investigator.main()
                            except SystemExit as exc:
                                code = exc.code
            report_text = report_path.read_text(encoding="utf-8") if report_path.exists() else ""
            report = json.loads(report_text) if report_text else None
            printed = json.loads(out.getvalue()) if out.getvalue().strip() else None
            return code, out.getvalue(), report, report_text, printed

    def assert_five_fields(self, receipt_row):
        for key in self.RECEIPT_KEYS:
            self.assertIn(key, receipt_row)
        self.assertFalse(receipt_row["response_body_recorded"])

    def test_success_writes_and_prints_one_receipt(self):
        runs_body = json_body({"workflow_runs": [
            {"id": 11, "name": "Aurex heartbeat", "status": "completed",
             "conclusion": "failure", "html_url": "https://github.com/run/11"},
            {"id": 12, "name": "Aurex agent cycle", "status": "completed",
             "conclusion": "success", "html_url": "https://github.com/run/12"},
        ]})
        jobs_body = json_body({"jobs": [{"name": "heartbeat", "steps": [
            {"name": "Run safe heartbeat", "conclusion": "failure"},
            {"name": "Persist verified state", "conclusion": "skipped"},
        ]}]})
        requests_seen = []

        def respond(request, timeout=None):
            requests_seen.append(request)
            if request.full_url.endswith("/jobs"):
                return FakeResponse(jobs_body)
            return FakeResponse(runs_body)

        code, stdout, report, report_text, printed = self.run_investigator(
            respond, env={"GITHUB_TOKEN": "ghs_SECRETTOKEN123"})
        self.assertEqual(code, 0)
        self.assertEqual(printed, report)
        self.assertEqual(report["status"], "observed")
        self.assertEqual(report["runs_inspected"], 2)
        self.assertEqual(len(report["failures"]), 1)
        finding = report["failures"][0]
        self.assertEqual(finding["run_id"], 11)
        self.assertEqual(finding["failed_steps"],
                         [{"job": "heartbeat", "step": "Run safe heartbeat"}])
        receipt_row = report["receipt"]
        self.assert_five_fields(receipt_row)
        self.assertEqual(receipt_row["status"], "ok")
        self.assertEqual(receipt_row["stage"], "live_investigation")
        self.assertEqual(receipt_row["http_status"], 200)
        self.assertEqual(receipt_row["status_class"], "2xx")
        self.assertEqual(receipt_row["content_type"], "application/json")
        self.assertEqual(receipt_row["response_bytes_read"], len(runs_body) + len(jobs_body))
        self.assertIsNone(receipt_row["error_category"])
        self.assertEqual(receipt_row["responses_read"], 2)
        self.assertEqual(len(requests_seen), 2)
        self.assertEqual(requests_seen[0].get_header("Authorization"),
                         "Bearer ghs_SECRETTOKEN123")
        self.assertNotIn("SECRETTOKEN", stdout)
        self.assertNotIn("SECRETTOKEN", report_text)

    def test_http_error_receipt_counts_error_body_without_recording_it(self):
        marker = b'{"message":"SECRET-MARKER-403"}'
        headers = Message()
        headers["Content-Type"] = "application/json; charset=utf-8"
        error = urllib.error.HTTPError(
            live_investigator.API, 403, "Forbidden", headers, io.BytesIO(marker))
        code, stdout, report, report_text, _ = self.run_investigator(error)
        self.assertEqual(code, "Live investigation failed")
        self.assertNotIn("SECRET-MARKER", stdout)
        self.assertNotIn("SECRET-MARKER", report_text)
        self.assertEqual(report["status"], "error")
        self.assertEqual(report["error_category"], "HTTPError")
        self.assertEqual(report["failures"], [])
        receipt_row = report["receipt"]
        self.assert_five_fields(receipt_row)
        self.assertEqual(receipt_row["status"], "http_error")
        self.assertEqual(receipt_row["http_status"], 403)
        self.assertEqual(receipt_row["status_class"], "4xx")
        self.assertEqual(receipt_row["content_type"], "application/json")
        self.assertEqual(receipt_row["response_bytes_read"], len(marker))
        self.assertEqual(receipt_row["error_category"], "HTTPError")
        self.assertEqual(receipt_row["responses_read"], 0)

    def test_timeout_receipt_redacts_exception_text(self):
        error = TimeoutError("timed out talking to https://private/host")
        code, stdout, report, report_text, _ = self.run_investigator(error)
        self.assertEqual(code, "Live investigation failed")
        self.assertNotIn("private/host", stdout)
        self.assertNotIn("private/host", report_text)
        receipt_row = report["receipt"]
        self.assert_five_fields(receipt_row)
        self.assertEqual(receipt_row["status"], "transport_error")
        self.assertEqual(receipt_row["status_class"], "no_response")
        self.assertEqual(receipt_row["content_type"], "")
        self.assertEqual(receipt_row["response_bytes_read"], 0)
        self.assertEqual(receipt_row["error_category"], "TimeoutError")
        self.assertEqual(report["error_category"], "TimeoutError")

    def test_html_200_is_invalid_json_receipt(self):
        body = b"<html>STUB-MARKER-OK</html>"
        response = FakeResponse(body, status=200, content_type="text/html; charset=utf-8")
        code, stdout, report, report_text, _ = self.run_investigator(response)
        self.assertEqual(code, "Live investigation failed")
        self.assertNotIn("STUB-MARKER", stdout)
        self.assertNotIn("STUB-MARKER", report_text)
        receipt_row = report["receipt"]
        self.assert_five_fields(receipt_row)
        self.assertEqual(receipt_row["status"], "invalid_json_response")
        self.assertEqual(receipt_row["status_class"], "2xx")
        self.assertEqual(receipt_row["content_type"], "text/html")
        self.assertEqual(receipt_row["response_bytes_read"], len(body))
        self.assertEqual(receipt_row["error_category"], "JSONDecodeError")
        self.assertEqual(receipt_row["responses_read"], 1)

    def test_unexpected_runs_payload_is_receipted(self):
        body = json_body({"message": "STRUCT-MARKER not a runs list"})
        response = FakeResponse(body)
        code, stdout, report, report_text, _ = self.run_investigator(response)
        self.assertEqual(code, "Live investigation failed")
        self.assertNotIn("STRUCT-MARKER", stdout)
        self.assertNotIn("STRUCT-MARKER", report_text)
        receipt_row = report["receipt"]
        self.assert_five_fields(receipt_row)
        self.assertEqual(receipt_row["status"], "unexpected_response")
        self.assertEqual(receipt_row["status_class"], "2xx")
        self.assertEqual(receipt_row["content_type"], "application/json")
        self.assertEqual(receipt_row["response_bytes_read"], len(body))
        self.assertEqual(receipt_row["error_category"], "UnexpectedRunsPayload")

    def test_unexpected_jobs_payload_is_receipted(self):
        runs_body = json_body({"workflow_runs": [{"id": 21, "name": "wf", "status": "completed",
                                                 "conclusion": "failure",
                                                 "html_url": "https://github.com/run/21"}]})
        jobs_body = json_body({"jobs": "JOBSTRUCT-MARKER"})

        def respond(request, timeout=None):
            if request.full_url.endswith("/jobs"):
                return FakeResponse(jobs_body)
            return FakeResponse(runs_body)

        code, stdout, report, report_text, _ = self.run_investigator(respond)
        self.assertEqual(code, "Live investigation failed")
        self.assertNotIn("JOBSTRUCT-MARKER", stdout)
        self.assertNotIn("JOBSTRUCT-MARKER", report_text)
        receipt_row = report["receipt"]
        self.assert_five_fields(receipt_row)
        self.assertEqual(receipt_row["status"], "unexpected_response")
        self.assertEqual(receipt_row["response_bytes_read"], len(runs_body) + len(jobs_body))
        self.assertEqual(receipt_row["error_category"], "UnexpectedJobsPayload")
        self.assertEqual(receipt_row["responses_read"], 2)

    def test_second_call_http_error_keeps_total_count_in_dispatch_receipt(self):
        runs_body = json_body({"workflow_runs": [{"id": 31, "name": "wf", "status": "completed",
                                                 "conclusion": "failure",
                                                 "html_url": "https://github.com/run/31"}]})
        marker = b'{"message":"SECOND-MARKER-500"}'
        headers = Message()
        headers["Content-Type"] = "application/json; charset=utf-8"
        error = urllib.error.HTTPError(
            live_investigator.API + "/actions/runs/31/jobs", 500, "Server Error",
            headers, io.BytesIO(marker))
        calls = {"n": 0}

        def respond(request, timeout=None):
            calls["n"] += 1
            if calls["n"] == 1:
                return FakeResponse(runs_body)
            raise error

        code, stdout, report, report_text, _ = self.run_investigator(respond)
        self.assertEqual(code, "Live investigation failed")
        self.assertNotIn("SECOND-MARKER", stdout)
        self.assertNotIn("SECOND-MARKER", report_text)
        receipt_row = report["receipt"]
        self.assert_five_fields(receipt_row)
        self.assertEqual(receipt_row["status"], "http_error")
        self.assertEqual(receipt_row["http_status"], 500)
        self.assertEqual(receipt_row["status_class"], "5xx")
        self.assertEqual(receipt_row["response_bytes_read"], len(runs_body) + len(marker))
        self.assertEqual(receipt_row["error_category"], "HTTPError")
        self.assertEqual(receipt_row["responses_read"], 1)

    def test_oversize_response_is_receipted(self):
        body = b'{"workflow_runs": [' + b"x" * 100
        with patch.object(live_investigator, "MAX_BYTES", 16):
            code, stdout, report, report_text, _ = self.run_investigator(FakeResponse(body))
        self.assertEqual(code, "Live investigation failed")
        self.assertNotIn("xxxx", stdout)
        self.assertNotIn("xxxx", report_text)
        receipt_row = report["receipt"]
        self.assert_five_fields(receipt_row)
        self.assertEqual(receipt_row["status"], "oversize_response")
        self.assertEqual(receipt_row["response_bytes_read"], 17)
        self.assertEqual(receipt_row["error_category"], "OversizeResponse")
        self.assertEqual(receipt_row["status_class"], "2xx")


class LiveInvestigatorApiTests(unittest.TestCase):
    def test_investigate_counts_requests_in_stats(self):
        runs_body = json_body({"workflow_runs": [{"id": 41, "name": "wf", "status": "completed",
                                                 "conclusion": "failure",
                                                 "html_url": "https://github.com/run/41"}]})
        jobs_body = json_body({"jobs": [{"name": "j", "steps": [
            {"name": "s", "conclusion": "failure"}]}]})

        def respond(request, timeout=None):
            if request.full_url.endswith("/jobs"):
                return FakeResponse(jobs_body)
            return FakeResponse(runs_body)

        stats = DispatchStats()
        with patch("experiments.live_investigator.urllib.request.urlopen", side_effect=respond):
            report = investigate(stats)
        self.assertEqual(len(report["failures"]), 1)
        self.assertEqual(stats.responses_read, 2)
        self.assertEqual(stats.bytes_read, len(runs_body) + len(jobs_body))
        self.assertEqual(stats.http_status, 200)
        self.assertEqual(stats.content_type, "application/json")

    def test_empty_runs_reports_no_data(self):
        body = json_body({"workflow_runs": []})
        code_out = io.StringIO()
        with tempfile.TemporaryDirectory() as td:
            report_path = Path(td) / "live-investigation.json"
            with patch.object(live_investigator, "REPORT", report_path):
                with patch("experiments.live_investigator.urllib.request.urlopen",
                           return_value=FakeResponse(body)):
                    with contextlib.redirect_stdout(code_out):
                        live_investigator.main()
            report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(report["status"], "no_data")
        self.assertEqual(report["runs_inspected"], 0)
        self.assertEqual(report["receipt"]["response_bytes_read"], len(body))


if __name__ == "__main__":
    unittest.main()
