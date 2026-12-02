import { test as base } from '@playwright/test';
import { BACKEND } from './helpers';

const LOCAL_HOSTS = new Set(['localhost', '127.0.0.1', '[::1]']);
// Must match CLOUDFRONT_DOMAIN and the upload bucket in backend/tests/e2e_server.py and conftest.py.
const CLOUDFRONT_HOST = 'cdn.e2e.test';
const UPLOAD_BUCKET = 'sera-test-uploads';

/**
 * Keep the browser offline: requests to anything but localhost are aborted, except presigned
 * S3 URLs and signed CloudFront URLs, which are answered from the backend's moto bucket.
 */
export async function isolate(context) {
  await context.route((url) => !LOCAL_HOSTS.has(url.hostname), (route) => route.abort('blockedbyclient'));
  await context.route((url) => url.hostname.endsWith('.amazonaws.com'), async (route) => {
    const url = new URL(route.request().url());
    // Virtual-hosted (bucket.s3.amazonaws.com/key) or path style (s3.region.amazonaws.com/bucket/key).
    const virtualHost = url.hostname.match(/^(.+)\.s3[.-]/);
    const [bucket, key] = virtualHost
      ? [virtualHost[1], url.pathname.slice(1)]
      : [url.pathname.split('/')[1], url.pathname.split('/').slice(2).join('/')];
    const response = await route.fetch({ url: `${BACKEND}/__e2e__/s3/${bucket}/${key}`, headers: {} });
    await route.fulfill({ response });
  });
  await context.route((url) => url.hostname === CLOUDFRONT_HOST, async (route) => {
    const key = new URL(route.request().url()).pathname.slice(1);
    const response = await route.fetch({ url: `${BACKEND}/__e2e__/s3/${UPLOAD_BUCKET}/${key}`, headers: {} });
    await route.fulfill({ response });
  });
}

/** A new, isolated browser context, for tests with more than one user. */
export async function newContext(browser) {
  const context = await browser.newContext();
  await isolate(context);
  return context;
}

export const test = base.extend({
  context: async ({ context }, use) => {
    await isolate(context);
    await use(context);
  }
});

export { expect } from '@playwright/test';
