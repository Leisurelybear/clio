import { defineConfig } from 'vitest/config';

export default defineConfig({
  test: {
    environment: 'jsdom',
    setupFiles: ['clio/ui/static/src/__tests__/setup.js'],
    include: ['clio/ui/static/src/__tests__/**/*.test.js'],
    coverage: {
      provider: 'v8',
      include: ['clio/ui/static/src/**/*.js'],
      exclude: ['clio/ui/static/src/__tests__/**'],
      reporter: ['text', 'json-summary'],
      thresholds: {
        // O-06: the frontend suite now covers every production module, with
        // measured values ~67% lines / ~64% statements / ~69% functions /
        // ~58% branches. Keep the gate just below the measurement so it
        // catches regressions without being flaky across Node versions.
        lines: 66,
        statements: 63,
        functions: 67,
        branches: 57,
      },
    },
  },
});
