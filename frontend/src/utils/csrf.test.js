import { http, HttpResponse } from 'msw';
import { describe, expect, it, vi } from 'vitest';
import { api, CSRF_TOKEN, record, server } from '../test/server';
import { clearCsrfToken, getCsrfToken } from './csrf';

describe('getCsrfToken', () => {
  it('fetches the token once and then serves it from the cache', async () => {
    const calls = record();
    server.use(http.get(api('/csrf-token'), calls.handler(() => HttpResponse.json({ csrf_token: 't1' }))));

    expect(await getCsrfToken()).toBe('t1');
    expect(await getCsrfToken()).toBe('t1');

    expect(calls.requests).toHaveLength(1);
    expect(calls.requests[0].url.href).toBe('http://localhost:7001/api/csrf-token');
  });

  it('fetches a new token after the cache is cleared', async () => {
    expect(await getCsrfToken()).toBe(CSRF_TOKEN);
    server.use(http.get(api('/csrf-token'), () => HttpResponse.json({ csrf_token: 't2' })));

    clearCsrfToken();

    expect(await getCsrfToken()).toBe('t2');
  });

  it('rejects when the server refuses, and caches nothing', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    server.use(http.get(api('/csrf-token'), () => new HttpResponse(null, { status: 500 })));

    await expect(getCsrfToken()).rejects.toThrow('Failed to fetch CSRF token');

    server.resetHandlers();
    expect(await getCsrfToken()).toBe(CSRF_TOKEN);
  });
});
