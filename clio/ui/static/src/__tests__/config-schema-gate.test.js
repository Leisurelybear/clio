import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('../api.js', async () => {
  const actual = await vi.importActual('../api.js');
  return { ...actual, api: vi.fn() };
});

describe('config page schema gate (C-05)', () => {
  let resolveSchema;

  beforeEach(async () => {
    vi.resetModules();
    vi.clearAllMocks();
    document.body.innerHTML = '<div id="tab-config"></div><span id="status"></span>';
    const { seedCatalogs } = await import('./catalogs.js');
    seedCatalogs();
    const schemaPromise = new Promise((resolve) => { resolveSchema = resolve; });
    const { api } = await import('../api.js');
    api.mockImplementation((method, url) => {
      if (url === '/api/config/schema') return schemaPromise;
      return Promise.resolve({ ok: true });
    });
    const { state } = await import('../state.js');
    state.currentEntity = 'config';
    state.currentTab = 'merged';
    state.configTab = 'merged';
    state._needsConfigInit = false;
    state.configRaw = { whisper: { model_size: 'medium' } };
    state.configGlobal = {};
    state.configProject = { whisper: { model_size: 'medium' } };
  });

  afterEach(() => {
    document.body.replaceChildren();
  });

  it('renders no form controls while the schema request is pending', async () => {
    const { renderConfig } = await import('../editor-config-page.js');
    renderConfig();
    const pane = document.getElementById('tab-config');
    expect(pane.querySelector('#config-schema-loading')).not.toBeNull();
    expect(pane.querySelector('input, select, textarea')).toBeNull();
  });

  it('renders a schema dropdown as a select once the schema arrives', async () => {
    const { renderConfig } = await import('../editor-config-page.js');
    renderConfig();
    resolveSchema({
      project: [{
        key: 'whisper',
        fields: [{ path: 'whisper.model_size', ui: 'select', choices: ['small', 'medium', 'large'] }],
      }],
      global: [],
    });
    await vi.waitFor(() => {
      expect(document.querySelector('select[data-path="whisper.model_size"]')).not.toBeNull();
    });
    expect(document.querySelector('input[data-path="whisper.model_size"]')).toBeNull();
  });

  it('renders a disabled text input when the schema request fails', async () => {
    const { renderConfig } = await import('../editor-config-page.js');
    renderConfig();
    resolveSchema(null);
    await vi.waitFor(() => {
      expect(document.querySelector('input[disabled]')).not.toBeNull();
    });
    expect(document.querySelector('select')).toBeNull();
  });
});
