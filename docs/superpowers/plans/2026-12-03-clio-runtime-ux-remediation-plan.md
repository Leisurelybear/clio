# CLIO Runtime and UX Remediation Plan (2026-12-03)

This plan is executable by an agent. Keep each wave small, preserve unrelated working-tree changes,
and do not push without approval.

## R0 Baseline and evidence harness

- Fix default TaskStore location and add checkout-pollution regression coverage.
- Add fixtures for manifest snapshots, delayed HTTP responses, and SSE reconnect.
- Record baseline and remove only generated SQLite/WAL/SHM files.

Acceptance: isolation and full backend tests pass; no task DB files appear in checkout; fixtures
reproduce preview/start drift and stream disconnect deterministically.

## R1 Immutable Run scope

- Build one manifest containing project directory identity, MediaIdentity members, day, episode,
  selected files, source fingerprints, and config lineage.
- Return its fingerprint from preview; require it at start and retry.
- Return refresh-needed 409 on changed inputs and thread the manifest through readiness, pipeline,
  cut, and export.

Acceptance: source edits/additions/removals between preview and start block execution; same-name
projects stay isolated; one manifest build per preview is tested.

## R2 Truthful outcomes and recovery

- Define typed StageOutcome; adapt every stage.
- Persist processed, skipped, failed, warnings, and item diagnostics.
- Present partial completion explicitly; add per-item checkpoints keyed by stage and MediaIdentity.

Acceptance: partial work cannot look like full success; resume explains reused/rerun/skipped/blocked
items; kill/restart does not duplicate destructive writes.

## R3 Cancellation, retry, and SSE UX

- Add cancellation phases, elapsed diagnostics, and watchdog for non-acknowledging operations.
- Implement EventSource error handling, reconnect status, cursor reconciliation, and offline polling.
- Bind retry to project/scope/generation and show exact replay scope.

Acceptance: requested versus completed cancellation is clear; refresh/network loss restores the task
without duplicate notifications; late retries cannot mutate a new view.

## R4 Episode identity and URL contracts

- Replace basename members with versioned MediaIdentity references.
- Define empty, unknown, duplicate, same-basename, split, and mixed-day behavior.
- Include episode scope in preview, task input, retry, result summary, and session state.
- Replace manual media URL assembly with one canonical project-directory-aware builder.

Acceptance: same-basename members remain distinct; invalid episodes block with useful diagnostics;
player, preload, cut preview, and export resolve the same project/source identity.

## R5 Publication and diagnostics

- Complete JianYing bundle publication with staging, backup, overwrite confirmation, and cancellation-safe
  replacement.
- Centralize JSON plus sidecar publication.
- Standardize errors with code, stage, item, cause, action, and retryability.
- Show base estimate, retry allowance, and actual usage when available.

Acceptance: failed/cancelled export preserves the previous destination; manual edits survive an
unconfirmed export; Run shows a next action and Task Center keeps details.

## R6 Quality and release readiness

- Add browser smoke coverage for project switch, preview/start drift, refresh during Run, offline SSE,
  refine conflict, and export overwrite.
- Add stable artifact IDs, provider fairness/back-pressure, observability counters, dependency locks,
  and resolved release manifests.

Acceptance: stateful frontend coverage has ratchets; packaged builds reproduce dependencies; metrics
cover cache reuse, identity conflicts, preview cost, cancellation latency, and export outcomes.

## Verification for every wave

~~~powershell
python -m pytest clio/tests/ -q
npm run typecheck
npm test -- --run
ruff format --check clio main.py
ruff check clio main.py
mypy --check-untyped-defs --show-error-codes
python main.py check
git diff --check
~~~

Record focused tests, full-suite results, environment-limited drills, and roadmap status for every
wave. Do not mark identity, restart, network-loss, or export acceptance complete from unit tests alone.

