# Run Scope Plan-Centric Redesign (Step 1) — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the Run page's capture-day + episode dropdowns with a single plan selector that is the user's primary concept; hide all day1/day2 terminology from the UI.

**Architecture:** Extract a new `runner-episode-editor.js` module for inline plan CRUD; refactor the scope card HTML in `runner.js` to show a plan dropdown and three icon buttons; update `collectRunOptions` and `saveRunSession`/`loadRunSession` to track `planId` instead of `day`/`episode`/`all_days`. All backend routes and artifact naming are unchanged.

**Tech Stack:** Vanilla ES modules, Vitest, i18n via `t()`, `api()` helper, `confirmDialog`, `escapeHtml`/`html` tagged template, `state.videos` / `state.episodes`.

## Global Constraints

- No backend changes. `scope_kind`, `episode_id`, `scope_id`, `all_days`, `day_label` sent to backend follow the existing contract in the spec's mapping table.
- Use `escapeHtml()` for all user/filesystem data interpolated into HTML strings. Never use `unsafeHtml()` for user data.
- All user-visible copy goes through `t()` and must have matching keys in both `zh-CN.json` and `en.json`.
- Vitest ≥ 4.1, Node ≥ 22.12.
- One feature per commit.
- Run `npm test` (all 1082 tests) before every commit; run `npm run typecheck` before the final commit.

---

## File Map

| File | Action | Responsibility |
|---|---|---|
| `clio/ui/static/src/runner-episode-editor.js` | **Create** | Inline plan editor: render, wire, save, delete |
| `clio/ui/static/src/runner.js` | **Modify** | Scope card HTML, `collectRunOptions`, `saveRunSession`, `loadRunSession`, import editor |
| `clio/ui/static/locales/zh-CN.json` | **Modify** | Add new i18n keys |
| `clio/ui/static/locales/en.json` | **Modify** | Add same i18n keys |
| `clio/ui/static/style.css` | **Modify** | Inline editor card styles |
| `clio/ui/static/src/__tests__/runner-scope.test.js` | **Create** | Tests for scope card, plan CRUD, collectRunOptions mapping |
| `clio/ui/static/src/__tests__/runner-runtime.test.js` | **Modify** | Update `run-day` references → `run-plan` |
| `clio/ui/static/src/__tests__/runner-review-p3.test.js` | **Modify** | Update `run-day` / `run-episode` references |
| `clio/ui/static/src/__tests__/runner-stages.test.js` | **Modify** | Update session `day`/`episode` → `planId` |

---

## Task 1: i18n keys and CSS styles

**Files:**
- Modify: `clio/ui/static/locales/zh-CN.json`
- Modify: `clio/ui/static/locales/en.json`
- Modify: `clio/ui/static/style.css`

**Interfaces:**
- Produces: `t('run.plan_label')`, `t('run.plan_all_videos')`, `t('run.plan_new')`, `t('run.plan_edit')`, `t('run.plan_delete')`, `t('run.plan_delete_confirm')`, `t('run.plan_name_label')`, `t('run.plan_videos_label')`, `t('run.plan_save')`, `t('run.plan_saved')`, `t('run.plan_save_failed')`, `t('run.plan_none_hint')`, `t('run.scope.hint')` (updated)
- Produces: CSS classes `.run-plan-editor`, `.run-plan-editor-title`, `.run-plan-video-list`, `.run-plan-actions`

- [ ] **Step 1: Add zh-CN keys**

Open `clio/ui/static/locales/zh-CN.json` and add after the existing `run.scope.hint` entry:

```json
"run.plan_label": "方案",
"run.plan_all_videos": "▶ 所有视频",
"run.plan_new": "新建方案",
"run.plan_edit": "编辑方案",
"run.plan_delete": "删除方案",
"run.plan_delete_confirm": "确定删除方案「{name}」吗？删除后无法恢复。",
"run.plan_name_label": "方案名称",
"run.plan_videos_label": "包含视频",
"run.plan_save": "保存",
"run.plan_saved": "方案已保存。",
"run.plan_save_failed": "方案保存失败：{error}",
"run.plan_none_hint": "尚无方案，新建一个方案来组织视频和生成独立的剪辑规划。",
"run.scope.hint": "选择方案后，压缩、分析、转录结果按视频复用；规划类产物按方案单独保存。"
```

Also update `run.scope.heading` to `"方案"`.

- [ ] **Step 2: Add en keys**

Open `clio/ui/static/locales/en.json` and add the same keys:

```json
"run.plan_label": "Plan",
"run.plan_all_videos": "▶ All videos",
"run.plan_new": "New plan",
"run.plan_edit": "Edit plan",
"run.plan_delete": "Delete plan",
"run.plan_delete_confirm": "Delete plan "{name}"? This cannot be undone.",
"run.plan_name_label": "Plan name",
"run.plan_videos_label": "Videos",
"run.plan_save": "Save",
"run.plan_saved": "Plan saved.",
"run.plan_save_failed": "Failed to save plan: {error}",
"run.plan_none_hint": "No plans yet. Create a plan to organise videos and generate an independent edit.",
"run.scope.hint": "Compress, analyse, and transcription results are reused per video. Planning outputs are saved separately per plan."
```

Also update `run.scope.heading` to `"Plan"`.

- [ ] **Step 3: Add CSS**

Append to `clio/ui/static/style.css`:

```css
/* Inline plan editor card */
.run-plan-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.run-plan-select {
  flex: 1;
  min-width: 0;
}
.run-plan-icon-btn {
  background: none;
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  padding: 4px 8px;
  cursor: pointer;
  font-size: var(--text-sm);
  color: var(--text-secondary);
  line-height: 1;
  white-space: nowrap;
}
.run-plan-icon-btn:hover { color: var(--text-primary); border-color: var(--text-secondary); }
.run-plan-icon-btn:disabled { opacity: 0.4; cursor: default; }
.run-plan-editor {
  margin-top: 10px;
  padding: 12px;
  border: 1px solid var(--border);
  border-radius: var(--radius);
  background: var(--bg-input, #1e1e1e);
}
.run-plan-editor-title {
  font-size: var(--text-sm);
  font-weight: 600;
  margin-bottom: 8px;
}
.run-plan-name-input {
  width: 100%;
  box-sizing: border-box;
  padding: 6px 8px;
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--bg);
  color: var(--text-primary);
  font-size: var(--text-sm);
  font-family: inherit;
  margin-bottom: 10px;
}
.run-plan-video-list {
  max-height: 180px;
  overflow-y: auto;
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  padding: 4px;
  margin-bottom: 10px;
  font-size: var(--text-sm);
}
.run-plan-video-list label {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 3px 4px;
  cursor: pointer;
  border-radius: 3px;
}
.run-plan-video-list label:hover { background: var(--hover); }
.run-plan-actions {
  display: flex;
  gap: 8px;
  justify-content: flex-end;
}
```

- [ ] **Step 4: Verify no test impact**

```bash
npm test
```

Expected: 1082 passed. (No JS changed yet, only locale/CSS.)

- [ ] **Step 5: Commit**

```bash
git add clio/ui/static/locales/zh-CN.json clio/ui/static/locales/en.json clio/ui/static/style.css
git commit -m "feat(ui): add plan-centric scope i18n keys and editor styles"
```

---

## Task 2: `runner-episode-editor.js` — inline plan CRUD module

**Files:**
- Create: `clio/ui/static/src/runner-episode-editor.js`

**Interfaces:**
- Consumes: `api` from `./api.js`; `t`, `escapeHtml` from `./utils.js` / `./i18n.js`; `confirmDialog` from `./confirm.js`; `addToast` from `./toast.js`; `state` from `./state.js`
- Produces:
  - `export function nameToId(name: string): string`
  - `export function uniqueId(base: string, existing: Set<string>): string`
  - `export function renderPlanEditorHtml(mode: 'new'|'edit', episode: {id:string,name:string,members:string[]}|null, videos: {file:string,display:string}[]): string`
  - `export async function savePlan(projectDir: string, episodes: {id:string,name:string,members:string[]}[], onSuccess: (catalog:{episodes:[]}) => void): Promise<void>`
  - `export async function deletePlan(projectDir: string, episodeId: string, episodeName: string, episodes: {id:string,name:string,members:string[]}[], onSuccess: () => void): Promise<void>`

- [ ] **Step 1: Create the file with `nameToId` and `uniqueId`**

Create `clio/ui/static/src/runner-episode-editor.js`:

```js
import { api } from './api.js';
import { escapeHtml } from './utils.js';
import { t } from './i18n.js';
import { confirmDialog } from './confirm.js';
import { addToast } from './toast.js';

/**
 * Derive a valid episode ID from a display name.
 * Rules: lowercase, spaces → hyphen, remove chars outside [A-Za-z0-9._-], max 60 chars.
 * Falls back to 'plan' if the result is empty.
 */
export function nameToId(name) {
  return (name || '').trim().toLowerCase()
    .replace(/\s+/g, '-')
    .replace(/[^A-Za-z0-9._-]/g, '')
    .slice(0, 60) || 'plan';
}

/**
 * Return `base` if not in `existing`, else `base-2`, `base-3`, … until unique.
 * @param {string} base
 * @param {Set<string>} existing
 * @returns {string}
 */
export function uniqueId(base, existing) {
  if (!existing.has(base)) return base;
  let n = 2;
  while (existing.has(`${base}-${n}`)) n++;
  return `${base}-${n}`;
}
```

- [ ] **Step 2: Add `renderPlanEditorHtml`**

Append to `runner-episode-editor.js`:

```js
/**
 * Return the HTML for the inline plan editor card.
 *
 * @param {'new'|'edit'} mode
 * @param {{id:string,name:string,members:string[]}|null} episode  null for new
 * @param {{file:string,display:string}[]} videos  all project videos
 */
export function renderPlanEditorHtml(mode, episode, videos) {
  const memberSet = new Set(episode?.members || []);
  const videoRows = videos.map(v => {
    const checked = memberSet.has(v.file) || memberSet.has(v.display)
      ? ' checked' : '';
    return `<label>
      <input type="checkbox" class="run-plan-video-cb" value="${escapeHtml(v.file)}"${checked}>
      ${escapeHtml(v.display)}
    </label>`;
  }).join('');
  const title = mode === 'new' ? t('run.plan_new') : t('run.plan_edit');
  return `
    <div class="run-plan-editor" id="run-plan-editor">
      <div class="run-plan-editor-title">${escapeHtml(title)}</div>
      <label class="run-option" style="display:block;margin-bottom:4px">
        <span class="run-option-label">${escapeHtml(t('run.plan_name_label'))}</span>
        <input type="text" id="run-plan-name" class="run-plan-name-input"
          value="${escapeHtml(episode?.name || '')}"
          placeholder="${escapeHtml(t('run.plan_name_label'))}">
      </label>
      ${episode?.id ? `<input type="hidden" id="run-plan-id" value="${escapeHtml(episode.id)}">` : ''}
      <div style="font-size:var(--text-sm);margin-bottom:4px">${escapeHtml(t('run.plan_videos_label'))}</div>
      <div class="run-plan-video-list">${videoRows || `<p class="muted" style="padding:4px">${escapeHtml(t('run.plan_none_hint'))}</p>`}</div>
      <div class="run-plan-actions">
        <button type="button" id="btn-plan-cancel" class="btn-secondary">${escapeHtml(t('common.cancel'))}</button>
        <button type="button" id="btn-plan-save" class="btn-primary">${escapeHtml(t('run.plan_save'))}</button>
      </div>
    </div>`;
}
```

- [ ] **Step 3: Add `savePlan` and `deletePlan`**

Append to `runner-episode-editor.js`:

```js
/**
 * PUT /api/episodes with the new catalog; call onSuccess on HTTP 200.
 *
 * @param {string} projectDir
 * @param {{id:string,name:string,members:string[]}[]} episodes  full updated list
 * @param {function({episodes:Array}):void} onSuccess
 */
export async function savePlan(projectDir, episodes, onSuccess) {
  try {
    const response = await api('PUT', `/api/episodes?project_dir=${encodeURIComponent(projectDir)}`, {
      version: 1,
      episodes,
    });
    if (response?.ok) {
      addToast(t('run.plan_saved'), 'success', undefined, { persist: false });
      onSuccess(response);
    } else {
      addToast(t('run.plan_save_failed', { error: response?.error || '' }), 'error');
    }
  } catch (err) {
    addToast(t('run.plan_save_failed', { error: String(err) }), 'error');
  }
}

/**
 * Ask for confirmation, then PUT /api/episodes with the entry removed.
 *
 * @param {string} projectDir
 * @param {string} episodeId
 * @param {string} episodeName
 * @param {{id:string,name:string,members:string[]}[]} episodes  current full list
 * @param {function():void} onSuccess
 */
export async function deletePlan(projectDir, episodeId, episodeName, episodes, onSuccess) {
  const confirmed = await confirmDialog(
    t('run.plan_delete_confirm', { name: episodeName }),
    { danger: true }
  );
  if (!confirmed) return;
  const updated = episodes.filter(ep => ep.id !== episodeId);
  await savePlan(projectDir, updated, onSuccess);
}
```

- [ ] **Step 4: Write unit tests for `nameToId` and `uniqueId`**

Create `clio/ui/static/src/__tests__/runner-scope.test.js`:

```js
import { describe, it, expect } from 'vitest';
import { nameToId, uniqueId } from '../runner-episode-editor.js';

describe('nameToId', () => {
  it('lowercases and replaces spaces with hyphens', () => {
    expect(nameToId('法国 Day 1')).toBe('-day-1');
  });
  it('strips chars outside [A-Za-z0-9._-]', () => {
    expect(nameToId('Hello! World')).toBe('hello-world');
  });
  it('truncates to 60 chars', () => {
    expect(nameToId('a'.repeat(80))).toHaveLength(60);
  });
  it('returns "plan" for an empty result', () => {
    expect(nameToId('!!!!')).toBe('plan');
    expect(nameToId('')).toBe('plan');
  });
  it('preserves dots and underscores', () => {
    expect(nameToId('v1.0_final')).toBe('v1.0_final');
  });
});

describe('uniqueId', () => {
  it('returns base when not in existing', () => {
    expect(uniqueId('plan', new Set())).toBe('plan');
  });
  it('appends -2 on first collision', () => {
    expect(uniqueId('plan', new Set(['plan']))).toBe('plan-2');
  });
  it('increments until free', () => {
    expect(uniqueId('plan', new Set(['plan', 'plan-2', 'plan-3']))).toBe('plan-4');
  });
});
```

- [ ] **Step 5: Run focused tests**

```bash
npx vitest run clio/ui/static/src/__tests__/runner-scope.test.js
```

Expected: all pass.

- [ ] **Step 6: Run full suite**

```bash
npm test
```

Expected: 1082+ passed (new tests added).

- [ ] **Step 7: Commit**

```bash
git add clio/ui/static/src/runner-episode-editor.js clio/ui/static/src/__tests__/runner-scope.test.js
git commit -m "feat(ui): add runner-episode-editor module with nameToId, uniqueId, renderPlanEditorHtml, savePlan, deletePlan"
```

---

## Task 3: Rewrite the scope card HTML in `runner.js`

**Files:**
- Modify: `clio/ui/static/src/runner.js`

**Context:** `renderRun()` starts at line 302. The scope card is the `<section class="run-scope-card">` block (lines 348–368). We replace that block with a plan-selector row.

**Interfaces:**
- Consumes: `renderPlanEditorHtml`, `savePlan`, `deletePlan` from `./runner-episode-editor.js`
- Internal helper: `_renderScopeCard(container)` — replaces `runCaptureDayOptions`, `toggleDayScopeInputs`, `loadRunEpisodes`
- `collectRunOptions()` still exists and is updated in Task 4

- [ ] **Step 1: Add import at top of `runner.js`**

After the existing imports block, add:

```js
import { renderPlanEditorHtml, savePlan, deletePlan } from './runner-episode-editor.js';
```

- [ ] **Step 2: Replace the scope card HTML**

Find in `runner.js` (lines ~348–369):

```js
    <section class="run-scope-card">
      <div class="run-scope-heading">${t('run.scope.heading')}</div>
      <p class="hint">${t('run.scope.hint')}</p>
      <div id="run-scope">
        <div class="run-scope-row">
          <label class="run-option">
            <span class="run-option-label">${t('run.day_label')}</span>
            <select id="run-day" class="run-option-input">${runCaptureDayOptions(sessionDay || state.currentDay)}</select>
          </label>
          <label class="run-option run-option-check">
            <input type="checkbox" id="run-all-days" ${sessionAllDays ? 'checked' : ''}>
            <span>${t('run.all_days')}</span>
          </label>
        </div>
        <div class="run-episode-controls">
          <label class="run-option">
            <span class="run-option-label">${t('run.episode_label')}</span>
            <select id="run-episode" class="run-option-input" data-initial-value="${escapeHtml(sessionEpisode)}"><option value="">${t('run.episode_none')}</option></select>
          </label>
        </div>
      </div>
    </section>
```

Replace with:

```js
    <section class="run-scope-card">
      <div class="run-scope-heading">${t('run.scope.heading')}</div>
      <p class="hint">${t('run.scope.hint')}</p>
      <div id="run-scope">
        <div class="run-plan-row">
          <select id="run-plan" class="run-option-input run-plan-select"
            data-initial-plan="${escapeHtml(sessionPlanId)}">
            <option value="">${escapeHtml(t('run.plan_all_videos'))}</option>
          </select>
          <button type="button" id="btn-plan-new" class="run-plan-icon-btn" title="${escapeHtml(t('run.plan_new'))}">＋</button>
          <button type="button" id="btn-plan-edit" class="run-plan-icon-btn" title="${escapeHtml(t('run.plan_edit'))}" disabled>✎</button>
          <button type="button" id="btn-plan-delete" class="run-plan-icon-btn" title="${escapeHtml(t('run.plan_delete'))}" disabled>🗑</button>
        </div>
        <div id="run-plan-editor-container"></div>
      </div>
    </section>
```

- [ ] **Step 3: Update session variable extraction**

Find in `renderRun()`:

```js
  const sessionDay = typeof session?.day === 'string' ? session.day : '';
  const sessionEpisode = typeof session?.episode === 'string' ? session.episode : '';
  if (sessionDay && !_runActive) _lastRunDay = sessionDay;
  const sessionAllDays = Boolean(session?.all_days);
```

Replace with:

```js
  const sessionPlanId = typeof session?.planId === 'string' ? session.planId : '';
```

- [ ] **Step 4: Add `_loadRunPlans()` helper**

Remove the old `loadRunEpisodes()` function and `runCaptureDayOptions()` function.
Add the following new helper right before `renderRun()`:

```js
async function _loadRunPlans(selectEl, initialPlanId) {
  if (!selectEl || !currentProject()) return;
  try {
    const response = await api('GET', '/api/episodes');
    const episodes = Array.isArray(response?.episodes) ? response.episodes : [];
    state.episodes = episodes;
    const allOpt = `<option value="">${escapeHtml(t('run.plan_all_videos'))}</option>`;
    const episodeOpts = episodes.map(ep =>
      `<option value="${escapeHtml(ep.id)}">${escapeHtml(ep.name || ep.id)} (${Array.isArray(ep.members) ? ep.members.length : 0})</option>`
    ).join('');
    selectEl.innerHTML = allOpt + episodeOpts;
    const target = initialPlanId || selectEl.dataset.initialPlan || '';
    if (target && episodes.some(ep => ep.id === target)) selectEl.value = target;
    _syncPlanButtons();
  } catch {
    // Episodes are optional; fall back to all-videos if unavailable.
  }
}
```

- [ ] **Step 5: Add `_syncPlanButtons()` helper**

Add right after `_loadRunPlans`:

```js
function _syncPlanButtons() {
  const sel = $('run-plan');
  const hasEpisode = !!(sel?.value);
  const editBtn = $('btn-plan-edit');
  const delBtn = $('btn-plan-delete');
  if (editBtn) editBtn.disabled = !hasEpisode || _runActive;
  if (delBtn) delBtn.disabled = !hasEpisode || _runActive;
}
```

- [ ] **Step 6: Wire plan controls after `renderRun` builds the DOM**

Find the block after `pane.innerHTML = ...` that starts with:
```js
  $('btn-run-skip-transcribe').onclick = () => {
```

Just before that line add:

```js
  // Wire plan selector and CRUD buttons
  _loadRunPlans($('run-plan'), sessionPlanId);
  $('run-plan')?.addEventListener('change', () => {
    _syncPlanButtons();
    saveRunSession();
    refreshRunPreview({ silent: true });
  });
  $('btn-plan-new')?.addEventListener('click', () => _openPlanEditor('new', null));
  $('btn-plan-edit')?.addEventListener('click', () => {
    const sel = $('run-plan');
    const ep = (state.episodes || []).find(e => e.id === sel?.value) || null;
    if (ep) _openPlanEditor('edit', ep);
  });
  $('btn-plan-delete')?.addEventListener('click', async () => {
    const sel = $('run-plan');
    const ep = (state.episodes || []).find(e => e.id === sel?.value);
    if (!ep) return;
    await deletePlan(currentProject(), ep.id, ep.name, state.episodes || [], () => {
      _loadRunPlans($('run-plan'), '');
      saveRunSession();
      refreshRunPreview({ silent: true });
    });
  });
```

- [ ] **Step 7: Add `_openPlanEditor()` and `_closePlanEditor()`**

Add these two functions after `_syncPlanButtons`:

```js
function _openPlanEditor(mode, episode) {
  const container = $('run-plan-editor-container');
  if (!container) return;
  const videos = (state.videos || []).map(v => ({
    file: v.file,
    display: v.display_name || v.file.split(/[\\/]/).pop() || v.file,
  }));
  container.innerHTML = renderPlanEditorHtml(mode, episode, videos);
  $('btn-plan-cancel').onclick = _closePlanEditor;
  $('btn-plan-save').onclick = async () => {
    const name = $('run-plan-name')?.value?.trim() || '';
    if (!name) { $('run-plan-name')?.focus(); return; }
    const existingIds = new Set((state.episodes || []).map(e => e.id));
    const editingId = $('run-plan-id')?.value || null;
    if (editingId) existingIds.delete(editingId);
    const { nameToId, uniqueId } = await import('./runner-episode-editor.js');
    const baseId = nameToId(name);
    const id = editingId || uniqueId(baseId, existingIds);
    const members = [...container.querySelectorAll('.run-plan-video-cb:checked')].map(cb => cb.value);
    const updated = (state.episodes || []).filter(e => e.id !== id && e.id !== editingId);
    updated.push({ id, name, members });
    await savePlan(currentProject(), updated, () => {
      _closePlanEditor();
      _loadRunPlans($('run-plan'), id);
      saveRunSession();
      refreshRunPreview({ silent: true });
    });
  };
}

function _closePlanEditor() {
  const container = $('run-plan-editor-container');
  if (container) container.innerHTML = '';
}
```

- [ ] **Step 8: Remove old wiring for `run-day`, `run-episode`, `run-all-days`**

Delete or comment out the following blocks in `renderRun` (they wire controls that no longer exist):

1. The `allDaysCb.addEventListener('change', ...)` block
2. The `$('run-day')?.addEventListener('change', ...)` block
3. The `$('run-episode')?.addEventListener('change', ...)` block
4. The `loadRunEpisodes()` call

- [ ] **Step 9: Remove `toggleDayScopeInputs()` usages**

The function `toggleDayScopeInputs` is called in `togglePlanSubOptions()` and in `updateRunStartButtonState()`. Replace each call with `_syncPlanButtons()`. Then delete the `toggleDayScopeInputs` function body.

- [ ] **Step 10: Run full tests (expect failures — will fix in Task 4 and 5)**

```bash
npm test 2>&1 | tail -20
```

Note failures — do not fix here. Task 4 fixes `collectRunOptions`; Task 5 fixes tests.

---

## Task 4: Update `collectRunOptions` and `saveRunSession` / `loadRunSession`

**Files:**
- Modify: `clio/ui/static/src/runner.js`

**Interfaces:**
- `collectRunOptions()` returns `{ steps, overwrite, day_label, scope_kind, scope_id, episode_id?, all_days?, files?, use_transcripts?, context_override? }`

- [ ] **Step 1: Rewrite `collectRunOptions`**

Find `function collectRunOptions(...)` and replace its body with:

```js
function collectRunOptions({ includeUseTranscripts = false } = {}) {
  const checkedSteps = [...document.querySelectorAll('.run-step-cb:checked')].map(cb => cb.dataset.step);
  const guided = Boolean(document.getElementById('run-custom-steps')) && !_customRun;
  const steps = guided ? guidedStepKeys() : checkedSteps;
  const planId = $('run-plan')?.value?.trim() || '';
  const options = {
    day_label: 'day1',
    steps,
    overwrite: !!$('run-overwrite')?.checked,
  };
  if (planId) {
    // Named plan: scope to the episode's video list
    options.episode_id = planId;
    options.scope_kind = 'episode';
    options.scope_id = planId;
  } else if (state.selectionMode && state.selectedFiles.length > 0) {
    // Sidebar multi-select: explicit file list
    options.files = state.selectedFiles.slice();
    options.scope_kind = 'selection';
    options.scope_id = 'day1';
  } else {
    // All videos
    options.all_days = true;
    options.scope_kind = 'all_days';
    options.scope_id = 'day1';
  }
  if (includeUseTranscripts || explicitUseTranscripts() !== null) {
    options.use_transcripts = $('run-use-transcripts')?.checked ?? defaultUseTranscripts();
  }
  const contextOverride = $('run-context-override')?.value?.trim();
  if (contextOverride) options.context_override = contextOverride;
  return options;
}
```

- [ ] **Step 2: Rewrite `saveRunSession`**

Find `function saveRunSession()` and replace the `localStorage.setItem` payload:

```js
function saveRunSession() {
  const project = currentProject();
  if (!project) return;
  try {
    localStorage.setItem(sessionKey(), JSON.stringify({
      project,
      custom: _customRun,
      skipped: [..._guidedSkippedSteps],
      planId: $('run-plan')?.value?.trim() || '',
    }));
  } catch { /* ignore */ }
}
```

- [ ] **Step 3: Update `_lastRunDay` / `_lastRunAllDays` references**

`_lastRunDay` is used in several status/completion callbacks. We keep the variable for backward compat with task-restore paths but always set it to `'day1'`:

Find every assignment of the form `_lastRunDay = ...` and change them all to:

```js
_lastRunDay = 'day1';
```

Similarly set `_lastRunAllDays` to reflect the current scope: in `startRun` after building options:

```js
_lastRunDay = 'day1';
_lastRunAllDays = !!options.all_days;
```

- [ ] **Step 4: Update `_showRunCompletionTarget` plan navigation**

Find in `_showRunCompletionTarget`:

```js
const targetDay = allDays ? state.availablePlans?.[0]?.day_label || day : day;
await sidebar.selectPlan(targetDay);
```

Replace with:

```js
const planId = $('run-plan')?.value?.trim() || '';
const targetDay = planId || (state.availablePlans?.[0]?.day_label || 'day1');
await sidebar.selectPlan(targetDay);
```

- [ ] **Step 5: Run full test suite**

```bash
npm test 2>&1 | tail -30
```

Note remaining failures (all in test files referencing `run-day` / `run-episode`). Fix in Task 5.

---

## Task 5: Update affected tests

**Files:**
- Modify: `clio/ui/static/src/__tests__/runner-runtime.test.js`
- Modify: `clio/ui/static/src/__tests__/runner-review-p3.test.js`
- Modify: `clio/ui/static/src/__tests__/runner-stages.test.js`
- Modify: `clio/ui/static/src/__tests__/runner-scope.test.js`

**Context — what each test currently does that needs changing:**

- `runner-runtime.test.js:91` — sets `run-day` value to trigger preview debounce. Change to set `run-plan` value and dispatch `change`.
- `runner-review-p3.test.js:94,118,120,122,123,133,134,138,146,152` — queries `run-day`, `run-episode`. Rewrite to query `run-plan`.
- `runner-stages.test.js:372,550,557` — `run-scope` contains `run-day`; session has `day: 'day3'`. Update.

- [ ] **Step 1: Fix `runner-runtime.test.js`**

Find the test `'R-29: a preview refresh cannot re-enable Start while a start request is pending'`:

```js
    const day = document.getElementById('run-day');
    day.value = 'day2';
    day.dispatchEvent(new Event('change'));
```

Replace with:

```js
    const planSel = document.getElementById('run-plan');
    // Add a fake option so setting its value registers as a valid change
    const opt = document.createElement('option');
    opt.value = 'fake-plan';
    planSel.appendChild(opt);
    planSel.value = 'fake-plan';
    planSel.dispatchEvent(new Event('change'));
```

- [ ] **Step 2: Fix `runner-review-p3.test.js`**

Read the full file first:

```bash
cat clio/ui/static/src/__tests__/runner-review-p3.test.js
```

This file tests that changing scope triggers a preview re-request and that episode selection is applied to the request body. Update all `run-day` references to query/interact with `run-plan` instead, and all `run-episode` references similarly (the new UI has only `run-plan`). The key behavioral assertions to preserve:

- Changing the plan selector triggers a new preview request.
- The preview request body contains `episode_id` when a plan with an episode ID is selected.
- Switching back to "所有视频" (empty `run-plan`) sends `all_days: true`.

Rewrite the failing assertions to match the new HTML structure. The exact changes depend on the test helpers used — read the file, then apply surgical `str_replace` edits.

- [ ] **Step 3: Fix `runner-stages.test.js`**

Find (line 372):

```js
    expect(document.getElementById('run-scope').contains(document.getElementById('run-day'))).toBe(true);
```

Replace with:

```js
    expect(document.getElementById('run-scope').contains(document.getElementById('run-plan'))).toBe(true);
```

Find (line 550):

```js
    expect(session()).toMatchObject({ project: 'session-project', day: 'day3', custom: false });
```

Replace with:

```js
    expect(session()).toMatchObject({ project: 'session-project', planId: '', custom: false });
```

Find (line 557):

```js
    expect(document.getElementById('run-day').value).toBe('day3');
```

Remove this assertion (the concept of restoring a day no longer applies; a planId of `''` means "所有视频").

Also update `renderWithSkipAvailable` — remove the `state.availableDays = ['day1', 'day3']` line (no longer needed; `state.episodes` is what the new code reads).

- [ ] **Step 4: Extend `runner-scope.test.js` with integration tests**

Append to `runner-scope.test.js`:

```js
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { state } from '../state.js';
import { collectRunOptions, renderRun } from '../runner.js';
// (nameToId / uniqueId tests are already in this file from Task 2)

// Mock the api module so tests don't make real HTTP calls
vi.mock('../api.js', () => ({
  api: vi.fn(async () => ({ episodes: [] })),
  icon: (name) => `[${name}]`,
}));
vi.mock('../i18n.js', () => ({
  t: (key) => key,
  hasKey: () => true,
  onLocaleChange: () => {},
}));
vi.mock('../confirm.js', () => ({ confirmDialog: vi.fn(async () => true) }));
vi.mock('../toast.js', () => ({ addToast: vi.fn() }));
vi.mock('../task-center.js', () => ({
  subscribeTaskEvents: () => () => {},
  subscribeTaskStreamStatus: () => () => {},
  fetchTask: vi.fn(),
}));
vi.mock('../notification-center.js', () => ({ registerNotification: () => {} }));
vi.mock('../transcription-status.js', () => ({ transcriptionFailureNotice: () => null }));

function resetState() {
  state.currentProjectDir = 'test-proj';
  state.config = { output_dir: 'output' };
  state.videos = [];
  state.episodes = [];
  state.availableDays = [];
  state.availablePlans = [];
  state.currentDay = 'day1';
  state.selectionMode = false;
  state.selectedFiles = [];
}

describe('collectRunOptions — scope mapping', () => {
  beforeEach(() => {
    resetState();
    document.body.innerHTML = '<div id="tab-run"></div>';
    renderRun();
  });

  it('defaults to all_days when no plan selected', () => {
    const opts = collectRunOptions();
    expect(opts.all_days).toBe(true);
    expect(opts.scope_kind).toBe('all_days');
    expect(opts.episode_id).toBeUndefined();
  });

  it('maps a named plan to episode scope', async () => {
    // Inject an option as if loaded from API
    const sel = document.getElementById('run-plan');
    const opt = document.createElement('option');
    opt.value = 'france-d1';
    sel.appendChild(opt);
    sel.value = 'france-d1';
    const opts = collectRunOptions();
    expect(opts.episode_id).toBe('france-d1');
    expect(opts.scope_kind).toBe('episode');
    expect(opts.scope_id).toBe('france-d1');
    expect(opts.all_days).toBeUndefined();
  });

  it('maps sidebar selection to selection scope', () => {
    state.selectionMode = true;
    state.selectedFiles = ['/path/to/vid.mp4'];
    const opts = collectRunOptions();
    expect(opts.scope_kind).toBe('selection');
    expect(opts.files).toEqual(['/path/to/vid.mp4']);
    expect(opts.episode_id).toBeUndefined();
  });
});
```

- [ ] **Step 5: Run focused scope tests**

```bash
npx vitest run clio/ui/static/src/__tests__/runner-scope.test.js
```

Expected: all pass.

- [ ] **Step 6: Run full suite**

```bash
npm test
```

Expected: 1082+ passed, 0 failed.

- [ ] **Step 7: Run typecheck**

```bash
npm run typecheck
```

Expected: no errors.

- [ ] **Step 8: Commit**

```bash
git add clio/ui/static/src/runner.js clio/ui/static/src/runner-episode-editor.js \
  clio/ui/static/src/__tests__/runner-scope.test.js \
  clio/ui/static/src/__tests__/runner-runtime.test.js \
  clio/ui/static/src/__tests__/runner-review-p3.test.js \
  clio/ui/static/src/__tests__/runner-stages.test.js
git commit -m "feat(ui): replace capture-day scope card with plan-centric selector and inline editor"
```

---

## Self-Review

**Spec coverage:**

| Spec requirement | Task |
|---|---|
| Single plan dropdown replaces day+episode controls | Task 3 |
| + New / ✎ Edit / 🗑 Delete buttons | Task 3 |
| Inline editor with name + video checklist | Task 3 step 7 |
| ID auto-generate from name | Task 2, Task 3 step 7 |
| PUT /api/episodes on save | Task 2 (`savePlan`) |
| "所有视频" option replaces all_days checkbox | Task 3 step 2 |
| Sidebar selection mode still works | Task 4 `collectRunOptions` |
| Scope → backend mapping table | Task 4 step 1 |
| session persists planId not day | Task 4 step 2 |
| `nameToId` / `uniqueId` helpers | Task 2 |
| i18n keys zh-CN + en | Task 1 |
| CSS styles | Task 1 |
| Unit: scope card renders | Task 5 step 4 |
| Unit: plan CRUD | Task 2 step 4, Task 5 |
| Regression: existing tests pass | Task 5 steps 1–3 |

**Placeholder scan:** No TBDs found.

**Type consistency:** `savePlan` / `deletePlan` / `renderPlanEditorHtml` signatures consistent across Task 2 and Task 3 usages. `collectRunOptions` return shape consistent with backend mapping table.

**Ambiguity resolved:** When `planId` is empty string the UI sends `all_days=true`. When sidebar selection mode is active and no plan is selected, `scope_kind=selection` wins over `all_days`.
