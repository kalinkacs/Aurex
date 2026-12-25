"""Inspect live GitHub Actions runs and produce an evidence-backed failure report.

No fixtures, no model call, no issue posting. The report cites real run URLs.

Every dispatch writes and prints one receipt carrying the five-field law:
stage, HTTP status class, content type, response byte count and a redacted
exception category. Payload bytes are counted, never recorded, and no
exception text, header value or credential reaches the report, receipt or
stdout. The optional GITHUB_TOKEN travels only in the Authorization header.
"""
import json
import os
import urllib.request
from datetime import datetime, timezone
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError

API = "https://api.github.com/repos/kalinkacs/Aurex"
REPORT = Path(os.environ.get("AUREX_LIVE_REPORT", "receipts/live-investigation.json"))
STAGE = "live_investigation"
MAX_BYTES = 2 * 1024 * 1024
BODY_READ_LIMIT = 4096


def status_class(http_status):
    """Bucket an HTTP status into its class name, or 'no_response' when none arrived."""
    if not isinstance(http_status, int):
        return "no_response"
    return str(http_status // 100) + "xx"


def media_type(headers):
    """Return the bare media type from headers, tolerating missing headers."""
    try:
        value = headers.get("Content-Type") or ""
    except (AttributeError, TypeError):
        return ""
    return value.split(";", 1)[0].strip()


def receipt(status, http_status=None, content_type="", byte_count=0, error_category=None,
            responses_read=0):
    """Build the one-dispatch receipt with the five law fields always present.

    byte_count is a length, not content: no payload bytes reach the receipt.
    """
    return {
        "status": status,
        "stage": STAGE,
        "http_status": http_status,
        "status_class": status_class(http_status),
        "content_type": content_type,
        "response_bytes_read": byte_count,
        "error_category": error_category,
        "response_body_recorded": False,
        "responses_read": responses_read,
    }


def _count_error_body(exc):
    """Return the error body length without recording the body; close the stream."""
    try:
        return len(exc.read(BODY_READ_LIMIT))
    except (OSError, ValueError, AttributeError):
        return 0
    finally:
        try:
            exc.close()
        except Exception:
            pass


class InvestigateFailed(RuntimeError):
    """One investigation death carrying its redacted five-field receipt."""

    def __init__(self, receipt_row):
        self.receipt = receipt_row
        super().__init__(
            "AUREX_INVESTIGATION_FAILED stage={0} status={1} status_class={2} "
            "content_type={3} bytes={4} type={5}".format(
                receipt_row["stage"], receipt_row["status"],
                receipt_row["status_class"], receipt_row["content_type"],
                receipt_row["response_bytes_read"], receipt_row["error_category"]))


class DispatchStats:
    """Per-dispatch accounting for the single receipt: responses and bytes read."""

    def __init__(self):
        self.responses_read = 0
        self.bytes_read = 0
        self.http_status = None
        self.content_type = ""


def _failed(stats, status, error_category, http_status=None, content_type="",
            byte_count=None):
    return InvestigateFailed(receipt(
        status,
        http_status=http_status,
        content_type=content_type,
        byte_count=stats.bytes_read if byte_count is None else byte_count,
        error_category=error_category,
        responses_read=stats.responses_read,
    ))


def get_json(url, stats=None, timeout=25):
    """Fetch one GitHub API URL; return parsed JSON or raise InvestigateFailed."""
    if stats is None:
        stats = DispatchStats()
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "Aurex-live-investigator"}
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = "Bearer " + token
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            http_status = getattr(response, "status", None)
            content_type = media_type(getattr(response, "headers", None))
            raw = response.read(MAX_BYTES + 1)
    except HTTPError as exc:
        body_bytes = _count_error_body(exc)
        stats.bytes_read += body_bytes
        stats.http_status = exc.code
        stats.content_type = media_type(getattr(exc, "headers", None))
        raise _failed(stats, "http_error", "HTTPError",
                      http_status=exc.code, content_type=stats.content_type) from None
    except (URLError, TimeoutError, OSError, HTTPException) as exc:
        raise _failed(stats, "transport_error", type(exc).__name__) from None
    stats.responses_read += 1
    stats.http_status = http_status
    stats.content_type = content_type
    if len(raw) > MAX_BYTES:
        raise _failed(stats, "oversize_response", "OversizeResponse",
                      http_status=http_status, content_type=content_type,
                      byte_count=stats.bytes_read + len(raw))
    stats.bytes_read += len(raw)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _failed(stats, "invalid_json_response", type(exc).__name__,
                      http_status=http_status, content_type=content_type) from None
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise _failed(stats, "invalid_json_response", type(exc).__name__,
                      http_status=http_status, content_type=content_type) from None


def investigate(stats=None):
    """Return the inspection report, or raise InvestigateFailed with one receipt."""
    if stats is None:
        stats = DispatchStats()
    runs_payload = get_json(API + "/actions/runs?per_page=30", stats)
    if not isinstance(runs_payload, dict) or not isinstance(runs_payload.get("workflow_runs"), list):
        raise _failed(stats, "unexpected_response", "UnexpectedRunsPayload",
                      http_status=stats.http_status, content_type=stats.content_type)
    runs = runs_payload["workflow_runs"]
    findings = []
    for run in runs:
        if not isinstance(run, dict):
            continue
        if run.get("status") != "completed" or run.get("conclusion") != "failure":
            continue
        jobs_payload = get_json(API + "/actions/runs/" + str(run.get("id")) + "/jobs", stats)
        if not isinstance(jobs_payload, dict) or not isinstance(jobs_payload.get("jobs"), list):
            raise _failed(stats, "unexpected_response", "UnexpectedJobsPayload",
                          http_status=stats.http_status, content_type=stats.content_type)
        jobs = jobs_payload["jobs"]
        failed_steps = []
        for job in jobs:
            if not isinstance(job, dict):
                continue
            for step in job.get("steps") or []:
                if isinstance(step, dict) and step.get("conclusion") == "failure":
                    failed_steps.append({"job": job.get("name"), "step": step.get("name")})
        findings.append({
            "workflow": run.get("name"), "run_id": run.get("id"),
            "run_url": run.get("html_url"), "conclusion": run.get("conclusion"),
            "failed_steps": failed_steps,
            "hypothesis": "Investigate the named failed steps; job metadata alone does not establish root cause",
        })
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source": API + "/actions/runs?per_page=30",
        "runs_inspected": len(runs),
        "failures": findings,
        "status": "observed" if runs else "no_data",
        "model_invoked": False,
        "limitations": "Metadata inspection only; no model reasoning or automatic fixes",
    }


def main():
    stats = DispatchStats()
    try:
        report = investigate(stats)
    except InvestigateFailed as exc:
        row = exc.receipt
        report = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "source": API + "/actions/runs?per_page=30",
            "runs_inspected": 0,
            "failures": [],
            "status": "error",
            "error_category": row["error_category"],
            "model_invoked": False,
            "limitations": "Metadata inspection only; no model reasoning or automatic fixes",
            "receipt": row,
        }
    else:
        row = receipt("ok", http_status=stats.http_status, content_type=stats.content_type,
                      byte_count=stats.bytes_read, responses_read=stats.responses_read)
        report = dict(report)
        report["receipt"] = row
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    tmp = REPORT.with_suffix(".tmp")
    tmp.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    tmp.replace(REPORT)
    print(json.dumps(report, indent=2))
    if report["status"] == "error":
        raise SystemExit("Live investigation failed")


if __name__ == "__main__":
    main()
