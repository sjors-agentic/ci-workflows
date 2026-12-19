"""publish-homebrew: render (templates, cargo-dist formulas, the prerelease refusal) and the tap PR
against a small in-memory tap."""

from __future__ import annotations

import base64
import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from ciwf import homebrew
from ciwf.gha import CiwfError
from ciwf.ghapi import Api, ApiError

TAP = "tap-owner/homebrew-tap"
DMG = "App-1.2.3.dmg"
DMG_SHA = hashlib.sha256(b"dmg").hexdigest()
TGZ = "tool-1.2.3-x86_64.tar.xz"
TGZ_SHA = hashlib.sha256(b"tgz").hexdigest()
SUMS = f"{DMG_SHA}  {DMG}\n{TGZ_SHA} *{TGZ}\n"
CASK = """cask "app" do
  version "{{version}}"
  sha256 "{{sha256:App-{version}.dmg}}"
  url "{{url:App-{version}.dmg}}"
  # tag {{ tag }}
end
"""
FAMILIES = """
version: 1
base-branch: main
components:
  - name: tool
    path: "."
    families:
      - {kind: stable, prefix: "tool-"}
      - {kind: rc, prefix: "tool-"}
"""


def sums_file(tmp_path: Path, text: str = SUMS, name: str = "SHA256SUMS") -> str:
    p = tmp_path / name
    p.write_text(text)
    return str(p)


def write(tmp_path: Path, name: str, text: str) -> str:
    p = tmp_path / name
    p.write_text(text)
    return str(p)


def do_render(tmp_path: Path, **kw: Any) -> tuple[str, str, str]:
    args: dict[str, Any] = {
        "kind": "cask",
        "name": "app",
        "template": write(tmp_path, "t.rb", CASK),
        "formula_file": "",
        "checksums": sums_file(tmp_path),
        "tag": "v1.2.3",
        "version": "",
        "base_url": "",
        "repo": "o/r",
        "families_file": "",
    }
    args.update(kw)
    return homebrew.render(**args)


# --- render ---------------------------------------------------------------------------------------


def test_render_fills_every_placeholder(tmp_path):
    text, tap_path, version = do_render(tmp_path)
    assert (tap_path, version) == ("Casks/app.rb", "1.2.3")
    assert f'sha256 "{DMG_SHA}"' in text
    assert 'url "https://github.com/o/r/releases/download/v1.2.3/App-1.2.3.dmg"' in text
    assert "# tag v1.2.3" in text and 'version "1.2.3"' in text


def test_a_formula_goes_under_formula_and_base_url_wins(tmp_path):
    _, tap_path, _ = do_render(tmp_path, kind="formula", base_url="https://cdn.example/x/")
    assert tap_path == "Formula/app.rb"
    text, _, _ = do_render(tmp_path, base_url="https://cdn.example/x/")
    assert 'url "https://cdn.example/x/App-1.2.3.dmg"' in text


def test_an_explicit_version_overrides_the_tag_version(tmp_path):
    text, _, version = do_render(tmp_path, version="9.9.9", template=write(tmp_path, "v.rb", "v {{version}}\n"))
    assert (version, text) == ("9.9.9", "v 9.9.9\n")


def test_an_unknown_placeholder_is_an_error(tmp_path):
    with pytest.raises(CiwfError, match=r"unknown placeholder \{\{nope\}\}"):
        do_render(tmp_path, template=write(tmp_path, "bad.rb", "{{nope}}"))
    with pytest.raises(CiwfError, match="unknown placeholder"):
        do_render(tmp_path, template=write(tmp_path, "bad.rb", "{{url}}"))


def test_an_asset_missing_from_the_checksums_is_an_error(tmp_path):
    with pytest.raises(CiwfError, match=r"asset Other-1.2.3.dmg is not in the checksums"):
        do_render(tmp_path, template=write(tmp_path, "m.rb", "{{sha256:Other-{version}.dmg}}"))


def test_template_and_formula_file_both_empty_names_both(tmp_path):
    with pytest.raises(CiwfError, match="template.*formula-file"):
        do_render(tmp_path, template="")


def test_template_and_formula_file_together_are_refused(tmp_path):
    with pytest.raises(CiwfError, match="not both"):
        do_render(tmp_path, formula_file=write(tmp_path, "f.rb", "x"))


def test_a_cask_cannot_use_formula_file(tmp_path):
    with pytest.raises(CiwfError, match="formula-file is for kind formula"):
        do_render(tmp_path, template="", formula_file=write(tmp_path, "f.rb", "x"))


@pytest.mark.parametrize("tag", ["v1.2.3-rc.1", "rc/v1.2.3-rc.1", "1.2.3-beta.1"])
def test_a_prerelease_tag_is_refused(tmp_path, tag):
    with pytest.raises(CiwfError, match="prerelease"):
        do_render(tmp_path, tag=tag)


def test_a_tag_that_is_no_version_is_refused(tmp_path):
    with pytest.raises(CiwfError, match="not vX.Y.Z"):
        do_render(tmp_path, tag="release")


def test_a_leading_v_is_optional_without_a_families_file(tmp_path):
    assert do_render(tmp_path, tag="1.2.3")[2] == "1.2.3"


def test_the_families_file_strips_the_family_prefix(tmp_path):
    fam = write(tmp_path, "families.yml", FAMILIES)
    assert do_render(tmp_path, tag="tool-v1.2.3", families_file=fam)[2] == "1.2.3"
    with pytest.raises(CiwfError, match="prerelease"):
        do_render(tmp_path, tag="tool-v1.2.3-rc.2", families_file=fam)
    with pytest.raises(CiwfError, match="matches no tag family"):
        do_render(tmp_path, tag="v1.2.3", families_file=fam)


def test_a_missing_families_file_falls_back_to_the_v_rule(tmp_path):
    assert do_render(tmp_path, families_file=str(tmp_path / "none.yml"))[2] == "1.2.3"


def test_malformed_checksums_are_an_error(tmp_path):
    with pytest.raises(CiwfError, match="bad:1"):
        do_render(tmp_path, checksums=sums_file(tmp_path, "abc  file\n", "bad"))
    with pytest.raises(CiwfError, match="lists no assets"):
        do_render(tmp_path, checksums=sums_file(tmp_path, "\n", "empty"))


# --- formula-file (cargo-dist) --------------------------------------------------------------------

DIST = f"""class Tool < Formula
  version "1.2.3"
  on_macos do
    url "https://github.com/o/r/releases/download/v1.2.3/{TGZ}"
    sha256 "{TGZ_SHA}"
  end
  on_linux do
    url "https://github.com/o/r/releases/download/v1.2.3/{DMG}"
    sha256 "{DMG_SHA}"
  end
end
"""


def dist(tmp_path: Path, text: str = DIST, **kw: Any) -> tuple[str, str, str]:
    return do_render(tmp_path, kind="formula", name="tool", template="", formula_file=write(tmp_path, "f.rb", text), **kw)


def test_a_cargo_dist_formula_is_used_as_is(tmp_path):
    text, tap_path, version = dist(tmp_path)
    assert (text, tap_path, version) == (DIST, "Formula/tool.rb", "1.2.3")


def test_a_formula_with_another_version_fails(tmp_path):
    with pytest.raises(CiwfError, match="says version 1.2.2"):
        dist(tmp_path, DIST.replace('version "1.2.3"', 'version "1.2.2"'))


def test_a_formula_with_a_wrong_digest_fails(tmp_path):
    with pytest.raises(CiwfError, match="the checksums file says"):
        dist(tmp_path, DIST.replace(TGZ_SHA, "0" * 64))


def test_a_formula_url_for_another_tag_or_unknown_asset_fails(tmp_path):
    with pytest.raises(CiwfError, match="names neither tag"):
        dist(tmp_path, DIST.replace("v1.2.3/" + TGZ, "v1.2.2/" + TGZ.replace("1.2.3", "1.2.2")))
    with pytest.raises(CiwfError, match="not in the checksums"):
        dist(tmp_path, DIST.replace(TGZ, "other.tar.xz"))


def test_a_formula_without_urls_or_digest_fails(tmp_path):
    with pytest.raises(CiwfError, match="no url line"):
        dist(tmp_path, "class Tool < Formula\nend\n")
    with pytest.raises(CiwfError, match="no sha256 line"):
        dist(tmp_path, re.sub(r'\n\s*sha256 "[0-9a-f]+"', "", DIST))


def test_a_formula_for_a_prerelease_tag_is_refused(tmp_path):
    with pytest.raises(CiwfError, match="prerelease"):
        dist(tmp_path, tag="v1.2.3-rc.1")


# --- the tap PR -----------------------------------------------------------------------------------


@dataclass
class FakeTap(Api):
    """A tap: one default branch, branches as path -> bytes, pulls, and a record of the writes."""

    default: str = "main"
    branches: dict[str, dict[str, bytes]] = field(default_factory=lambda: {"main": {}})
    pulls: list[dict[str, Any]] = field(default_factory=list)
    writes: list[tuple[str, str, Any]] = field(default_factory=list)
    graphql_error: bool = False
    graphql_calls: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        Api.__init__(self, "t", TAP, sleep=lambda _s: None)

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        p = path.replace("{repo}", TAP).removeprefix(f"/repos/{TAP}")
        if p == "":
            return {"default_branch": self.default}
        if m := re.fullmatch(r"/git/ref/heads/(.+)", p):
            if m[1] not in self.branches:
                raise ApiError("GET", path, 404, "Not Found")
            return {"object": {"sha": f"sha-{m[1]}"}}
        if m := re.fullmatch(r"/contents/(.+)", p):
            ref = (params or {})["ref"]
            data = self.branches.get(ref, {}).get(m[1].replace("%2F", "/"))
            if data is None:
                raise ApiError("GET", path, 404, "Not Found")
            return {
                "type": "file",
                "sha": "blob-" + hashlib.sha256(data).hexdigest()[:8],
                "content": base64.encodebytes(data).decode(),
            }
        raise AssertionError(f"unrouted GET {path}")

    def paginate(self, path: str, params: dict[str, Any] | None = None, key: str | None = None):
        assert path.endswith("/pulls") and (params or {})["state"] == "open"
        head = (params or {})["head"]
        yield from (x for x in self.pulls if f"tap-owner:{x['head']['ref']}" == head)

    def send(self, method: str, path: str, payload: Any = None) -> Any:
        p = path.replace("{repo}", TAP).removeprefix(f"/repos/{TAP}")
        self.writes.append((method, p, payload))
        if p == "/git/refs":
            name = payload["ref"].removeprefix("refs/heads/")
            self.branches[name] = dict(self.branches[self.default])
            return {}
        if m := re.fullmatch(r"/contents/(.+)", p):
            assert method == "PUT"
            existing = self.branches[payload["branch"]].get(m[1].replace("%2F", "/"))
            if existing is not None:
                assert payload["sha"] == "blob-" + hashlib.sha256(existing).hexdigest()[:8]
            else:
                assert "sha" not in payload
            self.branches[payload["branch"]][m[1].replace("%2F", "/")] = base64.b64decode(payload["content"])
            return {}
        if p == "/pulls":
            pull = {
                "number": len(self.pulls) + 1,
                "node_id": f"PR_{len(self.pulls) + 1}",
                "html_url": f"https://github.com/{TAP}/pull/{len(self.pulls) + 1}",
                "head": {"ref": payload["head"]},
                "title": payload["title"],
                "base": payload["base"],
            }
            self.pulls.append(pull)
            return pull
        raise AssertionError(f"unrouted {method} {path}")

    def graphql(self, query: str, variables: dict[str, Any]) -> Any:
        self.graphql_calls.append(variables)
        if self.graphql_error:
            raise ApiError("POST", "/graphql", 200, "Auto merge is not allowed for this repository")
        return {}


PATH = "Casks/app.rb"
NEW = b"new cask\n"
OLD = b"old cask\n"


def tap(existing: bytes | None = None) -> FakeTap:
    t = FakeTap()
    t.branches["main"] = {} if existing is None else {PATH: existing}
    return t


def test_open_pr_creates_branch_file_and_pr():
    t = tap()
    url = homebrew.open_pr(t, PATH, NEW, "app", "1.2.3", False)
    assert url == f"https://github.com/{TAP}/pull/1"
    assert t.branches["ciwf/app-1.2.3"][PATH] == NEW
    assert [(m, p) for m, p, _ in t.writes] == [("POST", "/git/refs"), ("PUT", "/contents/Casks/app.rb"), ("POST", "/pulls")]
    assert t.pulls[0]["title"] == "app 1.2.3" and t.pulls[0]["base"] == "main"
    assert t.branches["main"] == {}
    assert t.graphql_calls == []


def test_open_pr_updates_an_existing_file_with_its_blob_sha():
    t = tap(OLD)
    homebrew.open_pr(t, PATH, NEW, "app", "1.2.3", False)
    assert t.branches["ciwf/app-1.2.3"][PATH] == NEW and t.branches["main"][PATH] == OLD


def test_a_rerun_reuses_the_branch_and_the_open_pr():
    t = tap()
    first = homebrew.open_pr(t, PATH, NEW, "app", "1.2.3", False)
    writes = len(t.writes)
    assert homebrew.open_pr(t, PATH, NEW, "app", "1.2.3", False) == first
    assert len(t.writes) == writes and len(t.pulls) == 1


def test_a_rerun_opens_the_missing_pr_on_an_existing_branch():
    t = tap()
    t.branches["ciwf/app-1.2.3"] = {PATH: NEW}
    assert homebrew.open_pr(t, PATH, NEW, "app", "1.2.3", False).endswith("/pull/1")
    assert [(m, p) for m, p, _ in t.writes] == [("POST", "/pulls")]


def test_a_branch_left_before_its_file_was_put_is_finished():
    t = tap(OLD)
    t.branches["ciwf/app-1.2.3"] = {PATH: OLD}  # created, the PUT failed
    homebrew.open_pr(t, PATH, NEW, "app", "1.2.3", False)
    assert t.branches["ciwf/app-1.2.3"][PATH] == NEW


def test_a_branch_with_other_content_fails_with_the_fix():
    t = tap(OLD)
    t.branches["ciwf/app-1.2.3"] = {PATH: b"someone else\n"}
    with pytest.raises(CiwfError, match="close its PR and delete the branch"):
        homebrew.open_pr(t, PATH, NEW, "app", "1.2.3", False)
    assert t.writes == []


def test_nothing_to_do_when_the_default_branch_has_the_file():
    t = tap(NEW)
    assert homebrew.open_pr(t, PATH, NEW, "app", "1.2.3", False) == ""
    assert t.writes == []


def test_auto_merge_asks_for_squash_on_the_pr_node():
    t = tap()
    homebrew.open_pr(t, PATH, NEW, "app", "1.2.3", True)
    assert t.graphql_calls == [{"id": "PR_1"}]


def test_auto_merge_refused_by_the_tap_warns_and_keeps_the_pr(capsys):
    t = tap()
    t.graphql_error = True
    assert homebrew.open_pr(t, PATH, NEW, "app", "1.2.3", True).endswith("/pull/1")
    assert "::warning::auto-merge was not enabled" in capsys.readouterr().out


# --- the commands ---------------------------------------------------------------------------------


def test_render_command_writes_the_file_and_outputs(tmp_path, monkeypatch):
    out = tmp_path / "gh-out"
    for k, v in {
        "CIWF_TAP": TAP,
        "CIWF_KIND": "cask",
        "CIWF_NAME": "app",
        "CIWF_TEMPLATE": write(tmp_path, "t.rb", CASK),
        "CIWF_CHECKSUMS": sums_file(tmp_path),
        "CIWF_TAG": "v1.2.3",
        "CIWF_OUT_DIR": str(tmp_path / "out"),
        "CIWF_RUNNER_ENVIRONMENT": "github-hosted",
        "CIWF_RUNNER_OS": "Linux",
        "GITHUB_REPOSITORY": "o/r",
        "GITHUB_OUTPUT": str(out),
    }.items():
        monkeypatch.setenv(k, v)
    assert homebrew.cmd_render() == 0
    assert (tmp_path / "out" / "Casks" / "app.rb").read_text().startswith('cask "app" do')
    lines = out.read_text().splitlines()
    assert f"file={tmp_path / 'out' / 'Casks' / 'app.rb'}" in lines
    assert "tap-path=Casks/app.rb" in lines and "version=1.2.3" in lines
    assert "tap-owner=tap-owner" in lines and "tap-repo=homebrew-tap" in lines
    assert "dry-run=false" in lines


def test_dry_run_prints_the_file_and_calls_nothing(tmp_path, monkeypatch, capsys):
    rendered = write(tmp_path, "app.rb", "cask body\n")
    for k, v in {
        "CIWF_TAP": TAP,
        "CIWF_FILE": rendered,
        "CIWF_TAP_PATH": PATH,
        "CIWF_NAME": "app",
        "CIWF_VERSION": "1.2.3",
        "CIWF_DRY_RUN": "true",
        "CIWF_AUTO_MERGE": "true",
    }.items():
        monkeypatch.setenv(k, v)
    outputs = tmp_path / "github-output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(outputs))
    monkeypatch.setattr(homebrew, "Api", lambda *a, **k: pytest.fail("dry-run must not build an API client"))
    assert homebrew.cmd_open_pr() == 0
    out = capsys.readouterr().out
    assert "cask body" in out and "branch ciwf/app-1.2.3" in out and f"on {TAP}" in out
    assert "pr-url=" in outputs.read_text(encoding="utf-8")


def test_open_pr_command_needs_a_token_and_a_tap(tmp_path, monkeypatch):
    rendered = write(tmp_path, "app.rb", "x")
    for k, v in {
        "CIWF_TAP": TAP,
        "CIWF_FILE": rendered,
        "CIWF_TAP_PATH": PATH,
        "CIWF_NAME": "app",
        "CIWF_VERSION": "1.2.3",
    }.items():
        monkeypatch.setenv(k, v)
    with pytest.raises(CiwfError, match="token is empty"):
        homebrew.cmd_open_pr()
    monkeypatch.setenv("CIWF_TAP", "nope")
    with pytest.raises(CiwfError, match="owner/repo"):
        homebrew.cmd_open_pr()


def test_an_api_failure_names_the_app_permissions(tmp_path, monkeypatch):
    rendered = write(tmp_path, "app.rb", "x")
    for k, v in {
        "CIWF_TAP": TAP,
        "CIWF_FILE": rendered,
        "CIWF_TAP_PATH": PATH,
        "CIWF_NAME": "app",
        "CIWF_VERSION": "1.2.3",
        "CIWF_TOKEN": "t",
    }.items():
        monkeypatch.setenv(k, v)

    def boom(*_a, **_k):
        raise ApiError("GET", "/repos/x", 403, "Resource not accessible")

    monkeypatch.setattr(homebrew, "open_pr", boom)
    with pytest.raises(CiwfError, match="App is installed on tap-owner/homebrew-tap"):
        homebrew.cmd_open_pr()


@pytest.mark.parametrize("dry_run", ["false", "true"])
@pytest.mark.parametrize(
    ("runner_env", "runner_os", "ok"),
    [
        ("github-hosted", "Linux", True),
        ("self-hosted", "Linux", False),
        ("github-hosted", "macOS", False),
        ("github-hosted", "Windows", False),
        ("", "", False),
        ("github-hosted", "", False),
    ],
)
def test_render_needs_a_hosted_linux_runner_on_every_run(monkeypatch, dry_run, runner_env, runner_os, ok):
    """Fail closed: an empty runner environment fails too, and a dry run gets no exemption."""
    monkeypatch.setenv("CIWF_TAP", TAP)
    monkeypatch.setenv("CIWF_DRY_RUN", dry_run)
    monkeypatch.setenv("CIWF_RUNNER_ENVIRONMENT", runner_env)
    monkeypatch.setenv("CIWF_RUNNER_OS", runner_os)
    with pytest.raises(CiwfError, match="kind must be" if ok else "GitHub-hosted Linux runner"):  # ok: past the guard
        homebrew.cmd_render()


def test_a_padded_dry_run_is_canonical_and_a_bad_one_fails(tmp_path, monkeypatch):
    out = tmp_path / "gh-out"
    for k, v in {
        "CIWF_TAP": TAP,
        "CIWF_KIND": "cask",
        "CIWF_NAME": "app",
        "CIWF_TEMPLATE": write(tmp_path, "t.rb", CASK),
        "CIWF_CHECKSUMS": sums_file(tmp_path),
        "CIWF_TAG": "v1.2.3",
        "CIWF_OUT_DIR": str(tmp_path / "out"),
        "CIWF_RUNNER_ENVIRONMENT": "github-hosted",
        "CIWF_RUNNER_OS": "Linux",
        "GITHUB_REPOSITORY": "o/r",
        "GITHUB_OUTPUT": str(out),
        "CIWF_DRY_RUN": "true ",
    }.items():
        monkeypatch.setenv(k, v)
    assert homebrew.cmd_render() == 0
    assert "dry-run=true" in out.read_text().splitlines()
    monkeypatch.setenv("CIWF_DRY_RUN", "TRUE")
    with pytest.raises(CiwfError, match="exactly true or false"):
        homebrew.cmd_render()
    monkeypatch.setenv("CIWF_DRY_RUN", "yes")
    monkeypatch.setenv("CIWF_FILE", write(tmp_path, "app.rb", "x"))
    for k, v in {"CIWF_TAP_PATH": PATH, "CIWF_NAME": "app", "CIWF_VERSION": "1.2.3"}.items():
        monkeypatch.setenv(k, v)
    with pytest.raises(CiwfError, match="exactly true or false"):
        homebrew.cmd_open_pr()


def test_render_refuses_a_tap_that_is_not_owner_repo(monkeypatch):
    monkeypatch.setenv("CIWF_TAP", "just-a-name")
    with pytest.raises(CiwfError, match="owner/repo"):
        homebrew.cmd_render()
