import { defineConfig, devices } from '@playwright/test';

// Browser end-to-end tests. Playwright starts both servers:
// - the backend harness (backend/tests/e2e_server.py): the real Flask app with moto, fakeredis,
//   a scripted Bedrock model and a fake ALB, on localhost:5001;
// - the production frontend build, served by `vite preview` on localhost:7001 with /api proxied
//   to the backend, the same ports as local development.
// Nothing reaches AWS or the internet.
const CI = !!process.env.CI;

export default defineConfig({
  testDir: './e2e',
  timeout: 60_000,
  expect: { timeout: 10_000 },
  fullyParallel: false,
  workers: 1,
  forbidOnly: CI,
  retries: CI ? 1 : 0,
  reporter: CI ? [['list'], ['html', { open: 'never' }]] : 'list',
  use: {
    baseURL: 'http://localhost:7001',
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure'
  },
  projects: [{ name: 'chromium', use: { ...devices['Desktop Chrome'] } }],
  webServer: [
    {
      command: 'uv run --locked python tests/e2e_server.py',
      cwd: '../backend',
      url: 'http://localhost:5001/health',
      reuseExistingServer: !CI,
      timeout: 120_000,
      stdout: 'ignore',
      stderr: 'pipe'
    },
    {
      command: 'npm run build && npx vite preview --port 7001 --strictPort',
      url: 'http://localhost:7001',
      reuseExistingServer: !CI,
      timeout: 120_000
    }
  ]
});
