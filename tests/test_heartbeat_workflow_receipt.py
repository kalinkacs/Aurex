"""Invariant: the heartbeat workflow persists its state even when the check fails.

heartbeat.py writes its failure state (status error plus the receipt row) and
then exits non-zero, so a persist step without `if: always()` is skipped and
the receipt never reaches state/heartbeat.json. This test pins that guard.
"""
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "aurex-heartbeat.yml"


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


class HeartbeatWorkflowReceiptTest(unittest.TestCase):
    def test_persist_step_runs_even_when_heartbeat_fails(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        block = step_lines(text, "Persist verified state")
        self.assertIn("if: always()", [line.strip() for line in block])
        self.assertTrue(any("git add state/heartbeat.json" in line for line in block))

    def test_heartbeat_runs_before_persist(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertLess(
            text.index("- name: Run safe heartbeat"),
            text.index("- name: Persist verified state"),
        )


if __name__ == "__main__":
    unittest.main()
