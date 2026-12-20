import pytest
from ciwf import pins, pr_title, runner
from ciwf.cargo import cargo_workspaces
from ciwf.gha import CiwfError

SHA = "3d3c42e5aac5ba805825da76410c181273ba90b1"
DIGEST = "sha256:" + "a" * 64


@pytest.mark.parametrize(
    ("line", "flagged"),
    [
        (f"      - uses: actions/checkout@{SHA} # v7.0.1", False),
        ("      - uses: actions/checkout@v4", True),
        ("    uses: ./.github/workflows/x.yml # zizmor: ignore[self-repository]", False),
        (f"    uses: owner/repo/.github/workflows/x.yml@{SHA}", False),
        ("    uses: owner/repo/.github/workflows/x.yml@main", True),
        (f"      - uses: docker://alpine@{DIGEST}", False),
        ("      - uses: docker://alpine:3", True),
        ("      - uses: 'actions/setup-go@v5'", True),
    ],
)
def test_uses_pins(line, flagged):
    assert bool(pins.check_uses("w.yml", line)) is flagged


def test_uses_pins_read_quoted_keys_and_skip_shell_text():
    workflow = f"""jobs:
  a:
    steps:
      - "uses": actions/checkout@v4
      - name: script
        run: |
          echo "uses: actions/checkout@v4"
          uses: not/an-action@main

      - uses: actions/setup-node@{SHA}
      - run: >-
          uses: still/shell@v1
      - 'uses': actions/cache@v4
"""
    issues = pins.check_uses("w.yml", workflow)
    assert [(i.line, i.ref) for i in issues] == [(4, "actions/checkout@v4"), (13, "actions/cache@v4")]


def test_uses_pins_report_multiline_values_as_unverified_and_ignore_comments():
    workflow = f"""steps:
  - uses: >-
      actions/checkout@v4
  - uses:
      actions/cache@v4
  - uses: actions/setup-go@{SHA} # {{uses: not/real@v1}}
  # - {{uses: commented/out@v1}}
"""
    issues = pins.check_uses("w.yml", workflow)
    assert [(i.line, i.status) for i in issues] == [(2, "unverified"), (4, "unverified")]


def test_uses_pins_see_sibling_keys_after_a_block_scalar_on_the_sequence_line():
    workflow = """steps:
      - name: >-
          Checkout
        uses: actions/checkout@v4
      - |
        uses: shell/text@v1
      - run: echo
"""
    issues = pins.check_uses("w.yml", workflow)
    assert [(i.line, i.ref) for i in issues] == [(4, "actions/checkout@v4")]


def test_uses_pins_treat_quotes_inside_plain_scalars_as_text():
    workflow = f"""steps:
  - name: Install project's dependencies # replaces {{uses: acme/install@v1}}
    run: npm ci
  - name: 'it''s quoted' # {{uses: acme/a@v1}}
  - name: "say \\"hi\\"" # {{uses: acme/b@v1}}
  - {{name: 'a # b', uses: actions/cache@v4}}
  - {{name: it's, uses: actions/setup-go@{SHA}}}
"""
    issues = pins.check_uses("w.yml", workflow)
    assert [(i.line, i.ref) for i in issues] == [(6, "actions/cache@v4")]


def test_uses_pins_read_flow_mappings_across_lines():
    workflow = f"""steps:
  - {{name: a,
     uses: actions/cache@v4}}
  - {{name: b,
     uses: actions/cache@{SHA}}}
  - {{name: c, uses:
       actions/cache@v4}}
  - uses: "actions/setup-go@v5"
"""
    issues = pins.check_uses("w.yml", workflow)
    assert [(i.line, i.ref, i.status) for i in issues] == [
        (3, "actions/cache@v4", "unpinned"),
        (6, "uses", "unverified"),
        (8, "actions/setup-go@v5", "unpinned"),
    ]


def test_uses_pins_check_composite_action_steps():
    action = f"""runs:
  using: composite
  steps:
    - uses: actions/checkout@v4
    - uses: actions/setup-go@{SHA}
    - {{name: cache, uses: actions/cache@v4, with: {{path: x}}}}
    - {{"uses": "actions/setup-node@{SHA}"}}
"""
    issues = pins.check_uses("action.yml", action)
    assert [(i.line, i.ref) for i in issues] == [(4, "actions/checkout@v4"), (6, "actions/cache@v4")]


@pytest.mark.parametrize(
    ("dockerfile", "statuses"),
    [
        (f"FROM alpine@{DIGEST}\n", []),
        ("FROM alpine:3.12\n", ["unpinned"]),
        (f"FROM golang@{DIGEST} AS build\nFROM build\nFROM scratch\n", []),
        # A stage alias only covers later FROM lines, so `build` here is an image from a registry.
        (f"FROM build\nFROM golang@{DIGEST} AS build\n", ["unpinned"]),
        (f"ARG BASE=alpine@{DIGEST}\nFROM $BASE\n", []),
        ("ARG BASE=alpine:3\nFROM ${BASE}\n", ["unpinned"]),
        ("ARG BASE\nFROM $BASE\n", ["unverified"]),
        (f"FROM ${{IMG:-alpine@{DIGEST}}}\n", []),
        (f"FROM --platform=$BUILDPLATFORM node@{DIGEST} AS deps\n", []),
    ],
)
def test_dockerfile_pins(dockerfile, statuses):
    assert [i.status for i in pins.check_dockerfile("Dockerfile", dockerfile)] == statuses


@pytest.mark.parametrize(
    ("cls", "blacksmith", "owner_type", "run_number", "expected"),
    [
        ("light", False, "Organization", 5, "ubuntu-latest"),
        ("light", True, "Organization", 4, "ubuntu-latest"),
        ("light", True, "Organization", 5, "blacksmith-2vcpu-ubuntu-2404"),
        ("heavy", True, "Organization", 5, "blacksmith-4vcpu-ubuntu-2404"),
        ("heavy", True, "User", 5, "ubuntu-latest"),
        ("heavy", True, "", 5, "ubuntu-latest"),
    ],
)
def test_runner_fallback(cls, blacksmith, owner_type, run_number, expected):
    label, _ = runner.fallback_label(cls=cls, override="", blacksmith=blacksmith, owner_type=owner_type, run_number=run_number)
    assert label == expected


@pytest.mark.parametrize("label", ["pool-x86", "pool-x86-large", "Pool-X86", "self-hosted", " pool-x86 "])
def test_pool_off_ignores_pool_label_fallback(label):
    got = runner.fallback_label(
        cls="heavy", override=label, blacksmith=True, owner_type="Organization", run_number=5, pool_off=True
    )
    assert got[0] == "blacksmith-4vcpu-ubuntu-2404"
    assert "names a pool runner" in got[1]


def test_pool_off_pool_label_fallback_without_blacksmith_is_hosted():
    label, _ = runner.fallback_label(
        cls="light", override="pool-x86", blacksmith=False, owner_type="", run_number=5, pool_off=True
    )
    assert label == "ubuntu-latest"


@pytest.mark.parametrize("label", ["ubuntu-24.04", "blacksmith-2vcpu-ubuntu-2404", "macos-latest"])
def test_pool_off_keeps_hosted_fallback(label):
    got = runner.fallback_label(
        cls="light", override=label, blacksmith=True, owner_type="Organization", run_number=5, pool_off=True
    )
    assert got == (label, "fallback input")


def test_pool_label_fallback_kept_without_pool_off():
    got = runner.fallback_label(cls="light", override="pool-x86", blacksmith=True, owner_type="Organization", run_number=5)
    assert got == ("pool-x86", "fallback input")


def test_runner_fallback_input_overrides_blacksmith():
    label, why = runner.fallback_label(
        cls="heavy", override="ubuntu-24.04", blacksmith=True, owner_type="Organization", run_number=5
    )
    assert (label, why) == ("ubuntu-24.04", "fallback input")


@pytest.mark.parametrize(("cls", "labels"), [("light", "pool-x86"), ("heavy", "pool-x86-large")])
def test_runner_class_labels(cls, labels):
    assert runner.pool_labels(cls) == f"self-hosted, linux, x64, {labels}"


def test_runner_rejects_unknown_class():
    with pytest.raises(CiwfError, match="class must be one of"):
        runner.pool_labels("gpu")


@pytest.mark.parametrize(
    "title",
    [
        "feat: add x",
        "fix(beads): catalog refresh fails when offline",
        "feat(api)!: drop v1",
        "ci(.github/workflows): pin",
        "docs(a.b_c-d): x",
    ],
)
def test_pr_title_accepted(title):
    assert pr_title.check(title) == []


@pytest.mark.parametrize(
    ("title", "fragment"),
    [
        ("Add x", "must look like"),
        ("feature: add x", "type 'feature'"),
        ("feat(my scope): x", "no whitespace"),
        ("feat(a(b)): x", "must look like"),
        ("feat(): x", "scope ''"),
        ("feat:  x", "leading or trailing"),
        ("feat(API): x", "must match"),
    ],
)
def test_pr_title_rejected(title, fragment):
    assert any(fragment in e for e in pr_title.check(title))


def test_pr_title_options():
    assert pr_title.check("spec: x", types="feat spec") == []
    assert pr_title.check("feat: x", require_scope=True)
    assert pr_title.check("feat!: x", allow_breaking=False)
    assert pr_title.check("feat: " + "x" * 80, max_length=72)


def test_cargo_workspaces_dedupe_by_workspace_root(tmp_path):
    (tmp_path / "core").mkdir()
    (tmp_path / "core" / "Cargo.lock").write_text("")
    (tmp_path / "sibling").mkdir()
    roots = {"core/Cargo.toml": "core", "core/member/Cargo.toml": "core", "sibling/Cargo.toml": "sibling"}
    ws = cargo_workspaces(list(roots), lambda m: {"workspace_root": str(tmp_path / roots[m])}, str(tmp_path))
    assert ws == [{"target": "core", "locked": True}, {"target": "sibling", "locked": False}]


def test_uses_pins_read_quoted_values_right_after_a_quoted_flow_key():
    workflow = """steps:
  - {"name":"Check out PR #${{ github.event.pull_request.number }}","uses":"actions/checkout@v4"}
  - {'name':'build # 2','uses':'actions/cache@v4'}
"""
    issues = pins.check_uses("w.yml", workflow)
    assert [(i.line, i.ref) for i in issues] == [(2, "actions/checkout@v4"), (3, "actions/cache@v4")]


@pytest.mark.parametrize(
    ("event", "override", "title", "verdict"),
    [
        ("pull_request", "", "Add things", "fail"),
        ("merge_group", "", "", "pass"),
        ("merge_group", "Add things", "", "fail"),
        ("merge_group", "feat: add things", "", "pass"),
        ("pull_request", "feat: add things", "Add things", "pass"),
    ],
)
def test_pr_title_main_events(tmp_path, monkeypatch, event, override, title, verdict):
    out = tmp_path / "out"
    for k, v in {
        "GITHUB_OUTPUT": str(out),
        "CIWF_EVENT": event,
        "CIWF_TITLE": title,
        "CIWF_TITLE_OVERRIDE": override,
        "CIWF_ENFORCE": "false",
    }.items():
        monkeypatch.setenv(k, v)
    assert pr_title.main() == 0
    assert f"verdict={verdict}" in out.read_text()
