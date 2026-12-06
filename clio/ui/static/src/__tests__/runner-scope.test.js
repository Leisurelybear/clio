import { describe, it, expect } from 'vitest';
import { nameToId, uniqueId } from '../runner-episode-editor.js';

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
