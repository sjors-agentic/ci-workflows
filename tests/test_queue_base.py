"""The merge_group diff base (ciwf.changed_base.queue_base): every consumer diffs a merge group against its base
branch, never `merge_group.base_sha`, which is the entry ahead in the queue.

The queue here is main (M), entry A, which changes uv.lock, and entry B on A, which changes only notes.md. B's
merge group is under test. Each consumer gets the base its own action or workflow wires in, so a consumer still
wired to `base_sha` sees only B's file.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
from fnmatch import fnmatch
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml
from ciwf import affected, bench, changed_base, contracts, hygiene, plan, supply_plan
from ciwf.gha import CiwfError
from gha_expr import condition, render
from ghfake import Fake, FakeApi
from test_bench import inputs as bench_inputs

REPO_ROOT = Path(__file__).resolve().parent.parent
BASE_SHA = "${{ github.event.merge_group.base_sha }}"
QUEUE_SHA = "${{ steps.queue-base.outputs.sha }}"
LANES = {
    "lanes": {"area_a": {"paths": ["uv.lock"]}, "area_b": {"paths": ["notes.md"]}, "smoke": {"paths": ["smoke.txt"]}},
    "force": {"merge_group": ["smoke"]},
}
# A `gh` that answers the one compare call the workflow steps make, from the queue's own repository.
FAKE_GH = """#!/usr/bin/env bash
set -euo pipefail
[ -z "${FAKE_GH_FAIL:-}" ] || { echo '{"message":"Not Found"}'; exit 1; }
[ -z "${FAKE_GH_ANSWER+set}" ] || { echo "$FAKE_GH_ANSWER"; exit 0; }
[ "$1" = api ] && [[ "$2" == repos/o/r/compare/main...* ]] && [ "$3 $4" = "--jq .merge_base_commit.sha" ] || exit 2
git -C "$FAKE_GH_REPO" merge-base refs/heads/main "${2##*...}"
"""


class Queue:
    def __init__(self, repo, scratch: Path, monkeypatch, *, schema: bool = False) -> None:
        self.repo, self.scratch, self.monkeypatch = repo, scratch, monkeypatch
        repo.write("uv.lock", "version = 1\n")
        repo.write("notes.md", "one\n")
        repo.write("smoke.txt", "smoke\n")
        if schema:
            repo.write("schemas/a.schema.json", "{}\n")
        repo.commit("main")
        self.main = self.rev("HEAD")
        repo.git("checkout", "-q", "--detach")
        repo.write("uv.lock", "version = 2\n")
        if schema:
            repo.git("rm", "-q", "schemas/a.schema.json")
        repo.commit("entry A")
        self.ahead = self.rev("HEAD")
        repo.write("notes.md", "two\n")
        repo.commit("entry B")
        self.head = self.rev("HEAD")
        self.api = Fake()
        self.event = scratch / "event.json"
        self.event.write_text(
            json.dumps({"merge_group": {"base_sha": self.ahead, "base_ref": "refs/heads/main", "head_sha": self.head}}),
            encoding="utf-8",
        )
        bin_dir = scratch / "bin"
        bin_dir.mkdir()
        (bin_dir / "gh").write_text(FAKE_GH, encoding="utf-8")
        (bin_dir / "gh").chmod(0o755)
        self.bin = bin_dir
        for key, value in {
            "GITHUB_EVENT_PATH": str(self.event),
            "GITHUB_EVENT_NAME": "merge_group",
            "GITHUB_REPOSITORY": "o/r",
            "GITHUB_WORKSPACE": str(repo.path),
            "GH_TOKEN": "t",
        }.items():
            monkeypatch.setenv(key, value)
        monkeypatch.delenv("CIWF_MERGE_GROUP_BASE", raising=False)

        def api(*_args, **_kwargs) -> FakeApi:
            fake = FakeApi(self.api)
            fake.merge_base_override = {self.head: repo.git("merge-base", "refs/heads/main", self.head).strip()}
            return fake

        monkeypatch.setattr(changed_base, "Api", api, raising=False)

    def rev(self, name: str) -> str:
        return self.repo.git("rev-parse", name).strip()

    def output(self, name: str = "out") -> Path:
        path = self.scratch / name
        path.write_text("", encoding="utf-8")
        self.monkeypatch.setenv("GITHUB_OUTPUT", str(path))
        return path

    def outputs(self, path: Path) -> dict[str, str]:
        return dict(line.split("=", 1) for line in path.read_text(encoding="utf-8").splitlines() if "=" in line)

    def resolve(self, *args: str) -> str:
        """`changed_base queue`, as the actions' queue-base step runs it."""
        out = self.output("queue-out")
        self.monkeypatch.setattr(sys, "argv", ["changed_base", "queue", *args])
        assert changed_base.main() == 0
        return self.outputs(out)["sha"]

    def wired(self, action: str, step_id: str, var: str = "CIWF_MERGE_GROUP_BASE") -> str | None:
        """What actions/<action> puts in `var` for the step, on this merge group. None: the step does not set it."""
        steps = action_steps(action)
        (step,) = [s for s in steps if s.get("id") == step_id]
        expr = step["env"].get(var)
        if expr is None:
            return None
        if expr in (BASE_SHA, "${{ github.event.merge_group.base_sha || '' }}"):
            return self.ahead
        assert QUEUE_SHA in expr, expr
        (queue,) = [s for s in steps if s.get("id") == "queue-base"]
        assert queue["env"]["GH_TOKEN"] == "${{ github.token }}"
        assert "github.event_name == 'merge_group'" in queue["if"]
        assert "changed_base queue" in queue["run"]
        return self.resolve(*(["--no-history"] if "--no-history" in queue["run"] else []))

    def set_base(self, action: str, step_id: str) -> None:
        base = self.wired(action, step_id)
        if base is not None:
            self.monkeypatch.setenv("CIWF_MERGE_GROUP_BASE", base)

    def bash(self, step: dict, values: dict[str, str], *, cwd: Path | None = None, **extra: str) -> subprocess.CompletedProcess:
        """A workflow or action step's script, its env expressions read from `values` (unlisted: empty)."""
        env = {k: values.get(str(v), "" if "${{" in str(v) else str(v)) for k, v in step.get("env", {}).items()}
        env = {**os.environ, **env, "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}", **extra}
        env |= {"FAKE_GH_REPO": str(self.repo.path), "RUNNER_TEMP": str(self.scratch)}
        env["GITHUB_STEP_SUMMARY"] = str(self.scratch / "summary.md")
        return subprocess.run(
            ["bash", "-e", "-c", step["run"]], cwd=cwd or self.repo.path, env=env, capture_output=True, text=True, check=False
        )

    def event_values(self) -> dict[str, str]:
        return {
            "${{ github.event_name }}": "merge_group",
            "${{ github.token }}": "t",
            "${{ github.event.merge_group.base_sha }}": self.ahead,
            "${{ github.event.merge_group.base_ref }}": "refs/heads/main",
            "${{ github.event.merge_group.head_sha }}": self.head,
        }


def action_steps(action: str) -> list[dict]:
    doc = yaml.safe_load((REPO_ROOT / "actions" / action / "action.yml").read_text(encoding="utf-8"))
    return doc["runs"]["steps"]


def workflow_job_steps(workflow: str, job: str) -> list[dict]:
    doc = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / workflow).read_text(encoding="utf-8"))
    return doc["jobs"][job]["steps"]


@pytest.fixture
def queue(git_repo, tmp_path_factory, monkeypatch):
    return Queue(git_repo, tmp_path_factory.mktemp("scratch"), monkeypatch)


def break_queue_base(queue: Queue, how: str) -> None:
    if how == "api-error":
        queue.api.fail.add("/compare/")
    elif how == "no-base-ref":
        queue.event.write_text(json.dumps({"merge_group": {"base_sha": queue.ahead, "head_sha": queue.head}}))
    elif how == "not-in-history":
        queue.repo.git("checkout", "-q", "--orphan", "elsewhere")
        queue.repo.commit("unrelated")
    elif how == "head-merged":
        queue.repo.git("branch", "-f", "main", queue.head)


# --- the helper ------------------------------------------------------------------------------------


def test_queue_base_is_the_merge_base_with_the_base_branch_not_the_entry_ahead(queue, capsys):
    assert queue.resolve() == queue.main
    assert f"merge group diff base: {queue.main}, the merge base of refs/heads/main" in capsys.readouterr().out


@pytest.mark.parametrize("how", ["api-error", "no-base-ref", "not-in-history", "head-merged"])
def test_an_unresolved_queue_base_is_empty_and_says_why(queue, how, capsys):
    break_queue_base(queue, how)
    assert queue.resolve() == ""
    assert "::warning::merge group: no diff base" in capsys.readouterr().out


def test_a_depth_1_checkout_resolves_the_sha_but_has_no_history_to_diff(queue, monkeypatch):
    monkeypatch.chdir(shallow_clone(queue))
    assert queue.resolve("--no-history") == queue.main
    assert queue.resolve() == ""


# --- cumulative coverage and fail-closed, per consumer ---------------------------------------------


def changed_files_base(queue: Queue) -> dict[str, str]:
    """The outputs of actions/changed-files' base step on this merge group."""
    queue.set_base("changed-files", "base")
    for key, value in {"CIWF_EVENT_NAME": "merge_group", "CIWF_HEAD": "HEAD"}.items():
        queue.monkeypatch.setenv(key, value)
    out = queue.output()
    queue.monkeypatch.setattr(sys, "argv", ["changed_base"])
    assert changed_base.main() == 0
    return queue.outputs(out)


def changed_files(queue: Queue) -> list[str]:
    return queue.repo.git("diff", "--name-only", f"{changed_files_base(queue)['sha']}..HEAD").split()


def test_changed_files_covers_the_entry_ahead(queue):
    assert changed_files(queue) == ["notes.md", "uv.lock"]


@pytest.mark.parametrize("how", ["api-error", "head-merged"])
def test_changed_files_lists_every_file_without_a_queue_base(queue, how):
    break_queue_base(queue, how)
    assert changed_files(queue) == ["notes.md", "smoke.txt", "uv.lock"]


@pytest.mark.parametrize("how", ["api-error", "head-merged"])
def test_changed_files_base_sha_output_is_empty_without_a_queue_base(queue, how):
    break_queue_base(queue, how)
    assert changed_files_base(queue)["base-sha"] == ""


def planned(queue: Queue, lanes: dict = LANES) -> dict[str, str]:
    """plan's render and plan steps, with paths-filter between them matching the diff render asks for."""
    for key, value in {
        "CIWF_LANES": json.dumps(lanes),
        "CIWF_BASE_DIR": "no-base-directory",
        "CIWF_REPO_PRIVATE": "false",
        "CIWF_OWNER_TYPE": "Organization",
    }.items():
        queue.monkeypatch.setenv(key, value)
    queue.set_base("plan", "render")
    out = queue.output()
    assert plan.render() == 0
    rendered = queue.outputs(out)
    if rendered["diff"] == "true":
        changed = queue.repo.git("diff", "--name-only", f"{rendered['base']}..{rendered['ref']}").split()
        results = {
            name: str(any(all(fnmatch(p, g) for g in globs) for p in changed)).lower()
            for name, globs in json.loads(rendered["filters"]).items()
        }
        queue.monkeypatch.setenv("CIWF_FILTER_OUTPUTS", json.dumps(results))
    queue.set_base("plan", "plan")
    out = queue.output()
    assert plan.main() == 0
    return queue.outputs(out)


def planned_lanes(queue: Queue) -> dict[str, bool]:
    return json.loads(planned(queue)["lanes"])


def test_plan_with_a_forced_subset_still_selects_the_lane_of_the_entry_ahead(queue):
    assert planned_lanes(queue) == {"area_a": True, "area_b": True, "smoke": True}


def test_plan_selects_every_lane_without_a_queue_base(queue):
    break_queue_base(queue, "api-error")
    # area_a would be off if the diff fell back to base_sha.
    queue.repo.write("notes.md", "three\n")
    assert planned_lanes(queue) == {"area_a": True, "area_b": True, "smoke": True}


def test_plan_never_skips_contracts_without_a_queue_base(git_repo, tmp_path_factory, monkeypatch):
    """Entry A deletes the last schema and B changes notes only: without a base, the head tree shows no contract."""
    queue = Queue(git_repo, tmp_path_factory.mktemp("scratch"), monkeypatch, schema=True)
    break_queue_base(queue, "api-error")
    got = planned(queue, {"lanes": {"contracts": {}}})
    assert json.loads(got["lanes"]) == {"contracts": True}
    # The unresolved marker: the contracts job resolves its own base and requires every kind it then finds.
    assert (got["contracts-skippable"], got["contracts-plan-digest"]) == ("false", "unresolved")


def supply(queue: Queue) -> dict:
    queue.set_base("supply-chain", "plan")
    out_dir = queue.scratch / "supply"
    for key, value in {"CIWF_EVENT": "merge_group", "CIWF_OUT": str(out_dir), "CIWF_REPO_PRIVATE": "false"}.items():
        queue.monkeypatch.setenv(key, value)
    queue.output()
    assert supply_plan.main() == 0
    return json.loads((out_dir / "plan.json").read_text(encoding="utf-8"))


def test_supply_chain_audits_the_lockfile_of_the_entry_ahead(queue):
    got = supply(queue)
    assert got["why"] == "merge_group diff (2 files)"
    assert got["auditors"]["osv-scanner"]["run"] is True


def test_supply_chain_runs_in_full_without_a_queue_base(queue):
    break_queue_base(queue, "api-error")
    got = supply(queue)
    assert got["why"] == "no merge group diff base"
    assert got["auditors"]["osv-scanner"]["run"] is True


@pytest.mark.parametrize("step", ["plan", "check"])
def test_hygiene_diffs_the_entry_ahead(queue, step):
    steps = action_steps("hygiene")
    step_id = next(s["id"] for s in steps if s.get("name", "").startswith(f"hygiene / {step}"))
    diff = hygiene.diff_of("merge_group", queue.wired("hygiene", step_id))
    assert diff is not None and diff["changed"] == ["notes.md", "uv.lock"]


def test_hygiene_has_no_diff_without_a_queue_base(queue):
    break_queue_base(queue, "api-error")
    assert hygiene.diff_of("merge_group", queue.wired("hygiene", "plan")) is None


def selected(queue: Queue, capsys) -> str:
    """actions/affected with mode merge_group: uv.lock is a shared input, so it selects everything."""
    queue.set_base("affected", "select")
    for key, value in {
        "CIWF_EVENT_NAME": "merge_group",
        "CIWF_MODE": "merge_group",
        "CIWF_LANGUAGES": '["rust"]',
        "CIWF_SHARED_INPUTS": "uv.lock",
        "CIWF_IGNORE": "notes.md",
        "CIWF_REPO_ROOT": str(queue.repo.path),
        "GITHUB_STEP_SUMMARY": str(queue.scratch / "summary.md"),
    }.items():
        queue.monkeypatch.setenv(key, value)
    queue.output()
    capsys.readouterr()
    assert affected.main() == 0
    return capsys.readouterr().out


def test_affected_merge_group_mode_selects_for_the_entry_ahead(queue, capsys):
    assert "affected: mode merge_group, 2 changed paths, everything selected: true\n" in selected(queue, capsys)


def test_affected_selects_everything_without_a_queue_base(queue, capsys):
    break_queue_base(queue, "api-error")
    assert "0 changed paths, everything selected: true" in selected(queue, capsys)


def secrets_scan(queue: Queue, cwd: Path | None = None) -> tuple[subprocess.CompletedProcess, Path]:
    """actions/secrets-scan's scan step with a gitleaks that records its arguments and reports no leak."""
    (step,) = [s for s in action_steps("secrets-scan") if s.get("id") == "scan"]
    seen = queue.scratch / "gitleaks-args"
    report = {"version": "2.1.0", "runs": [{"tool": {"driver": {"name": "gitleaks"}}, "results": []}]}
    (queue.bin / "gitleaks").write_text(
        f"#!/usr/bin/env bash\nprintf '%s\\n' \"$@\" > '{seen}'\n"
        'while [ $# -gt 0 ]; do [ "$1" = --report-path ] && out=$2; shift; done\n'
        f"echo '{json.dumps(report)}' > \"$out\"\n",
        encoding="utf-8",
    )
    (queue.bin / "gitleaks").chmod(0o755)
    wired = queue.wired("secrets-scan", "scan", "MQ_BASE")
    values = queue.event_values() | {"${{ inputs.mode }}": "auto", "${{ inputs.enforce }}": "true"}
    values[step["env"]["MQ_BASE"]] = wired or ""
    return queue.bash(step, values, cwd=cwd, GITHUB_OUTPUT=str(queue.output())), seen


def gitleaks_args(queue: Queue) -> list[str]:
    done, seen = secrets_scan(queue)
    assert done.returncode == 0, done.stdout + done.stderr
    return seen.read_text(encoding="utf-8").splitlines()


def shallow_clone(queue: Queue) -> Path:
    clone = queue.scratch / "shallow"
    queue.repo.git("branch", "entry-b", queue.head)
    url = f"file://{queue.repo.path}"
    subprocess.run(["git", "clone", "-q", "--depth=1", "--branch=entry-b", url, str(clone)], check=True)
    return clone


@pytest.mark.skipif(shutil.which("jq") is None, reason="needs jq")
def test_secrets_scan_does_not_pass_a_shallow_history_without_a_queue_base(queue):
    break_queue_base(queue, "api-error")
    done, _ = secrets_scan(queue, shallow_clone(queue))
    assert done.returncode != 0, done.stdout
    assert queue.outputs(queue.scratch / "out")["verdict"] == "error"


@pytest.mark.skipif(shutil.which("jq") is None, reason="needs jq")
def test_secrets_scan_ranges_from_the_base_branch(queue):
    assert f"--log-opts={queue.main}..HEAD" in gitleaks_args(queue)


@pytest.mark.skipif(shutil.which("jq") is None, reason="needs jq")
def test_secrets_scan_scans_the_history_without_a_queue_base(queue):
    break_queue_base(queue, "api-error")
    assert not [a for a in gitleaks_args(queue) if a.startswith("--log-opts")]


def contracts_workflow_base(queue: Queue) -> tuple[subprocess.CompletedProcess, dict[str, str]]:
    (step,) = [s for s in workflow_job_steps("contracts.yml", "contracts") if s.get("id") == "base"]
    out = queue.output()
    return queue.bash(step, queue.event_values(), GITHUB_OUTPUT=str(out)), queue.outputs(out)


def test_contracts_workflow_compares_with_the_base_branch(queue):
    done, outputs = contracts_workflow_base(queue)
    assert done.returncode == 0, done.stdout + done.stderr
    assert outputs == {"sha": queue.main}


@pytest.mark.parametrize("how", ["api-error", "head-merged"])
def test_contracts_workflow_fails_without_a_queue_base(queue, how):
    break_queue_base(queue, how)
    if how == "api-error":
        queue.monkeypatch.setenv("FAKE_GH_FAIL", "1")
    done, outputs = contracts_workflow_base(queue)
    assert done.returncode != 0 and "sha" not in outputs


def contracts_action_base(queue: Queue) -> str:
    """ciwf.contracts with an empty base-sha, as actions/contracts resolves it."""
    queue.set_base("contracts", "run")
    payload = json.loads(queue.event.read_text(encoding="utf-8"))
    return contracts.auto_base("merge_group", payload, str(queue.repo.path))[0]


def test_contracts_action_compares_with_the_base_branch(queue):
    assert contracts_action_base(queue) == queue.main


def test_contracts_action_has_no_base_without_a_queue_base(queue):
    break_queue_base(queue, "api-error")
    assert contracts_action_base(queue) == ""


def bench_queue_base(queue: Queue) -> str:
    """bench.yml's queue-base step; its sha is what the Plan step gets."""
    steps = workflow_job_steps("bench.yml", "bench")
    (planned_step,) = [s for s in steps if s.get("id") == "plan"]
    expr = planned_step["env"]["CIWF_MERGE_GROUP_BASE_SHA"]
    if expr == BASE_SHA:
        return queue.ahead
    assert expr == QUEUE_SHA
    (step,) = [s for s in steps if s.get("id") == "queue-base"]
    out = queue.output()
    done = queue.bash(step, queue.event_values(), GITHUB_OUTPUT=str(out))
    assert done.returncode == 0, done.stdout + done.stderr
    return queue.outputs(out)["sha"]


def test_bench_compares_with_the_base_branch(queue):
    assert bench_queue_base(queue) == queue.main


@pytest.mark.parametrize("lookup", ["fails", "empty", "head"])
@pytest.mark.parametrize("gate", ["false", "true"])
def test_bench_without_a_queue_base_reports_nothing_or_fails_the_gate(queue, lookup, gate):
    answers = {"fails": {"FAKE_GH_FAIL": "1"}, "empty": {"FAKE_GH_ANSWER": ""}, "head": {"FAKE_GH_ANSWER": queue.head}}
    for key, value in answers[lookup].items():
        queue.monkeypatch.setenv(key, value)
    sha = bench_queue_base(queue)
    env = bench_inputs(event="merge_group", merge_group_base=sha, gate=gate, runner="gungraun")
    env["root"] = str(queue.scratch)
    (queue.scratch / "Cargo.lock").write_text('[[package]]\nname = "gungraun"\nversion = "0.17.0"\n')
    if gate == "true":
        with pytest.raises(CiwfError, match="no merge base"):
            bench.plan(env)
    else:
        assert bench.plan(env)["base-sha"] == ""


# --- the packaged workflows --------------------------------------------------------------------------


def packaged_checkouts() -> list:
    """Every job that runs an action with a queue-base step from its own sparse checkout of this repository."""
    found = []
    for path in sorted((REPO_ROOT / ".github" / "workflows").glob("*.yml")):
        if path.name.startswith("self-test"):
            continue
        for job_name, job in yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"].items():
            steps = job.get("steps", [])
            sparse = {str(s["with"].get("path")): s["with"] for s in steps if "sparse-checkout" in (s.get("with") or {})}
            for step in steps:
                used = re.fullmatch(r"\./([\w.-]+)/actions/([\w-]+)", step.get("uses", ""))
                if used and used[1] in sparse and any(s.get("id") == "queue-base" for s in action_steps(used[2])):
                    checkout = sparse[used[1]]
                    cone = checkout.get("sparse-checkout-cone-mode", True)
                    patterns = checkout["sparse-checkout"].split()
                    found.append(pytest.param(used[2], patterns, cone, id=f"{path.stem}-{job_name}-{used[2]}"))
    return found


@pytest.fixture
def compare_api(queue, monkeypatch):
    """The compare endpoint over HTTP, for a resolver that runs in its own process."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            head = re.match(r"/repos/o/r/compare/main\.\.\.(\w+)", self.path)
            assert head, self.path
            merge_base = queue.repo.git("merge-base", "refs/heads/main", head[1]).strip()
            body = json.dumps({"merge_base_commit": {"sha": merge_base}}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("GITHUB_API_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    yield
    server.shutdown()
    server.server_close()


def test_changed_files_base_sha_output_is_the_base_the_list_is_given(queue, compare_api):
    """actions/changed-files' steps up to the list tool, run as the runner runs them, then its public output."""
    directory = REPO_ROOT / "actions" / "changed-files"
    action = yaml.safe_load((directory / "action.yml").read_text(encoding="utf-8"))
    context = queue.event_values()
    context = {key.strip("${} "): value for key, value in context.items()}
    context |= {"github.action_path": str(directory), "inputs.base-sha": "", "inputs.head-sha": "HEAD"}
    path = f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}"
    steps = action["runs"]["steps"]
    listing = next(number for number, step in enumerate(steps) if "uses" in step)
    for step in steps[:listing]:
        if not condition(step.get("if"), context):
            continue
        out = queue.output(step["id"])
        env = {name: str(render(value, context) or "") for name, value in step.get("env", {}).items()}
        env = {**os.environ, **env, "PATH": path, "RUNNER_TEMP": str(queue.scratch), "GITHUB_OUTPUT": str(out)}
        subprocess.run(["bash", "-e", "-c", step["run"]], cwd=queue.repo.path, env=env, check=True)
        context |= {f"steps.{step['id']}.outputs.{name}": value for name, value in queue.outputs(out).items()}
    base = render(action["outputs"]["base-sha"]["value"], context)
    assert base == render(steps[listing]["with"]["base_sha"], context) == queue.main
    assert "uv.lock" in queue.repo.git("diff", "--name-only", base, "HEAD").split()  # the entry ahead's change


@pytest.mark.parametrize(("action", "patterns", "cone"), packaged_checkouts())
def test_the_workflows_sparse_checkout_resolves_the_queue_base(queue, compare_api, action, patterns, cone):
    packaged = queue.scratch / "packaged"
    for name in ("actions", "scripts"):
        shutil.copytree(REPO_ROOT / name, packaged / name, ignore=shutil.ignore_patterns("__pycache__"))
    git = ["git", "-C", str(packaged), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
    for command in (
        ["init", "-q"],
        ["add", "-A"],
        ["commit", "-q", "--no-verify", "-m", "packaged"],
        ["sparse-checkout", "set", "--cone" if cone else "--no-cone", *patterns],
    ):
        subprocess.run([*git, *command], check=True)
    (step,) = [s for s in action_steps(action) if s.get("id") == "queue-base"]
    scripts = f"{packaged}/actions/{action}/../../scripts"
    values = queue.event_values() | {
        "${{ github.action_path }}/../../scripts": scripts,
        "${{ github.action_path }}/../../scripts/ciwf-run": f"{scripts}/ciwf-run",
    }
    out = queue.output()
    path = f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}"
    done = queue.bash(step, values, GITHUB_OUTPUT=str(out), CIWF_PYTHON=sys.executable, CIWF_SCRIPTS=scripts, PATH=path)
    assert queue.outputs(out).get("sha") == queue.main, done.stdout + done.stderr
