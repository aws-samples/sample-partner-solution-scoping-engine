import { expect, test } from './fixtures';
import { signIn, uniqueEmail } from './helpers';

test('an anonymous visitor is sent to sign in', async ({ page }) => {
  const signInRequest = page.waitForRequest((request) => request.url().includes('/api/auth?provider=oauth2'));

  await page.goto('/chats');

  await signInRequest;
});

test('a signed-in seller sees the home page', async ({ page, context }) => {
  const email = uniqueEmail('alice');
  await signIn(context, { email, firstName: 'Alice', lastName: 'Ng' });

  const authStatus = page.waitForResponse((response) => response.url().endsWith('/api/auth/auth-status'));
  await page.goto('/');

  expect((await (await authStatus).json()).user).toMatchObject({ email, display_name: 'Alice Ng', is_sales_person: true });
  await expect(page.getByText("Hi! I'm SERA")).toBeVisible();
  await expect(page.getByText('No recent chats')).toBeVisible();
  await expect(page.getByRole('button', { name: 'Start New Chat' })).toBeEnabled();
});

test('a user without a SERA role is refused', async ({ page, context }) => {
  await signIn(context, { email: uniqueEmail('mallory'), groups: ['some_other_group'] });

  const status = page.waitForResponse((response) => response.url().endsWith('/api/personas'));
  await page.goto('/');

  expect((await status).status()).toBe(403);
  await expect(page.getByText('Failed to load personas. Please try again later.').first()).toBeVisible();
  await expect(page.getByRole('button', { name: 'Start New Chat' })).toBeDisabled();
});
