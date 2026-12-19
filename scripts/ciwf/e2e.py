"""actions/e2e-cli, e2e-web and e2e-desktop (design §5.3, docs/e2e.md).

    python -m ciwf.e2e cli      # install the built artifact in isolation, run golden cases and a script
    python -m ciwf.e2e web      # serve the app, wait for its URL, run Playwright, stop the server
    python -m ciwf.e2e desktop  # Tauri real-UI tests through nextest under xvfb

E2E tests the built artifact, never the source tree: a wheel goes into a clean venv, an archive is
extracted to a temporary PATH directory, and with `isolate` HOME is an empty directory and golden
cases run in an empty working directory.
"""

from __future__ import annotations

import difflib
import glob
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request
import zipfile

from ciwf import gha
from ciwf.gha import CiwfError

MAX_DIFF_LINES = 80


def workspace() -> str:
    return os.environ.get("GITHUB_WORKSPACE") or os.getcwd()


def temp(name: str) -> str:
    path = os.path.join(os.environ.get("RUNNER_TEMP") or workspace(), name)
    os.makedirs(path, exist_ok=True)
    return path


def resolve(argv: list[str]) -> list[str]:
    return [shutil.which(argv[0]) or argv[0], *argv[1:]]


def bin_dir(venv: str) -> str:
    return os.path.join(venv, "Scripts" if os.name == "nt" else "bin")


# --- cli ------------------------------------------------------------------------------------------


def artifacts(pattern: str) -> list[str]:
    if not pattern:
        raise CiwfError("artifact is empty; name the built files, for example dist/*.whl")
    base = workspace()
    pats = [p for p in pattern.split() if p]
    found = sorted({f for p in pats for f in glob.glob(p if os.path.isabs(p) else os.path.join(base, p)) if os.path.isfile(f)})
    if not found:
        raise CiwfError(f"artifact {pattern} matches no file; download the build artifact first")
    return found


def extract(archive: str, dest: str) -> None:
    root = os.path.realpath(dest)
    if archive.endswith(".zip"):
        with zipfile.ZipFile(archive) as z:
            for name in z.namelist():
                if not os.path.realpath(os.path.join(dest, name)).startswith(root + os.sep):
                    raise CiwfError(f"{archive}: entry {name} leaves the extraction directory")
            z.extractall(dest)
    elif archive.endswith((".tar.gz", ".tgz", ".tar.xz", ".tar.zst", ".tar")):
        if archive.endswith(".tar.zst"):
            subprocess.run(["tar", "--zstd", "-xf", archive, "-C", dest], check=True)
            return
        with tarfile.open(archive) as t:
            t.extractall(dest, filter="data")
    else:
        raise CiwfError(f"{archive}: not a .zip, .tar.gz, .tar.xz or .tar.zst archive")


def path_dirs(root: str) -> list[str]:
    """The extraction root plus every directory below it that holds an executable file."""
    dirs = [root]
    for d, _, names in os.walk(root):
        if d != root and any(os.access(os.path.join(d, n), os.X_OK) and not n.endswith((".so", ".dylib")) for n in names):
            dirs.append(d)
    return dirs


def install_cli(mode: str, pattern: str, tmp: str) -> list[str]:
    """Install the artifact; return the directories to put first on PATH."""
    if mode == "none":
        return []
    if mode == "wheel":
        venv = os.path.join(tmp, "venv")
        if gha.run(resolve(["uv", "venv", "--quiet", "--clear", "--no-project", venv])):
            raise CiwfError("uv venv failed; e2e-cli needs uv (setup-ci installs it)")
        wheels = artifacts(pattern)
        if gha.run(resolve(["uv", "pip", "install", "--quiet", "--python", venv, *wheels])):
            raise CiwfError(f"uv pip install failed for {', '.join(os.path.basename(w) for w in wheels)}")
        return [bin_dir(venv)]
    if mode == "archive":
        dirs: list[str] = []
        for i, a in enumerate(artifacts(pattern)):
            dest = os.path.join(tmp, f"archive-{i}")
            os.makedirs(dest, exist_ok=True)
            extract(a, dest)
            dirs += path_dirs(dest)
        return dirs
    if mode == "cargo-install":
        root = os.path.join(tmp, "cargo")
        src = pattern or "."
        if gha.run(resolve(["cargo", "install", "--locked", "--path", os.path.join(workspace(), src), "--root", root])):
            raise CiwfError(f"cargo install --path {src} failed")
        return [os.path.join(root, "bin")]
    raise CiwfError(f"install must be wheel, archive, cargo-install or none, not '{mode}'")


def golden_cases(golden_dir: str) -> list[str]:
    if not os.path.isdir(golden_dir):
        return []
    return sorted(f[: -len(".cmd")] for f in os.listdir(golden_dir) if f.endswith(".cmd"))


def normalize(text: str) -> str:
    return text.replace("\r\n", "\n")


def run_golden(case: str, golden_dir: str, cwd: str, env: dict[str, str]) -> tuple[bool, str]:
    """A case is <case>.cmd (a bash command line), <case>.out (the expected stdout; absent means
    empty) and an optional <case>.code (the expected exit code, default 0)."""
    with open(os.path.join(golden_dir, case + ".cmd"), encoding="utf-8") as f:
        cmd = f.read().strip()
    want_code = 0
    code_file = os.path.join(golden_dir, case + ".code")
    if os.path.isfile(code_file):
        with open(code_file, encoding="utf-8") as f:
            want_code = int(f.read().strip() or "0")
    out_file = os.path.join(golden_dir, case + ".out")
    want = ""
    if os.path.isfile(out_file):
        with open(out_file, encoding="utf-8") as f:
            want = normalize(f.read())
    proc = subprocess.run(
        [shutil.which("bash") or "bash", "-c", cmd], cwd=cwd, env=env, capture_output=True, text=True, check=False
    )
    got = normalize(proc.stdout)
    problems = []
    if proc.returncode != want_code:
        problems.append(f"exit {proc.returncode}, expected {want_code}; stderr: {proc.stderr.strip()[-400:]}")
    if got != want:
        diff = list(difflib.unified_diff(want.splitlines(), got.splitlines(), f"{case}.out", "actual", lineterm=""))
        problems.append("stdout differs:\n" + "\n".join(diff[:MAX_DIFF_LINES]))
    return not problems, "\n".join(problems)


def cli() -> int:
    mode = gha.env("CIWF_INSTALL", "none")
    isolate = gha.env_bool("CIWF_ISOLATE", True)
    tmp = temp("ciwf-e2e-cli")
    dirs = install_cli(mode, gha.env("CIWF_ARTIFACT"), tmp)
    env = dict(os.environ)
    env.pop("VIRTUAL_ENV", None)
    env["PATH"] = os.pathsep.join([*dirs, env.get("PATH", "")])
    golden = os.path.join(workspace(), gha.env("CIWF_GOLDEN_DIR", "tests/golden"))
    env["CIWF_GOLDEN_DIR"] = golden
    work = workspace()
    if isolate:
        home = os.path.join(tmp, "home")
        work = os.path.join(tmp, "work")
        for d in (home, work):
            shutil.rmtree(d, ignore_errors=True)
            os.makedirs(d)
        env.update(
            {
                "HOME": home,
                "USERPROFILE": home,
                "XDG_CONFIG_HOME": os.path.join(home, ".config"),
                "XDG_CACHE_HOME": os.path.join(home, ".cache"),
                "XDG_DATA_HOME": os.path.join(home, ".local", "share"),
            }
        )
    cases = golden_cases(golden)
    script = gha.env("CIWF_SCRIPT")
    if not cases and not script:
        raise CiwfError(
            f"no golden cases (*.cmd) in {os.path.relpath(golden, workspace())} and no script; e2e-cli would test nothing"
        )
    lines = [f"### e2e-cli: install {mode}, isolate {str(isolate).lower()}", ""]
    failed = 0
    for case in cases:
        ok, detail = run_golden(case, golden, work, env)
        lines.append(f"- {'pass' if ok else 'FAIL'} `{case}`")
        if not ok:
            failed += 1
            gha.annotate("error", f"e2e-cli: golden case {case} failed: {detail.splitlines()[0]}")
            print(f"--- {case}\n{detail}")
    update = gha.env("CIWF_UPDATE_COMMAND")
    if failed and update:
        gha.annotate("notice", f"e2e-cli: to accept the new output, run `{update}` and commit the golden files")
    if script:
        rc = subprocess.run([shutil.which("bash") or "bash", "-c", script], cwd=workspace(), env=env, check=False).returncode
        lines.append(f"- {'pass' if rc == 0 else 'FAIL'} script (exit {rc})")
        if rc:
            failed += 1
            gha.annotate("error", f"e2e-cli: script failed with exit {rc}")
    verdict = "fail" if failed else "pass"
    lines += ["", f"Verdict: {verdict} ({len(cases)} golden cases{', script' if script else ''})."]
    gha.write_summary("\n".join(lines))
    gha.write_outputs({"verdict": verdict, "path": os.pathsep.join(dirs)})
    print("\n".join(lines))
    return 1 if failed else 0


# --- web ------------------------------------------------------------------------------------------


def wait_for(url: str, seconds: float, proc: subprocess.Popen | None) -> None:
    deadline = time.time() + seconds
    last = ""
    while time.time() < deadline:
        if proc is not None and proc.poll() is not None:
            raise CiwfError(f"the serve command exited with {proc.returncode} before {url} answered")
        try:
            with urllib.request.urlopen(url, timeout=5) as resp:
                if resp.status < 500:
                    return
        except (urllib.error.URLError, OSError) as exc:
            last = str(exc)
        time.sleep(1)
    raise CiwfError(f"{url} did not answer within {seconds:.0f} s ({last})")


def stop(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            proc.terminate()
        else:
            os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        proc.kill()


def js_exec(cwd: str) -> list[str]:
    if os.path.isfile(os.path.join(cwd, "pnpm-lock.yaml")):
        return ["pnpm", "exec"]
    if any(os.path.isfile(os.path.join(cwd, f)) for f in ("bun.lock", "bun.lockb")):
        return ["bun", "x"]
    return ["npx", "--no-install"]


def web() -> int:
    cwd = os.path.join(workspace(), gha.normalize_root(gha.env("CIWF_WORKDIR", ".")))
    url = gha.env("CIWF_URL")
    if not url.startswith(("http://", "https://")):
        raise CiwfError(f"url must be an http(s) URL, not '{url}'")
    shard = gha.env("CIWF_SHARD", "1/1") or "1/1"
    tmp = temp("ciwf-e2e-web")
    junit = os.path.join(tmp, "junit.xml")
    report = os.path.join(tmp, "playwright-report")
    argv = [
        *js_exec(cwd),
        "playwright",
        "test",
        "--reporter=line,junit,html",
        f"--trace={gha.env('CIWF_TRACE', 'on-first-retry')}",
    ]
    if gha.env("CIWF_CONFIG"):
        argv.append(f"--config={gha.env('CIWF_CONFIG')}")
    for project in gha.env("CIWF_PROJECT").replace(",", " ").split():
        argv.append(f"--project={project}")
    if shard != "1/1":
        argv.append(f"--shard={shard}")
    argv += shlex.split(gha.env("CIWF_ARGS"))
    env = {
        **os.environ,
        "PLAYWRIGHT_JUNIT_OUTPUT_FILE": junit,
        "PLAYWRIGHT_HTML_OUTPUT_DIR": report,
        "PLAYWRIGHT_HTML_OPEN": "never",
        "BASE_URL": url,
        "PLAYWRIGHT_BASE_URL": url,
    }
    serve = gha.env("CIWF_SERVE")
    proc = None
    log = os.path.join(tmp, "serve.log")
    try:
        if serve:
            with open(log, "w", encoding="utf-8") as out:
                proc = subprocess.Popen(
                    [shutil.which("bash") or "bash", "-c", serve],
                    cwd=cwd,
                    stdout=out,
                    stderr=subprocess.STDOUT,
                    start_new_session=os.name != "nt",
                )
        wait_for(url, float(gha.env("CIWF_WAIT_SECONDS", "60") or "60"), proc)
        print(f"::group::{shlex.join(argv)}\n::endgroup::", flush=True)
        rc = subprocess.run(resolve(argv), cwd=cwd, env=env, check=False).returncode
    finally:
        if proc is not None:
            stop(proc)
    if rc and os.path.isfile(log):
        with open(log, encoding="utf-8") as f:
            print("::group::serve log (last 60 lines)\n" + "".join(f.readlines()[-60:]) + "::endgroup::")
    verdict = "fail" if rc else "pass"
    gha.write_summary(f"### e2e-web: {verdict}, shard {shard}, exit {rc}")
    ident = f"{gha.env('CIWF_OS', 'os').lower()}-{shard.replace('/', 'of')}"
    gha.write_outputs({"verdict": verdict, "report-path": report, "junit-path": junit, "id": ident})
    return 1 if rc else 0


# --- desktop --------------------------------------------------------------------------------------


def prepare_app(app: str) -> str:
    """The app binary, resolved inside the workspace or a download directory, with owner-execute
    restored: download-artifact drops the mode bits that a zip does not keep."""
    path = os.path.realpath(app if os.path.isabs(app) else os.path.join(workspace(), app))
    tmp = os.environ.get("RUNNER_TEMP") or workspace()
    roots = [os.path.realpath(r) for r in (workspace(), os.path.join(tmp, "ciwf-app"), os.path.join(tmp, "ciwf-artifact"))]
    if not any(path == r or path.startswith(r + os.sep) for r in roots):
        raise CiwfError(f"app-path {app} resolves outside the workspace and the downloaded artifacts")
    if not os.path.isfile(path):
        raise CiwfError(f"app-path {app} is not a file; check app-artifact and app-path")
    if os.name != "nt":
        os.chmod(path, os.stat(path).st_mode | 0o100)
    return path


def desktop() -> int:
    os_name = gha.env("CIWF_RUNNER_OS")
    if os_name == "macOS":
        raise CiwfError(
            "e2e-desktop does not run on macOS: there is no working WebDriver for Tauri on GitHub macOS runners "
            "(platevault e2e.yml); use ubuntu-latest or windows-latest"
        )
    driver = gha.env("CIWF_DRIVER", "tauri-plugin-webdriver")
    if driver not in ("tauri-plugin-webdriver", "tauri-driver"):
        raise CiwfError(f"driver must be tauri-plugin-webdriver or tauri-driver, not '{driver}'")
    binary = "tauri-webdriver" if driver == "tauri-plugin-webdriver" else "tauri-driver"
    if shutil.which(binary) is None:
        raise CiwfError(f"{binary} is not on PATH; the composite's install step should have installed it")
    archive = gha.env("CIWF_ARCHIVE")
    filters = json.loads(gha.env("CIWF_FILTER") or "{}") if gha.env("CIWF_FILTER").startswith("{") else {}
    flt = filters.get(os_name.lower(), filters.get("default", "")) if filters else gha.env("CIWF_FILTER")
    profile = gha.env("CIWF_NEXTEST_PROFILE", "e2e")
    argv = ["cargo", "nextest", "run", "--profile", profile, "--no-tests=fail", "--test-threads", "1"]
    if archive:
        found = artifacts(archive)
        argv += ["--archive-file", found[0], "--workspace-remap", workspace()]
    else:
        feats = gha.env("CIWF_FEATURES", "e2e")
        argv += ["--workspace", "--locked"] + (["--features", feats] if feats else [])
    if flt:
        argv += ["-E", flt]
    argv += shlex.split(gha.env("CIWF_ARGS"))
    env = dict(os.environ)
    app = gha.env("CIWF_APP_PATH")
    if app:
        env[gha.env("CIWF_APP_ENV", "E2E_APP_BIN") or "E2E_APP_BIN"] = prepare_app(app)
    display = gha.env("CIWF_DISPLAY", "xvfb")
    if os_name == "Linux" and display == "xvfb":
        if shutil.which("xvfb-run") is None:
            raise CiwfError("display xvfb needs xvfb-run; add xvfb to setup-ci system-packages (hosted Linux only)")
        inner = shlex.join(argv)
        wm = gha.env("CIWF_WINDOW_MANAGER")
        if wm:
            inner = f"{shlex.quote(wm)} >/tmp/ciwf-wm.log 2>&1 & sleep 2; {inner}"
        argv = ["xvfb-run", "-a", "-s", "-screen 0 1600x1200x24", "sh", "-c", inner]
    print(f"::group::{shlex.join(argv)}\n::endgroup::", flush=True)
    rc = subprocess.run(resolve(argv), cwd=workspace(), env=env, check=False).returncode
    verdict = "fail" if rc else "pass"
    gha.write_summary(f"### e2e-desktop: {verdict} on {os_name} with {driver}, exit {rc}")
    gha.write_outputs({"verdict": verdict, "report-path": os.path.join(workspace(), "target", "nextest", profile)})
    return 1 if rc else 0


COMMANDS = {"cli": cli, "web": web, "desktop": desktop}


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        raise CiwfError(f"usage: python -m ciwf.e2e {{{','.join(COMMANDS)}}}")
    return COMMANDS[sys.argv[1]]()


if __name__ == "__main__":
    gha.run_main(main)
