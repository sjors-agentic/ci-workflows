"""supply-chain.yml verdict: parse every auditor's output, apply waivers and the threshold, decide.

Statuses per auditor: ran | empty | skipped | error. The verdict is `error` when any auditor
errored, `fail` when one that is not report-only counted a finding, `pass` when something ran,
and `empty` when nothing had inputs. Outputs are written before the final exit, so a caller's
`if: failure()` job can read the finding IDs.
"""

from __future__ import annotations

import json
import os

from ciwf import gha, languages
from ciwf.supply_plan import AUDITORS, waiver_applies

CVSS_FLOOR = {"low": 0.1, "moderate": 4.0, "high": 7.0, "critical": 9.0}
UNSCORED_CVSS = 4.0  # an osv group without a CVSS score ranks as moderate
ZIZMOR_RANK = {"informational": 0, "low": 1, "medium": 2, "high": 3}
ZIZMOR_FLOOR = {"low": 1, "moderate": 2, "high": 3, "critical": 3}  # zizmor has no critical


class ParseError(Exception):
    pass


def finding(ids, source, title, severity=None) -> dict:
    ids = [i for i in dict.fromkeys(ids) if i]
    return {"ids": ids, "source": source, "title": title, "severity": severity}


def _load_json(path: str):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError) as exc:
        raise ParseError(f"unreadable output {os.path.basename(path)}: {exc}") from exc


def parse_osv(path: str, cwd: str) -> tuple[int, list[dict]]:
    """osv-scanner --all-packages JSON -> (packages extracted, findings). Uncalled groups are dropped."""
    data = _load_json(path)
    packages, out = 0, []
    for res in data.get("results") or []:
        src = os.path.relpath(res.get("source", {}).get("path", ""), cwd).replace(os.sep, "/")
        for pkg in res.get("packages") or []:
            packages += 1
            p = pkg.get("package", {})
            for g in pkg.get("groups") or []:
                analysis = g.get("experimental_analysis") or {}
                if analysis and not any(a.get("called") for a in analysis.values()):
                    continue
                try:
                    score = float(g.get("max_severity") or "")
                except ValueError:
                    score = None
                title = f"{p.get('ecosystem')}/{p.get('name')}@{p.get('version')}"
                out.append(finding(list(g.get("ids", [])) + list(g.get("aliases", [])), src, title, score))
    return packages, out


def parse_cargo_deny(path: str, source: str) -> list[dict]:
    out = []
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError as exc:
        raise ParseError(f"no cargo-deny output: {exc}") from exc
    for line in lines:
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        fields = obj.get("fields", {}) if obj.get("type") == "diagnostic" else {}
        if fields.get("severity") != "error":
            continue
        adv = fields.get("advisory") or {}
        ids = [adv["id"], *adv.get("aliases", [])] if adv.get("id") else [str(fields.get("code", "cargo-deny"))]
        out.append(finding(ids, source, str(fields.get("message", ""))))
    return out


def parse_pip_audit(path: str, source: str) -> tuple[list[dict], list[str]]:
    """-> (findings, unassessed packages). A skip_reason is unassessed, never clean (review P2)."""
    data = _load_json(path)
    out, unassessed = [], []
    for dep in data.get("dependencies", []):
        if dep.get("skip_reason"):
            unassessed.append(f"{dep.get('name')}: {dep['skip_reason']}")
            continue
        for v in dep.get("vulns", []):
            out.append(finding([v.get("id"), *v.get("aliases", [])], source, f"{dep.get('name')}=={dep.get('version')}"))
    return out, unassessed


def parse_govulncheck(path: str, source: str) -> list[dict]:
    """govulncheck -json stream -> one finding per reachable OSV id (trace[0] names a function)."""
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except OSError as exc:
        raise ParseError(f"no govulncheck output: {exc}") from exc
    dec, i, aliases, reached = json.JSONDecoder(), 0, {}, set()
    while i < len(text):
        while i < len(text) and text[i].isspace():
            i += 1
        if i >= len(text):
            break
        try:
            obj, i = dec.raw_decode(text, i)
        except json.JSONDecodeError as exc:
            raise ParseError(f"govulncheck output is not a JSON stream: {exc}") from exc
        if "osv" in obj:
            aliases[obj["osv"]["id"]] = obj["osv"].get("aliases", [])
        fnd = obj.get("finding")
        if fnd and fnd.get("trace") and fnd["trace"][0].get("function"):
            reached.add(fnd["osv"])
    return [finding([vid, *aliases.get(vid, [])], source, f"{vid} is reachable") for vid in sorted(reached)]


def parse_bundler_audit(path: str, source: str) -> list[dict]:
    data = _load_json(path)
    out = []
    for r in data.get("results", []):
        if r.get("type") == "unpatched_gem":
            adv, gem = r.get("advisory", {}), r.get("gem", {})
            ids = [adv.get("id"), adv.get("cve") and f"CVE-{adv['cve']}", adv.get("ghsa") and f"GHSA-{adv['ghsa']}"]
            out.append(finding(ids, source, f"{gem.get('name')}@{gem.get('version')}"))
        elif r.get("type") == "insecure_source":
            out.append(finding(["insecure-source"], source, f"insecure source {r.get('source')}"))
        else:
            raise ParseError(f"unknown bundler-audit result type {r.get('type')!r}")
    return out


def read_zizmor_sarif(path: str) -> tuple[list[dict], str | None]:
    """-> (findings, error). A missing or malformed report is an error, never 0 findings (review P1-3)."""
    try:
        data = _load_json(path)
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


def evaluate(plan: dict, records: dict[str, list[dict] | None], cwd: str, dep_review: dict) -> dict[str, dict]:
    """Per-auditor results from the plan and the runner's records (None: the step did not run)."""
    results = {}
    for name in AUDITORS:
        sel = plan["auditors"][name]
        result = {"status": sel["status"] or "skipped", "count": 0, "ids": [], "waived": 0,
                  "report_only": name in plan["report_only"], "reason": sel["reason"], "targets": len(sel["targets"])}  # fmt: skip
        results[name] = result
        if not sel["run"]:
            continue
        if name == "dependency-review":
            _dependency_review(result, dep_review)
            continue
        recs = records.get(name)
        if recs is None:
            result.update(status="error", reason="the auditor step did not run")
            continue
        try:
            status, reason, found = _auditor(name, plan, recs, cwd)
        except ParseError as exc:
            status, reason, found = "error", str(exc), []
        if name == "osv-scanner" and sel.get("forced_error"):
            status, reason = "error", sel["reason"]
        result.update(status=status, reason=reason or result["reason"], targets=len(recs))
        if status == "ran":
            _count(result, name, plan, found)
    return results


def _dependency_review(result: dict, dr: dict) -> None:
    try:
        vulns = json.loads(dr.get("vulns") or "[]")
    except json.JSONDecodeError:
        vulns = []
    vulns = vulns if isinstance(vulns, list) else []
    ids = sorted({v.get("advisory_ghsa_id", "") for v in vulns if isinstance(v, dict)} - {""})
    if dr.get("outcome") == "success" or vulns:
        result.update(status="ran", count=len(vulns), ids=ids)
    else:
        result.update(status="error", reason=f"dependency-review outcome {dr.get('outcome') or 'unknown'} with no vulnerable changes reported")


def _auditor(name: str, plan: dict, recs: list[dict], cwd: str) -> tuple[str, str, list[dict]]:
    errors = [r["error"] for r in recs if r.get("error")]
    if errors:
        return "error", "; ".join(errors), []
    found: list[dict] = []
    if name == "osv-scanner":
        rc = recs[0]["rc"]
        if rc == 128:
            return "empty", "osv-scanner extracted no packages", []
        if rc not in (0, 1):
            return "error", f"osv-scanner exited {rc}", []
        packages, found = parse_osv(recs[0]["out"], cwd)
        found = [f for f in found if not languages.is_excluded(f["source"], plan["excludes"])]
        return ("ran", "", found) if packages else ("empty", "osv-scanner extracted no packages", [])
    for r in recs:
        rc, source = r["rc"], r["target"]
        if name == "cargo-deny":
            hits = parse_cargo_deny(r["out"], f"{source}/Cargo.toml")
            if rc != 0 and not hits:
                return "error", f"cargo-deny exited {rc} in {source} without a finding", []
        elif name == "pip-audit":
            if rc not in (0, 1):
                return "error", f"pip-audit exited {rc} on {source}", []
            hits, unassessed = parse_pip_audit(r["out"], source)
            if unassessed:
                return "error", f"pip-audit could not assess {', '.join(unassessed)} in {source}", []
        elif name == "govulncheck":
            if rc != 0:
                return "error", f"govulncheck exited {rc} in {source} (GOOS={r.get('goos')})", []
            hits = parse_govulncheck(r["out"], f"{source}/go.mod")
        elif name == "bundler-audit":
            if rc not in (0, 1):
                return "error", f"bundle-audit exited {rc} on {source}", []
            hits = parse_bundler_audit(r["out"], source)
        else:  # zizmor
            if rc != 0:
                return "error", f"zizmor exited {rc}", []
            hits, err = read_zizmor_sarif(r["out"])
            if err:
                return "error", err, []
        found += hits
    return "ran", "", found


def _counts(name: str, plan: dict, f: dict) -> bool:
    if name == "osv-scanner":
        score = UNSCORED_CVSS if f["severity"] is None else f["severity"]
        return score >= CVSS_FLOOR[plan["severity"]]
    if name == "zizmor":
        return f["severity"] >= ZIZMOR_FLOOR[plan["severity"]]
    return True


def _count(result: dict, name: str, plan: dict, found: list[dict]) -> None:
    ids, count, waived, seen = set(), 0, 0, set()
    for f in found:
        key = (f["source"], f["title"], f["ids"][0] if f["ids"] else "")
        if key in seen:
            continue
        seen.add(key)
        if not _counts(name, plan, f):
            continue
        if name != "zizmor" and any(w["id"] in f["ids"] and waiver_applies(w, f["source"]) for w in plan["waivers"]):
            waived += 1
            continue
        count += 1
        ids |= set(f["ids"])
        print(f"::error title={name}::{f['source']}: {f['title']}: {', '.join(f['ids'][:3])}", flush=True)
    result.update(count=count, ids=sorted(ids), waived=waived)


def verdict(results: dict[str, dict]) -> tuple[str, list[str]]:
    failed = [n for n, r in results.items() if r["status"] == "error" or (r["count"] and not r["report_only"])]
    if any(r["status"] == "error" for r in results.values()):
        return "error", failed
    if failed:
        return "fail", failed
    if any(r["status"] == "ran" for r in results.values()):
        return "pass", failed
    return "empty", failed


def summary(plan: dict, results: dict[str, dict], outcome: str, sarif_files: list[str]) -> str:
    lines = [
        f"### supply-chain: {outcome}",
        "",
        f"Mode: {'full' if plan['full'] else 'diff'} ({plan['why']}). Root: `{plan['root']}`. "
        f"Languages: `{json.dumps(plan['languages'])}`. Fails at: {plan['severity']}.",
        "",
        "| Auditor | Status | Findings | Waived | Note |",
        "|---|---|---|---|---|",
    ]
    for n, r in results.items():
        note = r["reason"] + (" (report-only)" if r["report_only"] and r["status"] == "ran" else "")
        lines.append(f"| {n} | {r['status']} | {r['count'] if r['status'] == 'ran' else ''} | {r['waived'] or ''} | {note} |")
    lines.append("")
    if sarif_files:
        lines.append(f"SARIF: {len(sarif_files)} file(s) saved in the `sarif-supply-chain` artifact; not uploaded by this workflow (see sarif-upload.yml).")
    else:
        lines.append("SARIF: none written (pull_request event, `sarif: false`, or no successful run).")
    if not plan["enforce"]:
        lines.append("`enforce: false`: the verdict is reported and never fails the job.")
    return "\n".join(lines)


def main() -> int:
    out_dir = gha.env("CIWF_OUT")
    with open(os.path.join(out_dir, "plan.json"), encoding="utf-8") as f:
        plan = json.load(f)
    records = {}
    for name in AUDITORS:
        p = os.path.join(out_dir, "runs", f"{name}.json")
        if os.path.isfile(p):
            with open(p, encoding="utf-8") as f:
                records[name] = json.load(f)
    dep = {"outcome": gha.env("CIWF_DR_OUTCOME"), "vulns": os.environ.get("CIWF_DR_VULNS", "")}
    results = evaluate(plan, records, os.getcwd(), dep)
    outcome, failed = verdict(results)
    sarif_dir = gha.env("CIWF_SARIF_DIR")
    sarif_files = sorted(os.listdir(sarif_dir)) if plan["sarif"] and sarif_dir and os.path.isdir(sarif_dir) else []
    gha.write_outputs(
        {
            "verdict": outcome,
            "findings": str(sum(r["count"] for r in results.values())),
            "failed": ",".join(failed),
            "languages": json.dumps(plan["languages"], separators=(",", ":")),
            "results": json.dumps(results, separators=(",", ":")),
            "sarif": str(bool(sarif_files)).lower(),
        }
    )
    text = summary(plan, results, outcome, sarif_files)
    gha.write_summary(text)
    print(text)
    if outcome in ("fail", "error"):
        gha.annotate("error" if plan["enforce"] else "warning", f"supply-chain verdict {outcome}: {', '.join(failed)}")
        return 1 if plan["enforce"] else 0
    return 0


if __name__ == "__main__":
    gha.run_main(main)
