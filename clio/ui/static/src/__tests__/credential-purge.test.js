import { beforeEach, describe, expect, it, vi } from 'vitest';
import { api } from '../api.js';
import { addToast } from '../toast.js';
import { purgePendingCredentials } from '../editor-plan-persistence.js';
import { state } from '../state.js';

vi.mock('../api.js', () => ({ api: vi.fn(), apiWithMeta: vi.fn() }));
vi.mock('../toast.js', () => ({ addToast: vi.fn() }));

beforeEach(() => { vi.resetAllMocks(); state.pendingCredentialPurges = new Set(); });

describe('purgePendingCredentials', () => {
  it('deletes each queued credential once and clears the queue', async () => {
    api.mockResolvedValue({ ok: true, remaining_sources: [] });
    state.pendingCredentialPurges = new Set(['custom_api_key']);
    await purgePendingCredentials();
    expect(api).toHaveBeenCalledTimes(1);
    expect(api).toHaveBeenCalledWith('DELETE', '/api/credentials/custom_api_key?scope=all&confirmed=true');
    expect(state.pendingCredentialPurges.size).toBe(0);
    expect(addToast).not.toHaveBeenCalled();
    await purgePendingCredentials();
    expect(api).toHaveBeenCalledTimes(1);
  });

  it('warns when a read-only environment value remains', async () => {
    api.mockResolvedValue({ ok: true, remaining_sources: ['environment'] });
    state.pendingCredentialPurges = new Set(['custom_api_key']);
    await purgePendingCredentials();
    expect(addToast.mock.calls[0][0]).toContain('environment');
  });

  it('warns and continues when a purge fails', async () => {
    api.mockResolvedValueOnce({ ok: false }).mockResolvedValueOnce({ ok: true });
    state.pendingCredentialPurges = new Set(['a_api_key', 'b_api_key']);
    await purgePendingCredentials();
    expect(api).toHaveBeenCalledTimes(2);
    expect(addToast).toHaveBeenCalledTimes(1);
    expect(addToast.mock.calls[0][0]).toContain('a_api_key');
  });
});
