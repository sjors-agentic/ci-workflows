"""The prek baseline fragments in presets/prek and the drift check of them (docs/presets/hooks.md#baseline)."""

import json
import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from ciwf_hooks import drift

ROOT = Path(__file__).resolve().parents[1]
PREK = ROOT / "presets" / "prek"
FRAGMENTS = sorted(PREK.glob("*.yaml"))
LINT = yaml.safe_load((ROOT / ".github/workflows/lint.yml").read_text(encoding="utf-8"))["env"]

# hook repository -> the lint.yml pin it pairs with, and how the hook's tag spells that version
PAIRS = {
    "https://github.com/crate-ci/typos": ("TYPOS_VERSION", "v{}"),
    "https://github.com/DavidAnson/markdownlint-cli2": ("MARKDOWNLINT_CLI2_VERSION", "v{}"),
    "https://github.com/shellcheck-py/shellcheck-py": ("SHELLCHECK_VERSION", "v{}.1"),
    "https://github.com/scop/pre-commit-shfmt": ("SHFMT_VERSION", "v{}-1"),
    "https://github.com/AleksaC/hadolint-py": ("HADOLINT_VERSION", "v{}"),
    "https://github.com/astral-sh/ruff-pre-commit": ("RUFF_VERSION", "v{}"),
    "https://github.com/biomejs/pre-commit": ("BIOME_VERSION", "v{}"),
    "https://github.com/golangci/golangci-lint": ("GOLANGCI_LINT_VERSION", "v{}"),
}


def load(name: str) -> dict:
    return yaml.safe_load((PREK / f"{name}.yaml").read_text(encoding="utf-8"))


def repos():
    for f in FRAGMENTS:
        for r in yaml.safe_load(f.read_text(encoding="utf-8"))["repos"]:
            yield f.stem, r


def test_the_language_fragments_exist():
    assert {f.stem for f in FRAGMENTS} == {"base", "rust", "python", "ts", "go", "shell", "docker", "pre-push", "hygiene"}


@pytest.mark.parametrize(("name", "repo"), list(repos()), ids=lambda v: v if isinstance(v, str) else v["repo"])
def test_a_remote_repo_has_a_rev_and_hooks(name, repo):
    assert repo["hooks"], name
    if repo["repo"] in ("local", "builtin"):
        assert "rev" not in repo
    else:
        assert repo["repo"].startswith("https://github.com/")
        assert repo["rev"]


@pytest.mark.parametrize(("url", "pair"), list(PAIRS.items()))
def test_a_hook_rev_is_the_version_lint_yml_runs(url, pair):
    pin, tag = pair
    revs = {r["rev"] for _, r in repos() if r["repo"] == url}
    assert revs == {tag.format(LINT[pin])}


def test_the_pre_push_fragment_is_one_local_hook_that_never_runs_in_the_pre_commit_stage():
    (repo,) = load("pre-push")["repos"]
    assert repo["repo"] == "local"
    (hook,) = repo["hooks"]
    assert hook["id"] == "generated-drift"
    assert hook["stages"] == ["pre-push"]
    assert hook["pass_filenames"] is False
    assert hook["always_run"] is True


RECORDER = """#!/usr/bin/env python3
import json, os, sys
with open(os.environ["RECORD"], "a", encoding="utf-8") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
"""


def hygiene_hooks() -> dict[str, dict]:
    (repo,) = load("hygiene")["repos"]
    return {h["id"]: h for h in repo["hooks"]}


def run_entry(hook: dict, tmp_path: Path, bin_dir: Path, **env: str) -> list[list[str]]:
    """Run a `language: system` hook as prek does (the entry, split like a shell word list, no file names), with
    `bin_dir` first on PATH; the argument lists the recorder saw."""
    record = tmp_path / "record.jsonl"
    record.unlink(missing_ok=True)
    base = {k: v for k, v in os.environ.items() if k not in ("CI", "GITHUB_ACTIONS")}
    run = subprocess.run(
        shlex.split(hook["entry"]),
        cwd=tmp_path,
        env={**base, "PATH": f"{bin_dir}{os.pathsep}{base['PATH']}", "RECORD": str(record), **env},
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    return [json.loads(line) for line in record.read_text(encoding="utf-8").splitlines()] if record.exists() else []


@pytest.fixture
def task_stub(tmp_path) -> Path:
    """A `task` on PATH that only records its arguments."""
    bin_dir = tmp_path / "stub-bin"
    bin_dir.mkdir()
    (bin_dir / "task").write_text(RECORDER, encoding="utf-8")
    (bin_dir / "task").chmod(0o755)
    return bin_dir


def test_the_hygiene_fragment_has_a_pre_commit_and_a_pre_push_hook():
    """Opt-in, never in base.yaml: both hooks need the taskfiles/hygiene.yml include."""
    hooks = hygiene_hooks()
    assert {i: h["stages"] for i, h in hooks.items()} == {"hygiene-staged": ["pre-commit"], "hygiene-deps": ["pre-push"]}
    staged = hooks["hygiene-staged"]
    assert re.search(staged["files"], "src/a.py") and re.search(staged["files"], "web/a.mts")
    assert not re.search(staged["files"], "README.md")
    assert hooks["hygiene-deps"]["always_run"] is True


def test_the_staged_hook_calls_task_hygiene_staged_and_nothing_under_ci(tmp_path, task_stub):
    hook = hygiene_hooks()["hygiene-staged"]
    assert run_entry(hook, tmp_path, task_stub) == [["hygiene:staged"]]
    assert run_entry(hook, tmp_path, task_stub, CI="true") == []


def test_the_pre_push_hook_selects_only_shear_and_vulture(tmp_path, task_stub):
    (argv,) = run_entry(hygiene_hooks()["hygiene-deps"], tmp_path, task_stub)
    assert argv[0] == "hygiene:diff"
    variables = dict(a.split("=", 1) for a in argv[1:])
    assert set(variables) == {"HYGIENE_CHECKS"} and set(variables["HYGIENE_CHECKS"].split()) == {"shear", "vulture"}


@pytest.mark.skipif(shutil.which("task") is None, reason="Task is not installed")
def test_the_hooks_reach_ciwf_hygiene_through_the_shared_taskfile(tmp_path):
    """The real `task` and taskfiles/hygiene.yml, with CIWF_HYGIENE replaced by the recorder: the pre-push hook runs
    `ciwf-hygiene local --mode diff --checks 'shear vulture'`, the pre-commit hook `--mode staged`."""
    (tmp_path / "hygiene.yml").write_text((ROOT / "taskfiles/hygiene.yml").read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "Taskfile.yml").write_text(
        "version: '3.55'\nincludes:\n  hygiene:\n    taskfile: ./hygiene.yml\n    flatten: true\n", encoding="utf-8"
    )
    (tmp_path / "recorder").write_text(RECORDER, encoding="utf-8")
    (tmp_path / "recorder").chmod(0o755)
    real = Path(shutil.which("task") or "").parent
    env = {"CIWF_HYGIENE": str(tmp_path / "recorder")}
    hooks = hygiene_hooks()
    (push,) = run_entry(hooks["hygiene-deps"], tmp_path, real, **env)
    (commit,) = run_entry(hooks["hygiene-staged"], tmp_path, real, **env)
    assert push[:5] == ["local", "--mode", "diff", "--checks", "shear vulture"]
    assert commit[:3] == ["local", "--mode", "staged"]


def write_taskfile(root: Path, include: dict) -> None:
    (root / "Taskfile.yml").write_text(yaml.safe_dump({"version": "3.55", "includes": include}), encoding="utf-8")


HYGIENE_URL = "https://github.com/sjors-agentic/ci-workflows.git//taskfiles/hygiene.yml?ref=v3.6.0"


def test_drift_names_the_taskfile_include_the_hygiene_hooks_need(tmp_path):
    add = (
        "add `hygiene: {taskfile: https://github.com/sjors-agentic/ci-workflows.git//taskfiles/hygiene.yml?ref=v3.6.0, "
        "flatten: true}` to its includes (docs/taskfiles.md)"
    )
    lead = "c.yaml: the hygiene hooks run `task hygiene:staged` and `task hygiene:diff`, but "
    assert drift.check_hygiene_include(tmp_path, "c.yaml", "3.6.0") == [f"{lead}there is no Taskfile.yml; {add}"]
    write_taskfile(tmp_path, {"ci": {"taskfile": "ci.yml", "flatten": True}})
    assert drift.check_hygiene_include(tmp_path, "c.yaml", "3.6.0") == [
        f"{lead}Taskfile.yml does not include taskfiles/hygiene.yml; {add}"
    ]


@pytest.mark.parametrize(
    ("include", "why"),
    [
        ({"h": {"taskfile": HYGIENE_URL}}, "its include `h` is not `flatten: true`, so the tasks are `h:hygiene:staged`"),
        ({"h": HYGIENE_URL}, "its include `h` is not `flatten: true`"),
        ({"h": {"taskfile": HYGIENE_URL, "flatten": True, "internal": True}}, "is `internal: true`"),
        ({"h": {"taskfile": HYGIENE_URL, "flatten": True, "excludes": ["hygiene:diff"]}}, "excludes hygiene:diff"),
        ({"h": {"taskfile": HYGIENE_URL, "flatten": True, "excludes": ["hygiene-run"]}}, "excludes hygiene-run"),
        ({"h": {"taskfile": HYGIENE_URL, "flatten": True, "excludes": ["hygiene-install"]}}, "excludes hygiene-install"),
    ],
)
def test_drift_rejects_an_include_that_does_not_provide_the_hook_tasks(tmp_path, include, why):
    write_taskfile(tmp_path, include)
    (error,) = drift.check_hygiene_include(tmp_path, "c.yaml", "3.6.0")
    assert why in error


def test_drift_requires_every_task_the_hook_tasks_run():
    """HYGIENE_HOOK_DEPS is what hygiene:staged and hygiene:diff run in taskfiles/hygiene.yml: their `task:` calls and
    `deps`, followed to the end."""
    tasks = yaml.safe_load((ROOT / "taskfiles/hygiene.yml").read_text(encoding="utf-8"))["tasks"]
    seen: set[str] = set()
    todo = list(drift.HYGIENE_HOOK_TASKS)
    while todo:
        spec = tasks[todo.pop()]
        called = [c["task"] for c in spec.get("cmds", []) if isinstance(c, dict) and "task" in c] + spec.get("deps", [])
        todo += [t for t in called if t not in seen]
        seen.update(called)
    assert seen == set(drift.HYGIENE_HOOK_DEPS)


def test_drift_accepts_a_flattened_include_of_the_shared_taskfile(tmp_path):
    write_taskfile(tmp_path, {"hygiene": {"taskfile": HYGIENE_URL, "flatten": True, "excludes": ["hygiene:baseline"]}})
    assert drift.check_hygiene_include(tmp_path, "c.yaml", "3.6.0") == []


def test_drift_checks_the_include_only_for_a_repository_that_lists_the_hygiene_fragment(tmp_path):
    """A repository on the other fragments alone needs no Taskfile include."""
    (tmp_path / ".pre-commit-config.yaml").write_text((PREK / "hygiene.yaml").read_text(encoding="utf-8"), encoding="utf-8")

    def include_errors(preset: str) -> list[str]:
        entry = drift.mf.Entry(path=".pre-commit-config.yaml", mode="verified", preset=preset)
        return [e for e in drift._check_entry(tmp_path, drift.presets_dir(), entry, "v3.6.0") if "task hygiene:" in e]

    assert include_errors("prek/pre-push.yaml") == []
    assert len(include_errors("prek/hygiene.yaml")) == 1


def test_the_go_formatter_runs_on_the_staged_files_only():
    hook = load("go")["repos"][0]["hooks"][0]
    assert hook["id"] == "golangci-lint-fmt"
    assert hook["pass_filenames"] is True


def test_the_rust_formatter_only_checks():
    entry = load("rust")["repos"][0]["hooks"][0]["entry"]
    assert entry.endswith("--check")


def test_check_jsonschema_rev_is_the_one_the_docs_show():
    revs = {r["rev"] for _, r in repos() if "check-jsonschema" in r["repo"]}
    docs = (ROOT / "docs/presets/hooks.md").read_text(encoding="utf-8")
    assert all(f"rev: {rev}" in docs for rev in revs)


def test_generated_files_are_excluded_from_every_hook():
    exclude = re.compile(load("base")["exclude"])
    for generated in drift.GENERATED:
        assert exclude.search(generated), generated
    for owned in drift.OWNED:
        assert not exclude.search(owned), owned


def test_typos_hook_excludes_what_the_shared_typos_toml_excludes():
    exclude = next(h["exclude"] for _, r in repos() for h in r["hooks"] if h["id"] == "typos")
    pattern = re.compile(exclude)
    for skipped in ("a/testdata/x.txt", "vendor/y.go", "logo.svg", "app.js.map", "x.min.js", "x.min.css"):
        assert pattern.search(skipped), skipped
    assert not pattern.search("src/main.rs")
    shared = (ROOT / "presets/typos/typos.toml").read_text(encoding="utf-8")
    for glob in ("**/testdata/**", "**/vendor/**", "*.svg", "*.min.js", "*.min.css", "*.map"):
        assert f'"{glob}"' in shared


def test_the_standalone_markdownlint_config_has_the_shared_rules():
    text = (PREK / "markdownlint-cli2.jsonc").read_text(encoding="utf-8")
    standalone = json.loads("\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("//")))
    shared = yaml.safe_load((ROOT / "presets/markdownlint/markdownlint.yaml").read_text(encoding="utf-8"))
    assert standalone["config"] == shared
    assert "CHANGELOG.md" in standalone["ignores"]


BASE = load("base")


def config(**overrides) -> dict:
    cfg = yaml.safe_load(yaml.safe_dump(BASE))
    for r in cfg["repos"]:
        if r["repo"].endswith("/ci-workflows"):
            r["rev"] = "v2.1.0"
    cfg.update(overrides)
    return cfg


def test_drift_passes_the_baseline_itself_and_extras():
    cfg = config()
    cfg["repos"][1]["hooks"][0]["args"] = ["--different"]
    cfg["repos"].append({"repo": "local", "hooks": [{"id": "own"}]})
    assert drift.check_prek("c.yaml", cfg, BASE, "v2.1.0") == []


def test_drift_passes_a_newer_tag_and_a_commit_sha():
    cfg = config()
    cfg["repos"][1]["rev"] = "v1.60.0"
    cfg["repos"][2]["rev"] = "a" * 40
    assert drift.check_prek("c.yaml", cfg, BASE, "v2.1.0") == []


@pytest.mark.parametrize("rev", ["main", "v1.53.0-rc.1", "v1.53.0-preview.1", "v1.53.0-nightly", "v1.52.9", "stable"])
def test_drift_rejects_a_branch_a_prerelease_and_an_older_tag(rev):
    cfg = config()
    cfg["repos"][1]["rev"] = rev
    errors = drift.check_prek("c.yaml", cfg, BASE, "v2.1.0")
    assert len(errors) == 1
    assert "crate-ci/typos" in errors[0]


def test_drift_orders_packaging_suffixes_like_shfmt_tags():
    def key(rev: str) -> tuple:
        result = drift._version(rev)
        assert result is not None
        return result

    assert key("v3.15.1-1") > key("v3.15.0-1")
    assert key("v3.15.0-rc.1") < key("v3.15.0-1")
    assert key("v3.15.0") > key("v3.15.0-rc.1")
    assert key("v3.15.0-preview.1") < key("v3.15.0-1") and key("v3.15.0-nightly") < key("v3.15.0")
    assert key("v3.15.0-1") > key("v3.15.0")
    assert drift._version("main") is None


def test_drift_names_an_older_tag_a_missing_hook_and_a_missing_repo():
    cfg = config()
    cfg["repos"][1]["rev"] = "v1.2.0"
    cfg["repos"][2]["hooks"] = []
    cfg["repos"] = [r for r in cfg["repos"] if "zizmor" not in r["repo"]]
    errors = drift.check_prek("c.yaml", cfg, BASE, "v2.1.0")
    assert any("crate-ci/typos is at 'v1.2.0', older than the baseline 'v1.53.0'" in e for e in errors)
    assert any("markdownlint-cli2 lacks the hook markdownlint-cli2" in e for e in errors)
    assert any("lacks the repo https://github.com/zizmorcore/zizmor-pre-commit" in e for e in errors)


def test_drift_ignores_an_older_pin_that_supplies_only_extra_hooks():
    cfg = config()
    cfg["repos"].append({"repo": "https://github.com/crate-ci/typos", "rev": "v1.0.0", "hooks": [{"id": "typos-src"}]})
    assert drift.check_prek("c.yaml", cfg, BASE, "v2.1.0") == []
    cfg["repos"][1]["hooks"] = []
    cfg["repos"].append({"repo": "https://github.com/crate-ci/typos", "rev": "v1.0.0", "hooks": [{"id": "typos"}]})
    assert any("older than the baseline" in e for e in drift.check_prek("c.yaml", cfg, BASE, "v2.1.0"))


def test_drift_ties_the_ciwf_rev_to_the_manifest_version():
    cfg = config()
    assert drift.check_prek("c.yaml", cfg, BASE, "v2.2.0") == [
        "c.yaml: https://github.com/sjors-agentic/ci-workflows is at 'v2.1.0', the manifest's ciwf version is 'v2.2.0'"
    ]


def test_drift_needs_the_commit_msg_hook_type():
    cfg = config(default_install_hook_types=["pre-commit"])
    assert "c.yaml: default_install_hook_types lacks 'commit-msg'" in drift.check_prek("c.yaml", cfg, BASE, "v2.1.0")


def test_drift_compares_the_exclude_by_what_it_matches():
    check = lambda exclude: drift.check_prek("c.yaml", config(exclude=exclude), BASE, "v2.1.0")
    assert check(BASE["exclude"]) == []
    # An equivalent pattern in two alternatives, and an extra one, pass.
    assert (
        check(
            r"(^|/)(CHANGELOG\.md|\.release-please-manifest\.json)$|(^|/)[^/]*\.lock$|(^|/)(package-lock\.json|pnpm-lock\.yaml|bun\.lockb?|go\.sum)$|^vendor/"
        )
        == []
    )
    # The baseline text followed by more text can match nothing: a substring test would pass it.
    assert check(BASE["exclude"] + "never")[0].startswith("c.yaml: top-level exclude does not skip")
    assert check(r"^x$")[0].startswith("c.yaml: top-level exclude does not skip the generated files")
    assert check(None)[0].startswith("c.yaml: lacks the top-level exclude")
    assert check("(")[0].startswith("c.yaml: top-level exclude does not compile")
    assert check(r".*")[0].endswith("which stay in scope")


def test_drift_needs_the_commit_only_default_stage_and_the_stages_the_fragment_sets():
    assert BASE["default_stages"] == ["pre-commit"]
    cfg = config(default_stages=["pre-commit", "pre-push"])
    assert any("default_stages must be" in e for e in drift.check_prek("c.yaml", cfg, BASE, "v2.1.0"))
    # typos declares pre-push upstream, so the baseline overrides its stages.
    cfg = config()
    del cfg["repos"][1]["hooks"][0]["stages"]
    assert any("hook typos must have stages ['pre-commit']" in e for e in drift.check_prek("c.yaml", cfg, BASE, "v2.1.0"))


# Hooks whose upstream manifest declares the pre-push stage, by repository.
UPSTREAM_PRE_PUSH = {
    "https://github.com/crate-ci/typos": {"typos"},
    "https://github.com/scop/pre-commit-shfmt": {"shfmt"},
    "builtin": {"trailing-whitespace", "end-of-file-fixer"},
}


def test_no_baseline_hook_runs_on_a_push_except_the_pre_push_fragment():
    # Remote hooks that declare pre-push upstream must override their stages here.
    seen = set()
    for name, repo in repos():
        for hook in repo["hooks"]:
            if hook["id"] in UPSTREAM_PRE_PUSH.get(repo["repo"], ()):
                assert hook["stages"] == ["pre-commit"], (name, hook)
                seen.add(hook["id"])
    assert seen == {"typos", "shfmt", "trailing-whitespace", "end-of-file-fixer"}


def test_the_pre_push_hook_must_stay_on_pre_push():
    base = load("pre-push")
    cfg = {"repos": [{"repo": "local", "hooks": [{"id": "generated-drift", "entry": "just x", "stages": ["pre-commit"]}]}]}
    errors = drift.check_prek("c.yaml", cfg, base, "v2.1.0")
    assert errors == ["c.yaml: local hook generated-drift must have stages ['pre-push']"]
    cfg["repos"][0]["hooks"][0]["stages"] = ["pre-push"]
    assert drift.check_prek("c.yaml", cfg, base, "v2.1.0") == []


def consumer_config(entry: str) -> dict:
    """What docs/presets/hooks.md#baseline tells a consumer to build: the base's top-level keys and the repos of every
    fragment, with the pre-push hooks' `entry` supplied. A remote repo becomes a local one whose hooks keep their id,
    `stages`, `always_run` and `files`/`exclude`, and fail if they run, so prek fetches nothing. A hook that sets no
    `stages` of its own and declares pre-push in its upstream manifest gets the manifest's stages, as prek would use them."""
    merged = {k: v for k, v in load("base").items() if k != "repos"}
    merged["repos"] = []
    for fragment in FRAGMENTS:
        for repo in load(fragment.stem)["repos"]:
            for hook in repo["hooks"]:
                if hook["id"] in ("generated-drift", "hygiene-deps"):
                    hook["entry"] = entry
            if repo["repo"] not in ("local", "builtin"):
                keep = ("id", "stages", "always_run", "files", "exclude")
                upstream = UPSTREAM_PRE_PUSH.get(repo["repo"], ())
                repo = {
                    "repo": "local",
                    "hooks": [
                        {
                            "stages": ["pre-commit", "pre-push"] if h["id"] in upstream else None,
                            **{k: v for k, v in h.items() if k in keep},
                            "name": h["id"],
                            "entry": "false",
                            "language": "system",
                        }
                        for h in repo["hooks"]
                    ],
                }
                for h in repo["hooks"]:
                    if h["stages"] is None:
                        del h["stages"]
            merged["repos"].append(repo)
    return merged


def effective_stages(hook: dict, cfg: dict) -> set[str] | None:
    """The stages prek 0.6.1 runs a hook in: its own `stages`, else the config's `default_stages`, else every stage
    (None). Checked with `prek run --hook-stage pre-push`: a hook with neither runs, one under default_stages: [pre-commit] does not."""
    stages = hook.get("stages", cfg.get("default_stages"))
    return None if stages is None else set(stages)


def test_only_the_drift_hook_and_the_opt_in_hygiene_hook_are_configured_for_a_push():
    cfg = consumer_config("true")
    on_push = {h["id"] for r in cfg["repos"] for h in r["hooks"] if (s := effective_stages(h, cfg)) is None or "pre-push" in s}
    assert on_push == {"generated-drift", "hygiene-deps"}


@pytest.mark.skipif(shutil.which("prek") is None, reason="prek is not installed")
def test_a_push_runs_the_generated_drift_and_hygiene_hooks_and_no_formatter(tmp_path):
    (tmp_path / ".pre-commit-config.yaml").write_text(yaml.safe_dump(consumer_config("true")), encoding="utf-8")
    unformatted = {"format_me.py": b"a = 1   \r\n", "notes.md": b"trailing  \r\nno final newline"}
    for name, content in unformatted.items():
        (tmp_path / name).write_bytes(content)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)

    run = subprocess.run(
        ["prek", "run", "--hook-stage", "pre-push", "--all-files", "--verbose"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )

    assert run.returncode == 0, run.stdout + run.stderr
    assert set(re.findall(r"^- hook id: (\S+)$", run.stdout, re.MULTILINE)) == {"generated-drift", "hygiene-deps"}
    for name, content in unformatted.items():
        assert (tmp_path / name).read_bytes() == content
