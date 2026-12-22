"""Result helpers shared by supply-chain and security: findings, zizmor SARIF and the verdict rule."""

from __future__ import annotations

import json
import os
import urllib.parse

from ciwf import languages

ZIZMOR_RANK = {"informational": 0, "low": 1, "medium": 2, "high": 3}
ZIZMOR_FLOOR = {"low": 1, "moderate": 2, "high": 3, "critical": 3}  # zizmor has no critical


class ParseError(Exception):
    pass


def finding(ids, source, title, severity=None) -> dict:
    ids = [i for i in dict.fromkeys(ids) if i]
    return {"ids": ids, "source": source, "title": title, "severity": severity}


def load_json(path: str):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError) as exc:
        raise ParseError(f"unreadable output {os.path.basename(path)}: {exc}") from exc


def read_zizmor_sarif(path: str) -> tuple[list[dict], str | None]:
    """-> (findings, error). A missing or malformed report is an error, never 0 findings (review P1-3)."""
    try:
        data = load_json(path)
        run = data["runs"][0]
        if data.get("version") != "2.1.0" or run["tool"]["driver"]["name"] != "zizmor":
            return [], "zizmor output is not zizmor SARIF 2.1.0"
        out = []
        for r in run.get("results", []):
            loc = (r.get("locations") or [{}])[0].get("physicalLocation", {}).get("artifactLocation", {}).get("uri", "")
            sev = str(r.get("properties", {}).get("zizmor/severity", "high")).lower()
            msg = r.get("message", {}).get("text", "")
            out.append(finding([r.get("ruleId", "zizmor")], loc, msg, ZIZMOR_RANK.get(sev, 3)))
        return out, None
    except ParseError as exc:
        return [], str(exc)
    except (KeyError, IndexError, TypeError) as exc:
        return [], f"zizmor SARIF lacks {exc}"


def verdict(results: dict[str, dict]) -> tuple[str, list[str]]:
    failed = [n for n, r in results.items() if r["status"] == "error" or (r["count"] and not r["report_only"])]
    if any(r["status"] == "error" for r in results.values()):
        return "error", failed
    if failed:
        return "fail", failed
    if any(r["status"] == "ran" for r in results.values()):
        return "pass", failed
    return "empty", failed


def _repo_path(uri: str, cwd: str, base: str = ".") -> str:
    """A SARIF artifact URI -> a repository-relative path. Relative URIs are relative to `base`."""
    path = urllib.parse.unquote(uri.removeprefix("file://"))
    if os.path.isabs(path):
        return os.path.relpath(path, cwd)
    return os.path.normpath(os.path.join(base, path.lstrip("/")))


def rebase_sarif_locations(sarif_path: str, cwd: str) -> int:
    """Rewrite absolute `file:` locations under cwd, the scan root, as repository-relative URIs; return
    how many changed. The checks run in a checkout beside ci-workflows', so an absolute path names that
    directory, which the uploader's own checkout does not have. Paths outside cwd stay as they are."""
    with open(sarif_path, encoding="utf-8") as f:
        data = json.load(f)
    root = os.path.realpath(cwd)
    changed = 0

    def rebase(loc: dict) -> None:
        nonlocal changed
        uri = loc.get("uri", "")
        path = urllib.parse.unquote(uri.removeprefix("file://")) if uri.startswith(("file:", "/")) else ""
        if not path or not os.path.isabs(path):
            return
        real = os.path.realpath(path)
        if real != root and not real.startswith(root + os.sep):
            return
        loc["uri"] = urllib.parse.quote(os.path.relpath(real, root))
        loc.pop("uriBaseId", None)
        changed += 1

    for run_ in data.get("runs") or []:
        for r in run_.get("results") or []:
            for loc in [*(r.get("locations") or []), *(r.get("relatedLocations") or [])]:
                rebase(loc.get("physicalLocation", {}).get("artifactLocation", {}))
        for art in run_.get("artifacts") or []:
            rebase(art.get("location", {}))
    if changed:
        with open(sarif_path, "w", encoding="utf-8") as f:
            json.dump(data, f)
    return changed


def drop_excluded_results(sarif_path: str, excludes: list[str], cwd: str, base: str = ".") -> int:
    """Remove SARIF results whose every location is under exclude-paths; return how many went."""
    if not excludes:
        return 0
    with open(sarif_path, encoding="utf-8") as f:
        data = json.load(f)
    dropped = 0
    for run_ in data.get("runs") or []:
        kept = []
        for r in run_.get("results") or []:
            uris = [
                loc.get("physicalLocation", {}).get("artifactLocation", {}).get("uri", "") for loc in r.get("locations") or []
            ]
            paths = [_repo_path(u, cwd, base) for u in uris if u]
            if paths and all(languages.is_excluded(p, excludes) for p in paths):
                dropped += 1
            else:
                kept.append(r)
        run_["results"] = kept
    with open(sarif_path, "w", encoding="utf-8") as f:
        json.dump(data, f)
    return dropped
