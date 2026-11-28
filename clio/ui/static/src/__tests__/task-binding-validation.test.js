import { beforeEach, describe, expect, it } from 'vitest';

import { applyLocale } from '../i18n.js';
import { attachTaskBindingHandlers, renderTaskBinding } from '../editor-task-binding.js';
import { state } from '../state.js';

const PROVIDERS = {
  gemini: { type: 'gemini', models: ['gemini-2.5-flash'] },
};

function mount(cfg, defaults = {}) {
  const pane = document.createElement('div');
  pane.innerHTML = renderTaskBinding(cfg.ai?.tasks || {}, PROVIDERS, {}, {
    tasksField: 'tasks',
    defaults,
  });
  document.body.innerHTML = '<span id="status"></span>';
  document.body.appendChild(pane);
  state.dirty = false;
  attachTaskBindingHandlers(pane, cfg, { tasksField: 'tasks', defaults }, () => {});
  return pane;
}

describe('task binding validation', () => {
  beforeEach(() => applyLocale('en'));

  it('unchecking follow copies a valid video analysis binding', () => {
    const cfg = { ai: { tasks: { video_analyze: { provider: 'gemini', model: 'gemini-2.5-flash' } } } };
    const pane = mount(cfg);
    const cb = pane.querySelector('.refine-follow-check');
    expect(cb.checked).toBe(true);

    cb.checked = false;
    cb.dispatchEvent(new Event('change'));

    expect(cb.checked).toBe(false);
    expect(cfg.ai.tasks.refine_text).toEqual({ provider: 'gemini', model: 'gemini-2.5-flash' });
    expect(state.dirty).toBe(true);
  });

  it('blocks unchecking follow when no valid binding is available', () => {
    const cfg = { ai: { tasks: {} } };
    const pane = mount(cfg);
    const cb = pane.querySelector('.refine-follow-check');

    cb.checked = false;
    cb.dispatchEvent(new Event('change'));

    expect(cb.checked).toBe(true);
    expect(cfg.ai.tasks.refine_text).toBeUndefined();
    expect(document.getElementById('status').textContent).toContain('valid video analysis provider');
  });

  it('never persists an empty provider or model selector', () => {
    const cfg = { ai: { tasks: { voiceover: { provider: 'gemini', model: 'gemini-2.5-flash' } } } };
    const pane = mount(cfg);

    const providerSelect = pane.querySelector('.task-provider-select[data-task="voiceover"]');
    providerSelect.value = '';
    providerSelect.dispatchEvent(new Event('change'));
    expect(cfg.ai.tasks.voiceover).toBeUndefined();

    cfg.ai.tasks.voiceover = { provider: 'gemini', model: 'gemini-2.5-flash' };
    const modelSelect = pane.querySelector('.task-model-select[data-task="voiceover"]');
    modelSelect.value = '';
    modelSelect.dispatchEvent(new Event('change'));
    expect(cfg.ai.tasks.voiceover.model).toBeUndefined();
  });
});
