import { http, HttpResponse } from 'msw';
import { setupServer } from 'msw/node';

// The app calls the API two ways: apiClient uses VITE_API_URL (http://localhost:5001/api by default),
// and some components fetch relative '/api/...' paths. The '*' prefix matches both origins.
export const api = (path) => `*/api${path}`;

export const CSRF_TOKEN = 'csrf-test-token';

// Handlers every test can rely on. Tests add their own with server.use().
export const server = setupServer(
  http.get(api('/csrf-token'), () => HttpResponse.json({ csrf_token: CSRF_TOKEN }))
);

/**
 * Records each request a handler receives, so tests can check method, URL, headers and body.
 * Usage: const calls = record(); server.use(http.post(api('/x'), calls.handler(() => HttpResponse.json({}))));
 */
export function record() {
  const requests = [];
  return {
    requests,
    handler: (resolver) => async (info) => {
      const body = info.request.method === 'GET' ? null : await info.request.clone().text();
      requests.push({
        method: info.request.method,
        url: new URL(info.request.url),
        headers: info.request.headers,
        body: body && info.request.headers.get('content-type')?.includes('application/json') ? JSON.parse(body) : body
      });
      return resolver(info);
    }
  };
}
