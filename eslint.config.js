/**
 * Flat ESLint config for the stdlib web UI (review item O-05).
 *
 * Dynamic markup must go through the `html` tagged template from utils.js, or
 * `unsafeHtml()` for trusted, code-owned markup. Raw template literals and
 * string concatenation must never be assigned to `innerHTML`.
 *
 * ESLint is optional in this repo; the dependency-free, baseline-enforced gate
 * is `npm run lint:innerHTML` (scripts/check-innerhtml.mjs), which CI runs and
 * which fails only on NEW violations. Keep this config in sync with it.
 */
export default [
  {
    files: ['clio/ui/static/src/**/*.js'],
    ignores: ['clio/ui/static/src/__tests__/**'],
    languageOptions: {
      ecmaVersion: 2022,
      sourceType: 'module',
    },
    rules: {
      'no-restricted-syntax': [
        'error',
        {
          selector: "AssignmentExpression[operator='='][left.property.name='innerHTML'] > TemplateLiteral",
          message: 'Use the html tagged template from utils.js (or unsafeHtml for trusted markup) instead of a raw template literal in innerHTML.',
        },
        {
          selector: "AssignmentExpression[operator='+='][left.property.name='innerHTML']",
          message: 'Do not concatenate into innerHTML; render through the html tagged template.',
        },
        {
          selector: "AssignmentExpression[operator='='][left.property.name='innerHTML'] > BinaryExpression[operator='+']",
          message: 'Do not assign string concatenation to innerHTML; use the html tagged template.',
        },
        {
          selector: "AssignmentExpression[operator='='][left.property.name='innerHTML'][right.type='Identifier'][right.name='html']",
          message: 'The html tagged template must be called as a template tag, not assigned as a bare identifier.',
        },
      ],
    },
  },
];
