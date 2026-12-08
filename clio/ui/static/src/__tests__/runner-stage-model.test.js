import { describe, it, expect } from 'vitest';
import { buildRunStageModel } from '../runner-stage-model.js';

describe('buildRunStageModel fallback', () => {
  it('dedupes repeated warnings and blockers from fallback rows', () => {
    const message = '无法为分集 “ep3” 运行：未找到已分析素材。可用分集：day1, day2。';
    const model = buildRunStageModel({
      selectedSteps: ['consistency', 'plan'],
      preview: {
        steps: [
          { name: 'consistency', total: 0, will_run: 0, will_skip: 0, warnings: [message] },
          { name: 'plan', total: 0, will_run: 0, will_skip: 0, warnings: [message] },
        ],
      },
    });
    const stage = model.find(item => item.key === 'plan_alignment');
    expect(stage).toBeTruthy();
    expect(stage.warnings.filter(item => item === message)).toHaveLength(1);
    expect(stage.blockers.filter(item => item === message)).toHaveLength(1);
  });
});
