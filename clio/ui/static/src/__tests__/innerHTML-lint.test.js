import fs from 'node:fs';
import path from 'node:path';
import { describe, expect, it } from 'vitest';
import {
  collectProductionSources,
  diffWithBaseline,
  findUnsafeInnerHtmlAssignments,
} from '../../../../../scripts/check-innerhtml.mjs';

describe('innerHTML lint gate (O-05)', () => {
  it('flags a new raw template literal assignment', () => {
    const hits = findUnsafeInnerHtmlAssignments('pane.innerHTML = `<b>${user}</b>`;', 'new.js');
    expect(hits).toHaveLength(1);
    expect(hits[0].reason).toBe('template-literal');
    expect(hits[0].line).toBe(1);
  });

  it('flags string concatenation assigned to innerHTML', () => {
    const hits = findUnsafeInnerHtmlAssignments('el.innerHTML = "<b>" + user + "</b>";', 'new.js');
    expect(hits).toHaveLength(1);
    expect(hits[0].reason).toBe('concatenation');
  });

  it('allows the html tagged template and trusted unsafeHtml markup', () => {
    expect(findUnsafeInnerHtmlAssignments('pane.innerHTML = html`<b>${user}</b>`;', 'ok.js')).toEqual([]);
    expect(findUnsafeInnerHtmlAssignments('pane.innerHTML = unsafeHtml(code);', 'ok.js')).toEqual([]);
  });

  it('fails the baseline check for a new file with a raw assignment', () => {
    const result = diffWithBaseline({ 'src/new.js': 'el.innerHTML = `<b>x</b>`;' }, {});
    expect(result.newViolations).toHaveLength(1);
  });

  it('accepts violations already covered by the baseline', () => {
    const result = diffWithBaseline(
      { 'src/old.js': 'el.innerHTML = `<b>x</b>`;' },
      { 'src/old.js': 1 },
    );
    expect(result.newViolations).toEqual([]);
  });

  it('keeps production sources inside the committed baseline', () => {
    const sources = collectProductionSources(process.cwd());
    const baselinePath = path.join(process.cwd(), 'scripts/innerHTML-baseline.json');
    const baseline = JSON.parse(fs.readFileSync(baselinePath, 'utf8'));
    expect(diffWithBaseline(sources, baseline).newViolations).toEqual([]);
  });
});
