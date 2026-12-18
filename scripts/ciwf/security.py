"""security.yml: actionlint, zizmor, the pin check, trivy config and OpenSSF Scorecard in one job.

Each check reports ran | empty | skipped | error with a count, like supply-chain. Scorecard is a
score, not a pass/fail test, so it is always report-only: it shows in the summary and never
fails the verdict.
"""

from __future__ import annotations

import json
import os
import shutil

from ciwf import ecosystems, gha, languages, pins
from ciwf.gha import CiwfError, run, slug
from ciwf.results import ZIZMOR_FLOOR, read_zizmor_sarif, verdict

CHECKS = ("actionlint", "zizmor", "pins", "trivy", "scorecard")
USED_LANGUAGES = ("actions", "docker", "terraform", "k8s")
TRIVY_SCANNERS = {"docker": ["dockerfile"], "terraform": ["terraform"], "k8s": ["kubernetes", "helm"]}
TRIVY_SEVERITIES = {
    "low": "LOW,MEDIUM,HIGH,CRITICAL",
    "moderate": "MEDIUM,HIGH,CRITICAL",
    "high": "HIGH,CRITICAL",
    "critical": "CRITICAL",
}
SCORECARD_LOW = 5  # checks scoring below this are listed


def result(status="skipped", count=0, ids=(), reason="", report_only=False) -> dict:
    return {"status": status, "count": count, "ids": sorted(set(ids)), "reason": reason, "report_only": report_only}


def parse_actionlint(path: str) -> list[dict]:
    with open(path, encoding="utf-8") as f:
        text = f.read().strip()
    return json.loads(text) if text else []


def parse_trivy(path: str) -> list[tuple[str, str]]:
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    return [
        (r.get("Target", ""), m.get("ID", ""))
        for r in data.get("Results") or []
        for m in r.get("Misconfigurations") or []
        if m.get("Status") == "FAIL"
    ]


def parse_scorecard(path: str) -> tuple[float, list[str]]:
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    low = [c["name"] for c in data.get("checks", []) if 0 <= c.get("score", -1) < SCORECARD_LOW]
    return float(data.get("score", -1)), low


class Security:
    def __init__(self, cfg: dict, out: str):
        self.cfg, self.out = cfg, out
        os.makedirs(out, exist_ok=True)
        if cfg["sarif"]:
            os.makedirs(cfg["sarif_dir"], exist_ok=True)
        files = languages.list_files(cfg["root"], cfg["excludes"])
        self.workflows = [gha.from_root(f, cfg["root"]) for f in files if ecosystems.matches_any(ecosystems.DETECT["actions"], f)]

    def sarif(self, tool: str) -> str | None:
        return os.path.join(self.cfg["sarif_dir"], f"{tool}-{slug(self.cfg['root'])}.sarif") if self.cfg["sarif"] else None

    def actionlint(self) -> dict:
        if "actions" not in self.cfg["languages"]:
            return result(reason="actions not selected")
        if not self.workflows:
            return result("empty", reason="no workflow or action files")
        out = os.path.join(self.out, "actionlint.json")
        rc = run(["actionlint", "-format", "{{json .}}", *self.workflows], stdout=out)
        if rc not in (0, 1):
            return result("error", reason=f"actionlint exited {rc}")
        try:
            errors = parse_actionlint(out)
        except (OSError, json.JSONDecodeError) as exc:
            return result("error", reason=f"unreadable actionlint output: {exc}")
        for e in errors:
            gha.annotate("error", f"actionlint [{e.get('kind')}]: {e.get('message')}", file=e.get("filepath"), line=e.get("line"))
        sarif = self.sarif("actionlint")
        if sarif:
            run(["actionlint", "-format", "{{sarif .}}", *self.workflows], stdout=sarif)
        return result("ran", len(errors), [e.get("kind", "actionlint") for e in errors])

    def zizmor(self) -> dict:
        if "actions" not in self.cfg["languages"]:
            return result(reason="actions not selected")
        if not self.workflows:
            return result("empty", reason="no workflow or action files")
        root = self.cfg["root"]
        args = ["zizmor", "--format", "sarif", "--min-severity", "low"] + ([] if self.cfg["zizmor_online"] else ["--offline"])
        cfg = next((c for c in (f"{root}/.github/zizmor.yml", f"{root}/zizmor.yml") if os.path.isfile(c)), "")
        out = os.path.join(self.out, "zizmor.sarif")
        rc = run(args + (["--config", cfg] if cfg else []) + self.workflows, stdout=out)
        if rc != 0:
            return result("error", reason=f"zizmor exited {rc}")
        found, err = read_zizmor_sarif(out)
        if err:
            return result("error", reason=err)
        hits = [f for f in found if f["severity"] >= ZIZMOR_FLOOR[self.cfg["severity"]]]
        for f in hits:
            gha.annotate("error", f"zizmor {f['ids'][0]}: {f['title']}", file=f["source"] or None)
        sarif = self.sarif("zizmor")
        if sarif:
            shutil.copyfile(out, sarif)
        return result("ran", len(hits), [f["ids"][0] for f in hits])

    def pins(self) -> dict:
        langs = self.cfg["languages"]
        if "actions" not in langs and "docker" not in langs:
            return result(reason="actions and docker not selected")
        issues = pins.scan(self.cfg["root"], self.cfg["excludes"], "actions" in langs, "docker" in langs)
        for i in issues:
            gha.annotate("error", i.message, file=i.file, line=i.line)
        return result("ran", len(issues), [i.status for i in issues])

    def trivy(self) -> dict:
        scanners = [s for lang in ("docker", "terraform", "k8s") if lang in self.cfg["languages"] for s in TRIVY_SCANNERS[lang]]
        if not self.cfg["trivy"]:
            return result(reason="trivy: false")
        if not scanners:
            return result(reason="docker, terraform and k8s not selected")
        base = ["trivy", "config", "--quiet", "--skip-check-update", "--misconfig-scanners", ",".join(scanners),
                "--severity", TRIVY_SEVERITIES[self.cfg["severity"]]]  # fmt: skip
        for g in self.cfg["excludes"]:
            base += ["--skip-files", g]
        out = os.path.join(self.out, "trivy.json")
        rc = run(base + ["--exit-code", "1", "--format", "json", "--output", out, self.cfg["root"]])
        if rc not in (0, 1):
            return result("error", reason=f"trivy exited {rc}")
        try:
            hits = parse_trivy(out)
        except (OSError, json.JSONDecodeError) as exc:
            return result("error", reason=f"unreadable trivy output: {exc}")
        for target, check in hits:
            gha.annotate("error", f"trivy {check}", file=gha.from_root(target, self.cfg["root"]))
        sarif = self.sarif("trivy")
        if sarif:
            run(base + ["--format", "sarif", "--output", sarif, self.cfg["root"]])
        return result("ran", len(hits), [c for _, c in hits])

    def scorecard(self) -> dict:
        mode, event = self.cfg["scorecard"], self.cfg["event"]
        if mode == "off":
            return result(reason="scorecard: off", report_only=True)
        if mode == "auto" and not (self.cfg["public"] and event in ("schedule", "workflow_dispatch")):
            return result(reason="auto: public repositories on schedule or workflow_dispatch only", report_only=True)
        out = os.path.join(self.out, "scorecard.json")
        rc = run(["scorecard", f"--repo=github.com/{self.cfg['repository']}", "--format=json", "--show-details"], stdout=out)
        if rc != 0:
            return result("error", reason=f"scorecard exited {rc}", report_only=True)
        try:
            score, low = parse_scorecard(out)
        except (OSError, json.JSONDecodeError, KeyError) as exc:
            return result("error", reason=f"unreadable scorecard output: {exc}", report_only=True)
        return result("ran", len(low), low, f"aggregate score {score}; checks below {SCORECARD_LOW} listed", report_only=True)


def config_from_env() -> dict:
    severity = gha.env("CIWF_SEVERITY", "high")
    if severity not in TRIVY_SEVERITIES:
        raise CiwfError(f"severity must be one of {', '.join(TRIVY_SEVERITIES)}, not '{severity}'")
    scorecard = gha.env("CIWF_SCORECARD", "auto")
    if scorecard not in ("auto", "always", "off"):
        raise CiwfError(f"scorecard must be auto, always or off, not '{scorecard}'")
    event = gha.env("CIWF_EVENT")
    return {
        "root": gha.normalize_root(gha.env("CIWF_ROOT", ".")),
        "languages": json.loads(gha.env("CIWF_LANGUAGES_RESOLVED", "[]")),
        "excludes": languages.parse_excludes(os.environ.get("CIWF_EXCLUDE_PATHS", "")),
        "severity": severity,
        "scorecard": scorecard,
        "trivy": gha.env_bool("CIWF_TRIVY", True),
        "zizmor_online": gha.env_bool("CIWF_ZIZMOR_ONLINE"),
        "enforce": gha.env_bool("CIWF_ENFORCE", True),
        "sarif": gha.env_bool("CIWF_SARIF", True) and event not in ("pull_request", "pull_request_target"),
        "sarif_dir": gha.env("CIWF_SARIF_DIR") or os.path.join(gha.env("RUNNER_TEMP", "/tmp"), "ciwf-sarif"),
        "event": event,
        "public": gha.env("CIWF_REPO_PRIVATE") != "true",
        "repository": gha.env("GITHUB_REPOSITORY"),
    }


def main() -> int:
    cfg = config_from_env()
    sec = Security(cfg, os.path.join(gha.env("RUNNER_TEMP", "/tmp"), "ciwf-security"))
    results = {name: getattr(sec, name)() for name in CHECKS}
    outcome, failed = verdict(results)
    sarif_files = sorted(os.listdir(cfg["sarif_dir"])) if cfg["sarif"] and os.path.isdir(cfg["sarif_dir"]) else []
    gha.write_outputs(
        {
            "verdict": outcome,
            "findings": str(sum(r["count"] for r in results.values() if not r["report_only"])),
            "failed": ",".join(failed),
            "languages": json.dumps(cfg["languages"], separators=(",", ":")),
            "results": json.dumps(results, separators=(",", ":")),
            "sarif": str(bool(sarif_files)).lower(),
        }
    )
    lines = [f"### security: {outcome}", "", f"Root: `{cfg['root']}`. Languages: `{json.dumps(cfg['languages'])}`.", "",
             "| Check | Status | Findings | Note |", "|---|---|---|---|"]  # fmt: skip
    for n, r in results.items():
        lines.append(
            f"| {n} | {r['status']} | {r['count'] if r['status'] == 'ran' else ''} | {r['reason']}{' (report-only)' if r['report_only'] else ''} |"
        )
    lines.append("")
    lines.append(
        f"SARIF: {len(sarif_files)} file(s) in the `sarif-security` artifact." if sarif_files else "SARIF: none written."
    )
    gha.write_summary("\n".join(lines))
    print("\n".join(lines))
    if outcome in ("fail", "error"):
        gha.annotate("error" if cfg["enforce"] else "warning", f"security verdict {outcome}: {', '.join(failed)}")
        return 1 if cfg["enforce"] else 0
    return 0


if __name__ == "__main__":
    gha.run_main(main)
