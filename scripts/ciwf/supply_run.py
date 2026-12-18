"""supply-chain.yml auditor runner: `python -m ciwf.supply_run <auditor>`.

Runs one auditor over the targets in plan.json and records, per target, the exit code and the
path of its machine-readable output in $CIWF_OUT/runs/<auditor>.json. It never judges results:
supply_verdict does. SARIF goes to $CIWF_SARIF_DIR/<tool>-<workspace-slug>.sarif, written only by
a run that succeeded in this job.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable

from ciwf import gha
from ciwf.gha import CiwfError
from ciwf.supply_verdict import read_zizmor_sarif


def slug(path: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", path).strip("-") or "root"


def run(cmd: list[str], *, cwd: str | None = None, stdout: str | None = None, stderr: str | None = None, env=None) -> int:
    print(f"::group::{' '.join(cmd)}" + (f" (in {cwd})" if cwd else ""), flush=True)
    with contextlib.ExitStack() as stack:
        out = stack.enter_context(open(stdout, "w", encoding="utf-8")) if stdout else None
        err = stack.enter_context(open(stderr, "w", encoding="utf-8")) if stderr else None
        try:
            rc = subprocess.run(cmd, cwd=cwd, stdout=out, stderr=err, env=env).returncode
        except FileNotFoundError:
            rc = 127
    print("::endgroup::", flush=True)
    print(f"exit {rc}", flush=True)
    return rc


def cargo_workspaces(manifests: list[str], metadata: Callable[[str], dict], cwd: str) -> list[dict]:
    """Cargo.toml paths -> one entry per workspace root, found with `cargo metadata --no-deps`, not by
    directory ancestry: an independent nested project is its own workspace (review P2)."""
    seen: dict[str, dict] = {}
    for manifest in manifests:
        try:
            ws_root = metadata(manifest)["workspace_root"]
        except (KeyError, ValueError, subprocess.CalledProcessError) as exc:
            seen.setdefault(manifest, {"target": os.path.dirname(manifest) or ".", "error": f"cargo metadata failed for {manifest}: {exc}"})
            continue
        rel = os.path.relpath(ws_root, cwd).replace(os.sep, "/")
        seen.setdefault(rel, {"target": rel, "locked": os.path.isfile(os.path.join(ws_root, "Cargo.lock"))})
    return list(seen.values())


def cargo_metadata(manifest: str) -> dict:
    out = subprocess.run(
        ["cargo", "metadata", "--no-deps", "--format-version", "1", "--manifest-path", manifest],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return json.loads(out)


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
        return os.path.join(self.sarif_dir, f"{tool}-{slug(target)}.sarif") if self.plan["sarif"] else None

    def osv_scanner(self) -> list[dict]:
        root = self.plan["root"]
        args = ["osv-scanner", "scan", "source", "-r"]
        if self.plan["ignore_file"] and os.path.isfile(self.plan["ignore_file"]):
            args += ["--config", self.plan["ignore_file"]]
        if not shutil.which("go"):
            args += ["--no-call-analysis=go"]
        out = self.path("osv", "results.json")
        rc = run(args + ["--all-packages", "--format", "json", "--output-file", out, root])
        sarif = self.sarif("osv-scanner", root)
        if sarif and rc in (0, 1):
            run(args + ["--format", "sarif", "--output-file", sarif, root])
        return [{"target": root, "rc": rc, "out": out}]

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
                gha.annotate("notice", "no deny.toml: cargo-deny checks advisories only (licenses, bans and sources need a policy)", file=f"{target}/Cargo.toml")
            out = self.path("cargo-deny", f"{n}.jsonl")
            rc = run(args + ["--format", "json", "check", *checks], stderr=out)
            records.append({"target": target, "rc": rc, "out": out, "locked": ws["locked"], "checks": checks or ["all"]})
            sarif = self.sarif("cargo-deny", target)
            if sarif and rc in (0, 1):
                run(args + ["--format", "sarif", "check", *checks], stdout=sarif, stderr=os.devnull)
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
                        records.append({"target": t["path"], "kind": t["kind"], "error": "uv export --frozen failed (is uv.lock current?)"})
                        continue
                else:
                    shutil.copyfile(t["path"], lockdir)
                rc = run(base + ["-o", report, "--locked", os.path.dirname(lockdir)])
            records.append({"target": t["path"], "kind": t["kind"], "rc": rc, "out": report})
        return records

    def govulncheck(self) -> list[dict]:
        records = []
        for d in self.plan["auditors"]["govulncheck"]["targets"]:
            for goos in self.plan["goos"]:
                out = self.path("govulncheck", f"{slug(d)}-{goos}.json")
                rc = run(["govulncheck", "-format", "json", "./..."], cwd=d, stdout=out, env={**os.environ, "GOOS": goos})
                records.append({"target": d, "goos": goos, "rc": rc, "out": out})
        return records

    def bundler_audit(self) -> list[dict]:
        if not shutil.which("ruby") or not shutil.which("bundle-audit"):
            return [{"target": self.plan["root"], "error": "Ruby auditing needs a hosted runner or ruby on PATH; route this call to ubuntu-latest"}]
        records = []
        for lock in self.plan["auditors"]["bundler-audit"]["targets"]:
            out = self.path("bundler-audit", f"{slug(lock)}.json")
            d = os.path.dirname(lock) or "."
            rc = run(["bundle-audit", "check", "--format", "json", "--gemfile-lock", os.path.basename(lock), "."], cwd=d, stdout=out)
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
