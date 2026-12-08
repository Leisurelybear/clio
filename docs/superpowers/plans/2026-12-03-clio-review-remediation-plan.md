# CLIO Review Remediation Plan (2026-12-03)

This plan is executable by an agent. Each wave is one independently reviewable feature and should
land as small Conventional Commit changes. Do not rewrite history or push without approval.

## Wave 0: establish a clean review baseline

1. Preserve unrelated user changes and identify the task-store path used by production startup.
2. Remove only generated checkout-local SQLite/WAL/SHM artifacts created by the failing test.
3. Add a regression proving the default handler store is outside the repository.
4. Run the full verification commands listed below.

Acceptance:

- `pytest clio/tests/test_task_store_isolation.py -q` passes twice in a clean checkout.
- Full backend pytest has zero failures.
- No `task-center.sqlite3`, `-wal`, or `-shm` appears under the repository root after tests.
- Existing user modifications remain intact.

## Wave 1: shared media identity manifest

1. Define one resolver in `clio/identity.py` for numeric index, aliases, original path,
   compressed path, segment offset, and ambiguity/conflict state.
2. Make cut, plan readiness, preview, and export consume the resolver.
3. Change stale-index cut behavior from “exact index wins” to an explicit conflict result.
4. Make export reject duplicate index mappings instead of silently overwriting them.
5. Add behavioral tests for reindex collision, duplicate analysis rows, legacy aliases, split clips,
   and cut/export identity agreement.

Acceptance:

- A stale plan cannot cut or export an unrelated current clip.
- Ambiguous identity produces a user-visible blocker with both candidate identities.
- Cut and export resolve the same original/compressed source for every accepted plan segment.
- Legacy artifacts remain readable.
- Focused identity/cut/export/preview tests and full backend tests pass.

## Wave 2: JianYing publication safety

1. Define the complete supported bundle (`draft_content.json`, `draft_meta_info.json`,
   `subtitles.srt`, and any required media manifest).
2. Use project identity plus day and format in the destination name or metadata.
3. Stage output in a temporary sibling directory, fsync/close files, then publish atomically.
4. On existing destination, require an explicit overwrite confirmation and create a recoverable backup.
5. Add tests for fresh copy, repeat export, two projects with the same day, cancellation, and failed
   publication.

Acceptance:

- Manual edits in an existing destination survive an unconfirmed export.
- Confirmed replacement can be restored from backup.
- Failed or cancelled export leaves the previous complete destination intact.
- Fresh JianYing destination contains the complete bundle and is importable in the supported app
  version.

## Wave 3: optimistic concurrency for refine and editor navigation

1. Capture artifact version before the AI call and pass it as `expected_version` to the save.
2. Return a stable 409 conflict payload when the artifact changed during refinement.
3. Add request generations for plan selection, refine, preview media, and save completion.
4. Include project directory, day/file, entity, and generation in async state checks.
5. Add delayed-response tests for cross-day, cross-video, edit-during-save, and refine-after-navigation.

Acceptance:

- A late response cannot replace the active plan, video artifact, or dirty editor buffer.
- A save cannot clear dirty state created after the request started.
- A concurrent refine returns 409 and leaves the newer user edit untouched.
- Frontend tests cover the races and `npm run typecheck` passes.

## Wave 4: artifact metadata integrity

1. Add nanosecond mtime fields to new `.vmeta` and `.vindex` records with legacy read support.
2. Replace stem-only `.vindex` names with a stable disambiguated identity for new files.
3. Add explicit ambiguity handling for legacy same-stem indexes.
4. Centralize canonical JSON plus Markdown/TXT sidecar publication.
5. Add same-size sub-second edit, same-basename source, and sidecar failure tests.

Acceptance:

- Same-size sub-second source edits invalidate reuse.
- Same-basename sources retain separate indexes and never resolve silently to one another.
- JSON and advertised sidecars share one version after save/refine.
- Legacy artifacts remain readable and migration is deterministic.

## Wave 5: runtime and URL contracts

1. Make provider readiness capability-aware so keyless Ollama passes `main.py check` while providers
   requiring credentials still fail with actionable diagnostics.
2. Add canonical project directory identity to the media URL builder and all callers.
3. Build one per-request media manifest for Run preview and thread it through readiness/clip collection.
4. Measure directory scans and probe calls before and after the change.

Acceptance:

- Two same-name projects can play original, compressed, and cut media independently.
- `main.py check` distinguishes keyless local providers from missing cloud credentials.
- One preview request performs one manifest build and no repeated full project scan.
- URL, auth, project identity, day, and revision parameters agree across player and preloader.

## Wave 6: episode feature as a separate feature

1. Write a design for episode membership by MediaIdentity, not basename.
2. Add backend and frontend i18n/UI contracts before enabling the route in the user workflow.
3. Define behavior for empty, unknown, duplicate, same-basename, split, and mixed-day episodes.
4. Add migration/versioning and a dedicated test module.
5. Include episode scope in Run preview, persisted session state, retries, and completion summaries.

Acceptance:

- An episode selects exactly the declared media identities, including same-basename sources.
- Empty/unknown episodes block preview and execution with actionable diagnostics.
- Reload, retry, cancellation, and completion preserve episode scope.
- Backend, frontend, i18n, typecheck, and full suites pass with no untracked runtime artifacts.

## Wave 7: P3 quality improvements

1. Add targeted browser smoke coverage and coverage ratchets for editor-plan, viewer, sidebar, and
   refine.
2. Design stable artifact IDs and a reversible title-stem migration.
3. Pin release build dependencies and publish resolved manifests/SBOMs.
4. Add metrics and structured diagnostics for cache reuse, identity conflicts, preview cost, and
   export outcomes.

## Required verification for every wave

```powershell
.venv/Scripts/python.exe -m pytest clio/tests/ -q
npm run typecheck
npm test -- --run
.venv/Scripts/python.exe -m ruff format --check clio main.py
.venv/Scripts/python.exe -m ruff check clio main.py
.venv/Scripts/python.exe -m mypy --check-untyped-defs --show-error-codes
.venv/Scripts/python.exe main.py check
git diff --check
```

The agent must record focused tests, full-suite results, known environment skips, and any changed
roadmap status in the same commit or review artifact. Do not mark a wave complete when only unit
tests pass but the end-to-end identity, persistence, or cross-process acceptance item is unverified.
