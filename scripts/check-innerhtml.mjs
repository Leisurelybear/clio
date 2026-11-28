/**
 * Scaffold/CI gate for unsafe `innerHTML` assignments (review item O-05).
 *
 * Production code must build dynamic markup with the `html` tagged template
 * from clio/ui/static/src/utils.js, or wrap code-owned markup in
 * `unsafeHtml()`. Raw template literals and string concatenation assigned to
 * `innerHTML` are forbidden.
 *
 * `scripts/innerHTML-baseline.json` records the pre-existing violations so the
 * gate is incremental: fixing old sites is always safe, adding a new one fails.
 * Run `npm run lint:innerHTML:update` to refresh the baseline after an
 * intentional cleanup. This check needs no dependencies and is what CI runs;
 * `eslint.config.js` carries the equivalent `no-restricted-syntax` rule for
 * editor/tooling when ESLint is installed.
 */
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const SRC_ROOT = 'clio/ui/static/src';
const BASELINE_REL = 'scripts/innerHTML-baseline.json';

/** Walk the expression after `=` and stop at a top-level `;` or newline. */
function readExpression(src, start) {
  let i = start;
  let depth = 0;
  let state = 'code'; // code | single | double | template | lineComment | blockComment
  for (; i < src.length; i += 1) {
    const c = src[i];
    const n = src[i + 1];
    if (state === 'lineComment') {
      if (c === '\n') state = 'code';
      continue;
    }
    if (state === 'blockComment') {
      if (c === '*' && n === '/') { state = 'code'; i += 1; }
      continue;
    }
    if (state === 'single' || state === 'double' || state === 'template') {
      if (c === '\\') { i += 1; continue; }
      const quote = state === 'single' ? "'" : state === 'double' ? '"' : '`';
      if (c === quote) state = 'code';
      continue;
    }
    if (c === '/' && n === '/') { state = 'lineComment'; i += 1; continue; }
    if (c === '/' && n === '*') { state = 'blockComment'; i += 1; continue; }
    if (c === "'") { state = 'single'; continue; }
    if (c === '"') { state = 'double'; continue; }
    if (c === '`') { state = 'template'; continue; }
    if (c === '(' || c === '[' || c === '{') { depth += 1; continue; }
    if (c === ')' || c === ']' || c === '}') { if (depth > 0) depth -= 1; continue; }
    if (depth === 0 && c === ';') break;
    if (depth === 0 && (c === '\n' || c === '\r')) break;
  }
  return src.slice(start, i).trim();
}

/** True when the expression contains a top-level string-concatenation operator. */
function hasConcatenation(expr) {
  let state = 'code';
  let depth = 0;
  for (let i = 0; i < expr.length; i += 1) {
    const c = expr[i];
    const n = expr[i + 1];
    if (state === 'lineComment') { if (c === '\n') state = 'code'; continue; }
    if (state === 'blockComment') { if (c === '*' && n === '/') { state = 'code'; i += 1; } continue; }
    if (state === 'single' || state === 'double' || state === 'template') {
      if (c === '\\') { i += 1; continue; }
      const quote = state === 'single' ? "'" : state === 'double' ? '"' : '`';
      if (c === quote) state = 'code';
      continue;
    }
    if (c === '/' && n === '/') { state = 'lineComment'; i += 1; continue; }
    if (c === '/' && n === '*') { state = 'blockComment'; i += 1; continue; }
    if (c === "'") { state = 'single'; continue; }
    if (c === '"') { state = 'double'; continue; }
    if (c === '`') { state = 'template'; continue; }
    if (c === '(' || c === '[' || c === '{') { depth += 1; continue; }
    if (c === ')' || c === ']' || c === '}') { if (depth > 0) depth -= 1; continue; }
    if (c === '+' && depth === 0) return true;
  }
  return false;
}

/**
 * Find raw template-literal / concatenation assignments to `innerHTML`.
 * @returns {Array<{line: number, column: number, expression: string, reason: string}>}
 */
export function findUnsafeInnerHtmlAssignments(source, filename = '<source>') {
  const hits = [];
  const re = /\.innerHTML\s*(\+=|\|\|=|&&=|\?\?=|=)/g;
  let match;
  while ((match = re.exec(source)) !== null) {
    const operator = match[1];
    const expr = readExpression(source, re.lastIndex);
    if (!expr) continue;
    const tagged = /^html\s*`/.test(expr) || /^unsafeHtml\s*\(/.test(expr);
    let reason = null;
    if (operator !== '=' || hasConcatenation(expr)) {
      reason = 'concatenation';
    } else if (!tagged && expr.includes('`')) {
      reason = 'template-literal';
    }
    if (!reason) continue;
    const before = source.slice(0, match.index);
    const line = before.split('\n').length;
    const column = before.length - before.lastIndexOf('\n');
    hits.push({ file: filename, line, column, expression: expr.slice(0, 120), reason });
  }
  return hits;
}

/** Compare a set of {relativePath: source} against the baseline. */
export function diffWithBaseline(sources, baseline) {
  const all = {};
  const newViolations = [];
  for (const [name, source] of Object.entries(sources)) {
    const hits = findUnsafeInnerHtmlAssignments(source, name);
    all[name] = hits.length;
    const allowed = Math.max(0, Number(baseline?.[name] ?? 0));
    if (hits.length > allowed) newViolations.push(...hits.slice(allowed));
  }
  return { counts: all, newViolations };
}

export function collectProductionSources(root = process.cwd()) {
  const out = {};
  const walk = (dir) => {
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) {
        if (entry.name !== '__tests__') walk(full);
      } else if (entry.name.endsWith('.js')) {
        const rel = path.relative(root, full).replace(/\\/g, '/');
        out[rel] = fs.readFileSync(full, 'utf8');
      }
    }
  };
  walk(path.join(root, SRC_ROOT));
  return out;
}

function main() {
  const root = process.cwd();
  const baselinePath = path.join(root, BASELINE_REL);
  const sources = collectProductionSources(root);
  if (process.argv.includes('--update-baseline')) {
    const { counts } = diffWithBaseline(sources, {});
    const kept = Object.fromEntries(Object.entries(counts).filter(([, n]) => n > 0));
    fs.writeFileSync(baselinePath, `${JSON.stringify(kept, null, 2)}\n`, 'utf8');
    console.log(`Baseline updated: ${Object.keys(kept).length} files, ${Object.values(kept).reduce((a, b) => a + b, 0)} known sites.`);
    return;
  }
  let baseline = {};
  try {
    baseline = JSON.parse(fs.readFileSync(baselinePath, 'utf8'));
  } catch {
    console.error(`Missing or invalid ${BASELINE_REL}; run npm run lint:innerHTML:update.`);
    process.exitCode = 1;
    return;
  }
  const { newViolations } = diffWithBaseline(sources, baseline);
  if (newViolations.length === 0) {
    console.log('innerHTML lint: no new unsafe assignments.');
    return;
  }
  for (const v of newViolations) {
    console.error(`${v.file}:${v.line}:${v.column} raw innerHTML ${v.reason}: ${v.expression}`);
  }
  console.error(`innerHTML lint: ${newViolations.length} new violation(s). Use the html tagged template or unsafeHtml().`);
  process.exitCode = 1;
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main();
}
