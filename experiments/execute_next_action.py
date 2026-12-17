"""Execute safe, read-only diagnostic tasks selected by Aurex.

Never logs authorization headers, response bodies, or credentials.

Every outcome past configuration carries the five-field receipt law:
stage, status class, content type, response byte count and a redacted
exception category. Payload bytes are counted, never recorded.
"""
import json
import os
import urllib.error
import urllib.request
from pathlib import Path

ENDPOINT = "https://models.github.ai/inference/chat/completions"
STAGE = "model"
BODY_READ_LIMIT = 4096


def status_class(http_status):
    """Bucket an HTTP status into its class name, or 'no_response' when none arrived."""
    if not isinstance(http_status, int):
        return "no_response"
    return str(http_status // 100) + "xx"


def receipt(status, http_status=None, content_type="", byte_count=0, error_category=None):
    """Build a receipt row with the five law fields always present.

    byte_count is a length, not content: no payload bytes reach the receipt.
    """
    return {
        "status": status,
        "stage": STAGE,
        "http_status": http_status,
        "status_class": status_class(http_status),
        "content_type": content_type or "",
        "response_bytes_read": byte_count,
        "error_category": error_category,
        "response_body_recorded": False,
    }


def _count_error_body(exc):
    """Return the error body length without recording the body."""
    try:
        return len(exc.read(BODY_READ_LIMIT))
    except (OSError, ValueError, AttributeError):
        return 0


def execute(decision):
    if decision.get("decision") != "diagnose_model_endpoint":
        return {"status": "not_applicable", "decision": decision.get("decision")}
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        return {"status": "blocked", "reason": "missing GitHub token"}
    payload = json.dumps({
        "model": "openai/gpt-4o-mini",
        "messages": [{"role": "user", "content": "Reply with exactly OK"}],
        "max_tokens": 8,
    }).encode()
    req = urllib.request.Request(ENDPOINT, data=payload, method="POST", headers={
        "Authorization": "Bearer " + token,
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
        "User-Agent": "Aurex-readonly-diagnostic",
    })
    try:
        with urllib.request.urlopen(req, timeout=20) as response:
            body = response.read(4096)
            content_type = response.headers.get("Content-Type", "")
            valid_json = False
            try:
                parsed = json.loads(body)
                valid_json = isinstance(parsed, dict) and "choices" in parsed
            except (ValueError, UnicodeDecodeError):
                pass
            return dict(receipt(
                "valid_model_response" if valid_json else "invalid_model_response",
                http_status=response.status,
                content_type=content_type,
                byte_count=len(body),
            ), json_with_choices=valid_json)
    except urllib.error.HTTPError as exc:
        return receipt(
            "http_error",
            http_status=exc.code,
            content_type=exc.headers.get("Content-Type", "") if exc.headers else "",
            byte_count=_count_error_body(exc),
            error_category="HTTPError",
        )
    except (OSError, TimeoutError) as exc:
        return dict(receipt("transport_error", error_category=type(exc).__name__),
                    error_type=type(exc).__name__)


if __name__ == "__main__":
    decision = json.loads(Path("receipts/bounded-decision.json").read_text())
    result = execute(decision)
    path = Path("receipts/executed-action.json")
    path.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result, indent=2))
