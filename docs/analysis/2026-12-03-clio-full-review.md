# CLIO Full Project Review (2026-12-03)

## Scope and baseline

This is a read-only engineering review of the repository at the current working tree on
2026-12-03. Existing user changes were preserved. The tree contains an uncommitted episode
selection feature in `clio/episodes.py`, `clio/pipeline.py`, `clio/ui/route_table.py`,
`clio/ui/routes/plan.py`, `clio/ui/routes/run.py`, and `clio/ui/services/run_preview.py`.
Those changes are reviewed as work in progress and are not treated as released behavior.

The project is mature and well covered. The main risk is now cross-stage identity and artifact
consistency: the analysis, plan preview, cut, and export paths still do not share one authoritative
media resolver. A second risk is destructive or stale persistence around JianYing export, refine,
and generated sidecars.

## Verification snapshot

| Check | Result | Evidence |
| --- | --- | --- |
| Ruff check | Pass | `323 files` checked |
| Ruff format | Pass | `323 files already formatted` |
| mypy | Pass | `Success: no issues found in 323 source files` |
| Frontend typecheck | Pass | `npm run typecheck` |
| Frontend tests | Pass | `105 files, 1079 tests passed` |
| Frontend coverage | Pass, but uneven | 65% statements, 58.63% branches; `editor-plan.js` 19.87% statements, `viewer.js` 38.46% |
| Backend tests | Failed | `3848 passed, 12 skipped, 1 xfailed`; `test_repo_root_task_db_is_redirected_to_tmp` failed |
| CLI environment check | Pass | `python main.py check` exit code 0 |
| Diff whitespace | Pass for tracked diff | `git diff --check` |

The backend failure is reproducible in isolation. A `task-center.sqlite3` file exists in the
repository root after the test. The test fixture currently monkeypatches `TaskStore` only inside
tests, while production handler construction still derives the store from `config_path.parent`
or `output_dir` (`clio/ui/handler_factory.py:749-751`).

## Findings by priority

### P0: release blockers

No P0 data-loss or remote-execution issue was established in this review. The project should not
be called release-ready until the P1 items and the backend suite failure are closed.

### P1: correctness and data-loss risks

#### P1-01: stale plan index can cut the wrong current clip

`clio/tasks/cut.py:474-506` first chooses a compressed file by the plan index. It consults the
legacy `MediaIdentity` alias only when no current file owns that index. If a reindex gives the
old clip a new index while an unrelated current clip occupies the old number, the exact index
wins and the cut silently uses unrelated footage. The existing regression
`test_exact_current_index_wins_over_legacy_alias` codifies this unsafe behavior.

Required behavior: identity mismatch must produce an explicit conflict/skip result. A plan must
never cut a different source merely because a numeric index was reused.

#### P1-02: JianYing export rebuilds identity from duplicate numeric indexes

`clio/export/jianying.py:104-150` builds a plain `index -> source_stem` map from every text JSON
and overwrites duplicate keys with the last sorted file (`mapping[key] = stem`). Export then uses
that map in `_build_materials`, while cut and preview use identity-aware resolution. The same plan
can therefore cut one source and export another.

Required behavior: export must consume the shared identity resolver, reject ambiguous mappings, and
have a regression asserting cut/export identity agreement.

#### P1-03: automatic JianYing copy can overwrite manual work

`clio/ui/routes/export.py:46-71` always writes to `vlog_export_<day>` and atomically replaces
`draft_content.json`. There is no project-scoped destination identity, confirmation gate, backup,
or failure-safe publication. Two projects exporting `day1` can collide, and a re-export can erase
manual edits. The copy also omits `draft_meta_info.json` and `subtitles.srt` even though the export
bundle creates them.

Required behavior: use a project-scoped draft identity, copy the complete supported bundle, stage
publication, and require explicit confirmation for replacement with a recoverable backup.

#### P1-04: backend task database can be created in the checkout

The full backend suite leaves `task-center.sqlite3` at repository root and fails
`clio/tests/test_task_store_isolation.py`. Production handler construction chooses the database
from the config file parent or output directory. Runtime state must resolve to an application data
directory or an explicitly configured project state directory, never the source checkout by
accident.

Required behavior: the default store path is outside the repository, the path is configurable,
and startup plus tests prove no SQLite/WAL/SHM files appear in the checkout.

#### P1-05: refine has a read/AI/write race

`clio/ui/routes/refine.py:337-360` reads the file, releases the busy marker after the AI call, and
then saves using `request_version(handler)`. The request does not capture the file version before
the AI call, so a concurrent editor update can be accepted or reported against the wrong version.
The busy marker also protects only in-process requests. Cross-process and late-write behavior need
an explicit optimistic-concurrency contract.

Required behavior: capture the source version before the AI call, save with that exact expected
version, return 409 on change, and retain the original artifact on every failure.

#### P1-06: frontend plan/refine/save responses can arrive out of order

`clio/ui/static/src/sidebar.js:102-133` has no request-generation guard for `selectPlan`, unlike
video selection. A slow earlier day can replace the currently selected plan. `editor-refine.js`
assigns response data at lines 52-56 without checking the active video/entity revision. Save
generation checks in `editor-plan-persistence.js` help, but the broader navigation identity is not
part of the request contract.

Required behavior: every async load/refine/save carries project, entity, day/file, and generation
identity; stale responses are ignored and cannot clear dirty state or overwrite editor buffers.

### P2: integrity, portability, and maintainability risks

#### P2-01: duplicate media identity helpers

Index normalization and identity keys are duplicated across `clio/index.py`,
`clio/plan_readiness.py`, `clio/run_scope.py`, and `clio/tasks/cut.py`. This is the structural cause
of drift between preview, cut, and export. Consolidate them in `clio/identity.py` and make callers
pass a single resolved media manifest.

#### P2-02: preview repeatedly scans and probes the project

Run preview derives scope and media aliases multiple times (`clio/ui/services/run_preview.py` and
`clio/tasks/plan.py`). On network shares this repeats directory iteration and media probing for one
request. Compute one manifest per request, pass it through readiness and clip collection, and add
a measured regression for scan count and latency.

#### P2-03: `.vindex` collisions for same-basename sources

`clio/vmeta.py:179-192` writes `<source_stem>.vindex`. Different source paths with the same stem
overwrite one index even though their compressed segments are distinct. Legacy reads must remain
compatible, but new indexes need a stable disambiguated identity and explicit ambiguity handling.

#### P2-04: source freshness truncates mtime to seconds

`clio/vmeta.py:80-83`, `130-137`, `173-174`, and `240-244` compare `int(st_mtime)` plus size.
Same-size edits within one second are treated as fresh. Store `st_mtime_ns` for new metadata,
read legacy second-resolution records safely, and document the content-signature tradeoff.

#### P2-05: generated sidecars can diverge from canonical JSON

Plan/refine writes update JSON artifacts without consistently regenerating Markdown/TXT sidecars.
This leaves UI and downstream tools reading different versions of the same artifact. Define JSON as
the canonical source and publish derived sidecars in the same versioned operation.

#### P2-06: keyless local providers fail `main.py check`

`clio/main.py:139-145` requires a non-empty API key for every bound provider. A keyless Ollama
provider is valid in the provider implementation but fails the global check. Credential readiness
must be capability-aware and shared with provider construction.

#### P2-07: token and project URL contracts need one canonical builder

The token query parameter issue from the November report is fixed: current `video-url.js` does not
append `token=`. However, media URLs still carry project name while omitting the canonical
`project_dir` selector (`sidebar.js:43-44`, `video-url.js:14-24`). Same-name projects can therefore
resolve ambiguously. Extend the shared builder with the selected project directory and use it for
player, preload, and cut preview URLs.

#### P2-08: task-store cross-process and lifecycle policy is implicit

The store uses SQLite WAL and thread-local connections, but the application-data location and
cross-process ownership policy are not explicit. Document one supported policy, add startup/recovery
tests, and make cleanup safe for concurrent server instances.

### P3: optimization and product quality

1. Raise meaningful frontend coverage around `editor-plan.js`, `viewer.js`, `sidebar.js`, refine,
   and delayed-response scenarios. Global coverage is 65% statements, but the most stateful modules
   remain below 25%.
2. Replace title-derived artifact stems with stable MediaIdentity IDs through a backwards-compatible
   migration. Retitling should not create orphaned analysis/script/label/cover artifacts.
3. Add release dependency locks and artifact-derived manifests for Windows and macOS builds.
4. Add a browser-level smoke flow for project selection, plan load, edit/save, refine conflict, and
   cut preview. Current Vitest coverage does not validate real routing or media URL resolution.
5. Add observability counters for cache reuse, identity conflicts, skipped artifacts, preview scan
   count, and export publication outcomes.

## Uncommitted episode feature review

The new episode code is not yet production-ready. It has no dedicated Python/frontend tests or UI
surface, and `episode_files()` resolves members to source basenames. Two distinct files with the
same basename can collapse into one selection, and the pipeline then filters by basename again
(`clio/pipeline.py:227-241`). Before merge, define episode membership by `MediaIdentity`, add
manifest/version migration rules, expose the feature in the Run preview contract, and cover unknown,
empty, duplicate, same-basename, and mixed-day episodes.

## Recommended priority order

1. Fix task-store isolation and make the full backend suite green.
2. Fix shared media identity resolution and add cut/export agreement tests (P1-01, P1-02, P2-01).
3. Protect JianYing destinations and publish complete bundles (P1-03).
4. Fix refine optimistic concurrency and frontend response generations (P1-05, P1-06).
5. Fix `.vindex` identity and mtime precision (P2-03, P2-04).
6. Unify sidecar publication and provider readiness (P2-05, P2-06).
7. Complete project URL identity and reduce preview scans (P2-02, P2-07).
8. Treat the episode feature as a separate feature wave with its own design, tests, and UI.
9. Schedule P3 coverage, stable artifact naming, release reproducibility, and observability.

## Review limitations

No live Gemini/DeepSeek request, real JianYing import, multi-process kill/restart drill, or
cross-platform symlink test was performed in this review. Windows symlink tests remain environment
limited. Those checks are acceptance requirements for the corresponding remediation waves.
