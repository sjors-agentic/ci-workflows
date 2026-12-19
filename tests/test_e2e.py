import io
import tarfile
import zipfile
from pathlib import Path

import pytest
from ciwf import e2e
from ciwf.gha import CiwfError


def test_golden_pass_and_diff(tmp_path: Path):
    (tmp_path / "hi.cmd").write_text("echo hi\n")
    (tmp_path / "hi.out").write_text("hi\n")
    (tmp_path / "red.cmd").write_text("echo nope; exit 2\n")
    (tmp_path / "red.out").write_text("nope\n")
    (tmp_path / "red.code").write_text("2\n")
    (tmp_path / "bad.cmd").write_text("echo actual\n")
    (tmp_path / "bad.out").write_text("expected\n")
    assert e2e.golden_cases(str(tmp_path)) == ["bad", "hi", "red"]
    env = {"PATH": "/usr/bin:/bin"}
    assert e2e.run_golden("hi", str(tmp_path), str(tmp_path), env) == (True, "")
    assert e2e.run_golden("red", str(tmp_path), str(tmp_path), env)[0]
    ok, detail = e2e.run_golden("bad", str(tmp_path), str(tmp_path), env)
    assert not ok and "-expected" in detail and "+actual" in detail


def test_zip_slip_refused(tmp_path: Path):
    archive = tmp_path / "evil.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("../escape.txt", "x")
    with pytest.raises(CiwfError, match="leaves the extraction directory"):
        e2e.extract(str(archive), str(tmp_path / "out"))


def test_tar_extract_and_path_dirs(tmp_path: Path):
    archive = tmp_path / "tool.tar.gz"
    data = b"#!/bin/sh\necho hi\n"
    with tarfile.open(archive, "w:gz") as t:
        info = tarfile.TarInfo("tool-1.0/bin/tool")
        info.size, info.mode = len(data), 0o755
        t.addfile(info, io.BytesIO(data))
    out = tmp_path / "out"
    out.mkdir()
    e2e.extract(str(archive), str(out))
    assert str(out / "tool-1.0" / "bin") in e2e.path_dirs(str(out))


def test_unknown_archive(tmp_path: Path):
    f = tmp_path / "x.rar"
    f.write_text("")
    with pytest.raises(CiwfError, match="not a .zip"):
        e2e.extract(str(f), str(tmp_path))


def test_install_mode_checked(tmp_path: Path):
    with pytest.raises(CiwfError, match="install must be"):
        e2e.install_cli("pipx", "", str(tmp_path))


def test_prepare_app_restores_execute_and_stays_inside(tmp_path: Path, monkeypatch):
    ws = tmp_path / "ws"
    temp = tmp_path / "temp"
    (temp / "ciwf-app").mkdir(parents=True)
    ws.mkdir()
    app = temp / "ciwf-app" / "app"
    app.write_text("#!/bin/sh\n")
    app.chmod(0o644)
    monkeypatch.setenv("GITHUB_WORKSPACE", str(ws))
    monkeypatch.setenv("RUNNER_TEMP", str(temp))
    assert e2e.prepare_app(str(app)) == str(app.resolve())
    assert app.stat().st_mode & 0o100
    outside = tmp_path / "elsewhere"
    outside.write_text("")
    with pytest.raises(CiwfError, match="resolves outside"):
        e2e.prepare_app(str(outside))
    with pytest.raises(CiwfError, match="is not a file"):
        e2e.prepare_app(str(temp / "ciwf-app" / "missing"))
