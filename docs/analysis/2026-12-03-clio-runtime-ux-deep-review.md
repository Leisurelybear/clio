# CLIO Runtime and UX Deep Review (2026-12-03)

## Scope and evidence

This second review follows the user path from project selection through Run preview, confirmation,
Task Center execution, cache/skip decisions, cancellation, retry, SSE restoration, and terminal
result handling. It covers project/day/file/episode scope, pipeline stage contracts, frontend state,
media URLs, export handoff, and failure recovery. Existing uncommitted episode edits remain work in
progress; no business code was changed by this review.

Evidence came from source inspection and existing behavioral tests, combined with the first review
baseline. Live provider calls, real JianYing import, process-kill drills, and remote-share sessions
were not run and remain acceptance work.

## Verification baseline

| Check | Result |
| --- | --- |
| Ruff check/format | Pass |
| mypy | Pass across 323 Python files |
| Frontend typecheck | Pass |
| Vitest | 1,079 passed |
| Backend pytest | 3,848 passed, 12 skipped, 1 xfailed, 1 failed |
| python main.py check | Pass |

The backend failure is test_repo_root_task_db_is_redirected_to_tmp; production handler construction
can create task-center.sqlite3 in the checkout.

## Complete Run lifecycle

| Stage | Input/output | Skip/failure/recovery behavior | User-visible state |
| --- | --- | --- | --- |
| Project/config load | selected project and config become AppConfig and project identity | invalid or disallowed path rejects before task creation | start error/status |
| Preview | day, all-days, files, episode, steps, overwrite, transcript choice to preview JSON | cache/lineage checks explain reuse; preview failure changes no artifacts | preview pane, warnings, retry |
| Start | preview options to queued Task Center task | missing dependency, empty steps, active task, or overwrite gate returns 400/409 | modal/status/toast |
| Execute | persisted input, config fingerprint, cancel event to artifacts/events | exceptions become failed/cancelled/interrupted; cache enables retry | progress, logs, terminal summary |
| Media stages | ffmpeg/ASR/AI inputs to compressed, transcript, analysis artifacts | optional transcript can skip; item failures use mixed return contracts | phase progress and errors |
| Planning/export | analysis/context/plan/media identity to plan, cuts, JianYing bundle | readiness and overwrite gates protect some artifacts; identity/export drift remains | plan status and task result |
| History/SSE | task DB cursor to snapshots/events/notifications | sequence dedupe and Last-Event-ID support reconnect; live disconnect is opaque | Task Center and Run tab |

## Findings

### P1 correctness and recovery

**R2-01 Preview/start scope drift.** Preview and start independently scan and validate the project.
There is no manifest revision tying confirmation to exact inputs. Files can be edited, renamed,
added, or removed between requests, especially on a network share. Evidence: separate handlers in
clio/ui/routes/run.py and separate calls in clio/ui/static/src/runner.js. Fix with an immutable
manifest fingerprint echoed by start and retry; return refresh-needed 409 on mismatch.

**R2-02 Cooperative cancellation can look frozen.** TaskManager sets a cancellation event, while
provider and subprocess calls observe it only at defined boundaries. The UI keeps controls disabled
until terminal status. Add cancellation phases, elapsed time, a watchdog, and a finishing-current-
operation state.

**R2-03 Inconsistent stage outcomes.** clio/pipeline.py handles a sentinel, integer error counts,
lists, and objects with failed fields differently. transcribe.py and scripts.py return integer counts.
A scope with skips or item failures can look like normal success. Define one StageOutcome schema with
processed/skipped/failed/warnings and item diagnostics; present partial completion explicitly.

**R2-04 Retry can replay stale scope after navigation.** Task Center retry uses persisted input, but
Run does not bind retry to a navigation generation or show exact replay scope. Include project
directory, day, files, episode, and manifest fingerprint in retry input; ignore late responses.

**R2-05 Episode members are basename-based.** The uncommitted feature stores string members and
pipeline.py filters with Path(item).name.casefold(). Same-basename files collapse and can select the
wrong source. Use versioned MediaIdentity references and explicit unknown/duplicate handling.

**R2-06 TaskStore checkout pollution.** The isolation test is red and leaves task-center.sqlite3
under the repository root. Runtime state must default to application data; project-local state only
by explicit validated configuration.

### P2 reliability, UX, and performance

**R2-07 SSE disconnect is invisible.** Server/client support cursors and sequence dedupe, but Run has
no explicit EventSource error state. Add reconnect/offline status, polling while disconnected, and
cursor reconciliation.

**R2-08 Cost estimates omit retry uncertainty.** Preview formulas estimate calls/tokens/cost/upload,
but retries can increase actual usage. Show a base estimate, retry allowance, and actual usage.

**R2-09 No durable per-item checkpoint contract.** Restart relies on artifact cache discovery; there
is no stage plus MediaIdentity record for claimed/completed/invalidated items. Add checkpoints and
resume diagnostics.

**R2-10 Media URL project identity is inconsistent.** api.js appends project and project_dir, while
sidebar.js builds player URLs manually with project name and absolute path. Same-name projects can
resolve different sources. Use one canonical project-directory-aware URL builder.

**R2-11 Preview repeats discovery/probing.** run_preview.py caches some durations but repeats scope,
alias/index, and probe work. Build one immutable request manifest and test scan/probe counts.

**R2-12 Errors lack next actions.** Provider, ffmpeg, malformed JSON, missing transcript, and identity
conflicts are surfaced mostly as raw messages. Standardize code, stage, item, cause, action, and
retryable fields, then render a short Run message plus detailed Task Center diagnostics.

## UX and functional gaps

- Preview needs one compact scope contract showing selected files, day/all-days, episode, cache reuse,
  estimated work, and overwrite consequences.
- Guided Run should expose resume versus selected steps after partial failure.
- Restored tasks should be labeled historical snapshot versus live stream.
- Cancellation needs elapsed time and provider/process hints.
- Task Center needs copy/export diagnostics.
- Add browser smoke coverage for project switch during preview, refresh during Run, offline SSE,
  refine conflict, and export overwrite.
- Episode controls are visible while identity/migration is incomplete, creating a discoverability risk.
- Add stable artifact IDs, provider fairness/back-pressure, and reproducible release manifests.

## Priority matrix

| Priority | Scope |
| --- | --- |
| P0 | None newly established |
| P1 | R2-01 through R2-06 |
| P2 | R2-07 through R2-12 |
| P3 | browser smoke, stable IDs, provider fairness, release manifests, task report export |

Recommended order: task-store isolation; immutable Run manifest; truthful stage outcomes; cancellation,
retry, and SSE UX; episode identity and URL contracts; JianYing publication safety; preview performance
and diagnostics; browser coverage, checkpoints, stable IDs, and release readiness.

## Acceptance limits

Still required: live provider timeout/cancellation, process kill/restart, two tabs switching projects
during a task, same-basename episode members, real network share, and real JianYing import/overwrite.

