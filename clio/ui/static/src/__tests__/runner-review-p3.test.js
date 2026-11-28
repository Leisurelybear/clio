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

describe('run day input debounce (R-35)', () => {
  it('sends one preview request for five rapid characters', async () => {
    renderRun();
    await settle();
    vi.mocked(api).mockClear();

    const day = document.getElementById('run-day');
    for (const ch of ['2', '0', '2', '6', '-']) {
      day.value += ch;
      day.dispatchEvent(new Event('input', { bubbles: true }));
    }
    expect(vi.mocked(api)).not.toHaveBeenCalled();

    await vi.advanceTimersByTimeAsync(299);
    expect(vi.mocked(api)).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(1);
    const previewCalls = vi.mocked(api).mock.calls.filter(call => call[1] === '/api/run/preview');
    expect(previewCalls).toHaveLength(1);
  });
});

describe('project-scoped run session storage (R-36)', () => {
  it('keeps two projects independent', () => {
    state.currentProjectDir = 'G:/review/project-A';
    renderRun();
    const dayA = document.getElementById('run-day');
    dayA.value = 'dayA';
    dayA.dispatchEvent(new Event('input', { bubbles: true }));

    state.currentProjectDir = 'G:/review/project-B';
    renderRun();
    const dayB = document.getElementById('run-day');
    expect(dayB.value).toBe('day1');
    dayB.value = 'dayB';
    dayB.dispatchEvent(new Event('input', { bubbles: true }));

    state.currentProjectDir = 'G:/review/project-A';
    renderRun();
    expect(document.getElementById('run-day').value).toBe('dayA');

    state.currentProjectDir = 'G:/review/project-B';
    renderRun();
    expect(document.getElementById('run-day').value).toBe('dayB');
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
