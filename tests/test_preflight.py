"""release-preflight.yml: dispatch each tag workflow on the head, wait for the runs, judge them (ciwf.preflight)."""

from __future__ import annotations

import json
from typing import Any

import pytest
from ciwf import preflight
from ciwf.gha import CiwfError
from ciwf.ghapi import ApiError

SHA = "a" * 40
REF = "release-please--branches--main"


class FakeApi:
    """Dispatch answers with a new run id; each run walks through `states` per poll."""

    def __init__(self, conclusions: dict[str, list[str]], *, head: str = SHA, manifest: Any = None, refuse: str = "") -> None:
        self.conclusions = conclusions  # workflow -> poll states; "" means in progress
        self.head, self.manifest, self.refuse = head, manifest, refuse
        self.runs: dict[int, dict[str, Any]] = {}
        self.dispatched: list[tuple[str, Any]] = []
        self.cancelled: list[int] = []

    def send(self, method: str, path: str, payload: Any = None) -> Any:
        if path.endswith("/cancel"):
            self.cancelled.append(int(path.split("/")[-2]))
            return None
        workflow = path.split("/")[-2]
        if workflow == self.refuse:
            raise ApiError(method, path, 422, "Workflow does not have 'workflow_dispatch' trigger")
        self.dispatched.append((workflow, payload))
        run_id = 100 + len(self.runs)
        self.runs[run_id] = {"states": list(self.conclusions[workflow]), "head_sha": self.head}
        return {"workflow_run_id": run_id, "html_url": f"https://github.com/o/r/actions/runs/{run_id}"}

    def get(self, path: str, params: Any = None) -> Any:
        run = self.runs[int(path.split("/")[-1])]
        state = run["states"].pop(0) if len(run["states"]) > 1 else run["states"][0]
        return {"head_sha": run["head_sha"], "status": "completed" if state else "in_progress", "conclusion": state or None}

    def raw(self, path: str, params: Any = None) -> bytes:
        assert params == {"ref": SHA}
        if self.manifest is None:
            raise ApiError("GET", path, 404, "Not Found")
        return json.dumps(self.manifest).encode()


@pytest.fixture
def env(monkeypatch, tmp_path):
    out = tmp_path / "out"
    values = {
        "CIWF_REF": REF,
        "CIWF_SHA": SHA,
        "CIWF_REF_TYPE": "branch",
        "CIWF_HEAD_REPO": "o/r",
        "GITHUB_REPOSITORY": "o/r",
        "CIWF_TAG": "v1.2.0",
        "CIWF_TIMEOUT_MINUTES": "10",
        "CIWF_WORKFLOWS": json.dumps(
            [
                {"workflow": "publish.yml", "inputs": {"tag": "{tag}", "dry-run": True}},
                {"workflow": "release.yml"},
            ]
        ),
        "GITHUB_OUTPUT": str(out),
    }
    for k, v in values.items():
        monkeypatch.setenv(k, v)
    return lambda: dict(line.split("=", 1) for line in out.read_text().splitlines())


def run(api: FakeApi) -> int:
    clock = iter(range(0, 10**6, 30))
    return preflight.main(sleep=lambda _: None, clock=lambda: next(clock), api=api)  # type: ignore[arg-type]


def test_every_run_succeeds(env):
    api = FakeApi({"publish.yml": ["", "", "success"], "release.yml": ["success"]})
    assert run(api) == 0
    assert env() == {"verdict": "pass", "tag": "v1.2.0"}
    body = dict(api.dispatched)["publish.yml"]
    assert body == {"ref": REF, "inputs": {"tag": "v1.2.0", "dry-run": "true"}, "return_run_details": True}


@pytest.mark.parametrize("conclusion", ["startup_failure", "failure", "cancelled", "timed_out"])
def test_any_other_conclusion_fails(env, conclusion):
    api = FakeApi({"publish.yml": ["success"], "release.yml": ["", conclusion]})
    assert run(api) == 1
    assert env()["verdict"] == "fail"


def test_a_run_on_another_commit_fails_and_is_cancelled(env):
    api = FakeApi({"publish.yml": ["success"], "release.yml": ["success"]}, head="b" * 40)
    assert run(api) == 1
    assert api.cancelled == [100, 101]


def test_a_refused_dispatch_fails_but_the_others_still_run(env):
    api = FakeApi({"publish.yml": ["success"]}, refuse="release.yml")
    assert run(api) == 1
    assert [w for w, _ in api.dispatched] == ["publish.yml"]


def test_a_run_past_the_deadline_fails(env):
    api = FakeApi({"publish.yml": [""], "release.yml": ["success"]})
    assert run(api) == 1
    assert env()["verdict"] == "fail"


def test_the_tag_comes_from_the_manifest_at_the_head(env, monkeypatch):
    monkeypatch.setenv("CIWF_TAG", "")
    monkeypatch.setenv("CIWF_TAG_FORMAT", "rc/v{version}")
    api = FakeApi({"publish.yml": ["success"], "release.yml": ["success"]}, manifest={".": "3.0.0-rc.16"})
    assert run(api) == 0
    assert dict(api.dispatched)["publish.yml"]["inputs"]["tag"] == "rc/v3.0.0-rc.16"


@pytest.mark.parametrize("manifest", [None, {"other": "1.0.0"}])
def test_no_manifest_version_is_an_error(env, monkeypatch, manifest):
    monkeypatch.setenv("CIWF_TAG", "")
    with pytest.raises(CiwfError):
        run(FakeApi({}, manifest=manifest))


@pytest.mark.parametrize(("name", "value"), [("CIWF_REF_TYPE", "tag"), ("CIWF_HEAD_REPO", "fork/r")])
def test_refuses_a_tag_ref_and_a_fork(env, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    api = FakeApi({})
    with pytest.raises(CiwfError):
        run(api)
    assert api.dispatched == []


@pytest.mark.parametrize(
    "workflows",
    [
        "",
        "[]",
        "{}",
        '[{"workflow": "../x.yml"}]',
        '[{"workflow": "a.yml", "inputs": {"k": []}}]',
        '[{"workflow": "a.yml", "with": {}}]',
    ],
)
def test_bad_workflows_are_refused(workflows):
    with pytest.raises(CiwfError):
        preflight.parse_workflows(workflows)
