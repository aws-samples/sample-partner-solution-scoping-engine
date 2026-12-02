import { expect, newContext, test } from './fixtures';
import { addSupportMember, openDocuments, SA, scriptModel, sendMessage, signIn, startChat, uniqueEmail } from './helpers';

const PDF = Buffer.from('%PDF-1.4\n% architecture notes\n');

test('a seller requests a review, an SA approves it, and the seller downloads the approved documents', async ({ browser, request }) => {
  const seller = { email: uniqueEmail('seller'), firstName: 'Sam', lastName: 'Seller' };
  const sa = { email: uniqueEmail('sa'), groups: [SA], firstName: 'Carol', lastName: 'Architect' };
  await addSupportMember(request, seller.email, sa.email);
  await scriptModel(request, 'design the platform', [
    { tool: 'update_conversation_stage', input: { stage: 'SOLUTION_PROPOSED' } },
    { text: ['Here is the proposed platform design.'] }
  ]);

  // Seller: get to a proposed solution with a document, then request a review.
  const sellerContext = await newContext(browser);
  await signIn(sellerContext, seller);
  const sellerPage = await sellerContext.newPage();
  const chatId = await startChat(sellerPage, { name: 'Platform review' });
  await sellerPage.locator('input[type="file"]').setInputFiles([{ name: 'Architecture.pdf', mimeType: 'application/pdf', buffer: PDF }]);
  await sendMessage(sellerPage, 'Please design the platform');
  await expect(sellerPage.getByText('Here is the proposed platform design.')).toBeVisible();

  await sellerPage.getByRole('button', { name: 'Request Review' }).click();
  const requestDialog = sellerPage.getByRole('dialog', { name: 'Request Review - Add Comment' });
  await requestDialog.getByRole('textbox').fill('Please check the DR design');
  await requestDialog.getByRole('button', { name: 'Request Review' }).click();
  await expect(sellerPage.getByText('Requested', { exact: true })).toBeVisible();

  // SA: take the review from the queue and approve it as-is.
  const saContext = await newContext(browser);
  await signIn(saContext, sa);
  const saPage = await saContext.newPage();
  await saPage.goto('/sa-review');
  const row = saPage.getByRole('row', { name: /Platform review/ });
  await expect(row).toBeVisible();
  await row.getByRole('button', { name: 'Take Review' }).click();
  await saPage.waitForURL((url) => /\/chat\//.test(url.pathname) && !url.pathname.endsWith(chatId));
  await expect(saPage.getByText('In Progress', { exact: true })).toBeVisible();

  await saPage.getByRole('button', { name: 'Approve As-Is' }).click();
  const approveDialog = saPage.getByRole('dialog', { name: 'Approve As-Is - Add Comment' });
  await expect(approveDialog.getByText('Documents to be approved:')).toBeVisible();
  await expect(approveDialog.locator('.document-row-hover')).toHaveCount(1);
  await approveDialog.getByRole('textbox').fill('Looks good');
  await approveDialog.getByRole('button', { name: 'Approve As-Is' }).click();
  await expect(saPage.getByText('OK As Is', { exact: true })).toBeVisible();

  // Seller: sees the outcome and downloads the approved documents.
  await sellerPage.reload();
  await expect(sellerPage.getByText('SA Review: ', { exact: false })).toBeVisible();
  await expect(sellerPage.getByText(/has reviewed this chat and approved the solution/)).toBeVisible();
  await expect(sellerPage.getByText('OK As Is', { exact: true })).toBeVisible();

  // The approval card shows the approver; its Download button returns a ZIP of the approved documents.
  await openDocuments(sellerPage);
  const approval = sellerPage.getByText(sa.email, { exact: true }).locator('..');
  const download = sellerPage.waitForEvent('download');
  await approval.getByTitle('Download').click();
  const file = await download;
  expect(file.suggestedFilename()).toMatch(/^approval_.+_documents\.zip$/);
  const zip = await streamToBuffer(await file.createReadStream());
  expect(zip.subarray(0, 4)).toEqual(Buffer.from('PK\x03\x04', 'binary'));
  expect(zip.includes(Buffer.from('Architecture.pdf'))).toBe(true);

  await sellerContext.close();
  await saContext.close();
});

async function streamToBuffer(stream) {
  const chunks = [];
  for await (const chunk of stream) chunks.push(chunk);
  return Buffer.concat(chunks);
}
