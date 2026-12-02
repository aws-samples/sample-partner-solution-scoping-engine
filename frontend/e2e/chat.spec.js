import { expect, test } from './fixtures';
import { modelCalls, scriptModel, sendMessage, signIn, startChat, uniqueEmail } from './helpers';

test.beforeEach(async ({ context }) => {
  await signIn(context, { email: uniqueEmail('seller'), firstName: 'Sam', lastName: 'Seller' });
});

test('start a chat, stream a reply, and find it again after a reload', async ({ page, request }) => {
  await scriptModel(request, 'serverless data lake', [
    { text: ['For a serverless data lake, ', 'use Amazon S3 with AWS Glue ', 'and Amazon Athena.'] }
  ]);

  const chatId = await startChat(page, { name: 'Acme data lake' });
  await sendMessage(page, 'We need a serverless data lake for clickstream data');

  const chat = page.getByRole('region', { name: 'Chat' });
  await expect(chat.getByText('We need a serverless data lake for clickstream data')).toBeVisible();
  await expect(chat.getByText('For a serverless data lake, use Amazon S3 with AWS Glue and Amazon Athena.')).toBeVisible();

  const [call] = await modelCalls(request, 'serverless data lake');
  expect(call.messages.at(-1).content.at(-1)).toEqual({ type: 'text', text: 'We need a serverless data lake for clickstream data' });

  await page.reload();
  await expect(chat.getByText('For a serverless data lake, use Amazon S3 with AWS Glue and Amazon Athena.')).toBeVisible();
  await expect(page.getByRole('link', { name: 'Acme data lake' })).toBeVisible();
  expect(page.url()).toContain(chatId);
});

test('the stage indicator follows the model', async ({ page, request }) => {
  await scriptModel(request, 'propose an architecture', [
    { tool: 'update_conversation_stage', input: { stage: 'SOLUTION_PROPOSED' } },
    { text: ['Here is the proposed architecture.'] }
  ]);

  await startChat(page, { name: 'Stage test' });
  await expect(page.getByText('Initial', { exact: true })).toBeVisible();

  await sendMessage(page, 'Please propose an architecture');

  await expect(page.getByRole('region', { name: 'Chat' }).getByText('Here is the proposed architecture.')).toBeVisible();
  await expect(page.getByText('Solution Proposed', { exact: true })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Request Review' })).toBeEnabled();
});
