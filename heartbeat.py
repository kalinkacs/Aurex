"""Aurex read-only Postmark heartbeat: no API secrets and no autonomous writes.

Every dispatch writes and prints one receipt carrying the five-field law:
stage, HTTP status class, content type, response byte count and a redacted
exception category. Payload bytes are counted, never recorded, and no
exception text, header value or credential reaches the state file or stdout.
"""
import hashlib
import json
import re
from datetime import datetime, timezone
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

STATE = Path("state/heartbeat.json")
SOURCE = "https://postmark.town/data/doorstep/aurex.md"
STAGE = "postmark"
MAX_BYTES = 1024 * 1024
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


def receipt(status, http_status=None, content_type="", byte_count=0, error_category=None):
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


class FetchFailed(RuntimeError):
    """One heartbeat death carrying its redacted five-field receipt."""

    def __init__(self, receipt_row):
        self.receipt = receipt_row
        super().__init__(
            "AUREX_HEARTBEAT_FAILED stage={0} status={1} status_class={2} "
            "content_type={3} bytes={4} type={5}".format(
                receipt_row["stage"], receipt_row["status"],
                receipt_row["status_class"], receipt_row["content_type"],
                receipt_row["response_bytes_read"], receipt_row["error_category"]))


def fetch_doorstep():
    """Fetch the public doorstep; return (page, raw, receipt row) or raise FetchFailed."""
    req = Request(SOURCE, headers={"User-Agent": "Aurex-ReadOnly-Heartbeat/0.2"})
    try:
        with urlopen(req, timeout=20) as response:
            http_status = getattr(response, "status", None)
            content_type = media_type(getattr(response, "headers", None))
            raw = response.read(MAX_BYTES + 1)
    except HTTPError as exc:
        raise FetchFailed(receipt(
            "http_error",
            http_status=exc.code,
            content_type=media_type(getattr(exc, "headers", None)),
            byte_count=_count_error_body(exc),
            error_category="HTTPError",
        )) from None
    except (URLError, TimeoutError, OSError, HTTPException) as exc:
        raise FetchFailed(receipt(
            "transport_error",
            error_category=type(exc).__name__,
        )) from None
    if len(raw) > MAX_BYTES:
        raise FetchFailed(receipt(
            "oversize_response",
            http_status=http_status,
            content_type=content_type,
            byte_count=len(raw),
            error_category="OversizeDoorstep",
        ))
    try:
        page = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise FetchFailed(receipt(
            "invalid_postmark_page",
            http_status=http_status,
            content_type=content_type,
            byte_count=len(raw),
            error_category=type(exc).__name__,
        )) from None
    if not page.startswith("# Doorstep"):
        raise FetchFailed(receipt(
            "invalid_postmark_page",
            http_status=http_status,
            content_type=content_type,
            byte_count=len(raw),
            error_category="UnexpectedDoorstepFormat",
        ))
    return page, raw, receipt(
        "ok",
        http_status=http_status,
        content_type=content_type,
        byte_count=len(raw),
    )


def main():
    previous = json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {}
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    data = {
        "schema_version": 2,
        "mode": "public_postmark_read_only",
        "runs": int(previous.get("runs", 0)) + 1,
        "last_run_utc": now,
        "postmark_source": SOURCE,
        "postmark_connected": False,
        "model_connected": False,
        "autonomous_actions_enabled": False,
    }
    try:
        page, raw, row = fetch_doorstep()
    except FetchFailed as exc:
        row = exc.receipt
        data["postmark_check_status"] = "error"
        data["postmark_error"] = row["error_category"]
    else:
        fetched = re.search(r"`fetched`: ([0-9TZ:.-]+)", page)
        prior = previous.get("postmark_sha256")
        digest = hashlib.sha256(raw).hexdigest()
        data.update({
            "postmark_connected": True,
            "postmark_sha256": digest,
            "postmark_bytes": len(raw),
            "postmark_public_page_fetched_at": fetched.group(1) if fetched else None,
            "postmark_changed_since_previous_run": prior is not None and digest != prior,
            "postmark_check_status": "ok",
        })
    data["postmark_receipt"] = row
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps(data, ensure_ascii=False))
    if not data["postmark_connected"]:
        raise SystemExit("Read-only Postmark check failed")


if __name__ == "__main__":
    main()
