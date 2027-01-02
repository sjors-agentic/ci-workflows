# Changelog

## [3.17.0](https://github.com/sjors-agentic/ci-workflows/compare/v3.16.0...v3.17.0) (2027-01-02)


### Features

* **cargo-dist-evidence:** wait for a merge_group run that is still going ([#302](https://github.com/sjors-agentic/ci-workflows/issues/302)) ([6ca5943](https://github.com/sjors-agentic/ci-workflows/commit/6ca59439fc84c46497ad20634c36e24b229b39b8))


### Bug Fixes

* **cargo-dist-dispatch:** find the version bump anywhere in a multi-commit push ([#307](https://github.com/sjors-agentic/ci-workflows/issues/307)) ([19b5da2](https://github.com/sjors-agentic/ci-workflows/commit/19b5da2cd1577c4f6f495e11544194462cdfec54))

## [3.16.0](https://github.com/sjors-agentic/ci-workflows/compare/v3.15.0...v3.16.0) (2027-01-01)


### Features

* **build:** library-only maturin wheels, manylinux compatibility and sdist-only builds ([#297](https://github.com/sjors-agentic/ci-workflows/issues/297)) ([50a0904](https://github.com/sjors-agentic/ci-workflows/commit/50a09045fcc1fa510d63c805b2966b429239a721))
* **release-verified-run:** wait for a merge_group run that is still going ([#300](https://github.com/sjors-agentic/ci-workflows/issues/300)) ([ce5aac7](https://github.com/sjors-agentic/ci-workflows/commit/ce5aac7b28bd30a0f50066717978d75bf91cde2c))

## [3.15.0](https://github.com/sjors-agentic/ci-workflows/compare/v3.14.0...v3.15.0) (2027-01-01)


### Features

* **cargo-dist-tag:** fail without ruleset-pins unless allow-unpinned is set ([#294](https://github.com/sjors-agentic/ci-workflows/issues/294)) ([99975ad](https://github.com/sjors-agentic/ci-workflows/commit/99975ad6a57804b2edbac68df914d2fb8e6c3e48))

## [3.14.0](https://github.com/sjors-agentic/ci-workflows/compare/v3.13.1...v3.14.0) (2026-12-31)


### Features

* cargo-dist releases: dispatch the release PR's merge commit, prove CI with exact-SHA evidence, sign as a dist publish job ([#273](https://github.com/sjors-agentic/ci-workflows/issues/273)) ([8b3a144](https://github.com/sjors-agentic/ci-workflows/commit/8b3a144c797617ef38e2d2c59177d7d15d6d0197))

## [3.13.1](https://github.com/sjors-agentic/ci-workflows/compare/v3.13.0...v3.13.1) (2026-12-31)


### Bug Fixes

* **pins:** accept GitHub's $/ self-repository reference, as dist's generated release.yml uses ([#288](https://github.com/sjors-agentic/ci-workflows/issues/288)) ([fb0c259](https://github.com/sjors-agentic/ci-workflows/commit/fb0c259ab380c0b5e3d6285adb072aa0d1604952))

## [3.13.0](https://github.com/sjors-agentic/ci-workflows/compare/v3.12.0...v3.13.0) (2026-12-31)


### Features

* **dist-plan:** an action that runs dist plan and checks the generated workflow, for pull requests and merge groups ([#285](https://github.com/sjors-agentic/ci-workflows/issues/285)) ([09e68f3](https://github.com/sjors-agentic/ci-workflows/commit/09e68f37b854341c1016164cf9f9afb68ed49c0d))

## [3.12.0](https://github.com/sjors-agentic/ci-workflows/compare/v3.11.0...v3.12.0) (2026-12-31)


### Features

* **changed-files:** a base-sha output, the base the list was computed against; HEADGREEN guidance in test-tiers ([#279](https://github.com/sjors-agentic/ci-workflows/issues/279)) ([33303fa](https://github.com/sjors-agentic/ci-workflows/commit/33303fa800b72a28e178a4152c9645c0aca1e490))
* **homebrew-tap-test:** an online input for a Linux cask check, and the self-tests' macOS legs off pull requests ([#277](https://github.com/sjors-agentic/ci-workflows/issues/277)) ([f54b118](https://github.com/sjors-agentic/ci-workflows/commit/f54b1185f42e41b1abae8868d87e84008be259b9))
* **renovate:** a cargo-dist preset that bumps cargo-dist-version, for review with the regenerated workflow ([#278](https://github.com/sjors-agentic/ci-workflows/issues/278)) ([c219d05](https://github.com/sjors-agentic/ci-workflows/commit/c219d05fbe2f9f0897796f1ef1b9588665e1af58))


### Bug Fixes

* **release:** catch a Cargo.lock that release-please left stale ([#272](https://github.com/sjors-agentic/ci-workflows/issues/272)) ([282224c](https://github.com/sjors-agentic/ci-workflows/commit/282224cb74f0b7c6c2671511804da43e267fbaf0))

## [3.11.0](https://github.com/sjors-agentic/ci-workflows/compare/v3.10.3...v3.11.0) (2026-12-30)


### Features

* add release-verified-run.yml, fetching the artifacts the merge queue built for a tagged commit ([#269](https://github.com/sjors-agentic/ci-workflows/issues/269)) ([eb154d6](https://github.com/sjors-agentic/ci-workflows/commit/eb154d6531aa928945423cf655c79f2c02389c25))

## [3.10.3](https://github.com/sjors-agentic/ci-workflows/compare/v3.10.2...v3.10.3) (2026-12-30)


### Bug Fixes

* diff merge groups against the base branch, not the entry ahead ([#258](https://github.com/sjors-agentic/ci-workflows/issues/258)) ([03f637a](https://github.com/sjors-agentic/ci-workflows/commit/03f637a5a6bb112a1df1a8e6a369226320fe81f9))
* nightly-since one-week max age, no queue-ref cache saves, refreshing go-build cache ([#257](https://github.com/sjors-agentic/ci-workflows/issues/257)) ([cac96db](https://github.com/sjors-agentic/ci-workflows/commit/cac96db3c730430cccbb425fd26e48446cdbe2d1))
* **plan:** force all on merge_group and push runs no heavy-tier lanes ([#256](https://github.com/sjors-agentic/ci-workflows/issues/256)) ([ff77ed4](https://github.com/sjors-agentic/ci-workflows/commit/ff77ed4fd33d9d4923cb6138c46c66a38454d28b))

## [3.10.2](https://github.com/sjors-agentic/ci-workflows/compare/v3.10.1...v3.10.2) (2026-12-29)


### Bug Fixes

* **homebrew-tap-test:** give brew audit --online the job token ([#251](https://github.com/sjors-agentic/ci-workflows/issues/251)) ([e7a4946](https://github.com/sjors-agentic/ci-workflows/commit/e7a4946ad58a839e7866e45239bf73a37ca70f27))

## [3.10.1](https://github.com/sjors-agentic/ci-workflows/compare/v3.10.0...v3.10.1) (2026-12-24)


### Bug Fixes

* **ci-gate:** check the live PR title before a carried pass ([#248](https://github.com/sjors-agentic/ci-workflows/issues/248)) ([d2ad9f2](https://github.com/sjors-agentic/ci-workflows/commit/d2ad9f2cb4a02eb08898a4d24caf1c6718860a62))

## [3.10.0](https://github.com/sjors-agentic/ci-workflows/compare/v3.9.0...v3.10.0) (2026-12-24)


### Features

* **ci-gate:** carry the verdict forward on metadata-only PR events ([#245](https://github.com/sjors-agentic/ci-workflows/issues/245)) ([ad99e80](https://github.com/sjors-agentic/ci-workflows/commit/ad99e80c4bc241cd3effada250dd4669ef672aa0))

## [3.9.0](https://github.com/sjors-agentic/ci-workflows/compare/v3.8.1...v3.9.0) (2026-12-24)


### Features

* **homebrew-tap-test:** runs-on input, so a tap can run its blocking check on Homebrew for Linux ([#242](https://github.com/sjors-agentic/ci-workflows/issues/242)) ([bbaa8c1](https://github.com/sjors-agentic/ci-workflows/commit/bbaa8c13f89ec9e70897b7364d7a5b9dd2d7bf5e))

## [3.8.1](https://github.com/sjors-agentic/ci-workflows/compare/v3.8.0...v3.8.1) (2026-12-24)


### Bug Fixes

* package-contents passes when every package is unpublishable ([#239](https://github.com/sjors-agentic/ci-workflows/issues/239)) ([9e4624c](https://github.com/sjors-agentic/ci-workflows/commit/9e4624c5d01def5e274d25d3e314bb2c69245192))

## [3.8.0](https://github.com/sjors-agentic/ci-workflows/compare/v3.7.0...v3.8.0) (2026-12-24)


### Features

* package-contents check, off by default ([#236](https://github.com/sjors-agentic/ci-workflows/issues/236)) ([317a222](https://github.com/sjors-agentic/ci-workflows/commit/317a222182e7cf9e353b7f4ee5a47dbf59b309d5))

## [3.7.0](https://github.com/sjors-agentic/ci-workflows/compare/v3.6.0...v3.7.0) (2026-12-23)


### Features

* **lint:** exclude paths from the hygiene checks ([#233](https://github.com/sjors-agentic/ci-workflows/issues/233)) ([96b4e4c](https://github.com/sjors-agentic/ci-workflows/commit/96b4e4c9b6ae93b486bca42f345c45820c5ecc25))

## [3.6.0](https://github.com/sjors-agentic/ci-workflows/compare/v3.5.2...v3.6.0) (2026-12-23)


### Features

* **lint:** complexity and dead-code checks in the lint job, warn first ([#230](https://github.com/sjors-agentic/ci-workflows/issues/230)) ([5137ab7](https://github.com/sjors-agentic/ci-workflows/commit/5137ab761e8899c98755e7720ff33b09f6c0f00c))

## [3.5.2](https://github.com/sjors-agentic/ci-workflows/compare/v3.5.1...v3.5.2) (2026-12-23)


### Bug Fixes

* **build:** drop the Intel macOS target ([#223](https://github.com/sjors-agentic/ci-workflows/issues/223)) ([5b04411](https://github.com/sjors-agentic/ci-workflows/commit/5b044114b9c16945590976decbdbd1acad9c68d3))
* retry and cache pinned tool downloads ([#224](https://github.com/sjors-agentic/ci-workflows/issues/224)) ([76de075](https://github.com/sjors-agentic/ci-workflows/commit/76de075194bcef6a972117c0c1f632e79c6f09af))

## [3.5.1](https://github.com/sjors-agentic/ci-workflows/compare/v3.5.0...v3.5.1) (2026-12-23)


### Bug Fixes

* **static-checks:** run the secrets scan first ([#220](https://github.com/sjors-agentic/ci-workflows/issues/220)) ([b842938](https://github.com/sjors-agentic/ci-workflows/commit/b8429386e93e35b6623d908feba86f3bd8a73c27))

## [3.5.0](https://github.com/sjors-agentic/ci-workflows/compare/v3.4.0...v3.5.0) (2026-12-22)


### Features

* **ci-gate:** fold the title check and the heavy gate into ci-gate, both opt-in ([#211](https://github.com/sjors-agentic/ci-workflows/issues/211)) ([f27d697](https://github.com/sjors-agentic/ci-workflows/commit/f27d6971785c0888dcc01dd42d00cfc49cc746f7))
* **flake-report:** report flaky tests from recent JUnit artifacts ([#206](https://github.com/sjors-agentic/ci-workflows/issues/206)) ([c994061](https://github.com/sjors-agentic/ci-workflows/commit/c994061e1456744c66611b71684799c291bee0a7))
* **static-checks:** run supply-chain, security and secrets-scan as one job ([#209](https://github.com/sjors-agentic/ci-workflows/issues/209)) ([ed2dfd6](https://github.com/sjors-agentic/ci-workflows/commit/ed2dfd651118ea54df8dd30db007866d57da132b))
* **taskfiles:** remote self-test; shared entry points fail closed ([#205](https://github.com/sjors-agentic/ci-workflows/issues/205)) ([8f1fae1](https://github.com/sjors-agentic/ci-workflows/commit/8f1fae1b392c8d077c49db1441573b27760bd5d0))


### Bug Fixes

* check the emitted snippet body for its input; run the non-UTF-8 name test on macOS ([#207](https://github.com/sjors-agentic/ci-workflows/issues/207)) ([c3e0d33](https://github.com/sjors-agentic/ci-workflows/commit/c3e0d33683353f6012a2768db445d8d8a9f7f8b2))
* **pr-title:** pass on events without a pull request ([#214](https://github.com/sjors-agentic/ci-workflows/issues/214)) ([bea7f13](https://github.com/sjors-agentic/ci-workflows/commit/bea7f13091bd5996132edae55d4a4e881f7ba44b))

## [3.4.0](https://github.com/sjors-agentic/ci-workflows/compare/v3.3.0...v3.4.0) (2026-12-22)


### Features

* **presets:** add the prek baseline fragments ([#151](https://github.com/sjors-agentic/ci-workflows/issues/151)) ([e240cf2](https://github.com/sjors-agentic/ci-workflows/commit/e240cf259e218b38625643d84d9cf2fe27b91ce3))

## [3.3.0](https://github.com/sjors-agentic/ci-workflows/compare/v3.2.0...v3.3.0) (2026-12-22)


### Features

* **publish-npm:** add protect-latest to refuse moving latest backward ([#67](https://github.com/sjors-agentic/ci-workflows/issues/67)) ([7fcfb4f](https://github.com/sjors-agentic/ci-workflows/commit/7fcfb4f983fa7c5e2c36890e75c3a80ee157f29c))
* **warm-cache:** opt-in warm-cache.yml guard (lookup-only marker probe, mark after every warm leg, refuses PR, merge-group, dispatch and fork events) ([4bc9776](https://github.com/sjors-agentic/ci-workflows/commit/4bc9776bb1ad579e53152bb4392ad98908ef6288))


### Bug Fixes

* **cache:** a hosted merge_group restores only in lint, security, supply-chain and docs-publish, freeing about 160-270 MB per queue run in Rust repositories near the 10 GB cap; the pool still saves into its host caches ([4bc9776](https://github.com/sjors-agentic/ci-workflows/commit/4bc9776bb1ad579e53152bb4392ad98908ef6288))

## [3.2.0](https://github.com/sjors-agentic/ci-workflows/compare/v3.1.0...v3.2.0) (2026-12-22)


### Features

* **blocks:** exact-head checkout in test-report, plan, contracts, codspeed and homebrew-tap-test ([#188](https://github.com/sjors-agentic/ci-workflows/issues/188)) ([99aaf3b](https://github.com/sjors-agentic/ci-workflows/commit/99aaf3b8674f26e9802769d3e5bd1623d0d74d0e))
* **codspeed:** run walltime on PRs labelled bench:macro (opt-in, same-repo only) ([#187](https://github.com/sjors-agentic/ci-workflows/issues/187)) ([5f9b3d8](https://github.com/sjors-agentic/ci-workflows/commit/5f9b3d8161bd6b2473a5697ca44f941b6228adb3))


### Bug Fixes

* **certify:** fail the reconcile job when a listing read leaves targets unlisted ([#192](https://github.com/sjors-agentic/ci-workflows/issues/192)) ([2b6c59c](https://github.com/sjors-agentic/ci-workflows/commit/2b6c59cedf480b9ecdf0a657941cfdf69f3b99dc))
* **self-test:** check out the exact head for plan-action on release PRs ([#195](https://github.com/sjors-agentic/ci-workflows/issues/195)) ([858902b](https://github.com/sjors-agentic/ci-workflows/commit/858902b53f7066f86ffc75ba004b3c400a3016ad))

## [3.1.0](https://github.com/sjors-agentic/ci-workflows/compare/v3.0.0...v3.1.0) (2026-12-22)


### Features

* **affected:** fail safe on paths nobody owns ([#166](https://github.com/sjors-agentic/ci-workflows/issues/166)) ([879e239](https://github.com/sjors-agentic/ci-workflows/commit/879e2392dac82cc8585772220a1d34a19a4799cc))
* **blocks:** exact-head checkout on release PRs in seven blocks, the rest tracked in [#185](https://github.com/sjors-agentic/ci-workflows/issues/185) ([f4f391d](https://github.com/sjors-agentic/ci-workflows/commit/f4f391d7c36642ea84b19ffb9666aaafaad184ca))
* **ci-wall:** read-only per-run CI wall-time collector ([#170](https://github.com/sjors-agentic/ci-workflows/issues/170)) ([d3e4e2b](https://github.com/sjors-agentic/ci-workflows/commit/d3e4e2b7ff25948a0bf37414c479d8b4755984d5))
* **codspeed:** keep benchmarks inside the pull-request budget ([#167](https://github.com/sjors-agentic/ci-workflows/issues/167)) ([50bfa24](https://github.com/sjors-agentic/ci-workflows/commit/50bfa24c2845b995404bb20aa1c6f0fc356e7a86))
* **heavy:** a shared sharded heavy-tier workflow with its heavy-gate ([#173](https://github.com/sjors-agentic/ci-workflows/issues/173)) ([ab755bf](https://github.com/sjors-agentic/ci-workflows/commit/ab755bf8f9eef05083401da1aefa03ebac97866c))
* **lint:** skip-hooks, prek hook ids to skip ([#172](https://github.com/sjors-agentic/ci-workflows/issues/172)) ([368eb17](https://github.com/sjors-agentic/ci-workflows/commit/368eb17d9ff34a5fac9fbdec5734f369731585d5))
* **nightly-since:** run the full suite at least once a day ([#178](https://github.com/sjors-agentic/ci-workflows/issues/178)) ([acbcbfa](https://github.com/sjors-agentic/ci-workflows/commit/acbcbfa599b9bb0076851d28f3e31425e911127c))
* **plan:** paths-ignore, the exclude-list form of a lane's paths ([#179](https://github.com/sjors-agentic/ci-workflows/issues/179)) ([b5c6855](https://github.com/sjors-agentic/ci-workflows/commit/b5c685531d6008f15d598dc2672f9027c8b788e7))
* **plan:** run the full suite in the merge queue ([#165](https://github.com/sjors-agentic/ci-workflows/issues/165)) ([dac24d2](https://github.com/sjors-agentic/ci-workflows/commit/dac24d2a2b853118f8d6fd250daa6f2b02dcb79f))
* **plan:** single-lane fast path, a lane job that is its own gate ([#161](https://github.com/sjors-agentic/ci-workflows/issues/161)) ([9d5f324](https://github.com/sjors-agentic/ci-workflows/commit/9d5f324a53a7b65b78b91559f93b423c2fcd9c1b))
* **test:** changed-only Bun runs that fail safe on files outside the module graph ([#169](https://github.com/sjors-agentic/ci-workflows/issues/169)) ([630f2cf](https://github.com/sjors-agentic/ci-workflows/commit/630f2cf50086e53956f5a5118b1523983262b1ad))

## [3.0.0](https://github.com/sjors-agentic/ci-workflows/compare/v2.1.0...v3.0.0) (2026-12-21)


### ⚠ BREAKING CHANGES

* the inputs `recipe` (lint.yml), `build-recipe` (docs-publish.yml) and `cel-recipes` (contracts.yml, actions/contracts) are now `task`, `build-task` and `cel-tasks`, the contracts manifest key `cel.recipes` is `cel.tasks`, and they name Task tasks, not just recipes. The `suite` task receives the engine after `--`. A repository needs a Taskfile.yml instead of a justfile when it takes this release.

### Features

* **affected:** add the affected-selection action and workflow ([#141](https://github.com/sjors-agentic/ci-workflows/issues/141)) ([8f11a3e](https://github.com/sjors-agentic/ci-workflows/commit/8f11a3e875b3d47ce27e4e6d6109431d73c63912))
* **bench:** add the bench and codspeed workflows ([#133](https://github.com/sjors-agentic/ci-workflows/issues/133)) ([457e991](https://github.com/sjors-agentic/ci-workflows/commit/457e991bf9830f60a947b665b385bbd8af46a424))
* **changed-files:** add the changed-files composite action ([#124](https://github.com/sjors-agentic/ci-workflows/issues/124)) ([11c8789](https://github.com/sjors-agentic/ci-workflows/commit/11c878943843f685f6f45b276f0311638108bac7))
* **codecov:** add the test-results input for Test Analytics ([#126](https://github.com/sjors-agentic/ci-workflows/issues/126)) ([be1aa04](https://github.com/sjors-agentic/ci-workflows/commit/be1aa0462b8bb6f057ce67d8793f99cf74831979))
* **flake-hunt:** add the nightly and weekly flake hunt workflow ([#134](https://github.com/sjors-agentic/ci-workflows/issues/134)) ([39175a9](https://github.com/sjors-agentic/ci-workflows/commit/39175a9d88adbc0c22293c7f30627a70796ce303))
* **fuzz:** add the fuzz workflow ([#132](https://github.com/sjors-agentic/ci-workflows/issues/132)) ([01fc143](https://github.com/sjors-agentic/ci-workflows/commit/01fc143f9badc96af3647f69b685b5310c2ef3c8))
* **hygiene:** add the opt-in hygiene workflow ([#143](https://github.com/sjors-agentic/ci-workflows/issues/143)) ([703fc09](https://github.com/sjors-agentic/ci-workflows/commit/703fc092bcef29be0c024d9e594b71a7173c623c))
* **lint:** add the shell, spell, docker, patterns, imports, markdown and links parts ([#127](https://github.com/sjors-agentic/ci-workflows/issues/127)) ([e5e120a](https://github.com/sjors-agentic/ci-workflows/commit/e5e120a8b43a399373daa55a6f7a10f794c00c8d))
* **mutation:** add the mutation workflow with diff-plus-tests PR mode and release mode ([#137](https://github.com/sjors-agentic/ci-workflows/issues/137)) ([88c309e](https://github.com/sjors-agentic/ci-workflows/commit/88c309e792826c0fbc7cc0a679b046c9f2205047))
* **plan:** match lane paths with dorny/paths-filter and run the planner as a step ([#144](https://github.com/sjors-agentic/ci-workflows/issues/144)) ([ed922b9](https://github.com/sjors-agentic/ci-workflows/commit/ed922b989ba30936380af6c7751cbc64d1fcdba4))
* **presets:** add the opt-in hygiene presets ([#145](https://github.com/sjors-agentic/ci-workflows/issues/145)) ([955c503](https://github.com/sjors-agentic/ci-workflows/commit/955c503f20fbf43b9d21da3b9448f1e960bea5d0))
* **presets:** add the zizmor preset and document check-jsonschema as the hook ([#125](https://github.com/sjors-agentic/ci-workflows/issues/125)) ([a24de5a](https://github.com/sjors-agentic/ci-workflows/commit/a24de5a000fa070d9ea5645080ca71bbdd5bda94))
* run repository tasks with Task instead of just ([#136](https://github.com/sjors-agentic/ci-workflows/issues/136)) ([dd39cc5](https://github.com/sjors-agentic/ci-workflows/commit/dd39cc5c67e2f5b0d3ecb8bfd55804116919ad00))
* **test-report:** add the test-report workflow ([#129](https://github.com/sjors-agentic/ci-workflows/issues/129)) ([94a89a9](https://github.com/sjors-agentic/ci-workflows/commit/94a89a96d86476727fffbfa337d695a2edd3122c))
* **test:** add the durations, flaky, quarantine, affected and xdist inputs ([#128](https://github.com/sjors-agentic/ci-workflows/issues/128)) ([90e1d29](https://github.com/sjors-agentic/ci-workflows/commit/90e1d29514d14c2183fc9a93ab785215d2cf8404))


### Bug Fixes

* **flake-hunt:** deselect quarantined pytest tests in a plugin, not with -m ([#147](https://github.com/sjors-agentic/ci-workflows/issues/147)) ([a96ecb9](https://github.com/sjors-agentic/ci-workflows/commit/a96ecb9ec93eec0174a463b3942d902a48d4f2e6))
* verifier follow-ups for mutation and test-report ([#154](https://github.com/sjors-agentic/ci-workflows/issues/154)) ([77c3c3b](https://github.com/sjors-agentic/ci-workflows/commit/77c3c3be8de6ad63efeb2013300c599fb20faaa8))

## [2.1.0](https://github.com/sjors-agentic/ci-workflows/compare/v2.0.0...v2.1.0) (2026-12-21)


### Features

* **codeql:** run on published releases, skip private repositories, detect languages ([#123](https://github.com/sjors-agentic/ci-workflows/issues/123)) ([0386a9a](https://github.com/sjors-agentic/ci-workflows/commit/0386a9a28d42ecc6609b5c193d34053d844f0dc7))

## [2.0.0](https://github.com/sjors-agentic/ci-workflows/compare/v1.9.1...v2.0.0) (2026-12-21)


### ⚠ BREAKING CHANGES

* select-runner.yml and actions/route are gone. plan.yml no longer accepts routing, blacksmith-enabled, blacksmith-public, fallback, min-idle-light, min-idle-heavy or the RUNNER_SELECT_APP_KEY secret, and no longer writes runs-on-light, runs-on-heavy, route-*, n-light, n-heavy, trusted or blacksmith. Callers drop their selector jobs and pass runs-on: ${{ vars.CI_RUNNER || '"ubuntu-latest"' }} in a private repository (docs/plan.md#runners).

### Features

* **release:** verify immutable releases end to end ([6b8007a](https://github.com/sjors-agentic/ci-workflows/commit/6b8007ac8791c4d941affe52d5ff01400b7013ea))
* remove the runner selector ([#121](https://github.com/sjors-agentic/ci-workflows/issues/121)) ([3de704b](https://github.com/sjors-agentic/ci-workflows/commit/3de704b4b174440f106484bb32cbfe878d080b60))
* two control hops per run (inline routing, route action, ci-gate action) ([#104](https://github.com/sjors-agentic/ci-workflows/issues/104)) ([4741a78](https://github.com/sjors-agentic/ci-workflows/commit/4741a789d863650c86572664f582bba9898845c6))


### Bug Fixes

* **contracts:** format the passing TypeSpec fixture and retry mise tool installs ([#106](https://github.com/sjors-agentic/ci-workflows/issues/106)) ([deb4692](https://github.com/sjors-agentic/ci-workflows/commit/deb469266930b2d5a395d1d0f2b1802f53520c0b))
* **contracts:** format the passing TypeSpec fixture, retry mise tool installs, guard fixture width ([deb4692](https://github.com/sjors-agentic/ci-workflows/commit/deb469266930b2d5a395d1d0f2b1802f53520c0b))
* harden inline routing and the ci-gate retries adapter (1.10.0 review) ([#108](https://github.com/sjors-agentic/ci-workflows/issues/108)) ([fc08711](https://github.com/sjors-agentic/ci-workflows/commit/fc087116ef2c3896c5ad077419438867f85c5090))

## [1.9.1](https://github.com/sjors-agentic/ci-workflows/compare/v1.9.0...v1.9.1) (2026-12-20)


### Bug Fixes

* **renovate:** keep ci-workflows pins out of the weekly actions group and offer releases at once ([db57180](https://github.com/sjors-agentic/ci-workflows/commit/db57180ee2a1ef0712abaf6570d565b933e1978e))

## [1.9.0](https://github.com/sjors-agentic/ci-workflows/compare/v1.8.0...v1.9.0) (2026-12-20)


### Features

* **rc-gate:** run on pull_request; pull_request_target is deprecated ([89b47c3](https://github.com/sjors-agentic/ci-workflows/commit/89b47c32f5b6a0e17c2cbbb03c6b14e8b09c8a1f))

## [1.8.0](https://github.com/sjors-agentic/ci-workflows/compare/v1.7.0...v1.8.0) (2026-12-20)


### Features

* **renovate:** automerge vulnerability fixes ([19694dc](https://github.com/sjors-agentic/ci-workflows/commit/19694dc5116e42fdfd1a1051f77bef9570f10e20))


### Bug Fixes

* **supply-chain:** retry osv-scanner without Go call analysis on a tool error ([b6f4160](https://github.com/sjors-agentic/ci-workflows/commit/b6f41606c483eae4810baca9dd08111d040e9b61))

## [1.7.0](https://github.com/sjors-agentic/ci-workflows/compare/v1.6.0...v1.7.0) (2026-12-20)


### Features

* **publish:** accept a named environment and add no-verify for crates ([6397431](https://github.com/sjors-agentic/ci-workflows/commit/6397431834885c573f19043fe7871bbddae229f3))
* **renovate:** label routine updates deps:routine ([6f5728b](https://github.com/sjors-agentic/ci-workflows/commit/6f5728b0d48d8dc9a102cb830bdba3eef2ffa146))
* **select-runner:** fixed pool split by POOL_SHARE ([2905c9e](https://github.com/sjors-agentic/ci-workflows/commit/2905c9e4ab1aa9f3f407ab3377c5b73308345b54))
* **select-runner:** light jobs use POOL_SHARE_LIGHT ([8883172](https://github.com/sjors-agentic/ci-workflows/commit/8883172856c288818686b2917f7e43f0174fa976))

## [1.6.0](https://github.com/sjors-agentic/ci-workflows/compare/v1.5.2...v1.6.0) (2026-12-20)


### Features

* **ci-gate:** run fast jobs first and skip slow jobs when a fast job fails ([6fa4fd6](https://github.com/sjors-agentic/ci-workflows/commit/6fa4fd6b01c32237216500c4193dd615494b57ef))

## [1.5.2](https://github.com/sjors-agentic/ci-workflows/compare/v1.5.1...v1.5.2) (2026-12-20)


### Bug Fixes

* **lint:** one cargo check per Rust run, mixed-slash target guard, clippy features ([3331b3a](https://github.com/sjors-agentic/ci-workflows/commit/3331b3a8ab6bd5b7a1cbd4e1670bd32bb10250df))
* **select-runner:** POOL_OFF ignores a pool-label fallback input ([d11fd16](https://github.com/sjors-agentic/ci-workflows/commit/d11fd166c9bf7a53667812b2ffd20fe9b6347992))

## [1.5.1](https://github.com/sjors-agentic/ci-workflows/compare/v1.5.0...v1.5.1) (2026-12-19)


### Bug Fixes

* **supply-chain:** skip unversioned local packages in the pip-audit input ([71bae70](https://github.com/sjors-agentic/ci-workflows/commit/71bae70e78650064beb913e0d2b62c5ac5b50c05))

## [1.5.0](https://github.com/sjors-agentic/ci-workflows/compare/v1.4.0...v1.5.0) (2026-12-19)


### Features

* **select-runner:** POOL_OFF kill switch ([ce2edbb](https://github.com/sjors-agentic/ci-workflows/commit/ce2edbba4ccf6b72b0a0d21f0bf1661f25aefc92))

## [1.4.0](https://github.com/sjors-agentic/ci-workflows/compare/v1.3.0...v1.4.0) (2026-12-19)


### Features

* test tiers, and the heavy tier blocks every release ([31c6702](https://github.com/sjors-agentic/ci-workflows/commit/31c67026cc2eb5974f510c0b8b6e691670b48bc5))

## [1.3.0](https://github.com/sjors-agentic/ci-workflows/compare/v1.2.0...v1.3.0) (2026-12-19)


### Features

* **select-runner:** POOL_FORCE and merge-queue fork trust in the shared selector ([6acc15f](https://github.com/sjors-agentic/ci-workflows/commit/6acc15fca7f05c5aa5dcdb8a68c416c4065f7cee))


### Bug Fixes

* **select-runner:** keep a workflow_dispatch run off the default branch off the pool ([bc12f76](https://github.com/sjors-agentic/ci-workflows/commit/bc12f76318d2601ff66e2a02990ee28e6124b8ff))

## [1.2.0](https://github.com/sjors-agentic/ci-workflows/compare/v1.1.0...v1.2.0) (2026-12-19)


### Features

* **contracts:** contracts check for TypeSpec, JSON Schema, OpenAPI, protobuf, JSON-RPC and CEL ([6f5067c](https://github.com/sjors-agentic/ci-workflows/commit/6f5067cd6cb0b3ec08007589eff7315b6429d961))
* **release:** signing, registry publishers and Homebrew (v2 blocks C, PR 2) ([b61cd4f](https://github.com/sjors-agentic/ci-workflows/commit/b61cd4f7b0f85ab1f36c189d2b6ecb5afa4ecbc2))
* v2 release core (release-candidate, rc-gate, build, attest, provenance) ([a955013](https://github.com/sjors-agentic/ci-workflows/commit/a95501319f13ff0cc2dd394758618e825e79360b))
* v2 test, e2e and plan blocks ([6afbcd8](https://github.com/sjors-agentic/ci-workflows/commit/6afbcd826df3928e0ad863dba433094fb654f3ef))

## [1.1.0](https://github.com/sjors-agentic/ci-workflows/compare/v1.0.1...v1.1.0) (2026-12-19)


### Features

* **presets:** shared config presets and remote prek hooks ([6da7b29](https://github.com/sjors-agentic/ci-workflows/commit/6da7b29ec327dc9ae8054e8c0b2d33cd14a70fc0))
* v2 setup-ci, type check and config check blocks ([6b80b33](https://github.com/sjors-agentic/ci-workflows/commit/6b80b338dc7fbccd95c9419c2267e6ae936f146a))

## [1.0.1](https://github.com/sjors-agentic/ci-workflows/compare/v1.0.0...v1.0.1) (2026-12-19)


### Bug Fixes

* **supply-chain:** export GH_TOKEN to zizmor only in online mode ([f865576](https://github.com/sjors-agentic/ci-workflows/commit/f865576f5dd75e6a57996e46eb77b3e3fd3ad9ad))

## 1.0.0 (2026-12-18)


### Features

* v1 shared workflows, presets and self-test ([0b23e98](https://github.com/sjors-agentic/ci-workflows/commit/0b23e98daf283bff9f0b70f0818a4af67be58976))
