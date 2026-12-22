"""supply-chain.yml planner: validate inputs, find each auditor's inputs, decide what runs.

Writes $CIWF_OUT/plan.json (read by supply_run and supply_verdict) and the step outputs the
workflow's `if:` conditions use. Paths in the plan are repository-relative.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import subprocess
import tomllib
from collections.abc import Callable

from ciwf import ecosystems, gha, languages
from ciwf.gha import CiwfError

AUDITORS = ("osv-scanner", "dependency-review", "cargo-deny", "pip-audit", "govulncheck", "bundler-audit", "zizmor")
# Languages supply-chain uses: one auditor each, except js (osv-scanner only, design §2.4).
USED_LANGUAGES = ("rust", "python", "js", "go", "ruby", "actions")
SEVERITIES = ("low", "moderate", "high", "critical")
MERGE_GROUP_NOOP = "merge_group: no lockfile, manifest, policy file or workflow changed between base and head; nothing to audit"

_PIN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*(\[[^\]]*\])?\s*===?\s*[^\s;,*]+\s*(;.*)?$")
_INCLUDE = re.compile(r"^(-r|--requirement|-c|--constraint)(\s+|=)(\S+)$")
_IGNORED_OPTION = re.compile(
    r"^(-i|--index-url|--extra-index-url|--no-index|-f|--find-links|--trusted-host|--pre|--prefer-binary"
    r"|--require-hashes|--only-binary|--no-binary|--use-feature)\b"
)


# --- git paths ---------------------------------------------------------------------------------


def parse_name_status(out: str) -> list[str]:
    """`git diff -z --name-status -M` output -> every path it names (old and new for renames)."""
    tokens = out.split("\0")
    paths, i = [], 0
    while i < len(tokens) and tokens[i]:
        status = tokens[i]
        n = 2 if status[:1] in ("R", "C") else 1
        paths.extend(tokens[i + 1 : i + 1 + n])
        i += 1 + n
    return [p for p in paths if p]


def pr_changes(cwd: str | None = None) -> list[str] | None:
    """Files the PR changes, from the test merge commit's parents; None when HEAD^2 is missing."""
    probe = subprocess.run(["git", "rev-parse", "--verify", "-q", "HEAD^2"], capture_output=True, cwd=cwd, check=False)
    if probe.returncode != 0:
        return None
    return parse_name_status(gha.git("diff", "-z", "--name-status", "-M", "HEAD^1", "HEAD", cwd=cwd))


def merge_group_changes(base: str, cwd: str | None = None) -> list[str] | None:
    """Files changed between the merge group's base and HEAD; None when the base commit is missing.

    The checkout is a blob-less partial clone, so renames are not detected: a rename lists both
    paths as a delete and an add, which names the same files for the trigger table.
    """
    if not base:
        return None
    probe = subprocess.run(
        ["git", "rev-parse", "--verify", "-q", f"{base}^{{commit}}"], capture_output=True, cwd=cwd, check=False
    )
    if probe.returncode != 0:
        return None
    return parse_name_status(gha.git("diff", "-z", "--name-status", "--no-renames", base, "HEAD", cwd=cwd))


# --- waivers -----------------------------------------------------------------------------------


def _as_datetime(value) -> datetime.datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime.datetime):
        return value if value.tzinfo else value.replace(tzinfo=datetime.UTC)
    if isinstance(value, datetime.date):
        return datetime.datetime.combine(value, datetime.time(), datetime.UTC)
    raise CiwfError(f"waiver date '{value}' is not a TOML date")


def load_waivers(path: str, scope: str, text: str, now: datetime.datetime) -> list[dict]:
    """Active [[IgnoredVulns]] entries. Expiry follows osv-scanner v2.7.1 internal/config/config.go:56-64:
    effectiveUntil, falling back to the deprecated ignoreUntil; an expired entry is not a waiver."""
    try:
        cfg = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise CiwfError(f"{path}: not valid TOML: {exc}") from exc
    out = []
    for entry in cfg.get("IgnoredVulns", []) or []:
        vid = str(entry.get("id", "")).strip()
        if not vid:
            continue
        until = _as_datetime(entry.get("effectiveUntil")) or _as_datetime(entry.get("ignoreUntil"))
        if until is not None and until <= now:
            gha.annotate("warning", f"waiver for {vid} expired on {until.date()}; the finding applies again", file=path)
            continue
        out.append({"id": vid, "scope": scope, "source": path})
    return out


def waiver_applies(waiver: dict, path: str) -> bool:
    scope = waiver["scope"]
    return scope == "" or path == scope or path.startswith(scope + "/")


# --- pip-audit inputs --------------------------------------------------------------------------


def requirements_pinned(path: str, read: Callable[[str], str], seen: set[str] | None = None) -> tuple[bool, str, set[str]]:
    """Is every requirement `name==version`, following -r/-c includes? Returns (ok, reason, included)."""
    seen = set() if seen is None else seen
    if path in seen:
        return True, "", set()
    seen.add(path)
    try:
        text = read(path)
    except OSError:
        return False, f"{path}: cannot be read", set()
    included: set[str] = set()
    for raw in text.replace("\\\n", " ").splitlines():
        line = re.sub(r"(^|\s)#.*$", "", raw).strip()
        line = re.sub(r"\s--hash[=\s]\S+", "", line).strip()
        if not line or _IGNORED_OPTION.match(line):
            continue
        inc = _INCLUDE.match(line)
        if inc:
            target = os.path.normpath(os.path.join(os.path.dirname(path), inc.group(3))).replace(os.sep, "/")
            included.add(target)
            ok, reason, more = requirements_pinned(target, read, seen)
            included |= more
            if not ok:
                return False, reason, included
            continue
        if not _PIN.match(line):
            return False, f"{path}: '{line}' is not pinned with ==", included
    return True, "", included


def pip_targets(paths: list[str], read: Callable[[str], str]) -> tuple[list[dict], list[str]]:
    """Repository-relative Python files -> pip-audit targets and notices for OSV-only files."""
    targets, notices, included = [], [], set()
    reqs = [p for p in paths if ecosystems.matches_any(("**/requirements*.txt", "**/requirements/*.txt"), p)]
    for p in paths:
        base = os.path.basename(p)
        if base == "uv.lock":
            targets.append({"kind": "uv", "path": p})
        elif ecosystems.matches_any(("**/pylock.toml", "**/pylock.*.toml"), p):
            targets.append({"kind": "pylock", "path": p})
        elif base in ("poetry.lock", "pdm.lock", "Pipfile.lock"):
            notices.append(f"pip-audit does not read {p}; osv-scanner covers it")
    pinned = []
    for p in reqs:
        ok, reason, inc = requirements_pinned(p, read)
        included |= inc
        if ok:
            pinned.append(p)
        else:
            notices.append(f"pip-audit skips {reason}; osv-scanner still reads it")
    targets += [{"kind": "requirements", "path": p} for p in pinned if p not in included]
    return targets, notices


# --- planning ----------------------------------------------------------------------------------


def go_module_dirs(paths: list[str]) -> list[str]:
    dirs = set()
    for p in paths:
        if os.path.basename(p) == "go.mod":
            d = os.path.dirname(p)
            if not any(seg[:1] in ("_", ".") for seg in d.split("/") if seg):
                dirs.add(d or ".")
    return sorted(dirs)


def parse_list(text: str, name: str, allowed: tuple[str, ...]) -> set[str]:
    out = set()
    for tok in re.split(r"[\s,]+", text or ""):
        if not tok:
            continue
        if tok == "all":
            out |= set(allowed)
        elif tok in allowed:
            out.add(tok)
        else:
            raise CiwfError(f"{name}: unknown auditor '{tok}'. Known: {', '.join(allowed)}, all")
    return out


def parse_goos(text: str) -> list[str]:
    try:
        goos = json.loads(text or '["linux"]')
    except json.JSONDecodeError:
        goos = None
    if not isinstance(goos, list) or not goos or not all(isinstance(g, str) and re.fullmatch(r"[a-z0-9]+", g) for g in goos):
        raise CiwfError(f'goos must be a JSON array of GOOS names, for example ["linux","windows"]; got \'{text}\'')
    return goos


def build_plan(
    *,
    inputs: dict[str, str],
    event: str,
    public: bool,
    tracked: list[str],
    changed: list[str] | None,
    read: Callable[[str], str],
    now: datetime.datetime,
) -> dict:
    """Pure planning step. `tracked` is repository-relative.

    `changed` lists the files a pull_request or merge_group changes; None off those events or when
    the diff base is missing, which means a full scan.
    """
    root = gha.normalize_root(inputs.get("root", "."))
    mode = inputs.get("mode", "auto")
    if mode not in ("auto", "full"):
        raise CiwfError(f"mode must be auto or full, not '{mode}'")
    severity = inputs.get("severity", "high")
    if severity not in SEVERITIES:
        raise CiwfError(f"severity must be one of {', '.join(SEVERITIES)}, not '{severity}'")
    dep_review = inputs.get("dependency-review", "auto")
    if dep_review not in ("auto", "off"):
        raise CiwfError(f"dependency-review must be auto or off, not '{dep_review}'")
    report_only = parse_list(inputs.get("report-only", ""), "report-only", AUDITORS)
    excludes = languages.parse_excludes(inputs.get("exclude-paths", ""))
    spec = languages.parse(inputs.get("languages", "auto"))
    goos = parse_goos(inputs.get("goos", '["linux"]'))
    code_security = public or inputs.get("code-security") == "true"

    rel: dict[str, str] = {}
    for p in tracked:
        r = gha.to_root(p, root)
        if r is not None and not languages.is_excluded(p, excludes) and not ecosystems.is_vendored(r):
            rel[p] = r
    files = list(rel)

    def under_root(globs) -> list[str]:
        return sorted(p for p in files if ecosystems.matches_any(globs, rel[p]))

    detected = languages.detect(list(rel.values()), lambda r: read(gha.from_root(r, root)))
    res = languages.resolve(spec, detected, USED_LANGUAGES)
    for n in res.notices:
        gha.annotate("notice", n)

    # Full or diff mode.
    full, why, hits, noop = True, f"{event} event", set(), False
    ignore_file = inputs.get("ignore-file", "").strip()
    if mode == "full":
        why = "mode: full"
    elif inputs.get("full-scan-reason", "").strip():
        why = f"full-scan-reason: {inputs['full-scan-reason'].strip()}"
    elif event in ("pull_request", "merge_group"):
        if changed is None:
            why = (
                "no test merge commit (HEAD^2) to diff against"
                if event == "pull_request"
                else "merge_group base commit not found"
            )
        else:

            def full_trigger(p: str) -> bool:
                r = gha.to_root(p, root)
                return (
                    p == ignore_file
                    or ecosystems.matches_any(ecosystems.FULL_SCAN_TRIGGERS, p)
                    or (r is not None and ecosystems.matches_any(ecosystems.FULL_SCAN_TRIGGERS, r))
                )

            who = "the PR" if event == "pull_request" else "the merge group"
            trigger = next((p for p in changed if full_trigger(p)), None)
            if trigger:
                why = f"{who} changes {trigger}"
            else:
                full, why = False, f"{'PR' if event == 'pull_request' else 'merge_group'} diff ({len(changed)} files)"
                osv_hit = False
                for p in changed:
                    r = gha.to_root(p, root)
                    if r is None or languages.is_excluded(p, excludes):
                        continue
                    hits |= {a for a, globs in ecosystems.AUDITOR_TRIGGERS.items() if ecosystems.matches_any(globs, r)}
                    osv_hit = osv_hit or ecosystems.matches_any(ecosystems.supply_chain_paths(), r)
                # A merge group that changes no audited file finishes as a no-op. A PR always runs
                # the osv-scanner base layer.
                noop = event == "merge_group" and not hits and not osv_hit

    auditors: dict[str, dict] = {}
    notices: list[str] = []

    def put(name, run, reason, targets=(), status=None):
        auditors[name] = {"run": run, "status": status, "reason": reason, "targets": list(targets)}

    if noop:
        why = MERGE_GROUP_NOOP
        put("osv-scanner", False, MERGE_GROUP_NOOP, [root], status="skipped")
    else:
        put("osv-scanner", True, "base layer: every ecosystem under the root", [root])
    if event != "pull_request":
        put("dependency-review", False, "not a pull_request", status="skipped")
    elif dep_review == "off":
        put("dependency-review", False, "dependency-review: off", status="skipped")
    elif not code_security:
        put("dependency-review", False, "private repository without code-security", status="skipped")
    else:
        put("dependency-review", True, "pull_request (compares the whole PR, not only root)")

    for name, lang in ecosystems.AUDITOR_LANGUAGE.items():
        if lang not in res.languages:
            put(name, False, "excluded by languages" if lang in spec.excluded else "language not selected", status="skipped")
            continue
        if name == "cargo-deny":
            targets = under_root(("**/Cargo.toml",))
        elif name == "pip-audit":
            targets, pip_notices = pip_targets(under_root(ecosystems.DETECT["python"]), read)
            notices += pip_notices
        elif name == "govulncheck":
            targets = go_module_dirs(under_root(("**/go.mod",)))
        elif name == "bundler-audit":
            targets = under_root(("**/Gemfile.lock", "**/gems.locked"))
        else:
            targets = under_root(ecosystems.DETECT["actions"])
        forced = lang in res.forced
        if noop:
            put(name, False, MERGE_GROUP_NOOP, targets, status="skipped")
        elif not targets:
            if forced:
                put(name, False, f"{lang} is forced but {name} found no inputs under '{root}'", status="error")
            else:
                put(name, False, f"{lang} detected but nothing {name} can audit", status="empty")
        elif full:
            put(name, True, why, targets)
        elif forced:
            put(name, True, f"{lang} forced by languages", targets)
        elif name in hits:
            put(name, True, f"the {'PR' if event == 'pull_request' else 'merge group'} changes its files", targets)
        else:
            put(
                name,
                False,
                f"the {'PR' if event == 'pull_request' else 'merge group'} does not change its files",
                targets,
                status="skipped",
            )
    if "js" in res.forced and not detected.get("js") and not noop:
        put("osv-scanner", True, f"js is forced but no package.json or tsconfig under '{root}'", [root])
        auditors["osv-scanner"]["forced_error"] = True

    waivers = []
    for p in files:
        if os.path.basename(p) == "osv-scanner.toml":
            waivers += load_waivers(p, os.path.dirname(p), read(p), now)
    if ignore_file:
        try:
            waivers += load_waivers(ignore_file, "", read(ignore_file), now)
        except OSError:
            notices.append(f"ignore-file {ignore_file} not found: no global waivers")

    go_dirs = go_module_dirs(under_root(("**/go.mod",)))
    call_analysis = inputs.get("osv-call-analysis", "true") != "false"
    sarif = inputs.get("sarif", "true") == "true" and event not in ("pull_request", "pull_request_target")
    return {
        "root": root,
        "event": event,
        "full": full,
        "noop": noop,
        "why": why,
        "severity": severity,
        "enforce": inputs.get("enforce", "true") == "true",
        "report_only": sorted(report_only),
        "languages": res.languages,
        "goos": goos,
        "zizmor_online": inputs.get("zizmor-online") == "true",
        "sarif": sarif,
        "excludes": excludes,
        "ignore_file": ignore_file,
        "waivers": waivers,
        "osv_call_analysis": call_analysis,
        "go_call_analysis": bool(go_dirs) and call_analysis,
        "auditors": auditors,
        "notices": notices,
    }


def step_outputs(plan: dict, versions: dict[str, str]) -> dict[str, str]:
    a = plan["auditors"]
    tools = [f"{t}@{versions[t]}" for t in ("osv-scanner", "cargo-deny", "zizmor") if a[t]["run"]]
    out = {f"run-{name}": str(a[name]["run"]).lower() for name in AUDITORS}
    out.update(
        {
            "tools": ",".join(tools),
            "go": str(a["govulncheck"]["run"] or (a["osv-scanner"]["run"] and plan["go_call_analysis"])).lower(),
            "languages": json.dumps(plan["languages"], separators=(",", ":")),
            "allow-ghsas": ",".join(
                sorted({w["id"] for w in plan["waivers"] if w["scope"] == "" and w["id"].startswith("GHSA-")})
            ),
            "fail-on-severity": plan["severity"],
        }
    )
    return out


def main() -> int:
    names = [
        "languages", "mode", "full-scan-reason", "dependency-review", "code-security", "report-only", "enforce",
        "severity", "ignore-file", "exclude-paths", "root", "goos", "zizmor-online", "sarif",
        "osv-call-analysis",
    ]  # fmt: skip
    inputs = {n: os.environ.get("CIWF_" + n.upper().replace("-", "_"), "") for n in names}
    inputs = {k: (v if k == "exclude-paths" else v.strip()) for k, v in inputs.items() if v.strip()}
    event = gha.env("CIWF_EVENT")
    root = gha.normalize_root(inputs.get("root", "."))
    changed = None
    if inputs.get("mode", "auto") == "auto":
        if event == "pull_request":
            changed = pr_changes()
        elif event == "merge_group":
            changed = merge_group_changes(gha.env("CIWF_MERGE_GROUP_BASE"))

    def read(path: str) -> str:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()

    plan = build_plan(
        inputs=inputs,
        event=event,
        public=gha.env("CIWF_REPO_PRIVATE") != "true",
        tracked=gha.tracked_files(root),
        changed=changed,
        read=read,
        now=datetime.datetime.now(datetime.UTC),
    )
    out_dir = gha.env("CIWF_OUT")
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "plan.json"), "w", encoding="utf-8") as f:
        json.dump(plan, f, indent=1)
    versions = {
        "osv-scanner": gha.env("OSV_SCANNER_VERSION"),
        "cargo-deny": gha.env("CARGO_DENY_VERSION"),
        "zizmor": gha.env("ZIZMOR_VERSION"),
    }
    gha.write_outputs(step_outputs(plan, versions))
    for n in plan["notices"]:
        gha.annotate("notice", n)
    print(
        f"mode: {'no-op' if plan['noop'] else 'full' if plan['full'] else 'diff'} ({plan['why']}); root: {plan['root']}; languages: {plan['languages']}"
    )
    for name, a in plan["auditors"].items():
        print(f"  {name:18} {'run ' if a['run'] else (a['status'] or 'skip'):8} {a['reason']}")
    return 0


if __name__ == "__main__":
    gha.run_main(main)
