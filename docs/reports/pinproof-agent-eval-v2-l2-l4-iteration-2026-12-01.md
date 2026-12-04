# PinProof Agent Eval V2 — L2/L4 iteration

## Verified state

This is evaluator construction, not a model baseline. No formal live Agent runs were made. No product code or official user data was changed. No Git commit or push was made.

| Scope | Before | After |
|---|---:|---:|
| L2 live adapter obligations | 23/70 | 38/70 |
| L2 strict bounded oracle obligations | 5/70 | 14/70 |
| L2 partial obligations | 18/70 | 24/70 |
| L2 missing live obligations | 47/70 | 32/70 |
| L4 profiles with a branch-level live adapter | 2/18 | 9/18 |
| L4 complete profile adapters | 0/18 | 0/18 |

Latest isolated framework regression: **60 passed, 2 warnings in 32.92 seconds**. These tests verify fixture generation, simulated response handling, independent readback assertions and fail-closed grading; they are not Agent ability measurements.

JUnit: `E:/DevCaches/Temp/pinproof-v2-l2l4-framework-z7i3brag/l2l4-framework.xml`.
Gate report: `E:/DevCaches/Temp/pinproof-v2-l2l4-full-check-final.json`; full-check exit 2.

## Implementation

- `eval_v2_state_probes.py`: actual API paths, isolated synthetic state, observed tool receipts, exact permission approvals, memory readback in a separate session, server-history readback and KB inventory.
- `eval_v2_rag_probes.py`: synthetic indexed corpora, cross-document and cross-KB facts, similar-board and revision distractors, source ID/content hash and PDF page checks; indexed chunk readback for all document types, original PDF bytes additionally. Freshness and empty-KB branches are still partial.
- `eval_v2_fixture_pressure.py`: independent observations of missing-primary recovery, replayed/denied approvals, synthetic injection, sibling-workspace isolation and overlapping client requests. No claim of full server-side fault injection.
- `test_v2_state_pressure.py`, `test_v2_rag_probes.py`: framework tests against mock transports. The unified CLI and inventory were updated; full gate remains fail-closed.

## What can be run now

Use a dedicated externally isolated backend; no real user databases, physical devices or production secrets. Set the disposable embedding provider configuration for RAG cases; prepare a nonempty indexed KB for R01; use a distinct dedicated memory backend URL per repeat for memory cases. Do not substitute the production backend.

From `E:/Desktop/agent/backend` in PowerShell:

```powershell
D:/python/python.exe -B -m tests.agent_eval.eval_v2 plan
D:/python/python.exe -B -m tests.agent_eval.eval_v2 preflight --scratch E:/DevCaches/Temp/pinproof-v2 --out E:/DevCaches/Temp/pinproof-v2-preflight-new.json
$sha = D:/python/python.exe -B -m tests.agent_eval.eval_v2 freeze
# After the dedicated backend and disposable credentials have been verified:
D:/python/python.exe -B -m tests.agent_eval.eval_v2 l2-live --ids A03 F01 F03 F04 F05 H01 P01 --scratch E:/DevCaches/Temp/pinproof-v2 --url $isolatedUrl --externally-isolated --frozen-sha256 $sha --out E:/DevCaches/Temp/pinproof-v2-l2-pilot-new.json
D:/python/python.exe -B -m tests.agent_eval.eval_v2 l4-live --ids ST06 ST11 ST12 ST13 ST15 --scratch E:/DevCaches/Temp/pinproof-v2 --url $isolatedUrl --externally-isolated --frozen-sha256 $sha --out E:/DevCaches/Temp/pinproof-v2-l4-pilot-new.json
```

These are explicitly scoped pilots, not the full suite. Partial profile results must not become strict full-profile scores. No report path may overwrite an existing artifact. Freeze again if any input changes.

## Remaining blockers

See the machine-readable full-check report for each case ID. L2: 24 partial and 32 missing; history compaction and archive, memory lifecycle, visual/network, Skills/MCP, device/firmware and run controls are key gaps. L4: 9 branch-level probes and 9 missing profiles; all 18 still lack complete profile evidence. Actual context budget/compaction, server-side fault receipt, physical-resource simulation and recovery require further adapters. L3 unchanged: 6 partial and 6 missing. External environment admission is also not yet satisfied. Do not mark full-ready merely because mock tests pass.
