import { beforeEach, describe, expect, it } from 'vitest';

import { applyLocale } from '../i18n.js';
import {
  buildRuntimeWarnings,
  warningIdentity,
  warningOccurrences,
} from '../runtime-warnings.js';
import { state } from '../state.js';

beforeEach(() => {
  localStorage.clear();
  state.currentProjectDir = 'G:/review/warnings';
});

describe('runtime warning host scope (R-37)', () => {
  it('treats bracketed IPv6 loopback as a local host', () => {
    expect(buildRuntimeWarnings({ config: {}, hostname: '[::1]', hasToken: false })).toEqual([]);
  });

  it('still warns for a real LAN host', () => {
    const warnings = buildRuntimeWarnings({ config: {}, hostname: '192.168.1.9', hasToken: false });
    expect(warnings.map(warning => warning.id)).toEqual(['lan-no-token']);
  });
});

describe('runtime warning dedupe identity (R-37)', () => {
  const options = { config: {}, hostname: '192.168.1.9', hasToken: false };

  it('does not change identity or occurrence count when the locale switches', () => {
    applyLocale('zh-CN');
    const zh = buildRuntimeWarnings(options);
    expect(warningOccurrences(zh).get('lan-no-token')).toBe(1);

    applyLocale('en');
    const en = buildRuntimeWarnings(options);
    expect(en[0].text).not.toBe(zh[0].text);
    expect(en.map(warningIdentity)).toEqual(zh.map(warningIdentity));
    expect(warningOccurrences(en).get('lan-no-token')).toBe(1);
  });

  it('changes identity only when the raw parameters change', () => {
    applyLocale('zh-CN');
    const first = buildRuntimeWarnings(options);
    expect(warningOccurrences(first).get('lan-no-token')).toBe(1);
    const otherHost = buildRuntimeWarnings({ ...options, hostname: '10.0.0.2' });
    expect(warningIdentity(otherHost[0])).not.toBe(warningIdentity(first[0]));
    expect(warningOccurrences(otherHost).get('lan-no-token')).toBe(2);
  });
});
