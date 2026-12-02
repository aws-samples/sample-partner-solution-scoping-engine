import { act, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { api, record, server } from '../test/server';
import ConversationStage from './ConversationStage';

// Chats the fake API serves from GET /chats/:id. Tests change them to simulate the backend.
let chats;
let actions;

beforeEach(() => {
  for (const level of ['log', 'debug', 'error']) vi.spyOn(console, level).mockImplementation(() => {});
  chats = {};
  actions = record();
  server.use(
    http.get(api('/chats/:id'), ({ params }) => (
      chats[params.id] ? HttpResponse.json(chats[params.id]) : HttpResponse.json({ error: 'Chat not found' }, { status: 404 })
    )),
    http.post(api('/sa-review/request'), actions.handler(async ({ request }) => {
      const { chat_id: id, comment } = await request.json();
      chats[id].review_status = 'requested';
      return HttpResponse.json({ success: true, system_message: `Review requested from Solutions Architect - Comment: ${comment}` });
    })),
    http.post(api('/sa-review/cancel-request'), actions.handler(async ({ request }) => {
      const { chat_id: id } = await request.json();
      chats[id].review_status = 'cancelled';
      return HttpResponse.json({ success: true, system_message: 'Review request cancelled' });
    })),
    http.post(api('/sa-review/actions'), actions.handler(async ({ request }) => {
      const { sa_copy_chat_id: id } = await request.json();
      chats[id].review_status = 'complete_no_changes';
      return HttpResponse.json({ success: true });
    }))
  );
  window.refreshRecentChats = vi.fn();
});

afterEach(() => {
  delete window.refreshRecentChats;
  vi.useRealTimers();
});

function renderStage(chat, props = {}) {
  chats.c1 = { chat_id: 'c1', ...chat };
  const onAddSystemMessage = vi.fn();
  render(<ConversationStage chatId="c1" onAddSystemMessage={onAddSystemMessage} {...props} />);
  return { onAddSystemMessage };
}

const button = (name) => screen.getByRole('button', { name });
const dialog = () => within(screen.getByRole('dialog'));

describe('ConversationStage for the chat owner', () => {
  it.each([
    ['INITIAL', 'none', 'Initial', 'Not Eligible', false, false],
    ['GATHERING_INFO', undefined, 'Gathering Info', 'Not Eligible', false, false],
    ['SOLUTION_PROPOSED', 'none', 'Solution Proposed', 'Ready to Request', true, false],
    ['SOLUTION_FINALIZED', 'requested', 'Solution Finalized', 'Requested', false, true],
    ['SOLUTION_PROPOSED', 'in_progress', 'Solution Proposed', 'In Progress', false, true],
    ['SOLUTION_PROPOSED', 'ready_for_merge', 'Solution Proposed', 'Ready for Merge', false, false],
    ['SOLUTION_PROPOSED', 'ready_for_user', 'Solution Proposed', 'Approved', false, false],
    ['SOLUTION_PROPOSED', 'rejected', 'Solution Proposed', 'Rejected', true, false],
    ['SOLUTION_PROPOSED', 'complete_no_changes', 'Solution Proposed', 'OK As Is', true, false],
    ['GATHERING_INFO', 'cancelled', 'Gathering Info', 'Cancelled', false, false]
  ])('%s with review %s: shows %s / %s', async (stage, reviewStatus, stageLabel, reviewLabel, canRequest, canCancel) => {
    renderStage({ stage, review_status: reviewStatus });
    await waitFor(() => expect(screen.queryByText('Loading...')).not.toBeInTheDocument());

    expect(screen.getByText(reviewLabel)).toBeInTheDocument();
    expect(screen.getByText(stageLabel)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /^Request (Review|Again!)$/ }).disabled).toBe(!canRequest);
    expect(button('Cancel Review').disabled).toBe(!canCancel);
    expect(screen.queryByRole('button', { name: 'Approve As-Is' })).not.toBeInTheDocument();
  });

  it('requests a review with a comment', async () => {
    const { onAddSystemMessage } = renderStage({ stage: 'SOLUTION_PROPOSED', review_status: 'none' });
    await screen.findByText('Ready to Request');

    await userEvent.click(button('Request Review'));
    expect(dialog().getByText('Request Review - Add Comment')).toBeInTheDocument();
    await userEvent.type(dialog().getByPlaceholderText('Enter your comment here (optional)...'), 'Check the RTO');
    await userEvent.click(dialog().getByRole('button', { name: 'Request Review' }));

    expect(await screen.findByText('Requested')).toBeInTheDocument();
    expect(actions.requests[0].url.pathname).toBe('/api/sa-review/request');
    expect(actions.requests[0].body).toEqual({ chat_id: 'c1', comment: 'Check the RTO' });
    expect(onAddSystemMessage).toHaveBeenCalledWith('Review requested from Solutions Architect - Comment: Check the RTO');
    expect(window.refreshRecentChats).toHaveBeenCalled();
    expect(button('Cancel Review')).toBeEnabled();
  });

  it('cancels a requested review', async () => {
    const { onAddSystemMessage } = renderStage({ stage: 'SOLUTION_PROPOSED', review_status: 'requested' });
    await screen.findByText('Requested');

    await userEvent.click(button('Cancel Review'));
    await userEvent.click(dialog().getByRole('button', { name: 'Submit' }));

    expect(await screen.findByText('Cancelled')).toBeInTheDocument();
    expect(actions.requests[0].body).toEqual({ chat_id: 'c1', comment: '' });
    expect(onAddSystemMessage).toHaveBeenCalledWith('Review request cancelled');
  });

  it('closing the comment dialog sends nothing', async () => {
    renderStage({ stage: 'SOLUTION_PROPOSED', review_status: 'none' });
    await screen.findByText('Ready to Request');

    await userEvent.click(button('Request Review'));
    await userEvent.click(dialog().getByRole('button', { name: 'Close' }));

    expect(actions.requests).toHaveLength(0);
  });

  it('polls a requested review and shows the new status', async () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
    renderStage({ stage: 'SOLUTION_PROPOSED', review_status: 'requested' });
    await screen.findByText('Requested');

    chats.c1.review_status = 'in_progress';
    await act(() => vi.advanceTimersByTimeAsync(5000));

    expect(await screen.findByText('In Progress')).toBeInTheDocument();
  });
});

describe('ConversationStage in an SA review copy', () => {
  const SA_BUTTONS = ['Ready For User', 'Approve As-Is', 'Reject', 'Reassign'];
  const reviewCopy = (status) => ({ stage: 'SOLUTION_PROPOSED', review_status: status, source_chat_id: 'orig' });

  it.each([
    ['in_progress', 'In Progress', true],
    ['ready_for_user', 'Approved', false]
  ])('with status %s shows %s and the SA actions enabled=%s', async (status, label, enabled) => {
    renderStage(reviewCopy(status));

    expect(await screen.findByText(label)).toBeInTheDocument();
    for (const name of SA_BUTTONS) expect(button(name).disabled).toBe(!enabled);
    expect(screen.queryByRole('button', { name: 'Request Review' })).not.toBeInTheDocument();
  });

  it('approves as-is with the documents the SA keeps', async () => {
    server.use(http.get(api('/sa-review/preview-approval/:id'), () => HttpResponse.json({
      success: true,
      documents: [
        { doc_id: 'd1', type: 'sow_document', file_size: 4096, created_timestamp: '2025-05-19T15:30:00', url: 'https://bucket/c1/sow.docx' },
        { doc_id: 'd2', type: 'cloudformation_template', name: 'vpc.yaml', file_size: 2048, created_timestamp: '2025-05-19T15:30:00', url: 'https://bucket/c1/vpc.yaml' }
      ]
    })));
    const { onAddSystemMessage } = renderStage(reviewCopy('in_progress'));
    await screen.findByText('In Progress');

    await userEvent.click(button('Approve As-Is'));
    expect(await dialog().findByText('SOW Document')).toBeInTheDocument();
    const cfn = dialog().getByText('CFN: vpc.yaml').closest('.document-row-hover');
    await userEvent.click(within(cfn).getByRole('button', { name: '×' }));
    expect(dialog().queryByText('CFN: vpc.yaml')).not.toBeInTheDocument();
    await userEvent.type(dialog().getByRole('textbox'), 'Looks good');
    await userEvent.click(dialog().getByRole('button', { name: 'Approve As-Is' }));

    expect(await screen.findByText('OK As Is')).toBeInTheDocument();
    expect(actions.requests[0].body).toEqual({
      action: 'complete_no_changes', sa_copy_chat_id: 'c1', comment: 'Looks good', documentIds: ['d1']
    });
    expect(onAddSystemMessage).toHaveBeenCalledWith('Approved solution as-is - Comment: Looks good');
  });

  it('ends the review when the customer cancels it on the original chat', async () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
    chats.orig = { chat_id: 'orig', review_status: 'in_progress' };
    const { onAddSystemMessage } = renderStage(reviewCopy('in_progress'));
    await screen.findByText('In Progress');

    await act(() => vi.advanceTimersByTimeAsync(10000));
    expect(onAddSystemMessage).not.toHaveBeenCalled();

    chats.orig.review_status = 'cancelled';
    await act(() => vi.advanceTimersByTimeAsync(10000));

    await waitFor(() => expect(onAddSystemMessage).toHaveBeenCalledWith('Review cancelled by customer.'));
    await waitFor(() => expect(actions.requests).toHaveLength(1));
    expect(actions.requests[0].body).toEqual({ chat_id: 'c1', comment: 'Cancelled by customer' });
  });
});
