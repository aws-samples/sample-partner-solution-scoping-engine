import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { api, record, server } from '../test/server';
import Approvals from './Approvals';

const OLDER = {
  approval_id: 'aaaaaaaa-1111', approved_by: 'carol@example.com', approved_timestamp: '2025-05-01T10:00:00Z',
  document_ids: ['d1'], action_type: 'completed', comment: ''
};
const NEWER = {
  approval_id: 'bbbbbbbb-2222', approved_by: 'dave@example.com', approved_timestamp: '2025-06-01T10:00:00Z',
  document_ids: ['d1', 'd2'], action_type: 'marked_ready', comment: 'Updated the diagram'
};
const DOCUMENTS = {
  d1: { document_type: 'sow_document', file_size: 2048, created_timestamp: '2025-05-01T09:00:00Z' },
  d2: { document_type: 'diagram', file_size: 1048576, created_timestamp: '2025-06-01T09:00:00Z' }
};

function serve(approvals) {
  server.use(
    http.get(api('/chats/c1'), () => HttpResponse.json({ chat_id: 'c1', approvals })),
    http.get(api('/chats/c1/documents'), () => HttpResponse.json({ success: true, documents: DOCUMENTS }))
  );
}

const cards = () => screen.getAllByTitle('Download').map((b) => b.closest('div[style*="border-radius: 12px"]'));

beforeEach(() => {
  vi.spyOn(console, 'error').mockImplementation(() => {});
});

afterEach(() => {
  delete URL.createObjectURL;
  delete URL.revokeObjectURL;
});

describe('Approvals', () => {
  it('renders nothing without approvals', async () => {
    const calls = record();
    server.use(
      http.get(api('/chats/c1'), calls.handler(() => HttpResponse.json({ chat_id: 'c1' }))),
      http.get(api('/chats/c1/documents'), () => HttpResponse.json({ documents: {} }))
    );

    const { container } = render(<Approvals chatId="c1" />);

    await waitFor(() => expect(calls.requests).toHaveLength(1));
    expect(container).toBeEmptyDOMElement();
  });

  it('lists approvals newest first', async () => {
    serve([OLDER, NEWER]);

    render(<Approvals chatId="c1" />);

    expect(await screen.findByText('Approvals')).toBeInTheDocument();
    expect(cards().map((card) => within(card).getByText(/@example\.com$/).textContent))
      .toEqual(['dave@example.com', 'carol@example.com']);
  });

  it('downloads the approved documents as a ZIP', async () => {
    serve([NEWER]);
    const downloads = record();
    server.use(http.get(api('/chats/c1/approvals/:id/download'), downloads.handler(() => (
      new HttpResponse(new Blob(['zip']), { headers: { 'content-type': 'application/zip' } })
    ))));
    URL.createObjectURL = vi.fn(() => 'blob:approval');
    URL.revokeObjectURL = vi.fn();
    const clicked = [];
    vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function () {
      clicked.push({ href: this.getAttribute('href'), download: this.download });
    });
    render(<Approvals chatId="c1" />);

    await userEvent.click(await screen.findByTitle('Download'));

    await waitFor(() => expect(clicked).toEqual([{ href: 'blob:approval', download: 'approval_bbbbbbbb-2222_documents.zip' }]));
    expect(downloads.requests[0].url.pathname).toBe('/api/chats/c1/approvals/bbbbbbbb-2222/download');
    expect(URL.revokeObjectURL).toHaveBeenCalledWith('blob:approval');
  });

  it('shows the approval details with readable document names', async () => {
    serve([NEWER]);
    render(<Approvals chatId="c1" />);

    await userEvent.click(await screen.findByTitle('View Details'));

    const details = within(screen.getByRole('dialog'));
    expect(details.getByText('Approval #bbbbbbbb')).toBeInTheDocument();
    expect(details.getByText('"Updated the diagram"')).toBeInTheDocument();
    expect(details.getByText('Approved Documents (2)')).toBeInTheDocument();
    expect(details.getByText('SOW Document')).toBeInTheDocument();
    expect(details.getByText('Architecture Diagram')).toBeInTheDocument();
  });
});
