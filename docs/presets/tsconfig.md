# tsconfig preset

`presets/tsconfig/tsconfig.base.json` turns on these compiler options (`lang-typescript-types`):

- `strict`, `noUncheckedIndexedAccess`, `exactOptionalPropertyTypes`;
- `noImplicitOverride`, `noFallthroughCasesInSwitch`;
- `verbatimModuleSyntax`, `isolatedModules`, `skipLibCheck`.

The repository sets `target`, `module`, `types` and paths.

## Extend it

The template copies the preset to `.config/ciwf/tsconfig.base.json`. The repository's
`tsconfig.json` extends it:

```json
{
  "extends": "./.config/ciwf/tsconfig.base.json",
  "compilerOptions": {
    "target": "es2024",
    "module": "esnext",
    "moduleResolution": "bundler",
    "types": ["node"]
  },
  "include": ["src"]
}
```

`extends` takes an array when the repository also extends a framework base.

## Check

```bash
tsc --noEmit -p .
```
