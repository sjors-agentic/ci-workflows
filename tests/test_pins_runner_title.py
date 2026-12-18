import pytest
from ciwf import pins, pr_title, runner
from ciwf.gha import CiwfError
from ciwf.supply_run import cargo_workspaces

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
    ("private", "run_number", "heavy", "expected"),
    [
        (False, 3, False, "ubuntu-latest"),
        (True, 4, False, "ubuntu-latest"),
        (True, 5, False, "blacksmith-2vcpu-ubuntu-2404"),
        (True, 5, True, "blacksmith-4vcpu-ubuntu-2404"),
        (True, 6, True, "ubuntu-latest"),
    ],
)
def test_runner_fallback_parity(private, run_number, heavy, expected):
    assert runner.fallback_label(private=private, run_number=run_number, heavy=heavy, fallback="ubuntu-latest") == expected


def test_runner_public_uses_the_callers_fallback():
    assert runner.fallback_label(private=False, run_number=1, heavy=False, fallback="ubuntu-24.04") == "ubuntu-24.04"


def test_runner_rejects_unknown_pool():
    with pytest.raises(CiwfError, match="labels must be one of"):
        runner.pool_labels("pool-gpu")
    assert runner.pool_labels("pool-x86-large") == "self-hosted, linux, x64, pool-x86-large"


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
