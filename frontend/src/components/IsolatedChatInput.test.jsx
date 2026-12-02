import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import IsolatedChatInput from './IsolatedChatInput';

function setup(props = {}) {
  const onSendMessage = vi.fn();
  render(<IsolatedChatInput onSendMessage={onSendMessage} isLoading={false} isConnected {...props} />);
  return {
    onSendMessage,
    user: userEvent.setup(),
    textbox: screen.getByRole('textbox'),
    send: screen.getByRole('button', { name: 'Send message' })
  };
}

describe('IsolatedChatInput', () => {
  it('sends with the button and clears the input', async () => {
    const { user, textbox, send, onSendMessage } = setup();
    expect(send).toBeDisabled();

    await user.type(textbox, 'Design a data lake');
    await user.click(send);

    expect(onSendMessage).toHaveBeenCalledExactlyOnceWith('Design a data lake');
    expect(textbox).toHaveValue('');
  });

  it('sends on Enter and adds a line on Shift+Enter', async () => {
    const { user, textbox, onSendMessage } = setup();

    await user.type(textbox, 'line one{Shift>}{Enter}{/Shift}line two');
    expect(onSendMessage).not.toHaveBeenCalled();
    expect(textbox).toHaveValue('line one\nline two');

    await user.keyboard('{Enter}');
    expect(onSendMessage).toHaveBeenCalledExactlyOnceWith('line one\nline two');
  });

  it('does not send blank text', async () => {
    const { user, textbox, send, onSendMessage } = setup();

    await user.type(textbox, '   {Enter}');

    expect(onSendMessage).not.toHaveBeenCalled();
    expect(send).toBeDisabled();
  });

  it('sends an empty message when files are attached', async () => {
    const { user, send, onSendMessage } = setup({ selectedFiles: [{ name: 'sow.pdf' }] });

    await user.click(send);

    expect(onSendMessage).toHaveBeenCalledExactlyOnceWith('');
  });

  it.each([
    ['loading', { isLoading: true }],
    ['disconnected', { isConnected: false }],
    ['disabled', { disabled: true }]
  ])('locks the input while %s', (_label, props) => {
    const { textbox, send } = setup({ selectedFiles: [{ name: 'sow.pdf' }], ...props });

    expect(textbox).toBeDisabled();
    expect(send).toBeDisabled();
  });

  it.each([
    [{}, 'Type your message...'],
    [{ pocMode: true }, 'Ask about POC funding or upload documents for analysis...'],
    [{ wafrMode: true }, 'Ask about WAFR or upload architecture documents for assessment...'],
    [{ disabled: true, pocMode: true }, 'Chat is disabled during review']
  ])('placeholder for %o', (props, placeholder) => {
    const { textbox } = setup(props);
    expect(textbox).toHaveAttribute('placeholder', placeholder);
  });
});
