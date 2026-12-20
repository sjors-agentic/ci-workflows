"""supply-chain.yml auditor runner: `python -m ciwf.supply_run <auditor>`.

Runs one auditor over the targets in plan.json and records, per target, the exit code and the
path of its machine-readable output in $CIWF_OUT/runs/<auditor>.json. It never judges results:
supply_verdict does. SARIF goes to $CIWF_SARIF_DIR/<tool>-<workspace-slug>.sarif, written only by
a run that succeeded in this job.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
import tomllib

from ciwf import gha
from ciwf.cargo import cargo_metadata, cargo_workspaces
from ciwf.gha import CiwfError, run, slug
from ciwf.results import drop_excluded_results, read_zizmor_sarif

CARGO_DENY_FINDINGS_MASK = 15
NO_GO_CALL_ANALYSIS = "--no-call-analysis=go"


def osv_tool_error(rc: int) -> bool:
    """osv-scanner exits 0 (clean), 1 (findings), 128 (no packages); anything else is a tool error."""
    return rc not in (0, 1, 128)


def valid_sarif(path: str) -> bool:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return False
    return isinstance(data, dict) and data.get("version") == "2.1.0" and isinstance(data.get("runs"), list)


PKG = r'"?packages"?'


def drop_unversioned_packages(path: str) -> tuple[list[str], int]:
    """Drop the named pylock entries pip-audit can't assess (an unversioned directory, archive or vcs source).

    Returns the dropped names and the count of entries left. A lock it cannot split safely raises CiwfError.
    """
    with open(path, encoding="utf-8") as f:
        text = f.read()
    blocks = re.split(rf"(?m)^(?=(?![ \t]*\[+\s*{PKG}\s*\.)[ \t]*\[)", text)  # an entry keeps its sub-tables
    keep, dropped, left = [], [], 0
    for b in blocks:
        pkg = tomllib.loads(b)["packages"][0] if re.match(rf"\s*\[\[\s*{PKG}\s*\]\]", b) else None
        if pkg and pkg.get("name") and "version" not in pkg and any(pkg.get(k) for k in ("directory", "archive", "vcs")):
            dropped.append(pkg["name"])
        else:
            keep.append(b)
            left += pkg is not None
    if not dropped:
        return [], left
    kept = "".join(keep)
    if len(tomllib.loads(kept).get("packages", [])) != left or left + len(dropped) != len(tomllib.loads(text)["packages"]):
        raise CiwfError(f"{path}: cannot remove the unversioned [[packages]] entries safely")
    with open(path, "w", encoding="utf-8") as f:
        f.write(kept)
    return dropped, left


class Runner:
    def __init__(self, plan: dict, out_dir: str, sarif_dir: str):
        self.plan, self.out, self.sarif_dir = plan, out_dir, sarif_dir
        os.makedirs(os.path.join(out_dir, "runs"), exist_ok=True)
        if plan["sarif"]:
            os.makedirs(sarif_dir, exist_ok=True)

    def path(self, *parts: str) -> str:
        p = os.path.join(self.out, *parts)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        return p

    def sarif(self, tool: str, target: str) -> str | None:
        if not self.plan["sarif"]:
            return None
        # The digest keeps targets whose slugs collide (svc/api and svc-api) in separate files.
        digest = hashlib.sha256(target.encode()).hexdigest()[:8]
        return os.path.join(self.sarif_dir, f"{tool}-{slug(target)}-{digest}.sarif")

    def osv_scanner(self) -> list[dict]:
        root = self.plan["root"]
        args = ["osv-scanner", "scan", "source", "-r"]
        if self.plan["ignore_file"] and os.path.isfile(self.plan["ignore_file"]):
            args += ["--config", self.plan["ignore_file"]]
        out = self.path("osv", "results.json")
        record: dict = {"target": root, "out": out}
        if not (self.plan.get("osv_call_analysis", True) and shutil.which("go")):
            args += [NO_GO_CALL_ANALYSIS]
        rc = run(args + ["--all-packages", "--format", "json", "--output-file", out, root])
        if osv_tool_error(rc) and NO_GO_CALL_ANALYSIS not in args and shutil.which("osv-scanner"):
            # Go call analysis needs the Go toolchain to load every package; a cgo package without its
            # system headers (libasound2-dev, libgl1-mesa-dev) fails the whole scan. Judge the re-run.
            gha.annotate(
                "warning",
                f"osv-scanner exited {rc}, a tool error rather than a finding (Go call analysis cannot load a package, "
                "for example a cgo package without its system libraries). Re-running with --no-call-analysis=go: "
                "Go vulnerabilities are then reported without reachability. "
                "Set osv-call-analysis: false to skip the first attempt.",
            )
            args += [NO_GO_CALL_ANALYSIS]
            record["first_rc"] = rc
            rc = run(args + ["--all-packages", "--format", "json", "--output-file", out, root])
        record["rc"] = rc
        sarif = self.sarif("osv-scanner", root)
        if sarif and rc in (0, 1):
            run(args + ["--format", "sarif", "--output-file", sarif, root])
            # The verdict drops findings under exclude-paths; the uploaded alerts must match it.
            if os.path.isfile(sarif):
                drop_excluded_results(sarif, self.plan["excludes"], os.getcwd())
        return [record]

    def cargo_deny(self) -> list[dict]:
        records = []
        for n, ws in enumerate(cargo_workspaces(self.plan["auditors"]["cargo-deny"]["targets"], cargo_metadata, os.getcwd())):
            if "error" in ws:
                records.append(ws)
                continue
            target = ws["target"]
            cfg = next((c for c in (f"{target}/deny.toml", f"{target}/.cargo/deny.toml", "deny.toml") if os.path.isfile(c)), "")
            args = ["cargo", "deny", "--manifest-path", f"{target}/Cargo.toml", "--workspace", "--all-features"]
            if ws["locked"]:
                args.append("--locked")
            if cfg:
                args += ["--config", cfg]
            checks = [] if cfg else ["advisories"]
            if not cfg:
                gha.annotate(
                    "notice",
                    "no deny.toml: cargo-deny checks advisories only (licenses, bans and sources need a policy)",
                    file=f"{target}/Cargo.toml",
                )
            out = self.path("cargo-deny", f"{n}.jsonl")
            rc = run(args + ["--format", "json", "check", *checks], stderr=out)
            records.append({"target": target, "rc": rc, "out": out, "locked": ws["locked"], "checks": checks or ["all"]})
            sarif = self.sarif("cargo-deny", target)
            # cargo-deny's exit code is a bitmask of the check classes with findings (advisories 1,
            # bans 2, licenses 4, sources 8), so any value up to 15 is a completed run.
            if sarif and 0 <= rc <= CARGO_DENY_FINDINGS_MASK:
                run(args + ["--format", "sarif", "check", *checks], stdout=sarif, stderr=os.devnull)
                if not valid_sarif(sarif):
                    os.remove(sarif)
        return records

    def pip_audit(self) -> list[dict]:
        records = []
        base = ["pip-audit", "--strict", "--progress-spinner", "off", "-f", "json"]
        for n, t in enumerate(self.plan["auditors"]["pip-audit"]["targets"]):
            report = self.path("pip-audit", f"{n}.json")
            if t["kind"] == "requirements":
                rc = run(base + ["-o", report, "-r", t["path"], "--no-deps", "--disable-pip"])
            else:
                lockdir = self.path("pip-audit", f"lock-{n}", "pylock.toml")
                if t["kind"] == "uv":
                    export = [
                        "uv", "export", "--frozen", "--format", "pylock.toml", "--all-extras", "--all-groups",
                        "--all-packages", "--no-emit-workspace", "--project", os.path.dirname(t["path"]) or ".",
                        "-o", lockdir,
                    ]  # fmt: skip
                    if run(export) != 0:
                        records.append(
                            {"target": t["path"], "kind": t["kind"], "error": "uv export --frozen failed (is uv.lock current?)"}
                        )
                        continue
                else:
                    shutil.copyfile(t["path"], lockdir)
                try:
                    dropped, left = drop_unversioned_packages(lockdir)
                except (tomllib.TOMLDecodeError, CiwfError) as exc:
                    records.append(
                        {"target": t["path"], "kind": t["kind"], "error": f"cannot filter the lock for pip-audit: {exc}"}
                    )
                    continue
                for name in dropped:
                    gha.annotate(
                        "notice",
                        f"pip-audit skips local package {name} (no version); osv-scanner still reads the lock",
                        file=t["path"],
                    )
                if dropped and not left:  # pip-audit rejects a lock without packages
                    with open(report, "w", encoding="utf-8") as f:
                        json.dump({"dependencies": [], "fixes": []}, f)
                    rc = 0
                else:
                    rc = run(base + ["-o", report, "--locked", os.path.dirname(lockdir)])
            records.append({"target": t["path"], "kind": t["kind"], "rc": rc, "out": report})
        return records

    def govulncheck(self) -> list[dict]:
        records = []
        # The index keeps reports apart when two targets share a slug (svc/api and svc-api).
        for n, d in enumerate(self.plan["auditors"]["govulncheck"]["targets"]):
            for goos in self.plan["goos"]:
                out = self.path("govulncheck", f"{n}-{slug(d)}-{goos}.json")
                rc = run(["govulncheck", "-format", "json", "./..."], cwd=d, stdout=out, env={**os.environ, "GOOS": goos})
                records.append({"target": d, "goos": goos, "rc": rc, "out": out})
        return records

    def bundler_audit(self) -> list[dict]:
        if not shutil.which("ruby") or not shutil.which("bundle-audit"):
            return [
                {
                    "target": self.plan["root"],
                    "error": "Ruby auditing needs a hosted runner or ruby on PATH; route this call to ubuntu-latest",
                }
            ]
        records = []
        for n, lock in enumerate(self.plan["auditors"]["bundler-audit"]["targets"]):
            out = self.path("bundler-audit", f"{n}-{slug(lock)}.json")
            d = os.path.dirname(lock) or "."
            rc = run(
                ["bundle-audit", "check", "--format", "json", "--gemfile-lock", os.path.basename(lock), "."], cwd=d, stdout=out
            )
            records.append({"target": lock, "rc": rc, "out": out})
        return records

    def zizmor(self) -> list[dict]:
        root = self.plan["root"]
        args = ["zizmor", "--format", "sarif", "--min-severity", "low"]
        if not self.plan["zizmor_online"]:
            args.append("--offline")
        cfg = next((c for c in (f"{root}/.github/zizmor.yml", f"{root}/zizmor.yml") if os.path.isfile(c)), "")
        if cfg:
            args += ["--config", cfg]
        out = self.path("zizmor", "results.sarif")
        rc = run(args + self.plan["auditors"]["zizmor"]["targets"], stdout=out)
        sarif = self.sarif("zizmor", root)
        if sarif and rc == 0 and read_zizmor_sarif(out)[1] is None:
            shutil.copyfile(out, sarif)
        return [{"target": root, "rc": rc, "out": out}]


METHODS = {
    "osv-scanner": "osv_scanner",
    "cargo-deny": "cargo_deny",
    "pip-audit": "pip_audit",
    "govulncheck": "govulncheck",
    "bundler-audit": "bundler_audit",
    "zizmor": "zizmor",
}


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] not in METHODS:
        raise CiwfError(f"usage: supply_run <{'|'.join(METHODS)}>")
    auditor = sys.argv[1]
    out_dir = gha.env("CIWF_OUT")
    with open(os.path.join(out_dir, "plan.json"), encoding="utf-8") as f:
        plan = json.load(f)
    runner = Runner(plan, out_dir, gha.env("CIWF_SARIF_DIR") or os.path.join(out_dir, "sarif"))
    records = getattr(runner, METHODS[auditor])()
    with open(os.path.join(out_dir, "runs", f"{auditor}.json"), "w", encoding="utf-8") as f:
        json.dump(records, f, indent=1)
    return 0


if __name__ == "__main__":
    gha.run_main(main)
