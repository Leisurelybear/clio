import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('../api.js', async () => {
  const actual = await vi.importActual('../api.js');
  return { ...actual, api: vi.fn() };
});

vi.mock('../plan-subtitle.js', () => ({
  renderPlanSubtitleFromState: vi.fn(),
}));

describe('subtitle style save (C-09)', () => {
  let api;

  beforeEach(async () => {
    vi.resetModules();
    vi.clearAllMocks();
    document.body.innerHTML = '<div id="subtitle-settings-wrap"></div><span id="status"></span>';
    const { seedCatalogs } = await import('./catalogs.js');
    seedCatalogs();
    ({ api } = await import('../api.js'));
    api.mockResolvedValue({ ok: true });
    const { state } = await import('../state.js');
    state.currentEntity = 'plan';
    // Last value read from the server.
    state.configProjectBaseline = {
      plan: { target_duration_sec: 60 },
      preview: { subtitles: { font_size: 20, mode: 'auto' } },
    };
    // Settings page has unsaved edits that must not be persisted by a
    // subtitle-style change.
    state.configProject = {
      plan: { target_duration_sec: 99 },
      preview: { subtitles: { font_size: 20, mode: 'auto' } },
      ui: { unsaved_setting: true },
    };
  });

  afterEach(() => {
    document.body.replaceChildren();
  });

  it('writes only the server baseline plus subtitle updates', async () => {
    const { renderPlanSubtitleSettings } = await import('../viewer-preview-support.js');
    renderPlanSubtitleSettings();
    const input = document.querySelector('[data-subtle="font_size"]');
    expect(input).not.toBeNull();
    input.value = '30';
    input.dispatchEvent(new Event('change'));

    await vi.waitFor(() => {
      expect(api).toHaveBeenCalledWith('PUT', '/api/config/project', expect.anything());
    });
    const call = api.mock.calls.find(c => c[0] === 'PUT' && c[1] === '/api/config/project');
    const body = call[2];
    expect(body.preview.subtitles.font_size).toBe(30);
    expect(body.plan.target_duration_sec).toBe(60);
    expect(body.ui).toBeUndefined();
  });

  it('keeps the next write based on the updated server baseline', async () => {
    const { renderPlanSubtitleSettings } = await import('../viewer-preview-support.js');
    renderPlanSubtitleSettings();
    const mode = document.querySelector('[data-subtle="mode"]');
    mode.value = 'scroll';
    mode.dispatchEvent(new Event('change'));

    await vi.waitFor(() => {
      expect(api).toHaveBeenCalledWith('PUT', '/api/config/project', expect.anything());
    });
    const firstBody = api.mock.calls.find(c => c[0] === 'PUT')[2];
    expect(firstBody.preview.subtitles.mode).toBe('scroll');
    expect(firstBody.preview.subtitles.font_size).toBe(20);

    const { state } = await import('../state.js');
    expect(state.configProjectBaseline.preview.subtitles.mode).toBe('scroll');
    expect(state.configProject.plan.target_duration_sec).toBe(99);
  });
});
