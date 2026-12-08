import { describe, it, expect } from 'vitest';
import { nameToId, uniqueId, renderPlanEditorHtml, bindPlanEditorToolbar, bindPlanEditorSelection } from '../runner-episode-editor.js';

import { vi, beforeEach, afterEach } from 'vitest';

vi.mock('../api.js', () => ({
  api: vi.fn(() => Promise.resolve({})),
  icon: vi.fn(() => ''),
}));
vi.mock('../confirm.js', () => ({
  confirmDialog: vi.fn(async () => true),
  alertDialog: vi.fn(async () => undefined),
  promptDialog: vi.fn(async () => ''),
}));
vi.mock('../task-center.js', () => ({
  subscribeTaskEvents: vi.fn(() => () => {}),
  subscribeTaskStreamStatus: vi.fn(listener => { listener('connected'); return () => {}; }),
  fetchTask: vi.fn(() => Promise.resolve(null)),
}));
vi.mock('../notification-center.js', () => ({
  registerNotification: vi.fn(() => Promise.resolve(null)),
}));
vi.mock('../toast.js', () => ({ addToast: vi.fn() }));
vi.mock('../transcription-status.js', () => ({ transcriptionFailureNotice: () => null }));
vi.mock('../sidebar.js', () => ({
  loadVideos: vi.fn(async () => {}),
  loadPlans: vi.fn(async () => {}),
  renderVideoList: vi.fn(),
  saveProject: vi.fn(async () => {}),
  selectPlan: vi.fn(),
  setSource: vi.fn(async () => {}),
  selectVideo: vi.fn(async () => {}),
}));

import { state } from '../state.js';
import { collectRunOptions, renderRun } from '../runner.js';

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

describe('renderPlanEditorHtml — video summaries', () => {
  it('shows each video title next to its name, escaped', () => {
    const html = renderPlanEditorHtml('new', null, [
      { file: 'A.MP4', display: 'A.MP4', title: 'Eiffel <Tower> at dusk' },
      { file: 'B.MP4', display: 'B.MP4', title: '' },
    ]);
    const root = document.createElement('div');
    root.innerHTML = html;
    const rows = root.querySelectorAll('.run-plan-video-list label');
    expect(rows).toHaveLength(2);
    expect(rows[0].querySelector('.run-plan-video-title')?.textContent).toBe('Eiffel <Tower> at dusk');
    expect(rows[0].querySelector('.run-plan-video-title script, .run-plan-video-title tower')).toBeNull();
    expect(rows[1].querySelector('.run-plan-video-title')).toBeNull();
  });
});

describe('bindPlanEditorToolbar', () => {
  function mount(members = []) {
    const root = document.createElement('div');
    root.innerHTML = renderPlanEditorHtml('edit', { id: 'p', name: 'P', members }, [
      { file: '001_A.MP4', display: 'A.MP4', index: '001', title: 'Eiffel tower', analyzed: true },
      { file: '002_B.MP4', display: 'B.MP4', index: '002', title: 'Louvre', analyzed: false },
      { file: '003_C.MP4', display: 'C.MP4', index: '003', title: 'Seine cruise', analyzed: true },
    ]);
    document.body.appendChild(root);
    bindPlanEditorToolbar(root);
    return root;
  }
  const checked = root => [...root.querySelectorAll('.run-plan-video-cb:checked')].map(cb => cb.value);
  const count = root => root.querySelector('#run-plan-count').textContent;
  const click = (root, kind) => root.querySelector(`[data-bulk="${kind}"]`).click();

  it('renders badges and marks pre-selected rows', () => {
    const root = mount(['002_B.MP4']);
    expect(root.querySelectorAll('.run-plan-badge.done')).toHaveLength(2);
    expect(root.querySelectorAll('.run-plan-video-row.checked')).toHaveLength(1);
    expect(count(root)).toContain('1');
    expect(count(root)).toContain('3');
  });

  it('select all / none / invert update checkboxes and count', () => {
    const root = mount(['001_A.MP4']);
    click(root, 'all');
    expect(checked(root)).toHaveLength(3);
    click(root, 'none');
    expect(checked(root)).toEqual([]);
    click(root, 'none');
    root.querySelector('[value="001_A.MP4"]').checked = true;
    click(root, 'invert');
    expect(checked(root)).toEqual(['002_B.MP4', '003_C.MP4']);
  });

  it('filters by summary and bulk actions only touch visible rows', () => {
    const root = mount();
    const filter = root.querySelector('#run-plan-filter');
    filter.value = 'louvre';
    filter.dispatchEvent(new Event('input'));
    const visible = [...root.querySelectorAll('.run-plan-video-row')].filter(r => !r.hidden);
    expect(visible).toHaveLength(1);
    click(root, 'all');
    expect(checked(root)).toEqual(['002_B.MP4']);
  });
});

describe('bindPlanEditorSelection', () => {
  let sel;
  function mount() {
    document.body.innerHTML = '';
    const root = document.createElement('div');
    root.innerHTML = renderPlanEditorHtml('new', null, ['001', '002', '003', '004'].map(i => (
      { file: `${i}_V.MP4`, display: `${i}.MP4`, index: i, title: `t${i}` }
    )));
    document.body.appendChild(root);
    const toolbar = bindPlanEditorToolbar(root);
    sel = bindPlanEditorSelection(root, { refresh: toolbar.refresh });
    return root;
  }
  const cb = (root, i) => root.querySelector(`[value="${i}_V.MP4"]`);
  const checked = root => [...root.querySelectorAll('.run-plan-video-cb:checked')].map(c => c.value);
  const shiftClick = (el) => el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true, shiftKey: true }));
  const mouse = (type, target, y) => target.dispatchEvent(new MouseEvent(type, { bubbles: true, cancelable: true, button: 0, clientX: 10, clientY: y }));

  afterEach(() => { sel?.destroy(); sel = null; });

  it('shift-click selects the range between anchor and target', () => {
    const root = mount();
    cb(root, '001').click();
    shiftClick(cb(root, '003'));
    expect(checked(root)).toEqual(['001_V.MP4', '002_V.MP4', '003_V.MP4']);
    expect(root.querySelector('#run-plan-count').textContent).toContain('3');
  });

  it('drag rectangle selects covered rows', () => {
    const root = mount();
    [...root.querySelectorAll('.run-plan-video-row')].forEach((row, i) => {
      row.getBoundingClientRect = () => ({ left: 0, top: i * 40, right: 200, bottom: i * 40 + 40, width: 200, height: 40 });
    });
    const list = root.querySelector('#run-plan-video-list');
    mouse('mousedown', list, 45);
    mouse('mousemove', window, 115);
    mouse('mouseup', window, 115);
    expect(checked(root)).toEqual(['002_V.MP4', '003_V.MP4']);
    expect(root.querySelectorAll('.run-plan-video-row.checked')).toHaveLength(2);
  });
});

async function settle() {
  await Promise.resolve();
  await Promise.resolve();
  await Promise.resolve();
}

function resetState() {
  state.currentEntity = 'run';
  state.currentProjectDir = 'test-proj';
  state.config = { output_dir: 'output' };
  state.videos = [];
  state.episodes = [];
  state.availableDays = [];
  state.availablePlans = [];
  state.currentDay = 'day1';
  state.selectionMode = false;
  state.selectedFiles = [];
  state.deps = null;
}

describe('collectRunOptions — scope mapping', () => {
  beforeEach(() => {
    localStorage.clear();
    resetState();
    document.body.innerHTML = '<div id="tab-run"></div><div id="run-state-container"></div>';
    // Custom mode keeps the Start button path simple; steps all enabled.
    localStorage.setItem('vlog_ui_run_steps:test-proj', JSON.stringify({ steps: {
      compress: true, transcribe: true, analyze: true, consistency: true,
      voiceover: true, plan: true, plan_voiceover: true, label: true,
    } }));
    renderRun();
  });

  it('defaults to all_days when no plan selected', async () => {
    await settle();
    expect(document.getElementById('run-plan').value).toBe('');
    const opts = collectRunOptions();
    expect(opts.all_days).toBe(true);
    expect(opts.scope_kind).toBe('all_days');
    expect(opts.day_label).toBe('day1');
    expect(opts.episode_id).toBeUndefined();
  });

  it('maps a named plan to episode scope', async () => {
    await settle();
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

  it('maps sidebar selection to selection scope', async () => {
    await settle();
    state.selectionMode = true;
    state.selectedFiles = ['/path/to/vid.mp4'];
    const opts = collectRunOptions();
    expect(opts.scope_kind).toBe('selection');
    expect(opts.files).toEqual(['/path/to/vid.mp4']);
    expect(opts.episode_id).toBeUndefined();
  });
});
