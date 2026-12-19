# gitleaks preset

`presets/gitleaks/gitleaks.toml` keeps the gitleaks default rules (`useDefault = true`) and skips
the `.beads/`, `node_modules/`, `target/`, `.venv/` and `.terraform/` trees.

## Extend it

The template copies the preset to `.config/ciwf/gitleaks.toml`. The repository's
`.gitleaks.toml` extends it:

```toml
title = "repository"

[extend]
path = ".config/ciwf/gitleaks.toml"
```

Add repository rules and allowlists to `.gitleaks.toml`. A `.gitleaksignore` stays in the
repository.

gitleaks reads `[extend] path` from the working directory, not from the config file's
directory. Run gitleaks from the repository root. `secrets-scan.yml` and the prek hook do.

## Check

```bash
gitleaks dir . --config .gitleaks.toml --redact
```
