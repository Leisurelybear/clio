import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('../api.js', () => ({
  api: vi.fn(() => Promise.resolve({})),
  icon: vi.fn(() => ''),
}));

vi.mock('../confirm.js', () => ({
  confirmDialog: vi.fn(async () => true),
  alertDialog: vi.fn(async () => undefined),
  promptDialog: vi.fn(async () => ''),
}));

vi.mock('../sidebar.js', () => ({
  loadVideos: vi.fn(() => Promise.resolve()),
  loadPlans: vi.fn(() => Promise.resolve()),
  renderVideoList: vi.fn(),
  saveProject: vi.fn(() => Promise.resolve()),
  selectPlan: vi.fn(() => Promise.resolve()),
  selectTasks: vi.fn(() => Promise.resolve()),
  selectConfig: vi.fn(() => Promise.resolve()),
  setSource: vi.fn(() => Promise.resolve()),
  selectVideo: vi.fn(() => Promise.resolve()),
}));

vi.mock('../task-center.js', () => ({
  subscribeTaskEvents: vi.fn(() => () => {}),
  subscribeTaskStreamStatus: vi.fn(listener => { listener('connected'); return () => {}; }),
  fetchTask: vi.fn(() => Promise.resolve(null)),
}));

vi.mock('../notification-center.js', () => ({
  registerNotification: vi.fn(() => Promise.resolve(null)),
}));

import en from '../../locales/en.json';
import zhCN from '../../locales/zh-CN.json';
import { api } from '../api.js';
import { applyLocale, t } from '../i18n.js';
import {
  _handleRunStatus,
  _taskToRunStatus,
  collectRunOptions,
  phaseLabel,
  renderRun,
} from '../runner.js';
import { formatNumber } from '../runner-preview.js';
import { state } from '../state.js';

const PHASE_KEYS = [
  'compress',
  'transcribe',
  'analyze',
  'consistency',
  'voiceover',
  'plan',
  'plan_voiceover',
  'label',
];

async function settle() {
  await Promise.resolve();
  await Promise.resolve();
  await Promise.resolve();
}

beforeEach(() => {
  vi.useFakeTimers();
  localStorage.clear();
  document.body.innerHTML = '<div id="tab-run"></div><div id="run-state-container"></div>';
  state.currentEntity = 'run';
  state.currentProjectDir = 'G:/review/p3';
  state.currentDay = 'day1';
  state.availableDays = ['day1', 'day2', 'dayA', 'dayB'];
  state.episodes = [];
  state.selectionMode = false;
  state.selectedFiles = [];
  state.deps = null;
  state.config = { plan: { use_transcripts: true } };
  vi.mocked(api).mockClear();
  vi.mocked(api).mockImplementation(() => Promise.resolve({}));
});

afterEach(() => {
  applyLocale('zh-CN');
  vi.useRealTimers();
});

describe('run plan selection triggers preview (R-35)', () => {
  it('sends a preview request when the plan selection changes', async () => {
    renderRun();
    await settle();
    vi.mocked(api).mockClear();

    const plan = document.getElementById('run-plan');
    const opt = document.createElement('option');
    opt.value = 'france-d1';
    plan.appendChild(opt);
    plan.value = 'france-d1';
    plan.dispatchEvent(new Event('change', { bubbles: true }));

    // refreshRunPreview fires immediately (no debounce)
    await settle();
    const previewCalls = vi.mocked(api).mock.calls.filter(call => call[1] === '/api/run/preview');
    expect(previewCalls.length).toBeGreaterThan(0);
    // body should contain episode scope fields
    const lastBody = previewCalls[previewCalls.length - 1][2];
    expect(lastBody).toMatchObject({ episode_id: 'france-d1', scope_kind: 'episode' });
  });
});

describe('plan scope → collectRunOptions mapping', () => {
  it('maps a named plan to episode scope', async () => {
    vi.mocked(api).mockImplementation(async (_method, url) => {
      if (url === '/api/episodes') {
        return { episodes: [{ id: 'ep3', name: 'Episode 3', members: ['clip.mp4'] }] };
      }
      return { preview: {} };
    });
    renderRun();
    await vi.waitFor(() =>
      expect([...document.querySelectorAll('#run-plan option')].some(o => o.value === 'ep3')).toBe(true)
    );
    document.getElementById('run-plan').value = 'ep3';
    expect(collectRunOptions()).toMatchObject({ episode_id: 'ep3', scope_kind: 'episode', scope_id: 'ep3' });
  });

  it('maps empty plan selection to all_days scope', () => {
    renderRun();
    expect(document.getElementById('run-plan').value).toBe('');
    expect(collectRunOptions()).toMatchObject({ all_days: true, scope_kind: 'all_days' });
  });
});

describe('project-scoped run session storage (R-36)', () => {
  it('keeps two projects independent', async () => {
    // Project A selects a plan
    state.currentProjectDir = 'G:/review/project-A';
    renderRun();
    await settle();
    const planA = document.getElementById('run-plan');
    const optA = document.createElement('option');
    optA.value = 'france-d1';
    planA.appendChild(optA);
    planA.value = 'france-d1';
    planA.dispatchEvent(new Event('change', { bubbles: true }));

    // Project B: fresh render, plan defaults to '' (所有视频)
    state.currentProjectDir = 'G:/review/project-B';
    renderRun();
    expect(document.getElementById('run-plan').value).toBe('');

    // Session for project A still has planId france-d1
    state.currentProjectDir = 'G:/review/project-A';
    renderRun();
    const sessionA = JSON.parse(localStorage.getItem('vlog_ui_run_session:G:/review/project-A') || 'null');
    expect(sessionA?.planId).toBe('france-d1');

    // Session for project B has empty planId
    state.currentProjectDir = 'G:/review/project-B';
    renderRun();
    const sessionB = JSON.parse(localStorage.getItem('vlog_ui_run_session:G:/review/project-B') || 'null');
    expect(sessionB?.planId ?? '').toBe('');
  });
});

describe('run copy localization (R-38)', () => {
  it('ships phase labels in both catalogs and shows them in the active locale', () => {
    for (const key of PHASE_KEYS) {
      expect(zhCN[`run.phase.${key}`], key).toBeTruthy();
      expect(en[`run.phase.${key}`], key).toBeTruthy();
    }

    applyLocale('zh-CN');
    expect(phaseLabel('compress')).toBe(zhCN['run.phase.compress']);
    applyLocale('en');
    expect(phaseLabel('compress')).toBe(en['run.phase.compress']);
  });

  it('formats preview numbers with the active UI locale', () => {
    const spy = vi.spyOn(Number.prototype, 'toLocaleString');
    try {
      applyLocale('zh-CN');
      expect(formatNumber(1234567)).toBe('1,234,567');
      expect(spy).toHaveBeenCalledWith('zh-CN');

      spy.mockClear();
      applyLocale('en');
      expect(formatNumber(1234567)).toBe('1,234,567');
      expect(spy).toHaveBeenCalledWith('en-US');
    } finally {
      spy.mockRestore();
    }
  });
});

describe('backend ETA read-back (R-39)', () => {
  it('renders eta_sec from the task record in the current locale', async () => {
    applyLocale('zh-CN');
    document.body.innerHTML = '<div id="run-progress"></div><div id="run-state-container"></div>';
    const status = _taskToRunStatus({
      status: 'running',
      current: 2,
      total: 4,
      progress_pct: 50,
      phase: 'compress',
      message: 'working',
      eta_sec: 42,
    });
    expect(status.eta_sec).toBe(42);
    await _handleRunStatus(status);
    expect(document.getElementById('run-progress').textContent).toContain(t('run.eta', { sec: 42 }));
  });
});
