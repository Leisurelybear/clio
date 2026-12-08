# Run scope selection and cache reuse plan

Date: 2026-12-04

## Goal

Make the Run page distinguish system-generated capture-day scopes (`day1`, `day2`, …) from project-defined custom episode collections, prevent users from typing a collection ID into the capture-day field, and explain which earlier work is reused when scope changes.

## Current behavior

- `clio/tasks/analyze.py::_build_day_labels()` assigns `dayN` labels from capture dates; unknown dates fall back to `day1`.
- The Run page renders the capture-day scope as a free-text input. Its custom-episode selector is separately labeled “自定义编排”. Selecting an episode also copies its ID into the day input, though the request later overrides scope through `episode_id`.
- The plan task validates capture-day labels against analyzed metadata. A manually entered `ep3` therefore fails with “available days: day1, …”.
- Compression, analysis, and transcription already validate reusable per-media artifacts. Plan/consistency/voiceover outputs are keyed by the chosen scope and should remain independent across scopes.

## Design

1. Extend the existing `GET /api/plans` payload with the analyzed capture-day labels discovered from project analysis artifacts. Keep the current `plans` field unchanged for existing callers.
2. Store those labels in frontend state and render capture day as a select. Preserve the saved/current day when still available; initialize to `day1` for a project with no analyzed labels so first-run workflows remain possible.
3. Keep custom episode selection as a distinct control, rename it to explain that it is a user-defined collection of materials, and never copy its ID into the capture-day value. Retain existing all-days and sidebar selected-file behavior.
4. Clarify in the Run scope hint that capture-day labels are generated from capture dates, custom collections can cross dates, and valid compressed media, AI analysis, and transcripts are reused when possible. Planning outputs remain specific to the selected scope.
5. Keep backend scope resolution and artifact naming unchanged. The server remains authoritative and rejects stale/invalid scopes.

## Acceptance criteria

- The capture-day control contains discovered analyzed days and does not accept arbitrary text.
- A custom episode choice does not mutate the stored capture-day selection and is submitted as `episode_id`/episode scope.
- A project with no analyzed media can still select the `day1` first-run default.
- The plans API remains backward compatible and exposes available analyzed days even when no plan file exists yet.
- Focused route and Run UI tests cover discovered days, fallback, selection preservation, and episode/capture-day separation.
- Existing preview and runtime use the same selected scope; no cache lineage rules are weakened.

## Review

Self-review found two edge cases that the implementation must cover: `/api/plans` cannot infer selectable days from existing plan files because analysis may exist before planning, so its day list must come from analysis metadata; and a new project has no discovered labels, so the UI must retain the `day1` first-run option. Scope changes must not invalidate per-media cache lineage. The current compression, analysis, and transcription tasks already perform independent cache validation, while plan artifacts stay scoped by `day_label`; no cache-key change is needed for this UX fix.

The design is backward compatible because the API only adds a response field, and existing plan listing consumers continue reading `plans`. No unresolved implementation blocker found.
