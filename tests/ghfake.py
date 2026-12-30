"""An in-memory GitHub for the release-core tests: refs, commits, contents, runs, jobs, check runs,
statuses, releases, pulls and the merge queue, behind the ciwf.ghapi.Api surface."""

from __future__ import annotations

import hashlib
import io
import json
import re
import zipfile
from dataclasses import dataclass, field
from typing import Any

from ciwf.ghapi import Api, ApiError

BOT = "release-bot[bot]"
SLUG = "release-bot"
REPO = "o/r"


def sha(name: str) -> str:
    return hashlib.sha256(name.encode()).hexdigest()[:40]


@dataclass
class Fake:
    files: dict[str, dict[str, bytes]] = field(default_factory=dict)  # commit -> path -> bytes
    trees: dict[str, str] = field(default_factory=dict)  # commit -> tree
    tags: dict[str, dict[str, Any]] = field(default_factory=dict)  # name -> {sha, annotated, message}
    branches: dict[str, str] = field(default_factory=dict)
    ancestors: dict[str, set[str]] = field(default_factory=dict)  # branch -> commits reachable
    runs: dict[int, dict[str, Any]] = field(default_factory=dict)
    jobs: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    artifacts: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    blobs: dict[int, bytes] = field(default_factory=dict)
    checks: list[dict[str, Any]] = field(default_factory=list)
    statuses: list[dict[str, Any]] = field(default_factory=list)
    releases: list[dict[str, Any]] = field(default_factory=list)
    pulls: dict[int, dict[str, Any]] = field(default_factory=dict)
    queue: list[dict[str, Any]] = field(default_factory=list)
    fail: set[str] = field(default_factory=set)  # path regexes that answer 500
    next_id: int = 1000
    writes: list[tuple[str, str, Any]] = field(default_factory=list)

    def new_id(self) -> int:
        self.next_id += 1
        return self.next_id

    # -- builders --

    def commit(self, name: str, files: dict[str, str], tree: str | None = None, on: tuple[str, ...] = ()) -> str:
        c = sha(name)
        self.files[c] = {k: v.encode() for k, v in files.items()}
        self.trees[c] = tree or sha("tree:" + json.dumps(files, sort_keys=True))
        for b in on:
            self.ancestors.setdefault(b, set()).add(c)
        return c

    def tag(self, name: str, commit: str, message: str | None = None) -> None:
        self.tags[name] = {
            "sha": commit,
            "annotated": message is not None,
            "message": message or "",
            "obj": sha("tagobj:" + name),
        }

    def pull(
        self,
        n: int,
        head: str,
        base: str,
        *,
        release: bool = True,
        ref: str = "release-please--branches--main",
        fork: bool = False,
    ) -> dict[str, Any]:
        p = {
            "number": n,
            "state": "open",
            "user": {"login": BOT if release else "dev"},
            "head": {"sha": head, "ref": ref if release else f"feature-{n}", "repo": {"full_name": "fork/r" if fork else REPO}},
            "base": {"sha": base, "ref": "main"},
            "merged_at": None,
        }
        self.pulls[n] = p
        return p

    def run(
        self,
        rid: int,
        tag: str,
        *,
        status: str = "completed",
        conclusion: str | None = "success",
        attempt: int = 1,
        path: str = ".github/workflows/release.yml",
        event: str = "push",
    ) -> dict[str, Any]:
        r = {
            "id": rid,
            "head_branch": tag,
            "head_sha": self.tags[tag]["sha"],
            "status": status,
            "conclusion": conclusion,
            "run_attempt": attempt,
            "path": path,
            "event": event,
        }
        self.runs[rid] = r
        return r

    def release(
        self,
        tag: str,
        assets: dict[str, bytes],
        *,
        author: str = BOT,
        draft: bool = False,
        manifest: dict[str, Any] | None = None,
        digest: bool = True,
    ) -> dict[str, Any]:
        rel = {
            "id": self.new_id(),
            "tag_name": tag,
            "draft": draft,
            "immutable": not draft,
            "prerelease": True,
            "author": {"login": author},
            "assets": [],
            "html_url": f"https://x/{tag}",
            "upload_url": f"https://uploads/{tag}{{?name}}",
        }
        for name, data in assets.items():
            self._asset(rel, name, data, digest)
        if manifest is not None:
            self._asset(rel, "release-manifest.json", json.dumps(manifest).encode(), digest)
        self.releases.append(rel)
        return rel

    def _asset(self, rel: dict[str, Any], name: str, data: bytes, digest: bool = True) -> None:
        aid = self.new_id()
        self.blobs[aid] = data
        rel["assets"].append(
            {
                "id": aid,
                "name": name,
                "digest": ("sha256:" + hashlib.sha256(data).hexdigest()) if digest else None,
                "browser_download_url": f"https://dl/{aid}",
            }
        )

    def evidence(self, rid: int, name: str, payload: dict[str, Any]) -> None:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("gate-evidence.json", json.dumps(payload))
        aid = self.new_id()
        self.blobs[aid] = buf.getvalue()
        self.artifacts.setdefault(rid, []).append({"id": aid, "name": name})

    def check_for(self, head: str, name: str, external: str, conclusion: str, *, slug: str = SLUG, text: str = "") -> None:
        self.checks.append(
            {
                "id": self.new_id(),
                "name": name,
                "head_sha": head,
                "external_id": external,
                "conclusion": conclusion,
                "app": {"slug": slug},
                "output": {"title": conclusion, "text": text},
            }
        )

    def status_of(self, commit: str) -> dict[str, Any] | None:
        mine = [s for s in self.statuses if s["sha"] == commit]
        return mine[-1] if mine else None


class FakeApi(Api):
    def __init__(self, fake: Fake, token: str = "t") -> None:
        super().__init__(token, REPO, sleep=lambda _s: None)
        self.f = fake
        self.merge_base_override: dict[str, str] = {}  # head -> the merge base /compare answers with

    def _guard(self, path: str) -> None:
        for pat in self.f.fail:
            if re.search(pat, path):
                raise ApiError("GET", path, 500, "boom")

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        path = path.replace("{repo}", REPO)
        self._guard(path)
        params = params or {}
        f = self.f
        p = path.removeprefix(f"/repos/{REPO}")
        if p == "":
            return {"default_branch": "main"}
        if m := re.fullmatch(r"/git/commits/(\w+)", p):
            if m[1] not in f.trees:
                raise ApiError("GET", path, 404, "Not Found")
            return {"tree": {"sha": f.trees[m[1]]}}
        if m := re.fullmatch(r"/git/ref/tags/(.+)", p):
            t = f.tags.get(m[1])
            if not t:
                raise ApiError("GET", path, 404, "Not Found")
            return {
                "ref": f"refs/tags/{m[1]}",
                "object": {"type": "tag" if t["annotated"] else "commit", "sha": t["obj"] if t["annotated"] else t["sha"]},
            }
        if m := re.fullmatch(r"/git/ref/heads/(.+)", p):
            if m[1] not in f.branches:
                raise ApiError("GET", path, 404, "Not Found")
            return {"object": {"type": "commit", "sha": f.branches[m[1]]}}
        if m := re.fullmatch(r"/git/tags/(\w+)", p):
            t = next(v for v in f.tags.values() if v["obj"] == m[1])
            return {"object": {"type": "commit", "sha": t["sha"]}, "message": t["message"], "tagger": {"name": "bot"}}
        if m := re.fullmatch(r"/compare/(\w+)\.\.\.([\w.-]+)", p):
            a, b = m[1], m[2]
            if b in f.ancestors:
                return {"status": "ahead" if a in f.ancestors[b] else "diverged", "merge_base_commit": {"sha": a}}
            pull = next((x for x in f.pulls.values() if x["head"]["sha"] == b and x["base"]["sha"] == a), None)
            base = pull["base"]["sha"] if pull else a
            return {"status": "ahead", "merge_base_commit": {"sha": self.merge_base_override.get(b, base)}}
        if m := re.fullmatch(r"/actions/runs/(\d+)", p):
            if int(m[1]) not in f.runs:
                raise ApiError("GET", path, 404, "Not Found")
            return f.runs[int(m[1])]
        if m := re.fullmatch(r"/actions/workflows/([^/]+)/runs", p):
            runs = [r for r in f.runs.values() if r["head_sha"] == params.get("head_sha") and r["path"].endswith(m[1])]
            if params.get("event"):
                runs = [r for r in runs if r["event"] == params["event"]]
            if params.get("status") == "success":
                runs = [r for r in runs if r["conclusion"] == "success"]
            return {"workflow_runs": runs}
        if m := re.fullmatch(r"/actions/runs/(\d+)/artifacts", p):
            return {"artifacts": [a for a in f.artifacts.get(int(m[1]), []) if a["name"] == params.get("name")]}
        if m := re.fullmatch(r"/releases/tags/(.+)", p):
            rel = next((r for r in f.releases if r["tag_name"] == m[1] and not r["draft"]), None)
            if not rel:
                raise ApiError("GET", path, 404, "Not Found")
            return rel
        if m := re.fullmatch(r"/pulls/(\d+)", p):
            return f.pulls[int(m[1])]
        if m := re.fullmatch(r"/commits/(\w+)/status", p):
            return {"statuses": [s for s in f.statuses if s["sha"] == m[1]][::-1]}
        raise AssertionError(f"unrouted GET {path}")

    def raw(self, path: str, params: dict[str, Any] | None = None, accept: str = "") -> bytes:
        path = path.replace("{repo}", REPO)
        self._guard(path)
        m = re.fullmatch(rf"/repos/{REPO}/contents/(.+)", path)
        if m is None:
            raise AssertionError(path)
        ref = str((params or {}).get("ref") or "main")
        commit = self.f.branches.get(ref, ref)
        data = self.f.files.get(commit, {}).get(str(m[1]))
        if data is None:
            raise ApiError("GET", path, 404, "Not Found")
        return data

    def paginate(self, path: str, params: dict[str, Any] | None = None, key: str | None = None):
        path = path.replace("{repo}", REPO)
        self._guard(path)
        params = params or {}
        f = self.f
        p = path.removeprefix(f"/repos/{REPO}")
        if m := re.fullmatch(r"/git/matching-refs/tags/(.*)", p):
            yield from ({"ref": f"refs/tags/{t}"} for t in sorted(f.tags) if t.startswith(m[1]))
        elif m := re.fullmatch(r"/commits/(\w+)/check-runs", p):
            yield from (c for c in f.checks if c["head_sha"] == m[1] and c["name"] == params.get("check_name"))
        elif re.fullmatch(r"/actions/workflows/([^/]+)/runs", p):
            yield from self.get(path, params)["workflow_runs"]
        elif m := re.fullmatch(r"/actions/runs/(\d+)/jobs", p):
            yield from f.jobs.get(int(m[1]), [])
        elif p == "/pulls":
            yield from (x for x in f.pulls.values() if x["state"] == "open")
        elif p == "/releases":
            yield from f.releases
        else:
            raise AssertionError(f"unrouted paginate {path}")

    def graphql(self, query: str, variables: dict[str, Any]) -> Any:
        self._guard("/graphql")
        return {"repository": {"mergeQueue": {"entries": {"nodes": list(self.f.queue)}}}}

    def download(self, path: str, accept: str = "") -> bytes:
        path = path.replace("{repo}", REPO)
        self._guard(path)
        m = re.search(r"/(?:assets|artifacts)/(\d+)", path)
        assert m, path
        return self.f.blobs[int(m[1])]

    def send(self, method: str, path: str, payload: Any = None) -> Any:
        path = path.replace("{repo}", REPO)
        self._guard(path)
        f = self.f
        f.writes.append((method, path, payload))
        p = path.removeprefix(f"/repos/{REPO}")
        if p == "/check-runs":
            c = dict(payload, id=f.new_id(), app={"slug": SLUG})
            f.checks.append(c)
            return c
        if m := re.fullmatch(r"/statuses/(\w+)", p):
            f.statuses.append(dict(payload, sha=m[1]))
            return {}
        if p == "/git/tags":
            obj = sha("tagobj:" + payload["tag"])
            f.pending_tag = {"name": payload["tag"], "sha": payload["object"], "message": payload["message"], "obj": obj}  # type: ignore[attr-defined]
            return {"sha": obj}
        if p == "/git/refs":
            name = payload["ref"].removeprefix("refs/tags/")
            if name in f.tags:
                raise ApiError("POST", path, 422, "Reference already exists")
            pt = f.pending_tag  # type: ignore[attr-defined]
            f.tags[name] = {"sha": pt["sha"], "annotated": True, "message": pt["message"], "obj": pt["obj"]}
            return {}
        raise AssertionError(f"unrouted {method} {path}")
