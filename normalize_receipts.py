#!/usr/bin/env python3
"""Normalize cross-tool task receipts into task-map-readable unified data.

Simulated-data trial piece only. Standard library only, no network,
no paid interfaces, no real data, no Harness changes, no auto-dispatch.

Rules implemented (see README.md for the full contract):
  1. Every unified step keeps: task, step, parent step / dependencies,
     tool / model, times, and status.
  2. Duplicate receipts are counted once:
     - same receipt_id twice, or
     - same (task, step, updated_at, tool, tool_status) with a different
       receipt_id (same content re-delivered).
  3. Out-of-order updates: a receipt is applied only when its
     updated_at is strictly newer than the stored one. An older (or
     equal-timestamp) receipt is recorded as stale and ignored.
  4. Tool-reported completion is NOT acceptance:
     tool_status == "completed" with no explicit acceptance evidence
     gives acceptance_status == "pending" and unified status
     "tool_completed_pending_acceptance". Only an explicit
     acceptance == "passed" yields unified status "accepted".
  5. Failure and timeout are preserved as distinct unified statuses
     ("failed", "timeout"). A timeout is recognised from the raw
     status, or when elapsed_seconds exceeds timeout_seconds on a
     receipt that has not already finished.
  6. Per-task usage is always "unknown": receipts carry no per-task
     usage, so none is invented. Tool totals are a separate list,
     keyed by tool / unit / statistics period / updated_at, and are
     never divided or allocated across tasks.
  7. Repeatable: output is fully sorted, keys are sorted, and the
     only timestamps in the output come from the input (the maximum
     updated_at), never from the wall clock. Running the script twice
     on the same input produces byte-identical output.

Usage:
    python3 normalize_receipts.py \
        --receipts sample_receipts.json \
        --tool-totals sample_tool_totals.json \
        --out unified_tasks.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

SCHEMA_VERSION = "1.0"

# Raw tool wording -> normalized tool status. Unknown wording -> "unknown".
RAW_STATUS_MAP = {
    "completed": "completed",
    "complete": "completed",
    "done": "completed",
    "success": "completed",
    "succeeded": "completed",
    "finished": "completed",
    "failed": "failed",
    "failure": "failed",
    "error": "failed",
    "errored": "failed",
    "timeout": "timeout",
    "timed_out": "timeout",
    "timed-out": "timeout",
    "running": "running",
    "in_progress": "running",
    "in-progress": "running",
    "started": "running",
    "pending": "pending",
    "queued": "pending",
    "cancelled": "cancelled",
    "canceled": "cancelled",
}

RAW_ACCEPTANCE_MAP = {
    "passed": "passed",
    "pass": "passed",
    "accepted": "passed",
    "failed": "failed",
    "fail": "failed",
    "rejected": "failed",
    "pending": "pending",
    "not_checked": "pending",
    "unchecked": "pending",
}


def normalize_tool_status(raw) -> str:
    if raw is None:
        return "unknown"
    return RAW_STATUS_MAP.get(str(raw).strip().lower(), "unknown")


def normalize_acceptance(raw) -> str | None:
    """Return the explicit acceptance status, or None when absent."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    return RAW_ACCEPTANCE_MAP.get(str(raw).strip().lower(), "unknown")


def derive_unified_status(tool_status: str, acceptance_status: str) -> str:
    if acceptance_status == "failed":
        return "acceptance_failed"
    if acceptance_status == "passed":
        return "accepted"
    if tool_status == "timeout":
        return "timeout"
    if tool_status == "failed":
        return "failed"
    if tool_status == "cancelled":
        return "cancelled"
    if tool_status == "completed":
        # Tool says done, but no explicit acceptance passed.
        return "tool_completed_pending_acceptance"
    if tool_status == "running":
        return "in_progress"
    if tool_status == "pending":
        return "pending"
    return "unknown"


def derive_task_status(step_statuses: list[str]) -> str:
    if not step_statuses:
        return "unknown"
    if "acceptance_failed" in step_statuses:
        return "acceptance_failed"
    if "failed" in step_statuses or "timeout" in step_statuses:
        return "has_failed_step"
    if all(s == "accepted" for s in step_statuses):
        return "accepted"
    if "tool_completed_pending_acceptance" in step_statuses:
        return "awaiting_acceptance"
    if "in_progress" in step_statuses:
        return "in_progress"
    if "cancelled" in step_statuses:
        return "cancelled"
    if all(s == "pending" for s in step_statuses):
        return "pending"
    return "unknown"


def _sorted_unique(values) -> list:
    if not values:
        return []
    if isinstance(values, str):
        values = [values]
    return sorted({str(v) for v in values if v is not None and str(v) != ""})


def normalize_receipts(receipts: list[dict], tool_totals: list[dict]) -> dict:
    """Normalize a list of raw receipts into the unified document."""
    stats = {
        "input_receipts": len(receipts),
        "duplicate_receipts_ignored": 0,
        "stale_updates_ignored": 0,
        "receipts_applied": 0,
        "unresolved_dependencies": 0,
    }
    warnings: list[str] = []

    seen_receipt_ids: set[str] = set()
    seen_content_keys: set[str] = set()

    # (task_id, step_id) -> merged step record (latest by updated_at).
    steps: dict[tuple[str, str], dict] = {}
    # (task_id, step_id) -> task title seen (first non-empty wins).
    task_titles: dict[str, str] = {}
    max_updated_at: str | None = None

    # Apply receipts in input (arrival) order, without pre-sorting:
    # pre-sorting by updated_at would hide out-of-order arrivals and
    # make the stale-update rule untestable. The updated_at comparison
    # below decides whether a receipt applies, so the final state
    # depends only on the newest updated_at, not on arrival order
    # (equal-timestamp ties keep the first arrival, and are counted
    # as stale). Same input file -> same output, every run.
    ordered = list(receipts)

    for receipt in ordered:
        updated_at = receipt.get("updated_at")
        if updated_at is not None and (
            max_updated_at is None or str(updated_at) > max_updated_at
        ):
            max_updated_at = str(updated_at)

        receipt_id = receipt.get("receipt_id")
        if receipt_id is not None:
            if str(receipt_id) in seen_receipt_ids:
                stats["duplicate_receipts_ignored"] += 1
                continue
            seen_receipt_ids.add(str(receipt_id))

        task_id = receipt.get("task_id") or receipt.get("task") or ""
        step_id = receipt.get("step_id") or receipt.get("step") or ""
        if not task_id or not step_id:
            warnings.append(
                f"receipt {receipt_id!r} skipped: missing task_id or step_id"
            )
            continue

        tool = str(receipt.get("tool") or "unknown")
        model = receipt.get("model")
        tool_status = normalize_tool_status(receipt.get("status_raw"))

        # Timeout by elapsed time: a receipt still open (or reported
        # running) whose elapsed time passed its own timeout limit.
        elapsed = receipt.get("elapsed_seconds")
        timeout_limit = receipt.get("timeout_seconds")
        if (
            tool_status in ("running", "pending")
            and elapsed is not None
            and timeout_limit is not None
            and float(elapsed) > float(timeout_limit)
        ):
            tool_status = "timeout"

        # Content-level duplicate: same step, same time, same tool and
        # same tool status, delivered under a different receipt_id.
        content_key = hashlib.sha256(
            json.dumps(
                [task_id, step_id, str(updated_at), tool, tool_status],
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()
        if content_key in seen_content_keys:
            stats["duplicate_receipts_ignored"] += 1
            continue
        seen_content_keys.add(content_key)

        explicit_acceptance = normalize_acceptance(receipt.get("acceptance"))
        if explicit_acceptance is not None:
            acceptance_status = explicit_acceptance
        elif tool_status == "completed":
            # Tool completed, no acceptance evidence: pending, not passed.
            acceptance_status = "pending"
        else:
            acceptance_status = "not_applicable"

        key = (str(task_id), str(step_id))
        existing = steps.get(key)
        # Out-of-order rule: only a strictly newer updated_at applies.
        if existing is not None and not (
            updated_at is not None
            and str(updated_at) > str(existing["updated_at"] or "")
        ):
            stats["stale_updates_ignored"] += 1
            continue

        if receipt.get("task_title"):
            task_titles.setdefault(str(task_id), str(receipt["task_title"]))

        parent = receipt.get("parent_step_id")
        depends_on = _sorted_unique(receipt.get("depends_on"))
        if parent:
            # A parent is also a dependency for map traversal.
            if str(parent) not in depends_on:
                depends_on = sorted(depends_on + [str(parent)])

        steps[key] = {
            "task_id": str(task_id),
            "step_id": str(step_id),
            "title": str(receipt.get("step_title") or step_id),
            "parent_step_id": str(parent) if parent else None,
            "depends_on": depends_on,
            "tool": tool,
            "model": str(model) if model else None,
            "tool_status": tool_status,
            "acceptance_status": acceptance_status,
            "status": derive_unified_status(tool_status, acceptance_status),
            "started_at": receipt.get("started_at"),
            "ended_at": receipt.get("ended_at"),
            "updated_at": str(updated_at) if updated_at else None,
            # No per-task usage exists in any receipt: always unknown.
            "usage": {
                "status": "unknown",
                "reason": "no per-task usage in receipt",
            },
            "receipt_ids": [str(receipt_id)] if receipt_id is not None else [],
        }
        stats["receipts_applied"] += 1

    # receipt_ids on a step lists the winning (latest applied) receipt
    # only. Stale and duplicate receipts are not listed as applied.
    # Assemble tasks, sorted for repeatability.
    tasks: dict[str, dict] = {}
    for (task_id, _step_id), step in steps.items():
        tasks.setdefault(
            task_id,
            {
                "task_id": task_id,
                "title": task_titles.get(task_id, task_id),
                "steps": [],
            },
        )
        tasks[task_id]["steps"].append(step)

    known_steps = {
        (t["task_id"], s["step_id"]) for t in tasks.values() for s in t["steps"]
    }
    for task in tasks.values():
        task["steps"].sort(key=lambda s: s["step_id"])
        for step in task["steps"]:
            for dep in step["depends_on"]:
                if (task["task_id"], dep) not in known_steps:
                    stats["unresolved_dependencies"] += 1
                    warnings.append(
                        f"task {task['task_id']} step {step['step_id']}: "
                        f"dependency {dep!r} has no step in this input"
                    )
        task["task_status"] = derive_task_status(
            [s["status"] for s in task["steps"]]
        )
        # Keep the unified record's own per-task usage unknown too.
        task["usage"] = {
            "status": "unknown",
            "reason": "no per-task usage in receipt",
        }

    task_list = [tasks[k] for k in sorted(tasks)]

    # Tool totals: separate list only, never allocated to tasks.
    # Sorted by tool / period / unit / updated_at for repeatability.
    totals = []
    for entry in tool_totals or []:
        totals.append(
            {
                "tool": str(entry.get("tool") or "unknown"),
                "unit": str(entry.get("unit") or "unknown"),
                "period_start": entry.get("period_start"),
                "period_end": entry.get("period_end"),
                "total": entry.get("total"),
                "updated_at": entry.get("updated_at"),
            }
        )
    totals.sort(
        key=lambda e: (
            e["tool"],
            str(e["period_start"] or ""),
            str(e["period_end"] or ""),
            e["unit"],
        )
    )

    stats["tasks"] = len(task_list)
    stats["steps"] = sum(len(t["steps"]) for t in task_list)

    return {
        "schema_version": SCHEMA_VERSION,
        "source": "simulated receipts only - no real data",
        "generated_from_max_updated_at": max_updated_at,
        "tasks": task_list,
        "tool_totals": totals,
        "stats": stats,
        "warnings": sorted(set(warnings)),
    }


def load_json(path: Path):
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Normalize cross-tool task receipts (simulated data)."
    )
    parser.add_argument("--receipts", required=True, help="Input receipts JSON")
    parser.add_argument(
        "--tool-totals", required=True, help="Tool totals JSON (separate list)"
    )
    parser.add_argument("--out", required=True, help="Output unified JSON")
    args = parser.parse_args(argv)

    data = load_json(Path(args.receipts))
    receipts = data["receipts"] if isinstance(data, dict) else data
    totals_data = load_json(Path(args.tool_totals))
    totals = (
        totals_data["tool_totals"]
        if isinstance(totals_data, dict)
        else totals_data
    )

    result = normalize_receipts(receipts, totals)

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    out_path.write_text(text, encoding="utf-8")
    print(
        f"wrote {out_path}: {result['stats']['tasks']} tasks, "
        f"{result['stats']['steps']} steps, "
        f"{result['stats']['input_receipts']} input receipts, "
        f"{result['stats']['duplicate_receipts_ignored']} duplicates ignored, "
        f"{result['stats']['stale_updates_ignored']} stale updates ignored"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
