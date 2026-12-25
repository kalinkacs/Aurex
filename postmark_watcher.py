"""Read-only Postmark doorstep change detector with durable, bounded receipts.

No model calls, credentials or outbound messages. This is infrastructure,
not an autonomous conversation agent.

Every dispatch writes and prints one receipt carrying the five-field law:
stage, HTTP status class, content type, response byte count and a redacted
exception category. Payload bytes are counted, never recorded, and no
exception text, header value or credential reaches the state file or stdout.
"""
import hashlib
import json
import os
from datetime import datetime, timezone
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

SOURCE = "https://postmark.town/data/doorstep/aurex.md"
STATE = Path(os.environ.get("AUREX_WATCH_STATE", "state/postmark_watch.json"))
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
    """One watcher death carrying its redacted five-field receipt."""

    def __init__(self, receipt_row):
        self.receipt = receipt_row
        super().__init__(
            "AUREX_WATCH_FAILED stage={0} status={1} status_class={2} "
            "content_type={3} bytes={4} type={5}".format(
                receipt_row["stage"], receipt_row["status"],
                receipt_row["status_class"], receipt_row["content_type"],
                receipt_row["response_bytes_read"], receipt_row["error_category"]))


def inspect(raw, previous, now):
    text = raw.decode("utf-8")
    if not text.startswith("# Doorstep"):
        raise ValueError("Unexpected Postmark doorstep format")
    digest = hashlib.sha256(raw).hexdigest()
    old_digest = previous.get("last_sha256")
    changed = old_digest is not None and digest != old_digest
    return {
        "schema_version": 1,
        "source": SOURCE,
        "checked_at_utc": now,
        "checks": int(previous.get("checks", 0)) + 1,
        "last_sha256": digest,
        "last_bytes": len(raw),
        "changed": changed,
        "changes_observed": int(previous.get("changes_observed", 0)) + int(changed),
        "last_changed_at_utc": now if changed else previous.get("last_changed_at_utc"),
        "status": "ok",
        "model_connected": False,
        "outbound_messages_enabled": False,
    }


def fetch_doorstep():
    """Fetch the public doorstep; return (raw, receipt row) or raise FetchFailed."""
    request = Request(SOURCE, headers={"User-Agent": "Aurex-Postmark-Watcher/0.1"})
    try:
        with urlopen(request, timeout=20) as response:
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
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise FetchFailed(receipt(
            "invalid_postmark_page",
            http_status=http_status,
            content_type=content_type,
            byte_count=len(raw),
            error_category=type(exc).__name__,
        )) from None
    if not text.startswith("# Doorstep"):
        raise FetchFailed(receipt(
            "invalid_postmark_page",
            http_status=http_status,
            content_type=content_type,
            byte_count=len(raw),
            error_category="UnexpectedDoorstepFormat",
        ))
    return raw, receipt(
        "ok",
        http_status=http_status,
        content_type=content_type,
        byte_count=len(raw),
    )


def main():
    previous = json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {}
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        raw, row = fetch_doorstep()
    except FetchFailed as exc:
        row = exc.receipt
        updated = {
            "schema_version": 1,
            "source": SOURCE,
            "checked_at_utc": now,
            "checks": int(previous.get("checks", 0)) + 1,
            "last_sha256": previous.get("last_sha256"),
            "last_bytes": previous.get("last_bytes"),
            "changed": False,
            "changes_observed": int(previous.get("changes_observed", 0)),
            "last_changed_at_utc": previous.get("last_changed_at_utc"),
            "status": "error",
            "error_category": row["error_category"],
            "model_connected": False,
            "outbound_messages_enabled": False,
            "receipt": row,
        }
    else:
        updated = inspect(raw, previous, now)
        updated["receipt"] = row
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(updated, indent=2) + "\n", encoding="utf-8")
    tmp.replace(STATE)
    print(json.dumps(updated))
    if updated["status"] != "ok":
        raise SystemExit("Postmark watcher failed")


if __name__ == "__main__":
    main()
