import { beforeEach, describe, expect, it, vi } from 'vitest';

const hooks = vi.hoisted(() => ({ listener: null }));

vi.mock('../api.js', () => ({ api: vi.fn(), icon: vi.fn(() => '') }));
vi.mock('../toast.js', () => ({ addToast: vi.fn() }));
vi.mock('../notification-center.js', () => ({ registerNotification: vi.fn(() => Promise.resolve(null)) }));
vi.mock('../confirm.js', () => ({
  confirmDialog: vi.fn(async () => true),
  alertDialog: vi.fn(async () => undefined),
  promptDialog: vi.fn(async () => ''),
}));
vi.mock('../sidebar.js', () => ({
  loadVideos: vi.fn(async () => {}),
  loadPlans: vi.fn(async () => {}),
  renderVideoList: vi.fn(),
  saveProject: vi.fn(async () => {}),
  selectPlan: vi.fn(),
  setSource: vi.fn(async () => {}),
  selectVideo: vi.fn(async () => {}),
}));
vi.mock('../task-center.js', () => ({
  subscribeTaskEvents: listener => { hooks.listener = listener; return () => {}; },
  subscribeTaskStreamStatus: listener => { listener('connected'); return () => {}; },
  fetchTask: async () => null,
}));

import { api } from '../api.js';
import { addToast } from '../toast.js';
import { loadPlans, loadVideos } from '../sidebar.js';
import { state } from '../state.js';
import { renderRun, startRun, _handleRunStatus } from '../runner.js';

let caseId = 0;
let project;

async function reset() {
  document.body.innerHTML = '<div id="tab-run"></div><span id="status"></span>';
  await _handleRunStatus({ status: 'idle' });
  vi.clearAllMocks();
  localStorage.clear();
  project = `runtime-${++caseId}`;
  // Custom mode keeps the Start button enabled without a fully staged preview.
  localStorage.setItem(`vlog_ui_run_steps:${project}`, JSON.stringify({ steps: {
    compress: true, transcribe: true, analyze: true, consistency: true,
    voiceover: true, plan: true, plan_voiceover: true, label: true,
  } }));
  localStorage.setItem(`vlog_ui_run_session:${project}`, JSON.stringify({
    project, custom: true, skipped: [], day: 'day1', all_days: false,
  }));
  state.currentEntity = 'run';
  state.currentProjectDir = project;
  state.currentDay = 'day1';
  state.selectionMode = true;
  state.selectedFiles = ['A.mp4'];
  state.deps = null;
  state.config = { output_dir: 'out' };
  api.mockImplementation(async (method, url) => {
    if (url === '/api/run/preview') return { preview: {} };
    if (url === '/api/run/start') return { ok: true, task_id: `task-${caseId}` };
    if (url.startsWith('/api/tasks?')) return { tasks: [] };
    if (url.includes('/cancel')) return { message: 'cancel requested' };
    return {};
  });
}

async function render() {
  renderRun();
  await vi.waitFor(() => expect(document.getElementById('btn-run-start').disabled).toBe(false));
}

describe('runner run-phase lifecycle', () => {
  beforeEach(reset);

  it('R-29: a preview refresh cannot re-enable Start while a start request is pending', async () => {
    let resolveStart;
    api.mockImplementation(async (method, url) => {
      if (url === '/api/run/preview') return { preview: {} };
      if (url === '/api/run/start') return new Promise(resolve => { resolveStart = resolve; });
      if (url.startsWith('/api/tasks?')) return { tasks: [] };
      return {};
    });
    await render();
    const btn = document.getElementById('btn-run-start');
    const pending = btn.onclick();
    await vi.waitFor(() => expect(resolveStart).toBeTypeOf('function'));
    expect(btn.disabled).toBe(true);
    expect(btn.textContent).toContain('启动中');

    // A preview refresh must not reset disabled based on its own result.
    const planSel = document.getElementById('run-plan');
    // Add a fake option so setting its value registers as a valid change
    const opt = document.createElement('option');
    opt.value = 'fake-plan';
    planSel.appendChild(opt);
    planSel.value = 'fake-plan';
    planSel.dispatchEvent(new Event('change'));
    await vi.waitFor(() => expect(api.mock.calls.filter(([, url]) => url === '/api/run/preview').length).toBeGreaterThan(1));
    expect(btn.disabled).toBe(true);
    expect(btn.textContent).toContain('启动中');

    resolveStart({ ok: true, task_id: 'in-flight' });
    await pending;
    expect(btn.disabled).toBe(true);
    expect(btn.textContent).toContain('运行中');
  });

  it('R-29: a project-busy 409 syncs the running task instead of reporting a failed start', async () => {
    let startCalls = 0;
    api.mockImplementation(async (method, url) => {
      if (url === '/api/run/preview') return { preview: {} };
      if (url === '/api/run/start') {
        startCalls += 1;
        if (startCalls === 1) {
          throw Object.assign(new Error('HTTP 409: busy'), {
            status: 409,
            body: { ok: false, error: '该项目已有任务正在运行' },
          });
        }
        return { ok: true, task_id: 'second' };
      }
      if (url.startsWith('/api/tasks?kind=pipeline')) return { tasks: [{
        id: 'first', kind: 'pipeline', status: 'running', project_id: project,
        current: 1, total: 3, phase: 'analyze', input_summary: { steps: ['analyze'] },
      }] };
      if (url.startsWith('/api/tasks?')) return { tasks: [] };
      return {};
    });
    await render();
    const btn = document.getElementById('btn-run-start');
    await btn.onclick();

    expect(api.mock.calls.filter(([, url]) => url === '/api/run/start')).toHaveLength(1);
    expect(api.mock.calls.some(([, url]) => url.startsWith('/api/tasks?kind=pipeline'))).toBe(true);
    expect(btn.disabled).toBe(true);
    expect(btn.textContent).toContain('运行中');
    expect(addToast.mock.calls.some(([message]) => String(message).includes('启动失败'))).toBe(false);
  });

  it('R-30: a terminal snapshot renders results without a toast or data reload', async () => {
    api.mockImplementation(async (method, url) => {
      if (url.startsWith('/api/tasks?kind=pipeline')) return { tasks: [{
        id: 'finished', kind: 'pipeline', status: 'succeeded', project_id: project,
        input_summary: { steps: ['analyze'], day_label: 'day1' },
        result_summary: { steps: [{ name: 'analyze', processed: 1 }] },
      }] };
      if (url.startsWith('/api/tasks?')) return { tasks: [] };
      if (url === '/api/run/preview') return { preview: {} };
      return {};
    });
    renderRun();
    await vi.waitFor(() => expect(document.getElementById('run-completion-actions').textContent).toContain('AI 分析'));

    expect(addToast.mock.calls.some(([message]) => String(message).includes('流水线完成'))).toBe(false);
    expect(loadPlans).not.toHaveBeenCalled();
    expect(loadVideos).not.toHaveBeenCalled();
  });

  it('R-31: the stale warning appears after 60s without events and clears on the next event', async () => {
    vi.useFakeTimers();
    try {
      document.body.innerHTML = '<div id="run-progress"></div><div id="run-state-container"></div><span id="status"></span>';
      await _handleRunStatus({
        status: 'running', running: true, current: 1, total: 3,
        message: 'working', phase: 'analyze', task_id: 'stale-task', project_id: project,
      });
      expect(document.getElementById('stale-warn').style.display).toBe('none');

      vi.advanceTimersByTime(61_000);
      expect(document.getElementById('stale-warn').style.display).toBe('');
      expect(addToast.mock.calls.some(([message]) => String(message).includes('进度长时间未更新'))).toBe(true);

      await _handleRunStatus({
        status: 'running', running: true, current: 2, total: 3,
        message: 'still working', phase: 'analyze', task_id: 'stale-task', project_id: project,
      });
      expect(document.getElementById('stale-warn').style.display).toBe('none');
    } finally {
      vi.useRealTimers();
      await _handleRunStatus({ status: 'idle' });
    }
  });

  it('R-32: progress events do not re-enable Cancel while cancellation is pending', async () => {
    await render();
    const btn = document.getElementById('btn-run-start');
    await btn.onclick();
    const cancelBtn = document.getElementById('btn-run-cancel');
    expect(cancelBtn.disabled).toBe(false);

    cancelBtn.click();
    await vi.waitFor(() => expect(cancelBtn.disabled).toBe(true));
    expect(cancelBtn.innerHTML).toContain('正在取消');

    await _handleRunStatus({
      status: 'running', running: true, current: 2, total: 3,
      message: 'late progress', phase: 'analyze',
    });
    expect(cancelBtn.disabled).toBe(true);
    expect(btn.disabled).toBe(true);
  });
});
