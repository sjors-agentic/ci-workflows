"""ciwf.contracts_plan: manifest union, pairs and digest (design §15.3), and parity with ciwf.plan."""

import json

import pytest
from ciwf import contracts_plan as cp
from ciwf.gha import CiwfError

MANIFEST_BASE = (
    "contracts:\n  kinds:\n    jsonschema:\n      paths:\n        - '**/*.schema.json'\n        - packages/schemas/events.json\n"
)
MANIFEST_HEAD = "contracts:\n  kinds:\n    jsonschema:\n      paths:\n        - '**/*.schema.json'\n"


@pytest.mark.parametrize(
    ("glob", "path", "want"),
    [
        ("**/*.schema.json", "a.schema.json", True),
        ("**/*.schema.json", "x/y/a.schema.json", True),
        ("**/openapi*.{json,yaml,yml}", "svc/openapi.3.1.json", True),
        ("**/*.openapi.{json,yaml,yml}", "services/poc/contracts/poc-api.openapi.yaml", True),
        ("*.json", "x/a.json", False),
        ("specs/**", "specs/001/contracts/load-config.schema.json", True),
    ],
)
def test_glob(glob, path, want):
    assert cp.matches(path, [glob]) is want


def test_negated_glob():
    assert not cp.matches("a/fixtures/x.schema.json", ["**/*.schema.json", "!**/fixtures/**"])


def test_defaults_without_a_manifest():
    m = cp.manifest({})
    assert set(m) == {"typespec", "jsonschema", "openapi", "proto"}
    assert cp.exclude({}) == cp.EXCLUDE


def test_manifest_rejects_unknown_kind():
    with pytest.raises(CiwfError, match="unknown kind graphql"):
        cp.manifest({"contracts": {"kinds": {"graphql": {}}}})


def test_mode_none_turns_the_check_off():
    assert cp.manifest({"contracts": {"kinds": {"jsonschema": {"paths": ["*.json"]}}}}, "none") == {}


def test_union_keeps_base_globs():
    base = cp.manifest({"contracts": {"kinds": {"jsonschema": {"paths": ["a", "b"]}}}})
    head = cp.manifest({"contracts": {"kinds": {"jsonschema": {"paths": ["a"]}, "cel": {"paths": ["r/**"]}}}})
    assert cp.union(base, head) == {
        "jsonschema": {"paths": ["a", "b"], "inputs": [], "emits": []},
        "cel": {"paths": ["r/**"], "inputs": [], "emits": []},
    }


def test_pairs_exclude_and_status():
    m = cp.manifest({})
    changes = [
        cp.Change("M", "a.schema.json", "a.schema.json"),
        cp.Change("D", "fixtures/x.schema.json", ""),
        cp.Change("R", "old.schema.json", "new.schema.json"),
        cp.Change("A", "", "README.md"),
    ]
    pairs = cp.pairs(m, cp.EXCLUDE, changes)
    assert pairs == [
        {"kind": "jsonschema", "status": "M", "base_path": "a.schema.json", "head_path": "a.schema.json"},
        {"kind": "jsonschema", "status": "R", "base_path": "old.schema.json", "head_path": "new.schema.json"},
    ]


def test_digest_is_order_independent():
    a = {"kind": "jsonschema", "status": "M", "base_path": "a", "head_path": "a"}
    b = {"kind": "openapi", "status": "D", "base_path": "b", "head_path": ""}
    assert cp.digest([a, b]) == cp.digest([b, a])
    assert cp.digest([a]) != cp.digest([a, b])


def test_compute_sees_the_deleted_nonstandard_schema(git_repo):
    git_repo.write(".github/ci-lanes.yml", MANIFEST_BASE)
    git_repo.write("a.schema.json", "{}")
    git_repo.write("packages/schemas/events.json", "{}")
    git_repo.commit("base")
    base = git_repo.git("rev-parse", "HEAD").strip()
    git_repo.write(".github/ci-lanes.yml", MANIFEST_HEAD)
    git_repo.git("rm", "-q", "packages/schemas/events.json")
    git_repo.commit("head")
    head = git_repo.git("rev-parse", "HEAD").strip()
    plan = cp.compute(base, head, str(git_repo.path))
    assert plan.present == ["jsonschema"]
    assert plan.pairs == [{"kind": "jsonschema", "status": "D", "base_path": "packages/schemas/events.json", "head_path": ""}]
    # Without the base manifest the deletion would be invisible, and the digest would differ.
    assert plan.digest != cp.digest([])


def test_compute_without_base(git_repo):
    git_repo.write("a.schema.json", "{}")
    git_repo.commit()
    plan = cp.compute("", "HEAD", str(git_repo.path))
    assert plan.pairs == [] and plan.present == ["jsonschema"] and plan.base == ""


def test_missing_base_fails(git_repo):
    git_repo.write("a", "")
    git_repo.commit()
    with pytest.raises(CiwfError, match="base commit"):
        cp.compute("1" * 40, "HEAD", str(git_repo.path))


def test_cli_digest(git_repo, capsys):
    git_repo.write("a.schema.json", "{}")
    git_repo.commit()
    base = git_repo.git("rev-parse", "HEAD").strip()
    git_repo.write("a.schema.json", '{"type": "object"}')
    git_repo.commit()
    assert cp.main(["digest", base, "HEAD"]) == 0
    want = cp.digest([{"kind": "jsonschema", "status": "M", "base_path": "a.schema.json", "head_path": "a.schema.json"}])
    assert capsys.readouterr().out.strip() == want
    assert cp.main(["nope"]) == 2


def test_parity_with_plan():
    """plan.yml (ciwf.plan) and actions/contracts must compute the same digest from the same inputs."""
    plan = pytest.importorskip("ciwf.plan")
    docs = [{}, {"contracts": {"kinds": {"jsonschema": {"paths": ["**/*.schema.json", "packages/schemas/events.json"]}}}}]
    changes = [
        cp.Change("M", "a.schema.json", "a.schema.json"),
        cp.Change("D", "packages/schemas/events.json", ""),
        cp.Change("R", "svc/openapi.json", "svc/v2.openapi.yaml"),
        cp.Change("A", "", "proto/buf.yaml"),
        # The widened default globs (design §15.2, rev 3): a *.openapi.* file and an openapi.3.1.json.
        cp.Change("A", "", "services/poc-runner/contracts/poc-api.openapi.yaml"),
        cp.Change("M", "packages/contract/generated/openapi.3.1.json", "packages/contract/generated/openapi.3.1.json"),
    ]
    for doc in docs:
        mine = cp.digest(cp.pairs(cp.manifest(doc), cp.exclude(doc), changes))
        theirs = plan.contracts_plan(
            plan.contract_manifest(doc, "auto"),
            plan.contract_exclude(doc),
            [],
            [],
            changes,
            fires_always=True,
        )["digest"]
        assert mine == theirs, json.dumps(doc)


@pytest.mark.parametrize(
    ("digest", "want"),
    [
        # plan had no queue base: its list came from the head tree only, so a kind that an entry ahead
        # deleted is missing. Every kind plan's recovered base..head inventory holds is required.
        (cp.UNRESOLVED_DIGEST, ["jsonschema", "proto"]),
        # A standalone call without a digest keeps its explicit subset, with an unchanged proto present.
        ("", ["jsonschema"]),
        # A plan made with a base is cross-checked by its digest; its list stands.
        ("d" * 64, ["jsonschema"]),
    ],
)
def test_only_an_unresolved_plan_widens_the_required_kinds(digest, want):
    from ciwf import contracts

    assert contracts.required_kinds(["jsonschema"], ["jsonschema", "proto"], plan_digest=digest) == want
