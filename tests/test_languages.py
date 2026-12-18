import pytest
from ciwf import languages
from ciwf.gha import CiwfError

ALL = ("rust", "python", "js", "go", "ruby", "actions")


@pytest.mark.parametrize(
    ("spec", "detected", "expected"),
    [
        ("auto", {"rust", "go"}, ["rust", "go"]),
        ('["auto"]', {"python"}, ["python"]),
        ('["auto","go"]', {"rust"}, ["rust", "go"]),
        ('["auto","!rust"]', {"rust", "python"}, ["python"]),
        ('["rust"]', {"rust", "python", "go"}, ["rust"]),
        ("[]", {"rust"}, []),
    ],
)
def test_resolution(spec, detected, expected):
    assert languages.resolve(languages.parse(spec), detected, ALL).languages == expected


def test_forced_names_are_reported():
    res = languages.resolve(languages.parse('["auto","go"]'), {"rust"}, ALL)
    assert res.forced == {"go"}


def test_unused_name_is_dropped_with_a_notice():
    res = languages.resolve(languages.parse('["auto","terraform"]'), {"rust"}, ALL)
    assert res.languages == ["rust"]
    assert res.notices == ["languages: 'terraform' has no effect on this workflow; ignored"]


@pytest.mark.parametrize(
    ("spec", "message"),
    [
        ('["cobol"]', "unknown name 'cobol'"),
        ("rust", "must be 'auto' or a JSON array"),
        ('{"rust": true}', "must be 'auto' or a JSON array"),
        ("", "must be 'auto' or a JSON array"),
        ('["rust","!rust"]', "both forced and excluded"),
        ('["!rust"]', 'needs "auto"'),
    ],
)
def test_invalid_specs_are_errors(spec, message):
    with pytest.raises(CiwfError, match=message):
        languages.parse(spec)


def test_detection_by_file_name_and_extension():
    found = languages.detect(
        [
            "Cargo.toml",
            "app/x.py",
            "web/tsconfig.build.json",
            "cmd/go.mod",
            "Gemfile",
            ".github/workflows/ci.yml",
            "Dockerfile.dev",
            "infra/main.tf",
            "chart/Chart.yaml",
        ]
    )
    assert set(found) == {"rust", "python", "js", "go", "ruby", "actions", "docker", "terraform", "k8s"}


def test_detection_skips_vendored_trees():
    assert languages.detect(["vendor/x/go.mod", "node_modules/p/package.json", ".specify/x.py"]) == {}


def test_k8s_detected_from_manifest_content():
    texts = {"deploy/app.yaml": "apiVersion: apps/v1\nkind: Deployment\n", "conf/other.yaml": "name: x\nkind: y\n"}
    found = languages.detect(list(texts), texts.__getitem__)
    assert found == {"k8s": ["deploy/app.yaml"]}


def test_excludes_cross_directories():
    assert languages.is_excluded("fixtures/a/b/go.mod", ["fixtures/**"])
    assert languages.is_excluded("fixtures/a/go.mod", ["fixtures"])
    assert not languages.is_excluded("src/go.mod", ["fixtures/**"])
