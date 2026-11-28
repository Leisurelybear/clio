import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, expect, it } from 'vitest';

describe('application bootstrap', () => {
  it('exchanges a URL API token for the cookie before initializing the notification center', () => {
    const source = readFileSync(resolve(process.cwd(), 'clio/ui/static/src/main.js'), 'utf8');
    const initStart = source.indexOf('async function init()');
    const tokenExchange = source.indexOf('establishApiToken(urlToken)', initStart);
    const notificationInit = source.indexOf('initNotificationCenter();', initStart);

    expect(initStart).toBeGreaterThanOrEqual(0);
    expect(tokenExchange).toBeGreaterThan(initStart);
    expect(tokenExchange).toBeLessThan(notificationInit);
    expect(source).not.toContain("sessionStorage.setItem('api_token'");
  });
});
