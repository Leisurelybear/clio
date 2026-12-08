/** Prefill the editable final-subtitle field for plan segment editing. */

import { apiWithMeta } from './api.js';
import { state, setArtifactVersion } from './state.js';
import { t } from './i18n.js';
import { findPlanVideo } from './plan-video.js';

/**
 * Prefill a segment's subtitle textarea with the saved plan subtitle, or fall
 * back to the video's voiceover text. The fallback is dispatched as an input
 * event so it is written into the plan (and marks it dirty) like a user edit.
 * Segments the user explicitly cleared (`subtitle_cleared`) are left empty.
 * @param {HTMLElement} li
 * @param {object} seg
 */
export function prefillPlanSegmentSubtitle(li, seg) {
  const subEl = li.querySelector('[data-k="subtitle"]');
  if (!subEl) return;
  const planText = typeof seg.subtitle === 'string' ? seg.subtitle.trim() : '';
  if (planText) {
    subEl.value = planText;
    subEl.placeholder = '';
    return;
  }
  if (seg.subtitle_cleared) { subEl.placeholder = ''; return; }
  const v = findPlanVideo(state.videos, seg.index);
  if (!v) { subEl.placeholder = t('plan.subtitle.no_video'); return; }
  if (!v.script_json) { subEl.placeholder = t('plan.subtitle.no_script'); return; }
  apiWithMeta('GET', `/api/voiceover?file=${encodeURIComponent(v.script_json)}`)
    .then(({ data, version }) => {
      setArtifactVersion('voiceover', v.script_json, version);
      const text = typeof data?.voiceover === 'string' ? data.voiceover : '';
      if (subEl.value === '' && text) {
        subEl.value = text;
        subEl.placeholder = '';
        subEl.dispatchEvent?.(new Event('input', { bubbles: true }));
      } else if (!text) {
        subEl.placeholder = t('plan.subtitle.none');
      }
    })
    .catch(() => { subEl.placeholder = t('plan.subtitle.load_failed'); });
}
