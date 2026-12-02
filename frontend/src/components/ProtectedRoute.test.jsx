import { render, screen } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { api, server } from '../test/server';
import ProtectedRoute from './ProtectedRoute';

const SIGN_IN = '/api/auth?provider=oauth2';

let location;
beforeEach(() => {
  vi.spyOn(console, 'log').mockImplementation(() => {});
  location = { href: 'http://localhost:7001/chat/c1' };
  vi.stubGlobal('location', location);
});

const renderPage = () => render(<ProtectedRoute><p>Secret page</p></ProtectedRoute>);

describe('ProtectedRoute', () => {
  it('shows a spinner, then the page for a signed-in user', async () => {
    server.use(http.get(api('/auth/auth-status'), () => HttpResponse.json({ user: { email: 'alice@example.com' } })));

    renderPage();

    expect(screen.getByText('Loading...')).toBeInTheDocument();
    expect(await screen.findByText('Secret page')).toBeInTheDocument();
    expect(location.href).toBe('http://localhost:7001/chat/c1');
  });

  it.each([
    ['the session has expired', () => new HttpResponse(null, { status: 401 })],
    ['the auth check fails', () => HttpResponse.json({ message: 'boom' }, { status: 500 })]
  ])('sends the user to sign in when %s', async (_label, resolver) => {
    server.use(http.get(api('/auth/auth-status'), resolver));

    renderPage();

    await vi.waitFor(() => expect(location.href).toBe(SIGN_IN));
    expect(screen.queryByText('Secret page')).not.toBeInTheDocument();
  });
});
