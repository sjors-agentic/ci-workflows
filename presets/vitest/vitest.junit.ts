// Shared vitest defaults for CI. A repository copies this file to .config/ciwf/vitest.junit.ts and
// merges it into its own config (docs/presets/vitest.md):
//
//   import { defineConfig, mergeConfig } from 'vitest/config';
//   import ciwf from './.config/ciwf/vitest.junit';
//   export default mergeConfig(ciwf, defineConfig({ test: { include: ['src/**/*.test.ts'] } }));
//
// actions/test passes its own --reporter and --retry flags, and they win over this file.
import { defineConfig } from 'vitest/config';

export default defineConfig({
  test: {
    reporters: process.env.CI ? ['default', 'junit'] : ['default'],
    outputFile: { junit: 'junit.xml' },
    // A retry hides a flake from the author, so it runs in the merge queue only.
    retry: process.env.CI_EVENT === 'merge_group' ? 2 : 0,
    coverage: { provider: 'v8' },
  },
});
