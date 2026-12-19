"""schema-compat: one failing and one passing pair per rule, and the raw TypeSpec 1.18 emitter output
(design §15.2 gate 8; toolchain-api, "JSON Schema additive-only gate")."""

import json
from pathlib import Path

import pytest
from ciwf import schema_compat as sc

EMITTED = Path(__file__).resolve().parent.parent / "fixtures" / "contracts" / "typespec" / "ok" / "generated"
SEAL = {"not": {}}

OBJ = {"type": "object", "properties": {"a": {"type": "string"}, "b": {"type": "integer"}}, "required": ["a"]}


def obj(**over):
    out = json.loads(json.dumps(OBJ))
    out.update(over)
    return out


# (rule, base, failing head, passing head)
CASES = [
    ("property-removed", OBJ, obj(properties={"a": {"type": "string"}}), obj(properties={**OBJ["properties"], "c": {}})),
    (
        "definition-removed",
        {"$defs": {"X": {"type": "string"}, "Y": {}}},
        {"$defs": {"X": {"type": "string"}}},
        {"$defs": {"X": {"type": "string"}, "Y": {}, "Z": {}}},
    ),
    ("type-narrowed", {"type": ["string", "null"]}, {"type": "string"}, {"type": ["string", "null", "integer"]}),
    ("type-narrowed", {"type": "number"}, {"type": "integer"}, {"type": "number"}),
    ("type-narrowed", {"type": "string", "nullable": True}, {"type": "string"}, {"type": "string", "nullable": True}),
    ("enum-narrowed", {"enum": ["a", "b"]}, {"enum": ["a"]}, {"enum": ["a", "b", "c"]}),
    ("enum-narrowed", {"type": "string"}, {"type": "string", "const": "x"}, {"type": "string"}),
    ("format-narrowed", {"type": "string"}, {"type": "string", "format": "uuid"}, {"type": "string"}),
    (
        "format-narrowed",
        {"type": "string", "format": "uri"},
        {"type": "string", "format": "uuid"},
        {"type": "string"},
    ),
    ("pattern-narrowed", {"type": "string", "pattern": "^a"}, {"type": "string", "pattern": "^ab"}, {"type": "string"}),
    ("bound-narrowed", {"maximum": 10}, {"maximum": 9}, {"maximum": 11}),
    ("bound-narrowed", {"minLength": 1}, {"minLength": 2}, {"minLength": 0}),
    ("bound-narrowed", {"type": "array"}, {"type": "array", "maxItems": 3}, {"type": "array"}),
    ("bound-narrowed", {"multipleOf": 2}, {"multipleOf": 3}, {"multipleOf": 1}),
    ("bound-narrowed", {"type": "array"}, {"type": "array", "uniqueItems": True}, {"type": "array", "uniqueItems": False}),
    ("required-added", OBJ, obj(required=["a", "b"]), obj(required=[])),
    (
        "sealed-property-added",
        obj(unevaluatedProperties=SEAL),
        obj(unevaluatedProperties=SEAL, properties={**OBJ["properties"], "c": {"type": "string"}}),
        obj(unevaluatedProperties=SEAL),
    ),
    (
        "sealed-property-added",
        obj(additionalProperties=False),
        obj(additionalProperties=False, properties={**OBJ["properties"], "c": {}}),
        obj(additionalProperties=False),
    ),
    ("seal-added", OBJ, obj(unevaluatedProperties=SEAL), obj(unevaluatedProperties={})),
    ("seal-added", OBJ, obj(additionalProperties={"type": "string"}), obj(additionalProperties=True)),
    ("ref-changed", {"$ref": "#/$defs/A"}, {"$ref": "#/$defs/B"}, {"$ref": "#/$defs/A"}),
    (
        "branch-removed",
        {"oneOf": [{"type": "string"}, {"type": "integer"}]},
        {"oneOf": [{"type": "string"}]},
        {"oneOf": [{}, {}, {}]},
    ),
    ("combinator-added", {"allOf": [{}]}, {"allOf": [{}, {"type": "string"}]}, {"allOf": [{}]}),
    (
        "combinator-added",
        {"type": "object"},
        {"type": "object", "anyOf": [{"required": ["x"]}]},
        {"type": "object", "anyOf": [{}, {"required": ["x"]}]},
    ),
    ("property-removed", OBJ, {}, obj()),
    ("id-changed", {"$id": "a.json", "type": "string"}, True, {"$id": "a.json"}),
    ("schema-narrowed", {"items": {"type": "string"}}, {"items": False}, {"items": True}),
    ("bound-narrowed", {"minimum": 2}, {"exclusiveMinimum": 2}, {"exclusiveMinimum": 1}),
    ("bound-narrowed", {"exclusiveMinimum": 2}, {"exclusiveMinimum": 3}, {"minimum": 1}),
    ("bound-narrowed", {"minimum": 1, "exclusiveMinimum": True}, {"minimum": 2}, {"minimum": 1}),
    ("bound-narrowed", {"multipleOf": 0.3}, {"multipleOf": 0.2}, {"multipleOf": 0.1}),
    ("id-changed", {"$id": "a.json"}, {"$id": "b.json"}, {"$id": "a.json"}),
    ("schema-narrowed", {"properties": {"a": {}}}, {"properties": {"a": False}}, {"properties": {"a": True}}),
    ("schema-narrowed", {"properties": {"a": True}}, {"properties": {"a": SEAL}}, {"properties": {"a": {}}}),
]


@pytest.mark.parametrize(("rule", "base", "bad", "good"), CASES, ids=[f"{c[0]}-{i}" for i, c in enumerate(CASES)])
def test_rule_fails_and_passes(rule, base, bad, good):
    assert rule in {f.rule for f in sc.compare(base, bad)}
    assert sc.compare(base, good) == []


def test_every_rule_has_a_case():
    assert {c[0] for c in CASES} | {"schema-removed"} == set(sc.RULES)


def test_removed_document():
    assert [f.rule for f in sc.compare({"type": "string"}, None)] == ["schema-removed"]


def test_nested_paths_are_named():
    base = {"$defs": {"M": {"properties": {"x": {"type": "object", "properties": {"y": {"type": "string"}}}}}}}
    head = {"$defs": {"M": {"properties": {"x": {"type": "object", "properties": {}}}}}}
    assert [(f.rule, f.pointer) for f in sc.compare(base, head)] == [("property-removed", "/$defs/M/properties/x/properties/y")]


def test_items_and_prefix_items_are_walked():
    assert [f.rule for f in sc.compare({"items": {"type": "string"}}, {"items": {"type": "integer"}})] == ["type-narrowed"]
    assert [f.rule for f in sc.compare({"prefixItems": [{}, {}]}, {"prefixItems": [{}, {"type": "string"}]})] == ["type-narrowed"]


def test_widening_is_additive():
    base = obj(unevaluatedProperties={})
    head = obj(
        unevaluatedProperties={},
        properties={"a": {"type": ["string", "null"]}, "b": {"type": "number"}, "c": {}},
        required=[],
    )
    assert sc.compare(base, head) == []


def test_removed_anyof_branch_and_added_anyof_differ():
    base = {"type": "object", "anyOf": [{"required": ["x"]}, {"required": ["y"]}]}
    assert [f.rule for f in sc.compare(base, {"type": "object", "anyOf": [{"required": ["x"]}]})] == ["branch-removed"]
    assert sc.compare(base, {"type": "object"}) == []


@pytest.mark.parametrize(("base", "head", "rules"), [(True, False, ["schema-narrowed"]), (False, True, []), (True, True, [])])
def test_boolean_documents(base, head, rules):
    assert [f.rule for f in sc.compare(base, head)] == rules


def test_openapi_inline_payloads():
    def doc(props, seal=True):
        body = {"type": "object", "properties": props, **({"unevaluatedProperties": {"not": {}}} if seal else {})}
        return {
            "openapi": "3.1.0",
            "paths": {"/r": {"post": {"requestBody": {"content": {"application/json": {"schema": body}}}}}},
        }

    base = doc({"a": {"type": "string"}})
    got = sc.compare_openapi(base, doc({"a": {"type": "string"}, "b": {"type": "string"}}))
    assert [(f.rule, f.pointer) for f in got] == [
        ("sealed-property-added", "/paths/~1r/post/requestBody/content/application~1json/schema/properties/b")
    ]
    assert sc.compare_openapi(doc({"a": {}}, seal=False), doc({"a": {}, "b": {}}, seal=False)) == []


def test_openapi_components():
    base = {"openapi": "3.2.0", "components": {"schemas": {"A": OBJ, "B": {}}}}
    assert [f.rule for f in sc.compare_openapi(base, {"openapi": "3.2.0", "components": {"schemas": {"A": OBJ}}})] == [
        "definition-removed"
    ]
    assert sc.compare_openapi(base, base) == []
    assert [f.rule for f in sc.compare_openapi(base, None)] == ["schema-removed"]


# --- raw emitter output: the unchanged file passes, every mutation fails ---------------------------


def load(name: str):
    return json.loads((EMITTED / name).read_text(encoding="utf-8"))


@pytest.mark.parametrize("name", ["schema/runs.schema.json", "openapi/openapi.json"])
def test_raw_emitter_output_passes_unchanged(name):
    doc = load(name)
    cmp = sc.compare_openapi if name.startswith("openapi") else sc.compare
    assert cmp(doc, doc) == []


@pytest.mark.parametrize("mutation", sc.SCHEMA_MUTATIONS)
@pytest.mark.parametrize("name", ["schema/runs.schema.json", "openapi/openapi.json"])
def test_raw_emitter_mutations_fail(name, mutation):
    doc = load(name)
    mutated = sc.mutate(doc, mutation)
    assert mutated is not None, f"{mutation} found nothing to mutate in {name}"
    cmp = sc.compare_openapi if name.startswith("openapi") else sc.compare
    assert cmp(doc, mutated), f"{mutation} passed schema-compat on {name}"


def test_emitters_write_the_seal_form():
    """The sealed rule must see TypeSpec's seal: a literal-false-only check finds no sealed model."""
    doc = load("schema/runs.schema.json")
    assert doc["$defs"]["RunRequest"]["unevaluatedProperties"] == SEAL
    assert sc.sealed(doc["$defs"]["RunRequest"])
    assert sc.sealed(load("openapi/openapi.json")["components"]["schemas"]["RunRequest"])


def test_mutation_without_target_is_none():
    assert sc.mutate({"type": "string"}, "sealed-add-optional") is None


def test_cli(tmp_path, capsys):
    a, b = tmp_path / "a.json", tmp_path / "b.json"
    a.write_text(json.dumps(OBJ))
    b.write_text(json.dumps(obj(required=["a", "b"])))
    assert sc.main([str(a), str(a)]) == 0
    assert sc.main([str(a), str(b)]) == 1
    assert "required-added" in capsys.readouterr().out
    assert sc.main([str(a), str(tmp_path / "missing.json")]) == 2
    b.write_text("true")
    assert sc.main([str(a), str(b)]) == 1  # a boolean head: the properties of the base are gone


def test_invalid_type_keyword_does_not_crash():
    assert sc.compare({"type": "string"}, {"type": 123, "required": "x"}) == []


def test_oneof_with_an_always_true_branch_still_narrows():
    assert [f.rule for f in sc.compare({}, {"oneOf": [{}, {"type": "string"}]})] == ["combinator-added"]
    assert sc.compare({}, {"anyOf": [{}, {"type": "string"}]}) == []


def test_exact_decimals_from_json_text():
    from decimal import Decimal

    base = json.loads('{"minimum": 9007199254740992.0}', parse_float=Decimal)
    head = json.loads('{"minimum": 9007199254740993.0}', parse_float=Decimal)
    assert [f.rule for f in sc.compare(base, head)] == ["bound-narrowed"]


def test_referenced_request_body():
    body = {"type": "object", "properties": {"a": {}}, "unevaluatedProperties": {"not": {}}}

    def doc(props):
        b = json.loads(json.dumps(body))
        b["properties"].update(props)
        return {
            "openapi": "3.1.0",
            "components": {"requestBodies": {"S": {"content": {"application/json": {"schema": b}}}}},
            "paths": {"/r": {"post": {"requestBody": {"$ref": "#/components/requestBodies/S"}}}},
        }

    assert [f.rule for f in sc.compare_openapi(doc({}), doc({"b": {}}))] == ["sealed-property-added"]


def test_enum_values_compare_by_type_and_exact_value():
    from decimal import Decimal

    def load(text):
        return json.loads(text, parse_float=Decimal)

    assert [f.rule for f in sc.compare(load('{"enum": [0.5, 1]}'), load('{"enum": ["0.5", 1]}'))] == ["enum-narrowed"]
    assert sc.compare(load('{"enum": [0.5, 1]}'), load('{"enum": [0.50, 1.0]}')) == []


def test_invalid_multiple_of_does_not_crash():
    assert sc.compare({"multipleOf": 1}, {"multipleOf": 0}) == []


def test_single_always_true_oneof_branch_is_no_break():
    assert sc.compare({"type": "string"}, {"type": "string", "oneOf": [{}]}) == []
