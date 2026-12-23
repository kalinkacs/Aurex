"""Invariant: the agent-cycle workflow persists its receipt even when the cycle fails.

aurex_runner.py writes state/agent/last_run.json and then exits non-zero when
its verification fails (or when the cycle raises after writing). A "Save state"
step without `if: always()` is skipped on any earlier failure, so the receipt
never reaches state/agent/last_run.json. This test pins that guard.
"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import aurex_runner

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "aurex-agent-cycle.yml"


def step_lines(text, name):
    lines = text.splitlines()
    start = None
    for index, line in enumerate(lines):
        if line.strip() == "- name: " + name:
            start = index
            break
    if start is None:
        raise AssertionError("step not found: " + name)
    indent = len(lines[start]) - len(lines[start].lstrip())
    block = []
    for line in lines[start + 1:]:
        stripped = line.strip()
        if stripped and (len(line) - len(line.lstrip())) <= indent:
            break
        block.append(line)
    return block


class AgentCycleWorkflowReceiptTest(unittest.TestCase):
    def test_save_state_runs_even_when_cycle_fails(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        block = step_lines(text, "Save state")
        self.assertIn("if: always()", [line.strip() for line in block])
        self.assertTrue(any("git add state/agent" in line for line in block))

    def test_cycle_and_verify_run_before_save_state(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertLess(
            text.index("- name: Run bounded offline cycle"),
            text.index("- name: Verify persisted cycle receipt"),
        )
        self.assertLess(
            text.index("- name: Verify persisted cycle receipt"),
            text.index("- name: Save state"),
        )

    def test_failed_cycle_writes_receipt_before_exiting_nonzero(self):
        receipt = {
            "goal": None,
            "decisions": [],
            "verification": {
                "journal_contains_processed_events": False,
                "drafts_only": True,
            },
            "outbound_sent": 0,
        }
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder)
            with patch.object(aurex_runner, "STATE", state):
                with patch.object(aurex_runner, "cycle", return_value=receipt):
                    with self.assertRaises(SystemExit) as caught:
                        aurex_runner.main()
            self.assertEqual(caught.exception.code, 1)
            saved = json.loads((state / "last_run.json").read_text(encoding="utf-8"))
            self.assertFalse(saved["verification"]["journal_contains_processed_events"])
            self.assertEqual(saved["outbound_sent"], 0)


if __name__ == "__main__":
    unittest.main()
