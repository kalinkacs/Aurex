"""Aurex scheduled offline self-check; no credentials or outgoing actions.

Every dispatch writes one receipt to state/agent/last_run.json. A cycle that
raises still writes a receipt, carrying the five-field law: stage, HTTP status
class, content type, response byte count and a redacted exception category.
Payload bytes are never recorded and no exception text reaches the state file
or stdout.
"""
import json
from datetime import datetime, timezone
from pathlib import Path
from aurex_core.events import Event
from aurex_core.journal import Journal
from aurex_core.outbox import Outbox
from aurex_core.policy import Policy
from aurex_core.runtime import cycle

STATE = Path("state/agent")
STAGE = "cycle"


def failure_receipt(exc):
    """Build the one-receipt shape for a cycle that raised, without its text."""
    return {
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "status": "error",
        "stage": STAGE,
        "http_status": None,
        "status_class": "no_response",
        "content_type": "",
        "response_bytes_read": 0,
        "response_body_recorded": False,
        "error_category": type(exc).__name__,
        "goal": None,
        "decisions": [],
        "verification": {
            "journal_contains_processed_events": False,
            "drafts_only": True,
        },
        "outbound_sent": 0,
    }


def write_receipt(receipt):
    (STATE / "last_run.json").write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(receipt))


def main():
    STATE.mkdir(parents=True, exist_ok=True)
    try:
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        event = Event("internal", "health-" + day, "health", "scheduled check", datetime.now(timezone.utc).isoformat())
        result = cycle([event], Journal(STATE / "events.jsonl"), Outbox(STATE / "outbox.json"), Policy())
        receipt = {
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "status": "ok",
            "stage": STAGE,
            "goal": result["goal"],
            "decisions": result["decisions"],
            "verification": result["verification"],
            "outbound_sent": result["outbound_sent"],
        }
    except Exception as exc:
        write_receipt(failure_receipt(exc))
        raise SystemExit(1)
    write_receipt(receipt)
    if not result["verification"]["journal_contains_processed_events"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
