"""Manual, bounded OpenAI API connectivity test. Never prints credentials.

Every outcome past configuration prints one JSON receipt carrying the
five-field law: stage, HTTP status class, content type, response byte count
and a redacted exception category. Payload bytes are counted, never recorded,
and no header or credential value reaches the receipt.
"""
import json
import os
import sys
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

STAGE = "model"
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
    """Build the one-dispatch receipt with the five law fields always present."""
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


def main():
    key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not key:
        print("OPENAI_API_KEY is missing. Add it as a GitHub Actions repository secret.")
        return 2
    model = os.environ.get("OPENAI_MODEL", "gpt-4.1-mini")
    payload = json.dumps({
        "model": model,
        "input": "Reply with exactly AUREX_API_OK",
        "max_output_tokens": 24,
        "store": False,
    }).encode()
    req = Request("https://api.openai.com/v1/responses", data=payload, method="POST",
                  headers={"Authorization": "Bearer " + key,
                           "Content-Type": "application/json"})
    try:
        with urlopen(req, timeout=30) as response:
            http_status = getattr(response, "status", None)
            content_type = media_type(getattr(response, "headers", None))
            raw = response.read()
    except HTTPError as exc:
        print(json.dumps(receipt(
            "http_error",
            http_status=exc.code,
            content_type=media_type(getattr(exc, "headers", None)),
            byte_count=_count_error_body(exc),
            error_category="HTTPError",
        )))
        return 1
    except (URLError, TimeoutError, OSError) as exc:
        print(json.dumps(receipt("transport_error", error_category=type(exc).__name__)))
        return 1
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        print(json.dumps(receipt(
            "invalid_model_response",
            http_status=http_status,
            content_type=content_type,
            byte_count=len(raw),
            error_category=type(exc).__name__,
        )))
        return 1
    if not isinstance(data, dict):
        print(json.dumps(receipt(
            "invalid_model_response",
            http_status=http_status,
            content_type=content_type,
            byte_count=len(raw),
            error_category="NonObjectJSON",
        )))
        return 1
    outputs = []
    for item in data.get("output", []):
        for part in item.get("content", []):
            if part.get("type") == "output_text":
                outputs.append(part.get("text", ""))
    answer = "".join(outputs).strip()
    ok = answer == "AUREX_API_OK"
    result = receipt(
        "valid_model_response",
        http_status=http_status,
        content_type=content_type,
        byte_count=len(raw),
    )
    result.update({"model": model, "response_id": data.get("id"),
                   "test_passed": ok, "usage": data.get("usage", {})})
    print(json.dumps(result))
    return 0 if ok else 1

if __name__ == "__main__":
    sys.exit(main())
