# vitest preset

`presets/vitest/vitest.junit.ts` sets these options:

- the `junit` reporter beside `default`, when `CI` is set;
- `retry: 2` only when `CI_EVENT` is `merge_group`, and `0` otherwise;
- `coverage.provider = 'v8'`.

## Extend it

The template copies the preset to `.config/ciwf/vitest.junit.ts`. The repository's config merges it:

```ts
import { defineConfig, mergeConfig } from 'vitest/config';
import ciwf from './.config/ciwf/vitest.junit';

export default mergeConfig(ciwf, defineConfig({ test: { include: ['src/**/*.test.ts'] } }));
```

## Retries

actions/test sets `CI_EVENT` itself, and only when its `flaky` input is on and the event is
`merge_group`. The preset therefore retries exactly when the action also lists the retried tests in
the step summary. Outside actions/test, set `CI_EVENT` to the event name yourself. A retry that
nothing lists hides a flaky test.

## Check

```bash
npx vitest run
```
