// Self-test fixture for actions/e2e-web: the composite exports the served URL as BASE_URL.
import { defineConfig, devices } from "@playwright/test";

export default defineConfig({
  testDir: "tests",
  retries: 0,
  use: { baseURL: process.env.BASE_URL },
  projects: [
    { name: "chromium", use: { ...devices["Desktop Chrome"] } },
    { name: "firefox", use: { ...devices["Desktop Firefox"] } },
  ],
});
// scratch
