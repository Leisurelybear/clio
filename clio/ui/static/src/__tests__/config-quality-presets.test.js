import { describe, expect, it, vi } from 'vitest';

vi.mock('../api.js', async () => {
  const actual = await vi.importActual('../api.js');
  return { ...actual, api: vi.fn() };
});

const { applyQualityPreset } = await import('../editor-config.js');

const BALANCED = {
  id: 'balanced',
  label_key: 'settings.quality_preset.balanced',
  values: {
    project: {
      'compress.max_width': 1280,
      'analyze.media_resolution': 'medium',
      'analyze.window_max_min': 15,
      'plan.use_transcripts': true,
    },
    global: { 'compress.fps': 15 },
  },
};

describe('analysis quality presets', () => {
  it('writes project values to project.yaml state', () => {
    const project = {};
    const global = {};

    const applied = applyQualityPreset(project, global, BALANCED);

    expect(project.compress.max_width).toBe(1280);
    expect(project.analyze.media_resolution).toBe('medium');
    expect(project.analyze.window_max_min).toBe(15);
    expect(project.plan.use_transcripts).toBe(true);
    expect(applied).toContain('plan.use_transcripts');
  });

  it('writes global-only values to global state, not project state', () => {
    const project = {};
    const global = {};

    applyQualityPreset(project, global, BALANCED);

    expect(global.compress.fps).toBe(15);
    expect(project.compress.fps).toBeUndefined();
  });

  it('updates existing nested values in place', () => {
    const project = { compress: { max_width: 640 }, analyze: { window_max_min: 5 } };
    const global = { compress: { fps: 5 } };

    applyQualityPreset(project, global, BALANCED);

    expect(project.compress.max_width).toBe(1280);
    expect(project.analyze.window_max_min).toBe(15);
    expect(global.compress.fps).toBe(15);
  });
});
