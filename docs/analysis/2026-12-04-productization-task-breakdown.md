# Productization Task Breakdown and Progress (2026-12-04)

## Product outcome

Turn the current analysis pipeline into a dependable travel-video production workflow:

Import media -> classify and filter -> generate an editable story timeline -> export a complete JianYing bundle -> make only small manual adjustments.

The first implementation slice is intentionally narrow. It establishes runtime reliability and
visible task recovery before adding larger classification and story-template features.

## Workstreams

### Agent A: backend runtime reliability (R0)

Scope:

- Trace production TaskStore path resolution.
- Move the default task database outside the checkout.
- Preserve explicit project-local state only when configured and validated.
- Add regression coverage for startup, test isolation, SQLite WAL/SHM cleanup, and handler reuse.
- Run focused backend tests and report remaining failures.

Files expected:

- clio/ui/handler_factory.py
- clio/task_center/
- clio/tests/test_task_store_isolation.py
- Related configuration/docs only if required by the implementation.

Acceptance:

- The isolation regression passes twice from a clean temporary directory.
- Full backend tests no longer create task-center.sqlite3, -wal, or -shm under the checkout.
- Explicit configured state paths remain supported and path-safe.
- No unrelated episode or frontend edits are changed.

### Agent B: frontend runtime recovery UX (R3 slice)

Scope:

- Add visible task-stream connection state for Task Center and Run consumers.
- Handle EventSource.onerror with reconnecting/offline status and cursor-safe recovery.
- Poll the managed task snapshot while the stream is unavailable, without duplicate terminal toasts.
- Add focused Vitest coverage for disconnect, reconnect, snapshot reconciliation, and stale task events.

Files expected:

- clio/ui/static/src/task-center.js
- clio/ui/static/src/runner.js only when needed for the connection indicator
- clio/ui/static/src/__tests__/
- clio/ui/static/locales/en.json
- clio/ui/static/locales/zh-CN.json

Acceptance:

- A stream error is visible as reconnecting/offline and does not silently look like frozen progress.
- Snapshot polling restores the current task while offline.
- Reconnect resumes from the latest cursor without duplicate events or completion notifications.
- Typecheck and focused/full frontend tests pass.
- Existing uncommitted episode changes remain intact.

## Follow-up waves after these two slices

1. Immutable Run manifest and preview/start fingerprint.
2. Unified StageOutcome and truthful partial completion.
3. MediaIdentity-based episode membership and canonical media URL builder.
4. JianYing staged publication, backup, and complete bundle.
5. Classification workspace, story templates, locked clips, and partial regeneration.
6. Browser smoke tests, stable artifact IDs, provider fairness, and release reproducibility.

## Progress log

| Time (Asia/Shanghai) | Workstream | Status | Evidence / next action |
| --- | --- | --- | --- |
| 2026-12-04 start | Breakdown | complete | Task split created; two agents assigned. |
| 2026-12-04 02:05 | Agent B / frontend runtime recovery | complete | SSE status, reconnect handling, offline task polling, Run indicator, locales, CSS, and regression coverage implemented. Focused task-center/runner tests 30 passed; full Vitest 1,080 passed; typecheck passed. |
| 2026-12-04 02:08 | Agent A / backend runtime reliability | complete | Default TaskStore moved to platform user data. Isolation tests 2 passed; Ruff and diff checks passed. Existing checkout SQLite files were removed after verification. |
| 2026-12-04 02:10 | Main-agent acceptance | complete with follow-up risk | Both slices pass focused acceptance. Follow-up required: migrate or document legacy task DB history before release; then begin immutable Run manifest wave. |
| 2026-12-04 02:20 | R1 / Run manifest backend slice | partial | Added a run manifest fingerprint helper, preview response fingerprint, start 409 validation for a stale client fingerprint, persisted task fingerprint, and manifest regressions. 103 focused backend tests passed. Frontend still needs to copy preview fingerprint into /api/run/start; the end-to-end handoff is not complete. |
| 2026-12-04 02:25 | R1 / Run manifest handoff | complete with limits | Runner now copies preview.manifest_fingerprint into the start payload and renders a localized refresh message for run_manifest_changed. Runner preview/runtime tests: 30 passed. Remaining: browser-level mutation between preview/start and legacy task DB migration. |
| 2026-12-04 02:05 | Agent B / frontend runtime recovery | complete | SSE status, reconnect handling, offline task polling, Run indicator, locales, CSS, and regression coverage implemented. Focused tests 27 passed; runner tests 59 passed; full Vitest 1,080 passed; typecheck passed. |
| 2026-12-04 02:15 | Classification product skeleton | complete for backend contract slice | Added `ProductionSelectionRequest` normalization and deterministic `filter_production_clips` helper with category, score, quality, include/exclude, and locked-clip rules. Focused tests 3 passed; Ruff passed. Full pipeline/UI integration remains a follow-up wave. |

## Classification and production-selection contract (research slice)

The existing analysis output already provides enough material for a first classification workspace without changing `VideoAnalysis` or the persisted `Plan` JSON. `AnalysisTimelineItem` supplies time spans, score, quality, camera, shot size, direction, energy, audio, and tags. Clip-level analysis adds title, summary, location, mood, suggested use, key moments, highlights, and duration. `plan_input.build_plan_clips()` already projects these fields into bounded planning input, while `build_plan_shortlist_cards()` provides a compact candidate-card shape.

The minimum user-facing request should remain separate from `Plan` until the workspace and generation boundary are stable:

```json
{
  "schema_version": 1,
  "style": "travel_vlog",
  "target_duration_sec": 180,
  "categories": ["scenic", "food"],
  "min_score": 4,
  "exclude_quality": ["shaky", "dark"],
  "include_indices": ["001", "007"],
  "exclude_indices": ["004"],
  "locked_indices": ["001"]
}
```

Contract rules:

- `style` is an enum: `travel_vlog`, `scenic_documentary`, `city_walk`, `food_trip`, `short_highlight`; unknown values fall back to `travel_vlog`.
- `target_duration_sec` is positive and normalized before planning; the plan validator remains the final authority on timeline feasibility.
- `categories` are user-facing labels matched against clip `categories` when available, otherwise analysis `tags`; matching is case-insensitive.
- `min_score` is clamped to 1..5. `exclude_quality` accepts only the existing analysis quality values (`ok`, `shaky`, `dark`, `blocked`).
- `include_indices` and `exclude_indices` are explicit user filters. `locked_indices` are editorial commitments and must survive category/quality/score filters; unknown locked indices must produce a visible diagnostic in the workspace.
- Selection preserves source order and never mutates analysis clips. The selection result should include counts (`input`, `selected`, `locked`, `excluded`, `filtered`) for UI explanations.
- `schema_version` belongs to the request envelope and should not be added to legacy `Plan` until migration semantics are defined.

The current helper implements all rules except schema-version persistence and unknown-lock diagnostics; those belong at the API/workspace boundary, where the user can act on them.

## Next classification wave

1. **Workspace read model (R1):** expose analyzed clips as cards with thumbnail/preview URL, duration, location, capture time, score, quality, tags, key moments, and selection state. Reuse `MediaIdentity` and existing preview URL builders.
2. **Selection API (R1):** persist the request envelope beside the run/plan artifact, validate indices against the current media manifest, return diagnostics for unknown/duplicate indices, and make filtering deterministic.
3. **Story-template generation (R2):** map style and target duration to prompt context; pass only selected clips plus locked clips; validate generated ranges against projected timelines.
4. **Locked-clip editing (R2):** allow lock/unlock and reorder operations with optimistic UI; preserve locks through retries and partial regeneration.
5. **Partial regeneration (R2):** regenerate only unlocked beats or a selected beat range, retaining locked segments and their user text.
6. **JianYing bundle (R3):** export ordered source clips, cut ranges, subtitle/voiceover hints, transition suggestions, and a manifest that can be imported or followed manually.

Acceptance for the next wave: a user can filter cards, lock clips, choose style/duration, generate a validated ordered plan, regenerate one unlocked beat without changing locked clips, and export a reproducible bundle whose media identities and timeline offsets match the preview.

## Coordination rules

- Preserve pre-existing uncommitted files; do not reset or rewrite user changes.
- Keep each workstream in its own small commit if a commit is created.
- No push without explicit approval.
- Record focused tests, full-suite results, and blockers here after each agent update.

| 2026-12-04 09:20 | Main-agent acceptance of R0/R1/product-selection slices | complete with limits | Backend focused suite 108 passed; frontend focused suite 55 passed; typecheck passed; prior full backend suite 3,859 passed, 12 skipped, 1 xfailed. Remaining limits: browser-level mutation drill, legacy task DB migration, and Selection API/UI integration. |
