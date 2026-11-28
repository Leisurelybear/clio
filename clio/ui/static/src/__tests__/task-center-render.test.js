import { beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('../api.js', () => ({ api: vi.fn() }));
vi.mock('../toast.js', () => ({ addToast: vi.fn() }));

import { api } from '../api.js';
import { state } from '../state.js';
import { renderTasks, subscribeTaskEvents, _waitForTaskStream } from '../task-center.js';

const sources = [];

class FakeEventSource {
  constructor(url) {
    this.url = url;
    sources.push(this);
  }
  close() {}
}

beforeEach(() => {
  globalThis.EventSource = FakeEventSource;
  api.mockReset();
  state.tasks = [];
  state.taskFilters = { status: 'all', kind: 'all', project: 'all' };
  state.selectedTaskId = null;
  state.taskDetail = null;
  state.taskLatestSeq = 0;
  state.currentEntity = 'tasks';
  document.body.innerHTML = '<div id="tab-tasks"></div><span id="status"></span>';
  api.mockImplementation(async (method, url) => {
    if (url.startsWith('/api/tasks?')) return { tasks: [], latest_seq: 0 };
    return {};
  });
});

describe('task center stream and render lifecycle', () => {
  it('R-33: primes the stream cursor from the task snapshot before subscribing', async () => {
    api.mockImplementation(async (method, url) => {
      if (url.startsWith('/api/tasks?')) return {
        tasks: [{ id: 'a', status: 'running', kind: 'pipeline' }],
        latest_seq: 42,
      };
      return {};
    });

    renderTasks();
    await _waitForTaskStream();

    expect(sources.length).toBeGreaterThan(0);
    expect(sources.at(-1).url).toBe('/api/tasks/stream?after=42');
  });

  it('R-34: coalesces a burst of events into one render and keeps unchanged row nodes', async () => {
    const frames = [];
    vi.stubGlobal('requestAnimationFrame', vi.fn(callback => {
      frames.push(callback);
      return frames.length;
    }));
    try {
      const stop = subscribeTaskEvents(() => {});
      await _waitForTaskStream();
      state.tasks = [
        { id: 'a', status: 'running', kind: 'pipeline', title: 'A' },
        { id: 'b', status: 'running', kind: 'rerun', title: 'B' },
      ];
      renderTasks();
      const list = document.querySelector('.task-list');
      const rowA = list.querySelector('[data-task-id="a"]');
      const rowB = list.querySelector('[data-task-id="b"]');
      expect(rowA).toBeTruthy();
      expect(rowB).toBeTruthy();

      frames.length = 0;
      for (let i = 1; i <= 50; i += 1) {
        sources.at(-1).onmessage({
          data: JSON.stringify({
            seq: 100 + i,
            task: { id: 'b', status: 'running', kind: 'rerun', title: 'B', progress_pct: i },
            event: { seq: 100 + i },
          }),
        });
      }

      expect(frames).toHaveLength(1);
      frames[0](0);

      expect(list.querySelector('[data-task-id="a"]')).toBe(rowA);
      expect(list.querySelector('[data-task-id="b"]')).toBe(rowB);
      expect(rowA.textContent).toContain('A');
      expect(rowB.textContent).toContain('50%');
      stop();
    } finally {
      vi.unstubAllGlobals();
    }
  });
});
