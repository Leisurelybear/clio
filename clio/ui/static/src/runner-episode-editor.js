import { api } from './api.js';
import { escapeHtml } from './utils.js';
import { t } from './i18n.js';
import { confirmDialog } from './confirm.js';
import { addToast } from './toast.js';
import { initVideoDragSelect } from './video-drag-select.js';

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

/**
 * Return the HTML for the inline plan editor card.
 *
 * @param {'new'|'edit'} mode
 * @param {{id:string,name:string,members:string[]}|null} episode  null for new
 * @param {{file:string,display:string,title?:string}[]} videos  all project videos
 */
export function renderPlanEditorHtml(mode, episode, videos) {
  const memberSet = new Set(episode?.members || []);
  const videoRows = videos.map(v => {
    const isChecked = memberSet.has(v.file) || memberSet.has(v.display);
    const titleHtml = v.title
      ? `<span class="run-plan-video-title" title="${escapeHtml(v.title)}">${escapeHtml(v.title)}</span>`
      : '';
    const indexHtml = v.index ? `<span class="run-plan-video-idx">[${escapeHtml(String(v.index))}]</span>` : '';
    const durHtml = (v.duration_sec != null && Number(v.duration_sec) >= 0)
      ? `<span class="run-plan-video-dur">${Math.round(Number(v.duration_sec))}s</span>`
      : '';
    const badgeHtml = v.analyzed
      ? `<span class="run-plan-badge done">${escapeHtml(t('run.plan_analyzed'))}</span>`
      : `<span class="run-plan-badge pending">${escapeHtml(t('run.plan_not_analyzed'))}</span>`;
    const search = `${v.index || ''} ${v.display || ''} ${v.file || ''} ${v.title || ''}`.toLowerCase();
    return `<label class="run-plan-video-row${isChecked ? ' checked' : ''}" data-search="${escapeHtml(search)}">
      <input type="checkbox" class="run-plan-video-cb" value="${escapeHtml(v.file)}"${isChecked ? ' checked' : ''}>
      ${v.thumbHtml || ''}
      <span class="run-plan-video-text">
        <span class="run-plan-video-head">${indexHtml}<span class="run-plan-video-name">${escapeHtml(v.display)}</span>${durHtml}${badgeHtml}</span>
        ${titleHtml}
      </span>
    </label>`;
  }).join('');
  const toolbarHtml = videos.length ? `
      <div class="run-plan-toolbar">
        <input type="search" id="run-plan-filter" class="run-plan-filter" placeholder="${escapeHtml(t('run.plan_filter_placeholder'))}">
        <span id="run-plan-count" class="run-plan-count"></span>
        <button type="button" class="btn-secondary run-plan-bulk" data-bulk="all">${escapeHtml(t('run.plan_select_all'))}</button>
        <button type="button" class="btn-secondary run-plan-bulk" data-bulk="none">${escapeHtml(t('run.plan_select_none'))}</button>
        <button type="button" class="btn-secondary run-plan-bulk" data-bulk="invert">${escapeHtml(t('run.plan_select_invert'))}</button>
      </div>` : '';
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
      ${toolbarHtml}
      <div class="run-plan-video-list" id="run-plan-video-list">${videoRows || `<p class="muted" style="padding:4px">${escapeHtml(t('run.plan_none_hint'))}</p>`}</div>
      <div class="run-plan-actions">
        <button type="button" id="btn-plan-cancel" class="btn-secondary">${escapeHtml(t('common.cancel'))}</button>
        <button type="button" id="btn-plan-save" class="btn-primary">${escapeHtml(t('run.plan_save'))}</button>
      </div>
    </div>`;
}

/**
 * Wire the plan editor toolbar: live count, search filter, bulk select.
 * Bulk actions only touch rows visible under the current filter.
 * Returns `refresh()` so other selection paths (drag, shift-range) can resync.
 *
 * @param {HTMLElement} root  element containing the rendered editor
 * @returns {{ refresh: () => void }}
 */
export function bindPlanEditorToolbar(root) {
  const rows = () => [...root.querySelectorAll('.run-plan-video-row')];
  const cbOf = row => row.querySelector('.run-plan-video-cb');
  const refresh = () => {
    const all = rows();
    let selected = 0;
    for (const row of all) {
      const on = !!cbOf(row)?.checked;
      row.classList.toggle('checked', on);
      if (on) selected++;
    }
    const countEl = root.querySelector('#run-plan-count');
    if (countEl) countEl.textContent = t('run.plan_selected_count', { selected, total: all.length });
  };
  root.querySelector('#run-plan-filter')?.addEventListener('input', (e) => {
    const q = String(e.target.value || '').trim().toLowerCase();
    for (const row of rows()) row.hidden = !!q && !(row.dataset.search || '').includes(q);
  });
  root.querySelectorAll('.run-plan-bulk').forEach(btn => {
    btn.addEventListener('click', () => {
      for (const row of rows()) {
        if (row.hidden) continue;
        const cb = cbOf(row);
        if (!cb) continue;
        cb.checked = btn.dataset.bulk === 'all' ? true : btn.dataset.bulk === 'none' ? false : !cb.checked;
      }
      refresh();
    });
  });
  root.addEventListener('change', (e) => {
    if (e.target?.classList?.contains('run-plan-video-cb')) refresh();
  });
  refresh();
  return { refresh };
}

/**
 * Wire shift-click range selection and rubber-band drag selection.
 * Both paths only act on rows visible under the current filter and call
 * `refresh()` afterwards so the count and row highlight stay in sync.
 *
 * @param {HTMLElement} root  element containing the rendered editor
 * @param {{ refresh?: () => void }} [options]
 * @returns {{ destroy: () => void }}
 */
export function bindPlanEditorSelection(root, { refresh = () => {} } = {}) {
  const visibleCbs = () => [...root.querySelectorAll('.run-plan-video-row')]
    .filter(row => !row.hidden)
    .map(row => row.querySelector('.run-plan-video-cb'))
    .filter(Boolean);
  let anchor = null;

  const onClick = (e) => {
    const cb = e.target;
    if (!cb?.classList?.contains('run-plan-video-cb')) return;
    const cbs = visibleCbs();
    const idx = cbs.indexOf(cb);
    if (e.shiftKey && anchor && cbs.includes(anchor) && idx >= 0) {
      const from = cbs.indexOf(anchor);
      const [lo, hi] = from < idx ? [from, idx] : [idx, from];
      for (let i = lo; i <= hi; i++) cbs[i].checked = cb.checked;
      refresh();
    }
    anchor = cb;
  };
  root.addEventListener('click', onClick);

  const list = root.querySelector('#run-plan-video-list');
  const drag = list ? initVideoDragSelect({
    list,
    enabled: () => true,
    selected: () => visibleCbs().filter(cb => cb.checked).map(cb => cb.value),
    commit: (files) => {
      const picked = new Set(files);
      for (const cb of visibleCbs()) cb.checked = picked.has(cb.value);
      refresh();
    },
    itemSelector: '.run-plan-video-row:not([hidden])',
    checkboxSelector: '.run-plan-video-cb',
    fileOf: cb => cb?.value || '',
  }) : null;

  return {
    destroy() {
      root.removeEventListener('click', onClick);
      drag?.destroy();
    },
  };
}

/**
 * PUT /api/episodes with the new catalog; call onSuccess on HTTP 200.
 *
 * @param {string} projectDir
 * @param {{id:string,name:string,members:string[]}[]} episodes  full updated list
 * @param {function({episodes:Array}):void} onSuccess
 */
export async function savePlan(projectDir, episodes, onSuccess) {
  try {
    // api() auto-appends project/project_dir query params from state.
    const response = await api('PUT', '/api/episodes', {
      version: 1,
      episodes,
    });
    addToast(t('run.plan_saved'), 'success', undefined, { persist: false });
    onSuccess(response);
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
