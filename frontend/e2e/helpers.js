import { expect } from '@playwright/test';

export const BACKEND = 'http://localhost:5001';
export const SELLER = 'sera_sales_person';
export const SA = 'sera_solutions_architect';

let counter = 0;

/** A unique email per test, so tests never share chats. */
export function uniqueEmail(name) {
  counter += 1;
  return `${name}-${Date.now()}-${counter}@example.com`;
}

/** Sign the browser context in as this user, the way the ALB does after Cognito sign-in. */
export async function signIn(context, { email, groups = [SELLER], firstName = 'Test', lastName = 'User' }) {
  const value = Buffer.from(JSON.stringify({ email, groups, first_name: firstName, last_name: lastName }))
    .toString('base64url');
  await context.addCookies([{ name: 'e2e_user', value, domain: 'localhost', path: '/' }]);
}

/** Script the fake model: when the user's message contains `match`, reply with these turns. */
export async function scriptModel(request, match, turns) {
  const response = await request.post(`${BACKEND}/__e2e__/model/scripts`, { data: { match, turns } });
  expect(response.ok()).toBeTruthy();
}

/** The requests the fake model received for messages containing `match`. */
export async function modelCalls(request, match) {
  const response = await request.get(`${BACKEND}/__e2e__/model/calls`, { params: { match } });
  return response.json();
}

export async function addSupportMember(request, seller, member) {
  const response = await request.post(`${BACKEND}/__e2e__/support`, { data: { seller, member } });
  expect(response.ok()).toBeTruthy();
}

/** Pick an option in a Cloudscape Select identified by its form field label. */
export async function choose(page, fieldLabel, optionText) {
  await page.getByRole('button', { name: fieldLabel }).click();
  await page.getByRole('option', { name: optionText }).click();
}

/** Start a chat from the home page and wait for the chat page. Returns the chat ID. */
export async function startChat(page, { name, assistant } = {}) {
  await page.goto('/');
  if (assistant) {
    await page.getByLabel('Select AI Assistant').click();
    await page.getByRole('option', { name: assistant }).click();
  }
  await page.getByRole('button', { name: 'Start New Chat' }).click();
  const dialog = page.getByRole('dialog', { name: 'Name Your Chat' });
  await dialog.getByPlaceholder('e.g., ACME Corp Migration').fill(name);
  await dialog.getByRole('button', { name: 'Create Chat' }).click();
  await page.waitForURL(/\/chat\/[0-9a-f-]+$/);
  return page.url().split('/').pop();
}

/** Type a message in the chat input and send it with Enter. */
export async function sendMessage(page, text) {
  const input = page.getByPlaceholder(/Type your message|Ask about/);
  await input.fill(text);
  await input.press('Enter');
}

/** Open the Documents panel on the chat page. */
export async function openDocuments(page) {
  const header = page.getByRole('button', { name: /^Documents \(\d+\)$/ });
  if ((await header.getAttribute('aria-expanded')) !== 'true') await header.click();
}
