#!/usr/bin/env python3
"""Two actual local LLM completions, with an explicit message handoff.

Every death past configuration produces one JSON receipt carrying the
five-field law: stage, HTTP status class, content type, response byte count
and a redacted exception category. Payload bytes are counted, never recorded.
"""
import json
from pathlib import Path
import subprocess
import sys
import time
import urllib.request
import urllib.error

OUT = Path("receipts/two-agent")
MODEL = "/tmp/aurex-model/qwen2.5-0.5b-instruct-q4_k_m.gguf"
SERVER = "/tmp/llama.cpp/build/bin/llama-server"
BASE = "http://127.0.0.1:18081"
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


def receipt(status, stage="model", http_status=None, content_type="",
            byte_count=0, error_category=None):
    """Build one receipt row with the five law fields always present.

    byte_count is a length, not content: no payload bytes reach the receipt.
    """
    return {
        "status": status,
        "stage": stage,
        "http_status": http_status,
        "status_class": status_class(http_status),
        "content_type": content_type or "",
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


class CallFailed(RuntimeError):
    """One model-call death carrying its redacted five-field receipt."""

    def __init__(self, receipt_row):
        self.receipt = receipt_row
        super().__init__(
            "AUREX_MODEL_CALL_FAILED stage={0} status_class={1} "
            "content_type={2} bytes={3} error_category={4}".format(
                receipt_row["stage"], receipt_row["status_class"],
                receipt_row["content_type"], receipt_row["response_bytes_read"],
                receipt_row["error_category"]))


def request(path, payload=None, timeout=20, stage="model"):
    """Call the local server; return (parsed JSON, receipt row) or raise CallFailed."""
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(BASE + path, data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            http_status = getattr(response, "status", None)
            content_type = media_type(getattr(response, "headers", None))
            raw = response.read()
    except urllib.error.HTTPError as exc:
        raise CallFailed(receipt(
            "http_error",
            stage=stage,
            http_status=exc.code,
            content_type=media_type(getattr(exc, "headers", None)),
            byte_count=_count_error_body(exc),
            error_category="HTTPError",
        )) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise CallFailed(receipt(
            "transport_error",
            stage=stage,
            error_category=type(exc).__name__,
        )) from None
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise CallFailed(receipt(
            "invalid_model_response",
            stage=stage,
            http_status=http_status,
            content_type=content_type,
            byte_count=len(raw),
            error_category=type(exc).__name__,
        )) from None
    return parsed, receipt(
        "valid_model_response",
        stage=stage,
        http_status=http_status,
        content_type=content_type,
        byte_count=len(raw),
    )


def ask(agent, system, user):
    started = time.monotonic()
    result, row = request("/v1/chat/completions", {
        "model": "local-qwen",
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "max_tokens": 180,
        "temperature": 0.5,
        "stream": False
    }, timeout=150)
    (OUT / (agent + "-response.json")).write_text(json.dumps(result, indent=2, ensure_ascii=False))
    try:
        answer = result["choices"][0]["message"]["content"].strip()
        unmeaningful = (len(answer) < 15 or "Loading model..." in answer
                        or "available commands:" in answer)
    except (KeyError, IndexError, TypeError, AttributeError) as exc:
        raise CallFailed(dict(row, status="invalid_model_response",
                              error_category=type(exc).__name__)) from None
    if unmeaningful:
        raise CallFailed(dict(row, status="invalid_model_response",
                              error_category="UnmeaningfulCompletion"))
    return {"agent": agent, "system": system, "user": user, "answer": answer,
            "seconds": round(time.monotonic() - started, 2)}, row


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    log = (OUT / "server.log").open("w")
    server = subprocess.Popen([SERVER, "-m", MODEL, "--host", "127.0.0.1", "--port", "18081", "-c", "2048", "-t", "2"], stdout=log, stderr=subprocess.STDOUT)
    try:
        for _ in range(90):
            if server.poll() is not None:
                raise CallFailed(receipt("server_exited", stage="server",
                                         error_category="ServerExitedEarly"))
            try:
                status, _ = request("/health", timeout=2, stage="health")
                if isinstance(status, dict) and status.get("status") == "ok":
                    break
            except CallFailed:
                pass
            time.sleep(1)
        else:
            raise CallFailed(receipt("server_not_ready", stage="health",
                                     error_category="ReadinessTimeout"))

        a, a_row = ask("agent-a",
            "You are Agent A, a software design proposer. Offer one concrete test in 2-4 sentences.",
            "Suggest a minimal experiment proving two LLM calls exchange generated messages, not scripted dialogue.")
        b, b_row = ask("agent-b",
            "You are Agent B, a skeptical reviewer. Critique Agent A's message with one specific weakness and improvement in 2-4 sentences.",
            "Here is the exact generated message from Agent A:\n" + a["answer"] + "\nWhat is one weakness and a practical improvement?")
        record = {"model": "Qwen2.5-0.5B-Instruct Q4_K_M", "calls": 2, "messages": [a, b]}
        (OUT / "exchange.json").write_text(json.dumps(record, indent=2, ensure_ascii=False))
        (OUT / "receipts.jsonl").write_text(
            json.dumps(a_row) + "\n" + json.dumps(b_row) + "\n")
        print("AGENT A:", a["answer"])
        print("AGENT B:", b["answer"])
        print("PASS: two noninteractive local completions and direct message handoff")
        return 0
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()
        log.close()


def run_cli():
    """Run one dispatch and print exactly one JSON receipt on failure."""
    try:
        return main()
    except CallFailed as exc:
        print(json.dumps(exc.receipt))
        return 1
    except Exception as exc:
        print(json.dumps(receipt("unexpected_error", stage="runtime",
                                 error_category=type(exc).__name__)))
        return 1


if __name__ == "__main__":
    sys.exit(run_cli())
