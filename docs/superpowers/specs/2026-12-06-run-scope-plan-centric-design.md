# Run Scope: Plan-Centric Redesign (Step 1)

Date: 2026-12-06

## Goal

Replace the Run page's "capture-day selector + custom episode dropdown" with a single
plan-selector whose options are user-named plans (episodes). The day1/day2 concept
disappears from the UI entirely.

The user creates a plan, picks videos, names it, and runs it. Compress / analyze /
transcribe artifacts are reused across plans because they are keyed per video file, not
per scope. Plan / consistency / plan_voiceover artifacts are written per scope_id
(`{scope_id}_plan.json`) so each plan produces its own output.

## Scope

**Step 1: UI only.** Backend artifact naming and route contracts are unchanged.

Out of scope: style/prompt/duration fields on plans (Step 2), sidebar panel for plan
management, plan editor scope switcher changes.

## UI Design

### Run page — scope card before

```
处理范围
├─ 拍摄日: [day1 ▼]   [☑ 全部拍摄日]
└─ 自定义分集（素材集合）: [无 ▼]
```

### Run page — scope card after

```
方案
[法国Day1-探索篇 ▼]  [+ 新建]  [✎ 编辑]  [🗑]
                          ↕ 点击展开内联编辑区
┌────────────────────────────────────────────────┐
│ 方案名称: [___________________________]        │
│ 包含视频:                                      │
│  [☑] VID_001.mp4   [☑] VID_002.mp4            │
│  [ ] VID_003.mp4                               │
│          [取消]  [保存]                        │
└────────────────────────────────────────────────┘
```

Dropdown options:
1. Each saved plan (episode), showing `name (N 个视频)`
2. Separator
3. "▶ 所有视频"  — replaces "全部拍摄日"

The sidebar multi-select ("直接选中运行") remains functional as a third implicit scope;
it activates when the user has files checked in the sidebar with no plan selected.
The files badge still appears.

## Scope → Backend Mapping

| UI selection | `scope_kind` | `scope_id` | `episode_id` | `all_days` |
|---|---|---|---|---|
| A named plan | `episode` | `<episode.id>` | `<episode.id>` | — |
| 所有视频 | `all_days` | `day1` (placeholder) | — | `true` |
| Sidebar selection | `selection` | `day1` (placeholder) | — | — |

`day_label` is set to `day1` as a silent placeholder for the first two rows; the backend
derives the actual artifact key from `scope_id` / `all_days`. Compression / analysis /
transcription artifacts are keyed per video file and are unaffected by scope changes.

## Plan CRUD — Inline Editor

### New plan

1. User clicks `+ 新建`. Editor opens (empty name, no videos checked).
2. ID is auto-derived from name: lowercase, spaces → `-`, strip non-`[A-Za-z0-9._-]`.
   If the derived ID collides, append `-2`, `-3`, …
3. User checks videos from the current project's video list (same `state.videos` already
   loaded by the sidebar).
4. Click 保存 → `PUT /api/episodes` with the full catalog (existing episodes + new one).
5. On success: reload episode list, select the new plan.

### Edit plan

1. User selects a plan then clicks `✎`. Editor opens pre-filled.
2. Same flow as New; saving replaces the entry in the catalog.

### Delete plan

1. User selects a plan then clicks `🗑`. Confirm dialog.
2. `PUT /api/episodes` with the entry removed.
3. Select "所有视频" after deletion.

## ID Auto-Generation

```js
function nameToId(name) {
  return name.trim().toLowerCase()
    .replace(/\s+/g, '-')
    .replace(/[^A-Za-z0-9._-]/g, '')
    .slice(0, 60) || 'plan';
}
function uniqueId(base, existing) {
  if (!existing.has(base)) return base;
  let n = 2;
  while (existing.has(`${base}-${n}`)) n++;
  return `${base}-${n}`;
}
```

## Files Changed

| File | Change |
|---|---|
| `clio/ui/static/src/runner.js` | Replace scope card HTML + wire new controls; extract `EpisodeEditor` helper |
| `clio/ui/static/src/runner-episode-editor.js` | New module: inline editor logic (create/edit/delete) |
| `clio/ui/static/locales/zh-CN.json` | Add `run.plan_label`, `run.plan_all_videos`, `run.plan_new`, `run.plan_edit`, `run.plan_delete`, `run.plan_delete_confirm`, `run.plan_name_label`, `run.plan_videos_label`, `run.plan_save`, `run.plan_saved`, `run.plan_save_failed`, `run.plan_none_hint` |
| `clio/ui/static/locales/en.json` | Same keys |
| `clio/ui/static/style.css` | Styles for inline editor card |
| `clio/ui/static/src/__tests__/runner-scope.test.js` | New: scope card rendering, plan CRUD, scope → options mapping |
| `clio/ui/static/src/__tests__/runner-runtime.test.js` | Update scope-related assertions |
| `clio/ui/static/src/__tests__/runner-stages.test.js` | Update session scope assertions |

## Key Invariants

1. **Compress / analyze / transcribe reuse is unchanged.** These steps check per-video
   artifact existence, not scope. The scope card change does not affect their cache keys.
2. **Plan artifacts stay scope-scoped.** `plan`, `consistency`, `plan_voiceover` write
   `{scope_id}_plan.json`. Different plans → different files. No collision.
3. **Backend is not modified.** `scope_kind=episode`, `episode_id`, `scope_id` are
   already accepted by `/api/run/start` and `/api/run/preview`.
4. **Empty-plan project still works.** When no episodes exist, the dropdown shows only
   "所有视频"; the user can still run compress / analyze / transcribe before creating
   any plan.
5. **Existing saved plan files remain readable.** The plan editor's scope switcher
   (`editor-plan.js`) is unchanged; it still shows existing `day_label` plans by their
   stored id.

## Testing

- Unit: scope card renders with episodes from API; selects first episode by default.
- Unit: "所有视频" maps to `all_days=true` in `collectRunOptions`.
- Unit: new plan → PUT episodes → list refreshes → new plan selected.
- Unit: edit plan → videos re-checked correctly.
- Unit: delete plan → confirms → PUT episodes → "所有视频" selected.
- Unit: `nameToId` and `uniqueId` helpers.
- Integration: `collectRunOptions` output matches scope → backend mapping table.
- Regression: existing runner-runtime and runner-stages tests still pass.
