# Security policy

## Reporting a vulnerability

Report a vulnerability in these workflows through a
[private security advisory](https://github.com/srobroek/ci-workflows/security/advisories/new).
Do not open a public issue.

## Intentionally vulnerable fixtures

Everything under `fixtures/` exists to prove that the scanners fire. The
lockfiles pin known-vulnerable versions, the fixture workflows are unsafe on
purpose, and `fixtures/secrets/canary.txt` holds a canary string that only the
self-test's own gitleaks rule matches. Nothing under `fixtures/` is built,
installed or run outside the self-test.

Dependabot and code scanning alerts for `fixtures/**` are dismissed as
"vulnerable code is not actually used". Renovate ignores `fixtures/**`, and
CodeQL's config excludes it.
