import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('../api.js', async () => {
  const actual = await vi.importActual('../api.js');
  return { ...actual, api: vi.fn() };
});

describe('Whisper model switch (C-10)', () => {
  let api;

  beforeEach(async () => {
    vi.resetModules();
    vi.clearAllMocks();
    document.body.innerHTML = `
      <div id="model-mgmt-content"></div>
      <div id="tab-config"></div>
      <span id="status"></span>
      <div id="toast-container"></div>
    `;
    const { seedCatalogs } = await import('./catalogs.js');
    seedCatalogs();
    ({ api } = await import('../api.js'));
    api.mockImplementation(async (method, url) => {
      if (url === '/api/whisper/models') {
        return {
          ok: true,
          current_model: 'medium',
          available: [{ name: 'small', label: 'Small' }, { name: 'medium', label: 'Medium' }],
          cached: [],
          free_display: '10 GB',
        };
      }
      if (url === '/api/whisper/check') return { cublas: true };
      if (url === '/api/config/schema') return { project: [], global: [] };
      if (url === '/api/whisper/model') return { ok: true, model_size: 'small' };
      if (url.startsWith('/api/tasks')) return { tasks: [] };
      return { ok: true };
    });
    const { state } = await import('../state.js');
    const project = { whisper: { model_size: 'medium', enabled: true }, compress: { target_size_mb: 5 } };
    state.configProject = project;
    state.configProjectBaseline = JSON.parse(JSON.stringify(project));
    state.currentEntity = 'config';
    state.configTab = 'project';
    state.dirty = true;
    state.configRaw = { _config_source: 'split', project: {}, global: {} };
    state.configGlobal = {};
    window.refreshFfmpegDepsUi = vi.fn(() => Promise.resolve());
  });

  afterEach(() => {
    document.body.replaceChildren();
    delete window.refreshFfmpegDepsUi;
  });

  it('keeps the new model when project settings are saved afterwards', async () => {
    const { loadModelManagement } = await import('../editor-models.js');
    await loadModelManagement();
    const select = document.getElementById('model-size-select');
    expect(select).not.toBeNull();
    select.value = 'small';
    select.dispatchEvent(new Event('change'));

    await vi.waitFor(() => {
      expect(api).toHaveBeenCalledWith('PUT', '/api/whisper/model', { model_size: 'small' });
    });
    const { state } = await import('../state.js');
    expect(state.configProject.whisper.model_size).toBe('small');
    expect(state.configProjectBaseline.whisper.model_size).toBe('small');
    expect(state.configProject.compress.target_size_mb).toBe(5);

    const { saveEditorPlan } = await import('../editor-plan-persistence.js');
    await saveEditorPlan();
    const saveCall = api.mock.calls.find(c => c[0] === 'PUT' && c[1] === '/api/config/project');
    expect(saveCall).toBeDefined();
    expect(saveCall[2].whisper.model_size).toBe('small');
  });

  it('renders the Whisper model control on the project tab, not the global tab', async () => {
    const { _loadConfigSchema } = await import('../editor-config-form.js');
    await _loadConfigSchema();
    const { renderConfig } = await import('../editor-config-page.js');
    const { state } = await import('../state.js');

    state.configTab = 'project';
    renderConfig();
    expect(document.querySelector('#whisper-model-mgmt')).not.toBeNull();

    state.configTab = 'global';
    renderConfig();
    expect(document.querySelector('#whisper-model-mgmt')).toBeNull();
  });
});
