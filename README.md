# Cross-tool task receipts -> task-map unified data (trial piece)

Simulated data only. No real receipts, no real tool usage, no real task
names. No network, no paid interfaces, no Harness changes, no
auto-dispatch. Standard library only (Python 3.12 tested).

## Files

| File | What it is |
| --- | --- |
| `normalize_receipts.py` | The repeatable local script |
| `sample_receipts.json` | Simulated input: 12 receipts, 3 tasks, 8 steps |
| `sample_tool_totals.json` | Simulated tool totals (separate list) |
| `unified_tasks.json` | Sample output from the command below |
| `test_normalize_receipts.py` | 14 unit tests |
| `TEST_RESULTS.txt` | Test run output (14 tests, OK) |

## Run it

```sh
python3 normalize_receipts.py \
  --receipts sample_receipts.json \
  --tool-totals sample_tool_totals.json \
  --out unified_tasks.json

python3 -m unittest -v test_normalize_receipts
```

Repeatability: running the script twice on the same input produces
byte-identical output (verified with `diff`). Output is fully sorted
and its only timestamps come from the input (max `updated_at`), never
from the wall clock.

## Contract implemented

- Each unified step keeps: task, step, `parent_step_id` / `depends_on`,
  tool / model, `started_at` / `ended_at` / `updated_at`, and status.
  Status is split three ways so nothing is silently conflated:
  `tool_status` (what the tool claimed), `acceptance_status`
  (explicit acceptance evidence only), and `status` (unified).
- Duplicate receipts counted once: same `receipt_id` twice, or the
  same content under a different `receipt_id` (same task, step,
  `updated_at`, tool, tool status). Sample: 12 input receipts ->
  2 duplicates ignored, 9 applied, 8 steps.
- Out-of-order updates: a receipt applies only when its `updated_at`
  is strictly newer than the stored one. Older (or equal-timestamp)
  receipts are counted as stale and ignored. Sample: 1 stale update
  ignored (an old `running` receipt arriving after `completed`).
  Receipts are processed in arrival order on purpose; pre-sorting
  by time would hide out-of-order arrivals.
- Tool completion is not acceptance: `tool_status == completed`
  with no explicit acceptance gives `acceptance_status == pending`
  and unified status `tool_completed_pending_acceptance`. Only an
  explicit `acceptance == passed` yields `accepted`; an explicit
  `acceptance == failed` yields `acceptance_failed` even when the
  tool reported completion.
- Failure and timeout stay distinct: `failed` and `timeout`.
  A timeout comes from the raw status (`timed_out`) or from
  `elapsed_seconds > timeout_seconds` on a still-open receipt.
- Per-task usage is always `unknown` (`usage.status == "unknown"`,
  reason: no per-task usage in receipt). Nothing is invented and
  nothing is allocated.
- Tool totals are a separate `tool_totals` list, each entry keyed by
  tool, unit, statistics period (`period_start` /
  `period_end`), and `updated_at`. They are never divided across tasks.

## Sample output (from `unified_tasks.json`)

- Stats: 12 input receipts, 9 applied, 2 duplicates ignored,
  1 stale update ignored, 3 tasks, 8 steps, 0 unresolved dependencies.
- T001 `has_failed_step`: S1 `tool_completed_pending_acceptance`
  (tool completed, no acceptance), S2 `accepted`, S3 `failed`.
- T002 `has_failed_step`: S1 `accepted`, S2 `timeout` (running
  3600s against a 600s limit), S3 `timeout` (raw `timed_out`).
- T003 `acceptance_failed`: S1 `acceptance_failed` (tool completed,
  acceptance failed), S2 `pending`.
- Tool totals: codex 42 calls, chatgpt-work 120000 tokens,
  muse-spark 18 calls, all for 2026-12-01 to 2026-12-07,
  updated 2026-12-08T00:00:00+08:00. Per-task usage stays `unknown`.

## Test results

`python3 -m unittest -v test_normalize_receipts` — 14 tests, all OK
(see `TEST_RESULTS.txt`). Coverage: duplicate receipt_id, duplicate
content under a new receipt_id, stale update rejected, newer update
applied, tool-completed-not-accepted, explicit acceptance passed,
explicit acceptance failed, failure preserved, raw timeout,
elapsed-beyond-timeout, parent/dependency preserved, per-task usage
unknown, tool totals separate and not allocated, repeatability.

Note: during development one test initially failed — the script
pre-sorted receipts by time, which hid out-of-order arrivals. The
fix was to process receipts in arrival order and let the
`updated_at` comparison decide. That failure and fix are part of
why the stale-update test exists.
