import { expect, test } from './fixtures';
import { BACKEND, modelCalls, openDocuments, scriptModel, sendMessage, signIn, startChat, uniqueEmail } from './helpers';

const PDF = Buffer.from('%PDF-1.4\n% e2e test file\n');
const JPEG = Buffer.from([0xff, 0xd8, 0xff, 0xe0, 0x00, 0x10, 0x4a, 0x46, 0x49, 0x46, 0x00, 0x01, 0xff, 0xd9]);

test.beforeEach(async ({ context }) => {
  await signIn(context, { email: uniqueEmail('uploader') });
});

async function attach(page, files) {
  await page.locator('input[type="file"]').setInputFiles(files);
  for (const file of files) {
    await expect(page.getByRole('button', { name: `Remove ${file.name}` })).toBeVisible();
  }
}

test('an attached file is stored and sent to the model', async ({ page, request }) => {
  await scriptModel(request, 'review the attached requirements', [{ text: ['I read your requirements document.'] }]);
  await startChat(page, { name: 'Upload test' });

  await attach(page, [{ name: 'Requirements.pdf', mimeType: 'application/pdf', buffer: PDF }]);
  await sendMessage(page, 'Please review the attached requirements');

  const chat = page.getByRole('region', { name: 'Chat' });
  await expect(chat.getByText('I read your requirements document.')).toBeVisible();
  await expect(chat.getByText('Uploaded Files (1):')).toBeVisible();
  await expect(chat.getByRole('link', { name: 'Requirements.pdf' })).toBeVisible();

  const [call] = await modelCalls(request, 'review the attached requirements');
  expect(call.messages.at(-1).content).toContainEqual({ type: 'document', name: 'Requirements', format: 'pdf' });

  // The upload is listed under Documents, and downloading it opens the stored file.
  await openDocuments(page);
  const tile = page.locator('.document-tile').filter({ hasText: 'Requirements' });
  await expect(tile).toBeVisible();
  const popup = page.waitForEvent('popup');
  const fileResponse = page.context().waitForEvent('response', (r) => r.url().startsWith('https://cdn.e2e.test/'));
  await tile.getByTitle('Download').click();
  await popup;
  const response = await fileResponse;
  const url = new URL(response.url());
  expect(url.hostname).toBe('cdn.e2e.test');
  expect(url.pathname).toMatch(/\/uploads\/Requirements\.pdf$/);
  expect(['versionId', 'Signature', 'Key-Pair-Id'].every((param) => url.searchParams.has(param))).toBe(true);
  expect(response.status()).toBe(200);
  expect(response.headers()['content-type']).toBe('application/pdf');
  // The PDF viewer keeps the body, so read the same object from the backend's bucket.
  const stored = await request.get(`${BACKEND}/__e2e__/s3/sera-test-uploads${url.pathname}`);
  expect(await stored.body()).toEqual(PDF);
});

test('POC funding files the rules are unsure about are classified by the user', async ({ page, request }) => {
  await scriptModel(request, 'check my POC request', [{ text: ['Starting the POC funding review.'] }]);
  await startChat(page, { name: 'POC test', assistant: 'APN Funding Assistant' });

  await attach(page, [
    { name: 'Acme proposal.pdf', mimeType: 'application/pdf', buffer: PDF },
    { name: 'whiteboard.jpg', mimeType: 'image/jpeg', buffer: JPEG }
  ]);
  await sendMessage(page, 'Please check my POC request');

  // The .jpg only matches a required type by extension, so SERA asks.
  const dialog = page.getByRole('dialog', { name: 'Classify Files for Analysis' });
  await expect(dialog).toBeVisible();
  await expect(dialog.getByText('POC Funding Requirements:')).toBeVisible();
  await dialog.getByRole('row', { name: /whiteboard\.jpg/ }).getByRole('button').click();
  await page.getByRole('option', { name: /^Architecture Diagram/ }).click();
  await dialog.getByRole('button', { name: 'Continue with Classifications' }).click();

  await expect(page.getByRole('region', { name: 'Chat' }).getByText('Starting the POC funding review.')).toBeVisible();
  const [call] = await modelCalls(request, 'check my POC request');
  const text = call.messages.at(-1).content.find((block) => block.type === 'text').text;
  expect(text).toContain('**POC Funding Documents Uploaded:**');
  expect(text).toMatch(/- SOW Document: \[Acme proposal\.pdf\]/);
  expect(text).toMatch(/- Architecture Diagram: !\[whiteboard\.jpg\]/);
  expect(call.messages.at(-1).content.filter((block) => block.type !== 'text')).toEqual([]);
});
