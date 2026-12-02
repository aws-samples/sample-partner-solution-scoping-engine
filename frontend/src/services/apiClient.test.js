import { http, HttpResponse } from 'msw';
import { File as NodeFile } from 'node:buffer';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { api, CSRF_TOKEN, record, server } from '../test/server';
import apiClient from './apiClient';

beforeEach(() => {
  vi.spyOn(console, 'log').mockImplementation(() => {});
  vi.spyOn(console, 'error').mockImplementation(() => {});
});

describe('apiClient requests', () => {
  it('GET calls the API base URL with cookies and no CSRF token', async () => {
    const csrf = record();
    const calls = record();
    server.use(
      http.get(api('/csrf-token'), csrf.handler(() => HttpResponse.json({ csrf_token: 'unused' }))),
      http.get(api('/chats/c1'), calls.handler(() => HttpResponse.json({ chat_id: 'c1' })))
    );

    expect(await apiClient.get('/chats/c1')).toEqual({ chat_id: 'c1' });

    expect(calls.requests[0].url.href).toBe('http://localhost:5001/api/chats/c1');
    expect(calls.requests[0].headers.get('x-csrftoken')).toBeNull();
    expect(csrf.requests).toHaveLength(0);
  });

  it.each(['post', 'put'])('%s sends JSON with the CSRF token', async (method) => {
    const calls = record();
    server.use(http[method](api('/support/add'), calls.handler(() => HttpResponse.json({ success: true }))));

    expect(await apiClient[method]('/support/add', { support_member_id: 'bob' })).toEqual({ success: true });

    const [request] = calls.requests;
    expect(request.method).toBe(method.toUpperCase());
    expect(request.headers.get('x-csrftoken')).toBe(CSRF_TOKEN);
    expect(request.headers.get('content-type')).toBe('application/json');
    expect(request.body).toEqual({ support_member_id: 'bob' });
  });

  it('DELETE sends the CSRF token', async () => {
    const calls = record();
    server.use(http.delete(api('/chats/c1'), calls.handler(() => new HttpResponse(null, { status: 204 }))));

    expect(await apiClient.delete('/chats/c1')).toBeNull();
    expect(calls.requests[0].headers.get('x-csrftoken')).toBe(CSRF_TOKEN);
  });

  it('still sends the request when the CSRF token cannot be fetched', async () => {
    const calls = record();
    server.use(
      http.get(api('/csrf-token'), () => new HttpResponse(null, { status: 500 })),
      http.post(api('/x'), calls.handler(() => HttpResponse.json({ ok: 1 })))
    );

    expect(await apiClient.post('/x', {})).toEqual({ ok: 1 });
    expect(calls.requests[0].headers.get('x-csrftoken')).toBeNull();
  });

  it('upload sends multipart form data with the CSRF token', async () => {
    const calls = record();
    server.use(http.post(api('/chats/c1/upload'), calls.handler(() => HttpResponse.json({ success: true }))));
    // jsdom replaces FormData and File with versions Node's fetch can't send. Use Node's own,
    // which behave like the browser's native classes.
    const NodeFormData = (await new Response(new URLSearchParams('a=1')).formData()).constructor;
    const form = new NodeFormData();
    form.append('file', new NodeFile(['hello'], 'notes.txt', { type: 'text/plain' }));
    form.append('option', 'read');

    expect(await apiClient.upload('/chats/c1/upload', form)).toEqual({ success: true });

    // Parsing multipart bodies under jsdom fails on recent Node versions, so check the raw body.
    const [request] = calls.requests;
    expect(request.body).toMatch(/name="file"; filename="notes.txt"\r\nContent-Type: text\/plain\r\n\r\nhello\r\n/);
    expect(request.body).toMatch(/name="option"\r\n\r\nread\r\n/);
    expect(request.headers.get('x-csrftoken')).toBe(CSRF_TOKEN);
    expect(request.headers.get('content-type')).toMatch(/^multipart\/form-data; boundary=/);
  });
});

describe('apiClient responses', () => {
  it('returns text for non-JSON responses and null for empty ones', async () => {
    server.use(
      http.get(api('/text'), () => HttpResponse.text('plain')),
      http.get(api('/empty'), () => new HttpResponse(null, { status: 200 }))
    );

    expect(await apiClient.get('/text')).toBe('plain');
    expect(await apiClient.get('/empty')).toBeNull();
  });

  it.each([
    ['a JSON message', HttpResponse.json({ message: 'Chat is locked' }, { status: 409 }), 'Chat is locked'],
    ['a text body', HttpResponse.text('Bad gateway', { status: 502 }), 'Bad gateway'],
    ['no body', new HttpResponse(null, { status: 503, statusText: 'Service Unavailable' }), 'Service Unavailable']
  ])('throws on errors with %s', async (_label, response, message) => {
    server.use(http.get(api('/x'), () => response));

    await expect(apiClient.get('/x')).rejects.toThrow(message);
  });

  it('reports network failures as a connection error', async () => {
    server.use(http.get(api('/x'), () => HttpResponse.error()));

    await expect(apiClient.get('/x')).rejects.toThrow('Network error: Unable to connect to the server');
  });
});

describe('apiClient recovery', () => {
  it('refreshes an invalid CSRF token and retries once', async () => {
    const tokens = ['old-token', 'new-token'];
    const calls = record();
    server.use(
      http.get(api('/csrf-token'), () => HttpResponse.json({ csrf_token: tokens.shift() })),
      http.post(api('/x'), calls.handler(({ request }) => (
        request.headers.get('x-csrftoken') === 'new-token'
          ? HttpResponse.json({ saved: true })
          : HttpResponse.json({ error: 'The CSRF token has expired.' }, { status: 400 })
      )))
    );

    expect(await apiClient.post('/x', { a: 1 })).toEqual({ saved: true });

    expect(calls.requests.map((r) => r.headers.get('x-csrftoken'))).toEqual(['old-token', 'new-token']);
    expect(calls.requests[1].body).toEqual({ a: 1 });
  });

  it('does not retry other 400 errors', async () => {
    const calls = record();
    server.use(http.post(api('/x'), calls.handler(() => HttpResponse.json({ message: 'chat_id is required' }, { status: 400 }))));

    await expect(apiClient.post('/x', {})).rejects.toThrow();
    expect(calls.requests).toHaveLength(1);
  });

  it('retries after a 401 when the session is still valid', async () => {
    let attempts = 0;
    server.use(
      http.get(api('/auth/auth-status'), () => HttpResponse.json({ authenticated: true })),
      http.get(api('/chats'), () => (++attempts === 1
        ? new HttpResponse(null, { status: 401 })
        : HttpResponse.json({ chats: [] })))
    );

    expect(await apiClient.get('/chats')).toEqual({ chats: [] });
    expect(attempts).toBe(2);
  });

  it('sends the user to sign in when the session has expired', async () => {
    const location = { href: 'http://localhost:7001/chat/c1' };
    vi.stubGlobal('location', location);
    server.use(
      http.get(api('/auth/auth-status'), () => new HttpResponse(null, { status: 401 })),
      http.get(api('/chats'), () => new HttpResponse(null, { status: 401 }))
    );

    expect(await apiClient.get('/chats')).toBeNull();
    expect(location.href).toBe('/api/auth?provider=oauth2');
  });
});
