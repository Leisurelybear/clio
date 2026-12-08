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
    const checked = memberSet.has(v.file) || memberSet.has(v.display)
      ? ' checked' : '';
    const titleHtml = v.title
      ? `<span class="run-plan-video-title" title="${escapeHtml(v.title)}">${escapeHtml(v.title)}</span>`
      : '';
    return `<label>
      <input type="checkbox" class="run-plan-video-cb" value="${escapeHtml(v.file)}"${checked}>
      <span class="run-plan-video-text">
        <span class="run-plan-video-name">${escapeHtml(v.display)}</span>
        ${titleHtml}
      </span>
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
