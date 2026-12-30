"""ciwf.contract_lint and the pure parts of ciwf.contracts (design §15.2)."""

import datetime as dt
import json
from pathlib import Path

import pytest
from ciwf import contract_lint as cl
from ciwf import contracts
from ciwf import contracts_plan as cp
from ciwf import schema_compat as sc
from ciwf.gha import CiwfError

OPENAPI = (
    Path(__file__).resolve().parent.parent
    / "fixtures"
    / "contracts"
    / "typespec"
    / "ok"
    / "generated"
    / "openapi"
    / "openapi.json"
)
TODAY = dt.date(2026, 12, 19)


def op(responses):
    return {"openapi": "3.2.0", "paths": {"/x": {"get": {"responses": responses}}}}


@pytest.mark.parametrize("key", ["200", "default", "4XX", "599", "x-extra"])
def test_status_key_ok(key):
    assert cl.status_key_findings(op({key: {}})) == []


@pytest.mark.parametrize("key", ["2xx", "600", "099", "ok", "20"])
def test_status_key_bad(key):
    assert len(cl.status_key_findings(op({key: {}}))) == 1


def test_json_schema_dialect():
    assert cl.status_key_findings({"jsonSchemaDialect": "https://spec.openapis.org/oas/3.1/dialect/base"}) == []
    assert cl.status_key_findings({"jsonSchemaDialect": "dialect/base"})


@pytest.mark.parametrize(
    ("pattern", "problem"),
    [
        ("^[0-9]+$", None),
        ("^(?:a|b)$", None),
        ("^[A-Za-z0-9_]+$", None),
        ("^\\d+$", "shorthand"),
        ("^\\\\d$", None),  # an escaped backslash, then d
        ("^\\w$", "shorthand"),
        ("^(?=a)a$", "lookaround"),
        ("^(a)\\1$", "backreference"),
        ("[0-9]+", "anchored"),
        ("^a|b$", "alternation"),
        ("^[|]$", None),
    ],
)
def test_pattern_problems(pattern, problem):
    got = cl.pattern_problems(pattern)
    assert (got == []) if problem is None else any(problem in p for p in got), got


def test_pattern_findings_walk_nested_schemas():
    doc = {"$defs": {"A": {"properties": {"p": {"pattern": "\\d"}}, "patternProperties": {"^x-": {}}}}}
    got = cl.pattern_findings(iter([("", doc)]))
    assert any(f.startswith("/$defs/A/properties/p") for f in got)
    # A property named "pattern" is a name, not a keyword.
    assert cl.pattern_findings(iter([("", {"properties": {"pattern": {"type": "string"}}})])) == []


def load_openapi():
    return json.loads(OPENAPI.read_text(encoding="utf-8"))


@pytest.mark.parametrize("name", cl.HTTP_MUTATIONS)
def test_http_mutations_apply_to_raw_emitter_output(name):
    doc = load_openapi()
    mutated = cl.mutate_http(doc, name)
    assert mutated is not None and mutated != doc


def mut(doc, name) -> dict:
    out = cl.mutate_http(doc, name)
    assert out is not None
    return out


def test_http_mutation_targets():
    doc = load_openapi()
    schemas = lambda name: mut(doc, name)["components"]["schemas"]
    assert "ciwfMutation" in schemas("new-required-request-property")["RunRequest"]["required"]
    assert schemas("request-property-max-decreased")["RunRequest"]["properties"]["shards"]["maximum"] == 15
    assert "ciwf-mutation" in schemas("response-property-enum-value-added")["State"]["enum"]
    removed = schemas("request-property-removed")["RunRequest"]["properties"]
    assert "repo" in removed and len(removed) == 2  # repo is required, so an optional one went
    assert sc.compare_openapi(doc, mut(doc, "sealed-add-optional"))
    assert cl.mutate_http({"openapi": "3.2.0", "paths": {}}, "request-property-removed") is None


ORPC = {
    "openrpc": "1.3.2",
    "methods": [
        {
            "name": "a",
            "params": [{"name": "x", "schema": {"type": "string"}}],
            "result": {"name": "r", "schema": {"type": "integer"}},
        },
        {"name": "b", "params": [], "result": {"name": "r", "schema": {}}},
    ],
}


def test_openrpc_compare():
    head = json.loads(json.dumps(ORPC))
    assert cl.compare_openrpc(ORPC, head) == []
    head["methods"] = head["methods"][:1]
    head["methods"][0]["params"][0]["required"] = True
    head["methods"][0]["result"]["schema"] = {"type": "integer", "minimum": 0}
    rules = {f.rule for f in cl.compare_openrpc(ORPC, head)}
    assert rules == {"method-removed", "required-added", "bound-narrowed"}
    assert [f.rule for f in cl.compare_openrpc(ORPC, None)] == ["schema-removed"]


def test_mcp_compare():
    base = {"tools": [{"name": "t", "inputSchema": {"type": "object"}}, {"name": "u"}]}
    head = {"result": {"tools": [{"name": "t", "inputSchema": {"type": "object", "required": ["a"]}}]}}
    assert {f.rule for f in cl.compare_mcp(base, head)} == {"tool-removed", "required-added"}
    assert cl.compare_mcp(base, base) == []


ENTRY = {"schema": "a.json", "rule": "property-removed", "reason": "moved", "version": "2.0.0", "expires": "2027-06-30"}


def test_allow_file_matches_and_validates():
    allow = cl.load_allow({"allow": [ENTRY, {**ENTRY, "pointer": "/properties/x", "schema": "b.json"}]}, TODAY)
    assert allow.errors == []
    assert allow.match("a.json", "property-removed", "/properties/y")
    assert not allow.match("a.json", "required-added")
    assert allow.match("b.json", "property-removed", "/properties/x/properties/z")
    assert not allow.match("b.json", "property-removed", "/properties/xy")


@pytest.mark.parametrize(
    ("entry", "error"),
    [
        ({**ENTRY, "reason": ""}, "no reason"),
        ({k: v for k, v in ENTRY.items() if k != "version"}, "no new version"),
        ({k: v for k, v in ENTRY.items() if k != "expires"}, "no expires date"),
        ({**ENTRY, "reason": ["a", "list"]}, "no reason"),
        ({"schema": "a", "rule": "renamed", "reason": "r", "to": "b", "expires": "2027-01-01"}, "no new version"),
        ({k: v for k, v in ENTRY.items() if k != "schema"}, "names no schema"),
        ({**ENTRY, "colour": "red"}, "unknown keys"),
        ({**ENTRY, "expires": "soon"}, "YYYY-MM-DD"),
        ({"schema": "a", "rule": "renamed", "reason": "r"}, "needs `to`"),
    ],
)
def test_allow_file_errors(entry, error):
    allow = cl.load_allow({"allow": [entry]}, TODAY)
    assert any(error in e for e in allow.errors), allow.errors


def test_allow_file_expiry_and_exemptions():
    allow = cl.load_allow(
        {
            "allow": [
                {**ENTRY, "expires": "2026-01-01"},
                {"schema": "api", "rule": "conformance-exempt", "reason": "corpus lands in #12"},
                {
                    "schema": "old.json",
                    "rule": "renamed",
                    "reason": "v2 name",
                    "to": "new.json",
                    "version": "2",
                    "expires": "2027-01-01",
                },
                {
                    "operation": "POST /runs",
                    "rule": "request-property-removed",
                    "reason": "r",
                    "version": "2",
                    "expires": "2027-01-01",
                },
            ]
        },
        TODAY,
    )
    assert allow.errors == [] and "expired" in allow.notes[0]
    assert not allow.match("a.json", "property-removed")
    assert allow.match("api", "conformance-exempt")
    assert allow.rename("old.json") == "new.json"
    assert allow.match("openapi.json", "request-property-removed", "", "POST /runs")
    with pytest.raises(CiwfError):
        cl.load_allow({"entries": []}, TODAY)


# --- ciwf.contracts --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "want"),
    [("", None), ("[]", []), ('["a", "b"]', ["a", "b"]), ("a, b\nc", ["a", "b", "c"])],
)
def test_list_input(raw, want):
    assert contracts.list_input(raw, "x") == want


def test_map_input():
    assert contracts.map_input('{"jsonschema": "task gen"}', "x") == {"jsonschema": "task gen"}
    with pytest.raises(CiwfError):
        contracts.map_input('{"a": 1}', "x")


def test_auto_base(monkeypatch):
    monkeypatch.setattr(contracts, "stable_tag", lambda cwd: "t" * 40)
    pr = {"pull_request": {"base": {"sha": "b" * 40}, "head": {"ref": "feat/x"}}}
    assert contracts.auto_base("pull_request", pr, ".")[0] == "b" * 40
    release = {"pull_request": {"base": {"sha": "b" * 40}, "head": {"ref": "release-please--branches--main"}}}
    assert contracts.auto_base("pull_request", release, ".") == ("t" * 40, "the last stable tag")
    monkeypatch.setenv("CIWF_MERGE_GROUP_BASE", "m" * 40)
    assert contracts.auto_base("merge_group", {"merge_group": {"base_sha": "a" * 40}}, ".")[0] == "m" * 40
    assert contracts.auto_base("schedule", {}, ".")[0] == "t" * 40
    assert contracts.auto_base("push", {"before": "p" * 40}, ".")[0] == "p" * 40
    assert contracts.auto_base("push", {"before": cp.ZERO_SHA}, ".")[0] == "t" * 40


def run_for(changes, allow=None):
    plan = cp.Plan("b" * 40, "h" * 40, {}, {}, cp.manifest({}), cp.EXCLUDE, changes, [], [], [], "", [])
    inp = object.__new__(contracts.Inputs)
    return contracts.Run(inp, ".", ".", plan, allow or cl.Allow(), contracts.Tools("."))


def test_pairs_rename_without_and_with_allow():
    changes = [cp.Change("R", "a.schema.json", "b.schema.json"), cp.Change("M", "c.schema.json", "c.schema.json")]
    got = [(p.status, p.base, p.head) for p in run_for(changes).pairs(["**/*.schema.json"])]
    assert got == [("D", "a.schema.json", ""), ("A", "", "b.schema.json"), ("M", "c.schema.json", "c.schema.json")]
    entry = {
        "schema": "a.schema.json",
        "rule": "renamed",
        "reason": "r",
        "to": "b.schema.json",
        "version": "2",
        "expires": "2027-01-01",
    }
    allow = cl.load_allow({"allow": [entry]}, TODAY)
    got = [(p.status, p.base, p.head) for p in run_for(changes, allow).pairs(["**/*.schema.json"])]
    assert got[0] == ("R", "a.schema.json", "b.schema.json")


def test_kind_result_status():
    r = contracts.KindResult()
    r.finish()
    assert r.status == "not run"  # nothing compared, no command run
    r.work = 1
    r.gate("a", "pass")
    r.check(0, "b", "", "x", "m")
    r.finish()
    assert r.status == "pass"
    r.check(1, "b", "p", "rule", "msg")
    r.gate("b", "pass")  # a later pass does not hide the failure
    r.finish()
    assert r.status == "fail" and r.gates["b"] == "fail" and r.findings[0]["rule"] == "rule"


def test_dirs_with():
    files = ["api/tspconfig.yaml", "tspconfig.yaml", "research/x/tspconfig.yaml", "api/main.tsp"]
    assert contracts.dirs_with(files, "tspconfig.yaml", cp.EXCLUDE) == [".", "api"]


def test_load_any_reads_json_numbers_as_numbers():
    assert contracts.load_any(b'{"maximum": 1e3}', "x") == {"maximum": 1000.0}
    assert contracts.load_any(b"maximum: 3\n", "x") == {"maximum": 3}


def test_missing_base_fails(git_repo, monkeypatch):
    git_repo.write("a.schema.json", "{}")
    git_repo.commit()
    monkeypatch.setenv("CIWF_WORKDIR", str(git_repo.path))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "schedule")
    monkeypatch.delenv("GITHUB_EVENT_PATH", raising=False)
    monkeypatch.setattr(contracts, "stable_tag", lambda cwd: "")
    with pytest.raises(CiwfError, match="no base on schedule: the last stable tag not found"):
        contracts.main()


def test_uncovered_pairs():
    pair = {"kind": "jsonschema", "status": "D", "base_path": "x.json", "head_path": ""}
    manifest = {"jsonschema": {"paths": ["*.json", "archive/*.json"], "inputs": [], "emits": []}}
    plan = cp.Plan("b", "h", {}, {}, manifest, [], [], [], [], [pair], "", [])
    ran = {"jsonschema": {"status": "pass", "base_paths": ["a.json"], "head_paths": ["a.json"]}}
    assert contracts.uncovered(plan, ran, []) == ["plan-not-covered: jsonschema D x.json"]
    ran["jsonschema"]["base_paths"].append("x.json")
    assert contracts.uncovered(plan, ran, []) == []
    # A move into an excluded directory needs only its removal checked.
    plan.pairs = [{"kind": "jsonschema", "status": "R", "base_path": "x.json", "head_path": "archive/x.json"}]
    assert contracts.uncovered(plan, ran, ["archive/**"]) == []
    assert contracts.uncovered(plan, ran, []) == ["plan-not-covered: jsonschema R x.json"]
