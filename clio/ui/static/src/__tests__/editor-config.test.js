import { afterEach, beforeEach, describe, it, expect, vi } from 'vitest';
import { api } from '../api.js';
import { state } from '../state.js';
import { _attachConfigForm, _attachProviderListHandlers, _loadConfigSchema, _renderConfigForm, _renderConfigGlobal, _renderPromptManagement, _renderTagInput, _renderProviderList, _renderTaskBinding, mergeTaskBindings, providerEnvName, renderConfig } from '../editor-config.js';
import { DEFAULT_MODELS } from '../editor-providers.js';

vi.mock('../api.js', async () => {
  const actual = await vi.importActual('../api.js');
  return {
    ...actual,
    api: vi.fn(),
  };
});

beforeEach(() => {
  vi.restoreAllMocks();
  vi.clearAllMocks();
  api.mockReset();
});

function renderTagInput(values = [], onChange = () => {}) {
  const container = document.createElement('div');
  _renderTagInput(container, values, onChange);
  return { container, wrapper: container.querySelector('.tag-input-wrapper'), chips: container.querySelector('.tag-chips'), input: container.querySelector('.tag-input') };
}

describe('providerEnvName', () => {
  it('normalizes provider names into valid environment variable names', () => {
    expect(providerEnvName('my-gemini')).toBe('MY_GEMINI_API_KEY');
    expect(providerEnvName(' my local.proxy ')).toBe('MY_LOCAL_PROXY_API_KEY');
    expect(providerEnvName('123-cloud')).toBe('PROVIDER_123_CLOUD_API_KEY');
  });

  it('adds a stable, distinct hash suffix to non-ASCII provider names', () => {
    expect(providerEnvName('本地')).toBe('CUSTOM_PROVIDER_7fc8bc21_API_KEY');
    expect(providerEnvName('云端')).toBe('CUSTOM_PROVIDER_6773c129_API_KEY');
    expect(providerEnvName('  本地  ')).toBe(providerEnvName('本地'));
  });

  it('keeps mixed ASCII and non-ASCII provider names distinct', () => {
    expect(providerEnvName('gemini-本地')).toBe('GEMINI_8c72a00d_API_KEY');
    expect(providerEnvName('gemini-云端')).toBe('GEMINI_319e0255_API_KEY');
  });
});

describe('_attachConfigForm select_or_number', () => {
  function mount(initial = 640) {
    const pane = document.createElement('div');
    pane.innerHTML = `<label class="config-field config-num">
      <select data-path="compress.max_width" data-schema-select="1">
        <option value="640">640</option><option value="1280">1280</option><option value="1920">1920</option>
      </select></label>`;
    const obj = { compress: { max_width: initial } };
    _attachConfigForm(pane, obj, {});
    return { pane, obj, select: pane.querySelector('select') };
  }

  it('stores a preset choice as a number', () => {
    const { obj, select } = mount();
    select.value = '1280';
    select.dispatchEvent(new Event('change'));
    expect(obj.compress.max_width).toBe(1280);
  });

  it('does not write the __custom__ sentinel and creates a number input', () => {
    const { pane, obj, select } = mount();
    select.insertAdjacentHTML('beforeend', '<option value="__custom__">custom</option>');
    select.value = '__custom__';
    select.dispatchEvent(new Event('change'));
    expect(obj.compress.max_width).toBe(640);
    const custom = pane.querySelector('.config-custom-num');
    expect(custom).not.toBeNull();
    custom.value = '700';
    custom.dispatchEvent(new Event('change'));
    expect(obj.compress.max_width).toBe(700);
  });

  it('removes the custom input after choosing a preset', () => {
    const pane = document.createElement('div');
    pane.innerHTML = `<label class="config-field config-num">
      <select data-path="compress.max_width" data-schema-select="1">
        <option value="640">640</option><option value="1280">1280</option>
      </select>
      <input type="number" class="config-custom-num" data-path="compress.max_width" value="700">
    </label>`;
    const obj = { compress: { max_width: 700 } };
    _attachConfigForm(pane, obj, {});
    const select = pane.querySelector('select');
    select.value = '1280';
    select.dispatchEvent(new Event('change'));
    expect(obj.compress.max_width).toBe(1280);
    expect(pane.querySelector('.config-custom-num')).toBeNull();
  });
});

describe('_renderConfigForm select_or_number', () => {
  beforeEach(async () => {
    api.mockResolvedValueOnce({
      project: [
        {
          key: 'compress',
          fields: [
            { path: 'compress.max_width', ui: 'select_or_number', choices: [640, 1280, 1920], group: 'basic' },
          ],
        },
      ],
      global: [],
    });
    await _loadConfigSchema();
  });

  it('offers the custom option for a preset value without an extra input', () => {
    const html = _renderConfigForm(1280, 'compress.max_width');
    expect(html).toContain('data-schema-select="1"');
    expect(html).toContain('value="__custom__"');
    expect(html).toContain('value="1280" selected');
    expect(html).not.toContain('config-custom-num');
  });

  it('selects the custom option and renders the number input for other values', () => {
    const html = _renderConfigForm(700, 'compress.max_width');
    expect(html).toContain('value="__custom__" selected');
    expect(html).toContain('config-custom-num');
  });
});

describe('_renderTagInput', () => {
  it('renders wrapper with correct class', () => {
    const { wrapper } = renderTagInput();
    expect(wrapper).not.toBeNull();
    expect(wrapper.className).toBe('tag-input-wrapper');
  });

  it('renders input field with placeholder', () => {
    const { input } = renderTagInput();
    expect(input).not.toBeNull();
    expect(input.type).toBe('text');
    expect(input.placeholder).toBe('输入模型名，按回车添加');
  });

  it('renders no chips for empty values', () => {
    const { chips } = renderTagInput();
    expect(chips.children.length).toBe(0);
  });

  it('renders chip for each value', () => {
    const { chips } = renderTagInput(['model-a', 'model-b']);
    const chipEls = chips.querySelectorAll('.tag-chip');
    expect(chipEls.length).toBe(2);
    expect(chipEls[0].textContent).toContain('model-a');
    expect(chipEls[1].textContent).toContain('model-b');
  });

  it('escapes HTML in chip text', () => {
    const { chips } = renderTagInput(['<script>alert(1)</script>']);
    const chip = chips.querySelector('.tag-chip');
    expect(chip.innerHTML).toContain('&lt;script&gt;alert(1)&lt;/script&gt;');
    expect(chip.innerHTML).not.toContain('<script>');
  });

  it('chip has remove button', () => {
    const { chips } = renderTagInput(['test-model']);
    const remove = chips.querySelector('.tag-chip-remove');
    expect(remove).not.toBeNull();
    expect(remove.textContent).toBe('×');
  });

  it('adds value on Enter key', () => {
    const values = [];
    const onChange = vi.fn();
    const { input } = renderTagInput(values, onChange);

    input.value = 'new-model';
    const ev = new KeyboardEvent('keydown', { key: 'Enter', cancelable: true });
    input.dispatchEvent(ev);

    expect(values).toEqual(['new-model']);
    expect(onChange).toHaveBeenCalledWith(['new-model']);
  });

  it('adds value on comma key', () => {
    const values = [];
    const onChange = vi.fn();
    const { input } = renderTagInput(values, onChange);

    input.value = 'model-x';
    const ev = new KeyboardEvent('keydown', { key: ',', cancelable: true });
    input.dispatchEvent(ev);

    expect(values).toEqual(['model-x']);
    expect(onChange).toHaveBeenCalledWith(['model-x']);
  });

  it('prevents default on Enter/comma', () => {
    const onChange = vi.fn();
    const { input } = renderTagInput([], onChange);
    input.value = 'm';

    const ev = new KeyboardEvent('keydown', { key: 'Enter', cancelable: true });
    const prevented = !input.dispatchEvent(ev);
    expect(prevented).toBe(true);
  });

  it('does not add duplicate values', () => {
    const values = ['existing'];
    const onChange = vi.fn();
    const { input } = renderTagInput(values, onChange);

    input.value = 'existing';
    input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter' }));

    expect(values).toEqual(['existing']);
    expect(onChange).not.toHaveBeenCalled();
  });

  it('does not add empty/whitespace values', () => {
    const values = [];
    const onChange = vi.fn();
    const { input } = renderTagInput(values, onChange);

    input.value = '   ';
    input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter' }));

    expect(values).toEqual([]);
    expect(onChange).not.toHaveBeenCalled();
  });

  it('clears input after adding', () => {
    const { input } = renderTagInput([], () => {});
    input.value = 'model';
    input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter' }));
    expect(input.value).toBe('');
  });

  it('removes chip on remove button click', () => {
    const values = ['keep', 'remove-me'];
    const onChange = vi.fn();
    const { container, chips } = renderTagInput(values, onChange);

    const removeBtns = container.querySelectorAll('.tag-chip-remove');
    removeBtns[1].click();

    expect(values).toEqual(['keep']);
    expect(onChange).toHaveBeenCalledWith(['keep']);
    expect(chips.querySelectorAll('.tag-chip').length).toBe(1);
  });

  it('removes last value on Backspace with empty input', () => {
    const values = ['first', 'second'];
    const onChange = vi.fn();
    const { input } = renderTagInput(values, onChange);

    input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Backspace' }));

    expect(values).toEqual(['first']);
    expect(onChange).toHaveBeenCalledWith(['first']);
  });

  it('does not remove on Backspace when input has text', () => {
    const values = ['item'];
    const onChange = vi.fn();
    const { input } = renderTagInput(values, onChange);

    input.value = 'text';
    input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Backspace' }));

    expect(values).toEqual(['item']);
    expect(onChange).not.toHaveBeenCalled();
  });
});

const GEMINI_PROVIDER = { type: 'gemini', api_key_env: 'GEMINI_KEY', base_url: '', models: ['gemini-2.5-flash', 'gemini-2.0-flash'] };
const OPENAI_PROVIDER = { type: 'openai', api_key_env: 'DS_KEY', base_url: 'https://api.deepseek.com/v1', models: ['deepseek-chat'] };
const PROVIDER_NO_MODELS = { type: 'openai', api_key_env: 'KEY', base_url: '', models: [] };
const OLLAMA_PROVIDER = { type: 'ollama', base_url: 'http://localhost:11434/v1', models: ['llama3.2'] };

describe('_renderProviderList', () => {
  it('renders fieldset with legend', () => {
    const html = _renderProviderList({});
    expect(html).toContain('<fieldset');
    expect(html).toContain('AI 模型列表');
    expect(html).toContain('</fieldset>');
  });

  it('shows empty state when no providers', () => {
    const html = _renderProviderList({});
    expect(html).toContain('config-empty-state');
    expect(html).toContain('还没有注册任何 AI 模型');
    expect(html).not.toContain('provider-card');
  });

  it('renders provider card with name and type badge', () => {
    const html = _renderProviderList({ gemini: GEMINI_PROVIDER });
    expect(html).toContain('provider-card');
    expect(html).toContain('gemini');
    expect(html).toContain('Gemini');
    expect(html).not.toContain('config-empty-state');
  });

  it('labels ollama providers as local', () => {
    const html = _renderProviderList({ ollama: OLLAMA_PROVIDER });
    expect(html).toContain('Ollama');
  });

  it('renders provider test button and status area', () => {
    const div = document.createElement('div');
    div.innerHTML = _renderProviderList({ gemini: GEMINI_PROVIDER });

    const btn = div.querySelector('.btn-provider-test');
    const status = div.querySelector('.provider-test-status');

    expect(btn).not.toBeNull();
    expect(btn.textContent).toBe('测试');
    expect(status).not.toBeNull();
    expect(status.textContent).toBe('');
  });

  it('shows OpenAI type label for openai providers', () => {
    const html = _renderProviderList({ deepseek: OPENAI_PROVIDER });
    expect(html).toContain('OpenAI 兼容');
  });

  it('renders the shared credential field with an authenticated reveal action', () => {
    const html = _renderProviderList({ gemini: GEMINI_PROVIDER });
    expect(html).toContain('credential-field');
    expect(html).toContain('data-credential-reveal');
    expect(html).not.toContain('btn-provider-show-key');
  });

  it('renders edit and delete buttons for non-default providers', () => {
    const html = _renderProviderList({ 'my-custom-provider': GEMINI_PROVIDER });
    expect(html).toContain('btn-provider-edit');
    expect(html).toContain('btn-provider-delete');
  });

  it('hides delete button for default providers', () => {
    const html = _renderProviderList({ gemini: GEMINI_PROVIDER });
    expect(html).toContain('btn-provider-edit');
    expect(html).not.toContain('btn-provider-delete');
  });

  it('renders model chips for providers with models', () => {
    const html = _renderProviderList({ gemini: GEMINI_PROVIDER });
    expect(html).toContain('gemini-2.5-flash');
    expect(html).toContain('gemini-2.0-flash');
    expect(html).toContain('tag-chip');
    expect(html).not.toContain('未注册模型');
  });

  it('shows warning when provider has no models', () => {
    const html = _renderProviderList({ nope: PROVIDER_NO_MODELS });
    expect(html).toContain('未注册模型');
    expect(html).toContain('warn');
  });

  it('shows base URL for non-gemini providers', () => {
    const html = _renderProviderList({ deepseek: OPENAI_PROVIDER });
    expect(html).toContain('https://api.deepseek.com/v1');
  });

  it('hides base URL for gemini providers', () => {
    const html = _renderProviderList({ gemini: GEMINI_PROVIDER });
    expect(html).not.toContain('接口地址');
  });

  it('shows the Gemini upload limit only for gemini providers', () => {
    const geminiHtml = _renderProviderList({ gemini: { ...GEMINI_PROVIDER, video_upload_max_mb: 50 } });
    expect(geminiHtml).toContain('video_upload_max_mb');
    expect(geminiHtml).toContain('50 MB');

    const openaiHtml = _renderProviderList({ deepseek: OPENAI_PROVIDER });
    expect(openaiHtml).not.toContain('video_upload_max_mb');
  });

  it('renders configured token pricing', () => {
    const html = _renderProviderList({
      gemini: { ...GEMINI_PROVIDER, prompt_price_per_1m_usd: 0.5, completion_price_per_1m_usd: 1.25 },
    });
    expect(html).toContain('provider-legacy-price');
    expect(html).toContain('$0.50 / $1.25 / 1M');
    expect(html).toContain('0.5');
    expect(html).toContain('1.25');
  });

  it('hides token pricing when both prices are zero', () => {
    const html = _renderProviderList({ gemini: GEMINI_PROVIDER });
    expect(html).not.toContain('provider-legacy-price');
    expect(html).not.toContain('$0.50 / $1.25 / 1M');
  });

  it('renders multiple provider cards', () => {
    const html = _renderProviderList({ gemini: GEMINI_PROVIDER, deepseek: OPENAI_PROVIDER });
    const matches = html.match(/class="provider-card"/g);
    expect(matches.length).toBe(2);
  });

  it('includes add provider button', () => {
    const html = _renderProviderList({ gemini: GEMINI_PROVIDER });
    expect(html).toContain('btn-add-provider');
    expect(html).toContain('添加 Provider');
  });

  it('opens an editable provider draft with a test action', () => {
    const div = document.createElement('div');
    div.innerHTML = _renderProviderList({ gemini: GEMINI_PROVIDER });
    _attachProviderListHandlers(div, { gemini: GEMINI_PROVIDER });

    div.querySelector('#btn-add-provider').click();
    const modal = document.querySelector('#modal-provider-name')?.closest('.modal');
    expect(modal).not.toBeNull();
    expect(modal.querySelector('#modal-provider-name').readOnly).toBe(false);
    expect(modal.querySelector('#modal-test')).not.toBeNull();
    modal.remove();
  });

  it('loads existing provider models and applies the selected models', async () => {
    api.mockResolvedValue({ ok: true, models: ['remote-a', 'remote-b'] });
    const div = document.createElement('div');
    div.innerHTML = _renderProviderList({});
    _attachProviderListHandlers(div, {});

    div.querySelector('#btn-add-provider').click();
    const modal = document.querySelector('#modal-provider-name').closest('.modal');
    modal.querySelector('#modal-provider-name').value = 'custom';
    modal.querySelector('#modal-load-models').click();

    await vi.waitFor(() => expect(api).toHaveBeenCalledWith('POST', '/api/ai/models', expect.objectContaining({
      provider: 'custom',
    })));
    const picker = document.querySelector('[data-model-choice]')?.closest('.modal');
    expect(picker).not.toBeNull();
    picker.querySelector('[data-model-choice="remote-b"]').checked = true;
    picker.querySelector('[data-model-confirm]').click();

    await vi.waitFor(() => expect(modal.querySelector('#modal-provider-models .tag-chip').textContent).toContain('remote-b'));
    modal.remove();
  });

  it('ignores a model response after the provider dialog is closed', async () => {
    let resolveApi;
    api.mockImplementation(() => new Promise(resolve => { resolveApi = resolve; }));
    const div = document.createElement('div');
    div.innerHTML = _renderProviderList({});
    _attachProviderListHandlers(div, {});

    div.querySelector('#btn-add-provider').click();
    const modal = document.querySelector('#modal-provider-name').closest('.modal');
    modal.querySelector('#modal-provider-name').value = 'custom';
    modal.querySelector('#modal-load-models').click();
    await vi.waitFor(() => expect(api).toHaveBeenCalledWith('POST', '/api/ai/models', expect.any(Object)));

    modal.remove();
    resolveApi({ ok: true, models: ['remote-a'] });
    await Promise.resolve();
    await Promise.resolve();

    expect(document.querySelector('[data-model-choice]')).toBeNull();
  });

  it('ignores a model response after the provider draft changes', async () => {
    let resolveApi;
    api.mockImplementation(() => new Promise(resolve => { resolveApi = resolve; }));
    const div = document.createElement('div');
    div.innerHTML = _renderProviderList({});
    _attachProviderListHandlers(div, {});

    div.querySelector('#btn-add-provider').click();
    const modal = document.querySelector('#modal-provider-name').closest('.modal');
    const nameInput = modal.querySelector('#modal-provider-name');
    nameInput.value = 'custom';
    nameInput.dispatchEvent(new Event('input', { bubbles: true }));
    modal.querySelector('#modal-load-models').click();
    await vi.waitFor(() => expect(api).toHaveBeenCalledWith('POST', '/api/ai/models', expect.any(Object)));

    nameInput.value = 'renamed';
    nameInput.dispatchEvent(new Event('input', { bubbles: true }));
    resolveApi({ ok: true, models: ['remote-a'] });
    await Promise.resolve();
    await Promise.resolve();

    expect(document.querySelector('[data-model-choice]')).toBeNull();
    modal.remove();
  });

  it('cancels model selection with Escape without changing the draft', async () => {
    api.mockResolvedValue({ ok: true, models: ['remote-a'] });
    const div = document.createElement('div');
    div.innerHTML = _renderProviderList({});
    _attachProviderListHandlers(div, {});

    div.querySelector('#btn-add-provider').click();
    const modal = document.querySelector('#modal-provider-name').closest('.modal');
    modal.querySelector('#modal-provider-name').value = 'custom';
    modal.querySelector('#modal-load-models').click();
    const picker = await vi.waitFor(() => {
      const value = document.querySelector('[data-model-choice]')?.closest('.modal');
      if (!value) throw new Error('picker not open');
      return value;
    });

    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
    await Promise.resolve();

    expect(picker.isConnected).toBe(false);
    expect(modal.querySelector('#modal-provider-models .tag-chip')).toBeNull();
    modal.remove();
  });

  it('reports when provider model discovery returns an empty list', async () => {
    api.mockResolvedValue({ ok: true, models: [] });
    const div = document.createElement('div');
    div.innerHTML = _renderProviderList({});
    _attachProviderListHandlers(div, {});

    div.querySelector('#btn-add-provider').click();
    const modal = document.querySelector('#modal-provider-name').closest('.modal');
    modal.querySelector('#modal-provider-name').value = 'custom';
    modal.querySelector('#modal-load-models').click();

    await vi.waitFor(() => {
      expect(api).toHaveBeenCalledWith('POST', '/api/notifications', expect.objectContaining({
        message: '接口没有返回可用模型', severity: 'warning', source_type: 'ui_status',
      }));
    });
    modal.remove();
  });

  it('saves a new provider key through the credential API without keeping it in provider state', async () => {
    const configPane = document.createElement('div');
    configPane.id = 'tab-config';
    document.body.appendChild(configPane);
    state.configGlobal = { ai: { providers: {} } };
    const providers = state.configGlobal.ai.providers;
    api.mockImplementation(async (method, url) => {
      if (url === '/api/credentials') return { ok: true, credentials: [], backends: { default_source: 'dotenv' } };
      if (url === '/api/credentials/custom_api_key') return {
        ok: true, credential_proof: 'proof', credential: {
          id: 'custom_api_key', label: 'Custom', kind: 'api_key', source: 'auto',
          env_name: 'CUSTOM_API_KEY', backend_account: 'custom_api_key',
        },
      };
      return {};
    });
    const div = document.createElement('div');
    div.innerHTML = _renderProviderList(providers);
    _attachProviderListHandlers(div, providers);
    div.querySelector('#btn-add-provider').click();
    const modal = document.querySelector('#modal-provider-name').closest('.modal');
    modal.querySelector('#modal-provider-name').value = 'custom';
    modal.querySelector('#modal-provider-key').value = 'private-new-secret';
    modal.querySelector('#modal-save').click();
    await vi.waitFor(() => expect(providers.custom?.credential_ref).toBe('custom_api_key'));
    expect(api).toHaveBeenCalledWith('PUT', '/api/credentials/custom_api_key', expect.objectContaining({ value: 'private-new-secret', source: 'dotenv' }));
    expect(JSON.stringify(providers)).not.toContain('private-new-secret');
    expect(providers.custom.api_key).toBeUndefined();
    expect(providers.custom.credential_proof).toBe('proof');
    expect(api.mock.calls.some(([, url]) => url === '/api/env')).toBe(false);
  });

  it('escapes HTML in provider name', () => {
    const html = _renderProviderList({ '<script>xss</script>': GEMINI_PROVIDER });
    expect(html).toContain('&lt;script&gt;xss&lt;/script&gt;');
    expect(html).not.toContain('<script>xss</script>');
  });

  it('posts first model when testing a single-model provider', async () => {
    api.mockResolvedValue({ ok: true, elapsed_ms: 123 });
    const div = document.createElement('div');
    div.innerHTML = _renderProviderList({ deepseek: OPENAI_PROVIDER });
    _attachProviderListHandlers(div, { deepseek: OPENAI_PROVIDER });

    div.querySelector('.btn-provider-test').click();
    await vi.waitFor(() => {
      expect(api).toHaveBeenCalledWith('POST', '/api/ai/test', {
        provider: 'deepseek',
        model: 'deepseek-chat',
      });
    });
  });

  it('prompts for a multi-model provider and posts the selected model', async () => {
    api.mockResolvedValue({ ok: true, elapsed_ms: 41 });
    const div = document.createElement('div');
    div.innerHTML = _renderProviderList({ gemini: GEMINI_PROVIDER });
    _attachProviderListHandlers(div, { gemini: GEMINI_PROVIDER });

    div.querySelector('.btn-provider-test').click();
    const modal = document.querySelector('[data-provider-test-model]')?.closest('.modal');
    expect(modal).not.toBeNull();
    const select = modal.querySelector('[data-provider-test-model]');
    select.value = 'gemini-2.0-flash';
    modal.querySelector('[data-provider-test-confirm]').click();
    await vi.waitFor(() => {
      expect(api).toHaveBeenCalledWith('POST', '/api/ai/test', {
        provider: 'gemini',
        model: 'gemini-2.0-flash',
      });
    });
  });

  it('does not call api and restores the button when model prompt is canceled', async () => {
    const div = document.createElement('div');
    div.innerHTML = _renderProviderList({ gemini: GEMINI_PROVIDER });
    _attachProviderListHandlers(div, { gemini: GEMINI_PROVIDER });

    const btn = div.querySelector('.btn-provider-test');
    btn.click();
    const modal = document.querySelector('[data-provider-test-model]')?.closest('.modal');
    expect(modal).not.toBeNull();
    modal.querySelector('[data-provider-test-cancel]').click();

    expect(btn.disabled).toBe(true);
    await vi.waitFor(() => {
      expect(btn.disabled).toBe(false);
      expect(api.mock.calls.some(([method, url]) => method === 'POST' && url === '/api/ai/test')).toBe(false);
      expect(api).toHaveBeenCalledWith('POST', '/api/notifications', expect.objectContaining({
        message: '已取消测试', severity: 'warning', source_type: 'ui_status',
      }));
      expect(div.querySelector('.provider-test-status').textContent).toBe('已取消测试');
    });
  });

  it('blocks providers without models before calling api', async () => {
    const div = document.createElement('div');
    div.innerHTML = _renderProviderList({ nope: PROVIDER_NO_MODELS });
    _attachProviderListHandlers(div, { nope: PROVIDER_NO_MODELS });

    const btn = div.querySelector('.btn-provider-test');
    btn.click();

    await vi.waitFor(() => {
      expect(btn.disabled).toBe(false);
      expect(api.mock.calls.some(([method, url]) => method === 'POST' && url === '/api/ai/test')).toBe(false);
      expect(api).toHaveBeenCalledWith('POST', '/api/notifications', expect.objectContaining({
        message: '测试失败：请先添加模型', severity: 'error', source_type: 'ui_status',
      }));
      expect(div.querySelector('.provider-test-status').textContent).toBe('测试失败：请先添加模型');
    });
  });

  it('disables the test button while the request is pending and restores it after resolve', async () => {
    let resolveApi;
    api.mockReturnValue(new Promise(resolve => { resolveApi = resolve; }));
    const div = document.createElement('div');
    div.innerHTML = _renderProviderList({ deepseek: OPENAI_PROVIDER });
    _attachProviderListHandlers(div, { deepseek: OPENAI_PROVIDER });

    const btn = div.querySelector('.btn-provider-test');
    btn.click();

    expect(btn.disabled).toBe(true);
    expect(div.querySelector('.provider-test-status').textContent).toBe('测试中...');

    resolveApi({ ok: true, elapsed_ms: 12 });
    await vi.waitFor(() => {
      expect(btn.disabled).toBe(false);
      expect(div.querySelector('.provider-test-status').textContent).toBe('测试成功：12 ms');
    });
  });

  it('shows successful test result using textContent', async () => {
    api.mockResolvedValue({ ok: true, elapsed_ms: 88 });
    const div = document.createElement('div');
    div.innerHTML = _renderProviderList({ deepseek: OPENAI_PROVIDER });
    _attachProviderListHandlers(div, { deepseek: OPENAI_PROVIDER });

    div.querySelector('.btn-provider-test').click();
    await vi.waitFor(() => {
      const status = div.querySelector('.provider-test-status');
      expect(status.textContent).toBe('测试成功：88 ms');
      expect(status.innerHTML).toBe('测试成功：88 ms');
    });
  });

  it('shows failed test result using textContent', async () => {
    api.mockResolvedValue({ ok: false, error: '<img src=x onerror=alert(1)>' });
    const div = document.createElement('div');
    div.innerHTML = _renderProviderList({ deepseek: OPENAI_PROVIDER });
    _attachProviderListHandlers(div, { deepseek: OPENAI_PROVIDER });

    div.querySelector('.btn-provider-test').click();
    await vi.waitFor(() => {
      const status = div.querySelector('.provider-test-status');
      expect(status.textContent).toBe('测试失败：<img src=x onerror=alert(1)>');
      expect(status.innerHTML).toBe('测试失败：&lt;img src=x onerror=alert(1)&gt;');
    });
  });

  it('ignores an unsaved provider test response after the editor closes', async () => {
    let resolveApi;
    api.mockImplementation(() => new Promise(resolve => { resolveApi = resolve; }));
    const div = document.createElement('div');
    div.innerHTML = _renderProviderList({ gemini: GEMINI_PROVIDER });
    _attachProviderListHandlers(div, { gemini: GEMINI_PROVIDER });

    div.querySelector('.btn-provider-edit').click();
    const editor = document.querySelector('#modal-provider-name').closest('.modal');
    editor.querySelector('#modal-test').click();
    const picker = await vi.waitFor(() => {
      const value = document.querySelector('[data-provider-test-model]')?.closest('.modal');
      if (!value) throw new Error('test model picker not open');
      return value;
    });
    picker.querySelector('[data-provider-test-confirm]').click();
    await vi.waitFor(() => expect(api).toHaveBeenCalledWith('POST', '/api/ai/test', expect.any(Object)));

    editor.remove();
    resolveApi({ ok: true, elapsed_ms: 9 });
    await Promise.resolve();
    await Promise.resolve();

    expect(api.mock.calls.some(([, url]) => url === '/api/notifications')).toBe(false);
  });

  it('ignores an unsaved provider test response after the draft changes', async () => {
    let resolveApi;
    api.mockImplementation(() => new Promise(resolve => { resolveApi = resolve; }));
    const div = document.createElement('div');
    div.innerHTML = _renderProviderList({ deepseek: { ...OPENAI_PROVIDER, models: ['deepseek-chat'] } });
    _attachProviderListHandlers(div, { deepseek: { ...OPENAI_PROVIDER, models: ['deepseek-chat'] } });

    div.querySelector('.btn-provider-edit').click();
    const editor = document.querySelector('#modal-provider-name').closest('.modal');
    editor.querySelector('#modal-test').click();
    await vi.waitFor(() => expect(api).toHaveBeenCalledWith('POST', '/api/ai/test', expect.any(Object)));

    const nameInput = editor.querySelector('#modal-provider-name');
    nameInput.value = 'renamed';
    nameInput.dispatchEvent(new Event('input', { bubbles: true }));
    resolveApi({ ok: true, elapsed_ms: 9 });
    await Promise.resolve();
    await Promise.resolve();

    expect(api.mock.calls.some(([, url]) => url === '/api/notifications')).toBe(false);
    editor.remove();
  });
});

const TASKS_WITH_VA = { video_analyze: { provider: 'gemini', model: 'gemini-2.5-flash' } };
const ALL_TASKS = {
  video_analyze: { provider: 'gemini', model: 'gemini-2.5-flash' },
  voiceover: { provider: 'deepseek', model: 'deepseek-chat' },
  vlog_plan: { provider: 'deepseek', model: 'deepseek-chat' },
  refine_text: { provider: 'deepseek', model: 'deepseek-chat' },
};

describe('DEFAULT_MODELS', () => {
  it('only offers current official DeepSeek model IDs', () => {
    expect(DEFAULT_MODELS.deepseek).toEqual(['deepseek-flash', 'deepseek-v4-pro']);
  });
});

describe('_renderTaskBinding', () => {
  it('renders fieldset with legend', () => {
    const html = _renderTaskBinding({}, { gemini: GEMINI_PROVIDER });
    expect(html).toContain('<fieldset');
    expect(html).toContain('AI 任务绑定');
    expect(html).toContain('</fieldset>');
  });

  it('shows empty state when no providers', () => {
    const html = _renderTaskBinding({}, {});
    expect(html).toContain('config-empty-state');
    expect(html).toContain('还没有注册任何 AI 模型');
    expect(html).toContain('goto-global-providers');
    expect(html).not.toContain('task-binding-card');
  });

  it('renders 4 task cards with correct labels', () => {
    const html = _renderTaskBinding(ALL_TASKS, { gemini: GEMINI_PROVIDER, deepseek: OPENAI_PROVIDER });
    const cards = html.match(/task-binding-card/g);
    expect(cards.length).toBe(4);
    expect(html).toContain('视频分析');
    expect(html).toContain('口播文案');
    expect(html).toContain('vlog 剪辑规划');
    expect(html).toContain('文本精修');
  });

  it('shows provider dropdown with all providers for non-video tasks', () => {
    const html = _renderTaskBinding(ALL_TASKS, { gemini: GEMINI_PROVIDER, deepseek: OPENAI_PROVIDER, extra: OPENAI_PROVIDER });
    expect(html).toContain('gemini (Gemini)');
    expect(html).toContain('deepseek (OpenAI 兼容)');
  });

  it('filters video_analyze provider dropdown to gemini only', () => {
    const html = _renderTaskBinding(TASKS_WITH_VA, { gemini: GEMINI_PROVIDER, deepseek: OPENAI_PROVIDER });
    expect(html).toContain('gemini (Gemini)');
    expect(html).toContain('deepseek (OpenAI 兼容)');
    const div = document.createElement('div');
    div.innerHTML = html;
    const vaCard = div.querySelector('.task-binding-card');
    const vaSelect = vaCard.querySelector('.task-provider-select');
    expect(vaSelect.textContent).not.toContain('deepseek');
    expect(vaSelect.textContent).toContain('gemini');
  });

  it('shows model dropdown when provider has models', () => {
    const html = _renderTaskBinding(ALL_TASKS, { gemini: GEMINI_PROVIDER, deepseek: OPENAI_PROVIDER });
    expect(html).toContain('gemini-2.5-flash');
    expect(html).toContain('deepseek-chat');
    expect(html).toContain('task-model-select');
  });

  it('renders the configured temperature on each task card', () => {
    const tasks = { voiceover: { provider: 'deepseek', model: 'deepseek-chat', temperature: 0.3 } };
    const html = _renderTaskBinding(tasks, { deepseek: OPENAI_PROVIDER });
    const div = document.createElement('div');
    div.innerHTML = html;
    const temp = div.querySelector('.task-temperature-input[data-task="voiceover"]');
    expect(temp).not.toBeNull();
    expect(temp.value).toBe('0.3');
    expect(temp.getAttribute('data-task')).toBe('voiceover');
  });

  it('leaves the temperature input empty when unset', () => {
    const tasks = { voiceover: { provider: 'deepseek', model: 'deepseek-chat' } };
    const html = _renderTaskBinding(tasks, { deepseek: OPENAI_PROVIDER });
    const div = document.createElement('div');
    div.innerHTML = html;
    expect(div.querySelector('.task-temperature-input[data-task="voiceover"]').value).toBe('');
  });

  it('renders the configured per-task timeout', () => {
    const tasks = { vlog_plan: { provider: 'deepseek', model: 'deepseek-chat', timeout_sec: 300 } };
    const html = _renderTaskBinding(tasks, { deepseek: OPENAI_PROVIDER });
    const div = document.createElement('div');
    div.innerHTML = html;
    const timeout = div.querySelector('.task-timeout-input[data-task="vlog_plan"]');
    expect(timeout).not.toBeNull();
    expect(timeout.value).toBe('300');
  });

  it('leaves the timeout input empty when unset', () => {
    const tasks = { vlog_plan: { provider: 'deepseek', model: 'deepseek-chat' } };
    const html = _renderTaskBinding(tasks, { deepseek: OPENAI_PROVIDER });
    const div = document.createElement('div');
    div.innerHTML = html;
    expect(div.querySelector('.task-timeout-input[data-task="vlog_plan"]').value).toBe('');
  });

  it('shows warning when provider has no registered models', () => {
    const html = _renderTaskBinding({ video_analyze: { provider: 'nope' } }, { nope: PROVIDER_NO_MODELS });
    expect(html).toContain('该 Provider 没有注册可用模型');
  });

  it('shows muted text when no provider selected', () => {
    const html = _renderTaskBinding({ video_analyze: {} }, { gemini: GEMINI_PROVIDER });
    expect(html).toContain('请先选择 Provider');
  });

  it('shows refine_text follow checkbox checked when no refine_text config', () => {
    const html = _renderTaskBinding(TASKS_WITH_VA, { gemini: GEMINI_PROVIDER });
    expect(html).toContain('refine-follow-check');
    expect(html).toContain('checked');
    expect(html).toContain('跟随视频分析');
  });

  it('shows inherited display when refine_text follows', () => {
    const html = _renderTaskBinding(TASKS_WITH_VA, { gemini: GEMINI_PROVIDER });
    expect(html).toContain('继承自 video_analyze');
    expect(html).toContain('gemini');
    expect(html).toContain('gemini-2.5-flash');
  });

  it('shows provider/model selects when refine_text is not following', () => {
    const html = _renderTaskBinding(ALL_TASKS, { gemini: GEMINI_PROVIDER, deepseek: OPENAI_PROVIDER });
    expect(html).toContain('task-provider-select');
    expect(html).toContain('task-model-select');
    expect(html).not.toContain('继承自 video_analyze');
  });

  it('shows unchecked follow checkbox when refine_text has config', () => {
    const html = _renderTaskBinding(ALL_TASKS, { gemini: GEMINI_PROVIDER, deepseek: OPENAI_PROVIDER });
    expect(html).toContain('refine-follow-check');
    expect(html).not.toContain('refine-follow-check" checked');
  });

  it('escapes HTML in provider names and model names', () => {
    const evil = { '<script>p</script>': { type: 'gemini', api_key_env: '', models: ['<script>m</script>'] } };
    const html = _renderTaskBinding({ video_analyze: { provider: '<script>p</script>', model: '<script>m</script>' } }, evil);
    expect(html).toContain('&lt;script&gt;p&lt;/script&gt;');
    expect(html).toContain('&lt;script&gt;m&lt;/script&gt;');
    expect(html).not.toContain('<script>p</script>');
  });

  it('renders inherited global defaults in project scope', () => {
    const defaults = { video_analyze: { provider: 'gemini', model: 'gemini-2.5-flash' } };
    const html = _renderTaskBinding({}, { gemini: GEMINI_PROVIDER }, {}, { scope: 'project', defaults });
    expect(html).toContain('继承全局');
    expect(html).toContain('gemini-2.5-flash');
  });

  it('marks project overrides and offers reset to global default', () => {
    const defaults = { voiceover: { provider: 'deepseek', model: 'deepseek-reasoner' } };
    const overrides = { voiceover: { provider: 'deepseek', model: 'deepseek-chat' } };
    const html = _renderTaskBinding(overrides, { deepseek: OPENAI_PROVIDER }, {}, { scope: 'project', defaults });
    expect(html).toContain('项目覆盖');
    expect(html).toContain('task-binding-reset');
    expect(html).toContain('deepseek-chat');
  });
});

describe('_renderConfigGlobal', () => {
  it('renders the global UI section with language and desktop notification settings', () => {
    const html = _renderConfigGlobal({
      ui: { language: 'en', desktop_notifications: true },
    }, {});

    const q = String.fromCharCode(34);
    const div = document.createElement('div');
    div.innerHTML = html;
    expect(div.querySelector(`[data-section-key=${q}global.ui${q}]`)).not.toBeNull();
    expect(div.querySelector(`[data-path=${q}ui.language${q}]`)).not.toBeNull();
    expect(div.querySelector(`[data-path=${q}ui.desktop_notifications${q}]`)).not.toBeNull();
    expect(html).toContain('界面');
  });
});

describe('mergeTaskBindings', () => {
  it('project overrides win while global defaults fill gaps', () => {
    const merged = mergeTaskBindings(
      { video_analyze: { provider: 'gemini', model: 'gemini-2.5-flash' }, voiceover: { provider: 'deepseek', model: 'deepseek-chat' } },
      { voiceover: { provider: 'deepseek', model: 'deepseek-reasoner' } },
    );
    expect(merged.video_analyze.model).toBe('gemini-2.5-flash');
    expect(merged.voiceover.model).toBe('deepseek-reasoner');
    expect(merged.refine_text).toEqual(merged.video_analyze);
  });

  it('project video override drives refine_text follow', () => {
    const merged = mergeTaskBindings(
      { video_analyze: { provider: 'gemini', model: 'gemini-2.5-flash' }, refine_text: { provider: 'deepseek', model: 'deepseek-chat' } },
      { video_analyze: { provider: 'gemini', model: 'gemini-3-flash' } },
    );
    expect(merged.refine_text).toEqual(merged.video_analyze);
  });
});

describe('_renderPromptManagement', () => {
  const payload = {
    prompts: [
      {
        name: 'ANALYZE_PROMPT',
        default: 'default analyze',
        content: 'custom analyze',
        has_override: true,
        override_path: 'project/templates/prompts/ANALYZE_PROMPT.md',
        source_path: 'project/templates/prompts/ANALYZE_PROMPT.md',
      },
      {
        name: 'SCRIPT_PROMPT',
        default: 'default script',
        content: 'default script',
        has_override: false,
        override_path: 'project/templates/prompts/SCRIPT_PROMPT.md',
        source_path: null,
      },
    ],
  };

  it('renders prompt list and selected editor', () => {
    const html = _renderPromptManagement(payload, 'ANALYZE_PROMPT');
    expect(html).toContain('prompt-management');
    expect(html).toContain('ANALYZE_PROMPT');
    expect(html).toContain('SCRIPT_PROMPT');
    expect(html).toContain('custom analyze');
    expect(html).toContain('保存覆盖');
    expect(html).toContain('恢复默认');
  });

  it('marks overridden prompts and enables restore', () => {
    const html = _renderPromptManagement(payload, 'ANALYZE_PROMPT');
    expect(html).toContain('prompt-badge override');
    expect(html).toContain('已覆盖');
    expect(html).not.toContain('id="btn-prompt-restore" class="btn-secondary" disabled');
  });

  it('disables restore for default prompts', () => {
    const html = _renderPromptManagement(payload, 'SCRIPT_PROMPT');
    expect(html).toContain('id="btn-prompt-restore" class="btn-secondary" disabled');
    expect(html).toContain('系统默认');
  });

  it('escapes prompt content and paths', () => {
    const html = _renderPromptManagement({
      prompts: [{
        name: 'ANALYZE_PROMPT',
        default: '<default>',
        content: '<script>alert(1)</script>',
        has_override: true,
        override_path: '<path>',
        source_path: '<source>',
      }],
    });
    expect(html).toContain('&lt;script&gt;alert(1)&lt;/script&gt;');
    expect(html).toContain('&lt;path&gt;');
    expect(html).not.toContain('<script>alert(1)</script>');
  });

  it('renders empty state without prompts', () => {
    const html = _renderPromptManagement({ prompts: [] });
    expect(html).toContain('config-empty-state');
  });
});

describe('renderConfig global tab', () => {
  it('collapses credentials and preserves the state through inventory and page refreshes', async () => {
    const pane = renderGlobalTab({});
    const card = () => pane.querySelector('[data-section-key="global.credentials"]');
    expect(card().classList.contains('collapsed')).toBe(false);
    card().querySelector('.config-card-header').click();
    expect(card().classList.contains('collapsed')).toBe(true);

    api.mockResolvedValue({ ok: true, credentials: [], backends: {} });
    const { loadCredentials } = await import('../editor-credentials.js');
    await loadCredentials(card().querySelector('#credentials-panel'));
    expect(card().classList.contains('collapsed')).toBe(true);
    expect(card().querySelector('.credentials-panel')).not.toBeNull();

    renderConfig();
    expect(card().classList.contains('collapsed')).toBe(true);
    card().querySelector('.config-card-header').click();
    expect(card().classList.contains('collapsed')).toBe(false);
    renderConfig();
    expect(card().classList.contains('collapsed')).toBe(false);
  });

  function renderGlobalTab(global) {
    document.body.innerHTML = '<div id="tab-config"></div><span id="status"></span>';
    state.configRaw = { _config_source: 'split', paths: { output_dir: 'out' } };
    state.configProject = {};
    state.configGlobal = global;
    state.configTab = 'global';
    state._needsConfigInit = false;
    state.currentEntity = 'config';
    api.mockResolvedValue({ ok: false });
    renderConfig();
    return document.getElementById('tab-config');
  }

  afterEach(() => {
    document.body.replaceChildren();
    state.currentEntity = null;
  });

  it('renders the ui card even when the config has no ui block', () => {
    const pane = renderGlobalTab({ paths: { output_dir: 'out' } });

    expect(pane.querySelector('[data-section-key="global.ui"]')).not.toBeNull();
    expect(pane.querySelector('[data-path="ui.language"]')).not.toBeNull();
    expect(state.configGlobal.ui).toEqual({ language: 'zh-CN', desktop_notifications: false });
  });

  it('keeps a stored ui block untouched', () => {
    const pane = renderGlobalTab({ ui: { language: 'en', desktop_notifications: true } });

    expect(pane.querySelector('[data-section-key="global.ui"]')).not.toBeNull();
    expect(state.configGlobal.ui).toEqual({ language: 'en', desktop_notifications: true });
  });
});

describe('task binding provider navigation', () => {
  afterEach(() => {
    document.body.replaceChildren();
    state.currentEntity = null;
  });

  it('opens the provider editor from a task binding edit link', async () => {
    document.body.innerHTML = '<div id="tab-config"></div><span id="status"></span>';
    state.configRaw = { _config_source: 'split', paths: { output_dir: 'out' } };
    state.configGlobal = {
      ai: { providers: { custom: { type: 'openai', models: [] } }, default_tasks: {} },
    };
    state.configProject = {
      ai: { tasks: { video_analyze: { provider: 'custom', model: '' } } },
    };
    state.configTab = 'project';
    state.dirty = false;
    state._needsConfigInit = false;
    state.currentEntity = 'config';
    api.mockResolvedValue({ ok: false });

    renderConfig();
    const link = document.querySelector('.edit-provider-link');
    expect(link).not.toBeNull();

    link.click();
    await new Promise(resolve => setTimeout(resolve, 150));

    expect(state.configTab).toBe('global');
    expect(document.querySelector('.modal')).not.toBeNull();
  });
});
