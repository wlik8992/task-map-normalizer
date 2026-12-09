#!/usr/bin/env python3
"""Tests for normalize_receipts.py. Simulated data only, stdlib unittest.

Run:  python3 -m unittest -v test_normalize_receipts
"""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from normalize_receipts import normalize_receipts  # noqa: E402


def receipt(rid, task="T1", step="S1", status="completed", updated="2026-12-08T10:00:00+08:00", **extra):
    base = {
        "receipt_id": rid,
        "task_id": task,
        "task_title": "Simulated",
        "step_id": step,
        "step_title": step,
        "parent_step_id": None,
        "depends_on": [],
        "tool": "codex",
        "model": "sim-model",
        "status_raw": status,
        "started_at": None,
        "ended_at": None,
        "updated_at": updated,
    }
    base.update(extra)
    return base


def step_of(result, task="T1", step="S1"):
    for t in result["tasks"]:
        if t["task_id"] == task:
            for s in t["steps"]:
                if s["step_id"] == step:
                    return s
    raise AssertionError(f"step {task}/{step} not found")


class TestDuplicates(unittest.TestCase):
    def test_same_receipt_id_counted_once(self):
        r = receipt("r1")
        result = normalize_receipts([r, dict(r)], [])
        self.assertEqual(result["stats"]["input_receipts"], 2)
        self.assertEqual(result["stats"]["duplicate_receipts_ignored"], 1)
        self.assertEqual(result["stats"]["steps"], 1)

    def test_same_content_different_receipt_id_counted_once(self):
        r1 = receipt("r1")
        r2 = receipt("r2")  # identical content, new receipt_id
        result = normalize_receipts([r1, r2], [])
        self.assertEqual(result["stats"]["duplicate_receipts_ignored"], 1)
        self.assertEqual(result["stats"]["steps"], 1)


class TestOutOfOrder(unittest.TestCase):
    def test_old_status_cannot_overwrite_new(self):
        new = receipt("r2", status="completed", updated="2026-12-08T10:20:00+08:00")
        old = receipt("r1", status="running", updated="2026-12-08T10:05:00+08:00")
        # Deliberately feed old after new (arrival order must not matter).
        result = normalize_receipts([new, old], [])
        self.assertEqual(result["stats"]["stale_updates_ignored"], 1)
        self.assertEqual(step_of(result)["tool_status"], "completed")
        self.assertEqual(step_of(result)["status"], "tool_completed_pending_acceptance")

    def test_newer_update_applies_after_older(self):
        old = receipt("r1", status="running", updated="2026-12-08T10:00:00+08:00")
        new = receipt("r2", status="completed", updated="2026-12-08T10:20:00+08:00")
        result = normalize_receipts([old, new], [])
        self.assertEqual(result["stats"]["stale_updates_ignored"], 0)
        self.assertEqual(step_of(result)["tool_status"], "completed")


class TestCompletionVsAcceptance(unittest.TestCase):
    def test_tool_completed_is_not_accepted(self):
        result = normalize_receipts([receipt("r1", status="completed")], [])
        s = step_of(result)
        self.assertEqual(s["tool_status"], "completed")
        self.assertEqual(s["acceptance_status"], "pending")
        self.assertEqual(s["status"], "tool_completed_pending_acceptance")

    def test_explicit_acceptance_passed_is_accepted(self):
        r = receipt("r1", status="completed", acceptance="passed")
        result = normalize_receipts([r], [])
        self.assertEqual(step_of(result)["status"], "accepted")

    def test_explicit_acceptance_failed_beats_tool_completed(self):
        r = receipt("r1", status="completed", acceptance="failed")
        result = normalize_receipts([r], [])
        self.assertEqual(step_of(result)["status"], "acceptance_failed")


class TestFailureAndTimeout(unittest.TestCase):
    def test_failure_preserved(self):
        result = normalize_receipts([receipt("r1", status="failed")], [])
        s = step_of(result)
        self.assertEqual(s["tool_status"], "failed")
        self.assertEqual(s["status"], "failed")
        self.assertEqual(s["acceptance_status"], "not_applicable")

    def test_raw_timeout(self):
        result = normalize_receipts([receipt("r1", status="timed_out")], [])
        self.assertEqual(step_of(result)["status"], "timeout")

    def test_elapsed_beyond_timeout_becomes_timeout(self):
        r = receipt(
            "r1", status="running",
            elapsed_seconds=3600, timeout_seconds=600,
        )
        result = normalize_receipts([r], [])
        self.assertEqual(step_of(result)["tool_status"], "timeout")
        self.assertEqual(step_of(result)["status"], "timeout")


class TestStructureAndUsage(unittest.TestCase):
    def test_parent_and_dependency_preserved(self):
        r = receipt(
            "r1", step="S2", parent_step_id="S1", depends_on=["S1"],
            tool="chatgpt-work", model="sim-model-2",
        )
        result = normalize_receipts(
            [receipt("r0", step="S1"), r], []
        )
        s = step_of(result, step="S2")
        self.assertEqual(s["parent_step_id"], "S1")
        self.assertEqual(s["depends_on"], ["S1"])
        self.assertEqual(s["tool"], "chatgpt-work")
        self.assertEqual(s["model"], "sim-model-2")
        self.assertEqual(s["updated_at"], "2026-12-08T10:00:00+08:00")

    def test_per_task_usage_always_unknown(self):
        result = normalize_receipts([receipt("r1")], [])
        s = step_of(result)
        self.assertEqual(s["usage"]["status"], "unknown")
        # No numeric usage anywhere on a task or step.
        self.assertNotIn("tokens", s)
        self.assertNotIn("calls", s)

    def test_tool_totals_separate_and_not_allocated(self):
        totals = [{
            "tool": "codex", "unit": "calls",
            "period_start": "2026-12-01", "period_end": "2026-12-07",
            "total": 42, "updated_at": "2026-12-08T00:00:00+08:00",
        }]
        result = normalize_receipts([receipt("r1")], totals)
        self.assertEqual(len(result["tool_totals"]), 1)
        self.assertEqual(result["tool_totals"][0]["tool"], "codex")
        self.assertEqual(result["tool_totals"][0]["unit"], "calls")
        self.assertEqual(result["tool_totals"][0]["period_start"], "2026-12-01")
        self.assertEqual(result["tool_totals"][0]["period_end"], "2026-12-07")
        self.assertEqual(result["tool_totals"][0]["total"], 42)
        # Tasks still report unknown usage; totals did not leak into them.
        self.assertEqual(step_of(result)["usage"]["status"], "unknown")


class TestRepeatability(unittest.TestCase):
    def test_same_input_same_output(self):
        data = json.loads(
            (Path(__file__).resolve().parent / "sample_receipts.json").read_text(encoding="utf-8")
        )
        totals = json.loads(
            (Path(__file__).resolve().parent / "sample_tool_totals.json").read_text(encoding="utf-8")
        )
        first = normalize_receipts(data["receipts"], totals["tool_totals"])
        second = normalize_receipts(data["receipts"], totals["tool_totals"])
        self.assertEqual(
            json.dumps(first, sort_keys=True),
            json.dumps(second, sort_keys=True),
        )


if __name__ == "__main__":
    unittest.main()
