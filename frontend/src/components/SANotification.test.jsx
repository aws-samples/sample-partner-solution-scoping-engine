import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { api, CSRF_TOKEN, record, server } from '../test/server';
import SANotification from './SANotification';

const READY = {
  status: 'ready_for_merge',
  sa_reviewer: 'Carol',
  message: 'Your solutions architect (Carol) has reviewed this chat and suggested improvements.'
};
const APPROVED = {
  status: 'complete_no_changes',
  sa_reviewer: 'Carol',
  message: 'Your solutions architect (Carol) has reviewed this chat and approved the solution.'
};

function notify(notification) {
  server.use(http.get(api('/sa-review/notification/:chatId'), () => HttpResponse.json({ success: true, notification })));
}

beforeEach(() => {
  vi.spyOn(console, 'error').mockImplementation(() => {});
});

describe('SANotification', () => {
  it.each(['no_notification', 'not_owner'])('shows nothing for %s', async (status) => {
    const calls = record();
    server.use(http.get(api('/sa-review/notification/:chatId'), calls.handler(() => (
      HttpResponse.json({ success: true, notification: { status } })
    ))));

    const { container } = render(<SANotification chatId="c1" />);

    await waitFor(() => expect(calls.requests).toHaveLength(1));
    expect(calls.requests[0].url.pathname).toBe('/api/sa-review/notification/c1');
    expect(container).toBeEmptyDOMElement();
  });

  it('accepts suggested changes', async () => {
    notify(READY);
    const merges = record();
    server.use(http.post(api('/sa-review/merge'), merges.handler(() => HttpResponse.json({ success: true, merged: 3 }))));
    const onMergeComplete = vi.fn();
    render(<SANotification chatId="c1" onMergeComplete={onMergeComplete} />);

    expect(await screen.findByText('SA Review: Carol')).toBeInTheDocument();
    expect(screen.getByText(READY.message)).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Accept Changes' }));

    await waitFor(() => expect(screen.queryByText('SA Review: Carol')).not.toBeInTheDocument());
    expect(merges.requests[0].body).toEqual({ chat_id: 'c1' });
    expect(merges.requests[0].headers.get('x-csrftoken')).toBe(CSRF_TOKEN);
    expect(onMergeComplete).toHaveBeenCalledWith({ success: true, merged: 3 });
  });

  it('keeps the notification when the merge fails', async () => {
    notify(READY);
    server.use(http.post(api('/sa-review/merge'), () => HttpResponse.json({ success: false, error: 'conflict' })));
    const onMergeComplete = vi.fn();
    render(<SANotification chatId="c1" onMergeComplete={onMergeComplete} />);

    await userEvent.click(await screen.findByRole('button', { name: 'Accept Changes' }));

    await waitFor(() => expect(screen.getByRole('button', { name: 'Accept Changes' })).toBeEnabled());
    expect(screen.getByText('SA Review: Carol')).toBeInTheDocument();
    expect(onMergeComplete).not.toHaveBeenCalled();
  });

  it('only offers Dismiss for an approval, and dismissing hides it', async () => {
    notify(APPROVED);
    const dismissals = record();
    server.use(http.post(api('/sa-review/dismiss'), dismissals.handler(() => HttpResponse.json({ success: true }))));
    render(<SANotification chatId="c1" />);

    expect(await screen.findByText(APPROVED.message)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Accept Changes' })).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Dismiss' }));

    await waitFor(() => expect(screen.queryByText(APPROVED.message)).not.toBeInTheDocument());
    expect(dismissals.requests[0].body).toEqual({ chat_id: 'c1' });
  });

  it('shows nothing when the check fails', async () => {
    server.use(http.get(api('/sa-review/notification/:chatId'), () => HttpResponse.error()));

    const { container } = render(<SANotification chatId="c1" />);

    await waitFor(() => expect(console.error).toHaveBeenCalled());
    expect(container).toBeEmptyDOMElement();
  });
});
