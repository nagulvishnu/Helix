// Playwright config for CODRA IDE workspace validation
// One worker only, as required by the project

module.exports = {
  testDir: './tests',
  testMatch: /.*\.spec\.js$/,
  fullyParallel: false,
  workers: 1,
  reporter: 'list',
  // Start CODRA for the run (deterministic mode, throwaway data directory) unless
  // one is already listening. State-based readiness: Playwright waits for the
  // URL to answer, no fixed sleeps.
  webServer: {
    command: 'python -m helix --port 8080',
    url: 'http://127.0.0.1:8080/api/health',
    reuseExistingServer: true,
    timeout: 60000,
    env: {
      HELIX_DATA_DIR: require('path').join(require('os').tmpdir(), 'codra-e2e', 'data'),
      HELIX_WORKSPACES_DIR: require('path').join(require('os').tmpdir(), 'codra-e2e', 'workspaces'),
      HELIX_BROWSER: '0',
    },
  },
  use: {
    baseURL: 'http://127.0.0.1:8080',
    trace: 'on-first-retry',
    screenshot: 'only-on-failure',
  },
  projects: [
    {
      name: 'desktop',
      use: { viewport: { width: 1440, height: 900 } },
    },
    {
      name: 'tablet',
      use: { viewport: { width: 834, height: 1112 } },
    },
    {
      name: 'mobile',
      use: { viewport: { width: 390, height: 844 } },
    },
  ],
};
