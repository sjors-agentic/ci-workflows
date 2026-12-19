"""The JSON Schema additive-only check, `schema-compat` (design §15.2 gate 8; toolchain-api,
"JSON Schema additive-only gate").

`compare(base, head)` walks both documents side by side and returns one finding per change that
lets the head schema reject a document the base schema accepted, plus the sealed-property rule:
a property added to a sealed model breaks older strict readers even when it is optional. A model is
sealed when `additionalProperties` or `unevaluatedProperties` is `false` or `{"not": {}}` (the
form the TypeSpec 1.18 emitters write).

Rules (each one has a failing and a passing fixture in tests/test_schema_compat.py):

    property-removed       a property of the base is gone
    definition-removed     a `$defs`, `definitions` or OpenAPI `components.schemas` entry is gone
    type-narrowed          the head allows fewer types (integer counts as a subset of number), or
                           an OpenAPI 3.0 `nullable: true` was dropped
    enum-narrowed          an enum or const where the base had none, or a removed enum value
    format-narrowed        a format added or changed
    pattern-narrowed       a pattern added or changed
    bound-narrowed         a lower bound raised or added, an upper bound lowered or added
                           (minimum and exclusiveMinimum read as one endpoint), multipleOf or
                           uniqueItems added
    required-added         a newly required property
    sealed-property-added  a property added to a model that is sealed at the base
    seal-added             a model that was open is sealed, or additional properties narrowed
    ref-changed            a `$ref` added or pointing elsewhere
    branch-removed         fewer anyOf/oneOf branches
    combinator-added       a new oneOf (other than a single always-true branch), a new anyOf
                           without an always-true branch, or more allOf members
    id-changed             a changed `$id`
    schema-narrowed        a subschema that accepted everything now accepts nothing
    schema-removed         the whole document is gone (a deletion, or an unmapped rename)

`true` and `{}` heads are walked as `{}`: they widen every constraint, but a removed property,
definition or `$id` still fails.

Not compared (accepted limitations, docs/contracts.md): `if`/`then`/`else`, `dependentSchemas`,
`contains`, `patternProperties`, `propertyNames` and the content of anyOf/oneOf branches beyond
pairing them by index. `$ref` targets are compared where they are defined, not where used.

    python -m ciwf.schema_compat <base.json> <head.json>   # prints findings, exit 1 on any
"""

from __future__ import annotations

import copy
import json
import sys
from dataclasses import dataclass
from decimal import Decimal

RULES = (
    "property-removed",
    "definition-removed",
    "type-narrowed",
    "enum-narrowed",
    "format-narrowed",
    "pattern-narrowed",
    "bound-narrowed",
    "required-added",
    "sealed-property-added",
    "seal-added",
    "ref-changed",
    "branch-removed",
    "combinator-added",
    "id-changed",
    "schema-narrowed",
    "schema-removed",
)
LOWER = ("minLength", "minItems", "minProperties", "minContains")
UPPER = ("maxLength", "maxItems", "maxProperties", "maxContains")
HTTP_METHODS = ("get", "put", "post", "delete", "options", "head", "patch", "trace", "query")
DEF_MAPS = ("$defs", "definitions")


@dataclass(frozen=True)
class Finding:
    rule: str
    pointer: str
    message: str

    def as_dict(self) -> dict:
        return {"rule": self.rule, "pointer": self.pointer, "message": self.message}


def is_false(s) -> bool:
    return s is False or s == {"not": {}}


def is_true(s) -> bool:
    return s is True or s == {}


def sealed(s) -> bool:
    return isinstance(s, dict) and (is_false(s.get("additionalProperties")) or is_false(s.get("unevaluatedProperties")))


def esc(key: str) -> str:
    return key.replace("~", "~0").replace("/", "~1")


def types(s: dict) -> set[str] | None:
    """The allowed types, or None for any type (an invalid `type` is the metaschema gate's finding)."""
    t = s.get("type")
    if isinstance(t, str):
        out = {t}
    elif isinstance(t, list) and t and all(isinstance(x, str) for x in t):
        out = set(t)
    else:
        return None
    if s.get("nullable") is True:
        out.add("null")
    return out


def covered(base_types: set[str], head_types: set[str]) -> bool:
    widened = head_types | ({"integer"} if "number" in head_types else set())
    return base_types <= widened


def allowed_values(s: dict) -> list | None:
    if "const" in s:
        return [s["const"]]
    if isinstance(s.get("enum"), list):
        return s["enum"]
    return None


def tagged(v):
    """A JSON value with its type made explicit, and numbers by exact value: 0.5 equals 0.50
    and 1 equals 1.0, but the number 0.5 never equals the string "0.5"."""
    if isinstance(v, bool) or v is None:
        return ["b", v]
    if isinstance(v, (int, float, Decimal)):
        return ["n", str(Decimal(str(v)).normalize())]
    if isinstance(v, str):
        return ["s", v]
    if isinstance(v, list):
        return ["l", [tagged(x) for x in v]]
    if isinstance(v, dict):
        return ["o", sorted([k, tagged(x)] for k, x in v.items())]
    return ["?", repr(v)]


def canon(v) -> str:
    return json.dumps(tagged(v), separators=(",", ":"))


def dict_at(s: dict, key: str) -> dict:
    v = s.get(key)
    return v if isinstance(v, dict) else {}


def list_at(s: dict, key: str) -> list:
    v = s.get(key)
    return v if isinstance(v, list) else []


def num(v) -> Decimal | None:
    """A JSON number as an exact decimal (0.1 stays 0.1), or None. Documents are read with
    parse_float=Decimal, so a float here comes from a YAML document."""
    if isinstance(v, Decimal):
        return v
    return Decimal(str(v)) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def endpoint(s: dict, side: str) -> tuple[Decimal, bool] | None:
    """The tightest (value, exclusive) lower (side=minimum) or upper (side=maximum) bound, from the
    2019+ numeric exclusive keywords and the OpenAPI 3.0 boolean form."""
    excl_key = "exclusiveMinimum" if side == "minimum" else "exclusiveMaximum"
    plain, excl = num(s.get(side)), s.get(excl_key)
    cands = []
    if plain is not None:
        cands.append((plain, excl is True))
    if num(excl) is not None:
        cands.append((num(excl), True))
    if not cands:
        return None
    sign = 1 if side == "minimum" else -1
    best = cands[0]
    for c in cands[1:]:
        if tighter(c, best, sign):
            best = c
    return best


def tighter(a: tuple[Decimal, bool], b: tuple[Decimal, bool], sign: int) -> bool:
    """True when bound a excludes a value that bound b allows (sign 1: lower bounds, -1: upper)."""
    if a[0] != b[0]:
        return (a[0] - b[0]) * sign > 0
    return a[1] and not b[1]


def show(bound: tuple[Decimal, bool] | None) -> str:
    if bound is None:
        return "none"
    return f"{'exclusive' if bound[1] else 'inclusive'} {bound[0]}"


class Walker:
    def __init__(self) -> None:
        self.findings: list[Finding] = []

    def add(self, rule: str, ptr: str, msg: str) -> None:
        self.findings.append(Finding(rule, ptr or "/", msg))

    def walk(self, b, h, ptr: str) -> None:
        if is_false(b):
            return  # the base accepted nothing; the head cannot narrow it
        if is_false(h):
            self.add("schema-narrowed", ptr, "the subschema now rejects every value")
            return
        # `true` and `{}` accept every value, but a removed property, definition or $id still breaks
        # a reader that relies on it, so the head is walked as `{}`.
        b = b if isinstance(b, dict) else {}
        h = h if isinstance(h, dict) else {}
        self.keywords(b, h, ptr)
        self.objects(b, h, ptr)
        self.arrays(b, h, ptr)
        self.defs(b, h, ptr)
        self.combinators(b, h, ptr)

    def keywords(self, b: dict, h: dict, ptr: str) -> None:
        if "$id" in b and b.get("$id") != h.get("$id"):
            self.add("id-changed", ptr, f"$id {b['$id']!r} -> {h.get('$id')!r}")
        if b.get("$ref") != h.get("$ref") and "$ref" in h:
            self.add("ref-changed", ptr, f"$ref {b.get('$ref')!r} -> {h['$ref']!r}")
        bt, ht = types(b), types(h)
        if ht is not None and (bt is None or not covered(bt, ht)):
            self.add("type-narrowed", ptr, f"type {sorted(bt) if bt else 'any'} -> {sorted(ht)}")
        bv, hv = allowed_values(b), allowed_values(h)
        if hv is not None:
            if bv is None:
                self.add("enum-narrowed", ptr, f"new enum/const {canon(hv)}")
            else:
                gone = [v for v in bv if canon(v) not in {canon(x) for x in hv}]
                if gone:
                    self.add("enum-narrowed", ptr, f"enum values removed: {canon(gone)}")
        for key, rule in (("format", "format-narrowed"), ("pattern", "pattern-narrowed")):
            if key in h and h[key] != b.get(key):
                self.add(rule, ptr, f"{key} {b.get(key)!r} -> {h[key]!r}")
        self.bounds(b, h, ptr)

    def bounds(self, b: dict, h: dict, ptr: str) -> None:
        for key in LOWER:
            hv, bv = num(h.get(key)), num(b.get(key))
            if hv is not None and (bv is None or hv > bv):
                self.add("bound-narrowed", ptr, f"{key} {b.get(key)!r} -> {h[key]!r}")
        for key in UPPER:
            hv, bv = num(h.get(key)), num(b.get(key))
            if hv is not None and (bv is None or hv < bv):
                self.add("bound-narrowed", ptr, f"{key} {b.get(key)!r} -> {h[key]!r}")
        for side, sign in (("minimum", 1), ("maximum", -1)):
            hb, bb = endpoint(h, side), endpoint(b, side)
            if hb is not None and (bb is None or tighter(hb, bb, sign)):
                self.add("bound-narrowed", ptr, f"{side} bound {show(bb)} -> {show(hb)}")
        if h.get("uniqueItems") is True and b.get("uniqueItems") is not True:
            self.add("bound-narrowed", ptr, "uniqueItems set")
        hm, bm = num(h.get("multipleOf")), num(b.get("multipleOf"))
        # Every multiple of the base's multipleOf must stay a multiple of the head's. A divisor
        # of 0 or below is invalid: the metaschema gate reports it.
        if hm is not None and hm > 0 and (bm is None or bm <= 0 or bm % hm != 0):
            self.add("bound-narrowed", ptr, f"multipleOf {b.get('multipleOf')!r} -> {h['multipleOf']!r}")

    def objects(self, b: dict, h: dict, ptr: str) -> None:
        bp, hp = dict_at(b, "properties"), dict_at(h, "properties")
        for name, sub in bp.items():
            p = f"{ptr}/properties/{esc(name)}"
            if name not in hp:
                self.add("property-removed", p, f"property {name!r} removed")
            else:
                self.walk(sub, hp[name], p)
        if sealed(b):
            for name in hp:
                if name not in bp:
                    self.add(
                        "sealed-property-added", f"{ptr}/properties/{esc(name)}", f"property {name!r} added to a sealed model"
                    )
        elif sealed(h):
            self.add("seal-added", ptr, "an open model is now sealed")
        else:
            for key in ("additionalProperties", "unevaluatedProperties"):
                bs, hs = b.get(key, True), h.get(key, True)
                if isinstance(hs, dict) and not is_true(hs):
                    if is_true(bs):
                        self.add("seal-added", f"{ptr}/{key}", f"{key} narrowed from open to a schema")
                    elif isinstance(bs, dict):
                        self.walk(bs, hs, f"{ptr}/{key}")
        breq = {x for x in list_at(b, "required") if isinstance(x, str)}
        for name in list_at(h, "required"):
            if isinstance(name, str) and name not in breq:
                self.add("required-added", f"{ptr}/required", f"property {name!r} is now required")

    def arrays(self, b: dict, h: dict, ptr: str) -> None:
        bi, hi = b.get("items"), h.get("items")
        if hi is not None and not isinstance(hi, list) and not isinstance(bi, list):
            self.walk({} if bi is None else bi, hi, f"{ptr}/items")
        for key in ("prefixItems", "items"):
            bl, hl = b.get(key), h.get(key)
            if isinstance(bl, list) and isinstance(hl, list):
                for i, (bs, hs) in enumerate(zip(bl, hl, strict=False)):
                    self.walk(bs, hs, f"{ptr}/{key}/{i}")

    def defs(self, b: dict, h: dict, ptr: str) -> None:
        for key in DEF_MAPS:
            bd, hd = dict_at(b, key), dict_at(h, key)
            for name, sub in bd.items():
                p = f"{ptr}/{key}/{esc(name)}"
                if name not in hd:
                    self.add("definition-removed", p, f"definition {name!r} removed")
                else:
                    self.walk(sub, hd[name], p)

    def combinators(self, b: dict, h: dict, ptr: str) -> None:
        for key in ("allOf", "anyOf", "oneOf"):
            bl, hl = list_at(b, key), list_at(h, key)
            if key == "allOf" and len(hl) > len(bl):
                self.add("combinator-added", f"{ptr}/{key}", f"allOf {len(bl)} -> {len(hl)} members")
            elif key == "anyOf" and key not in b and key in h and not any(is_true(x) for x in hl):
                self.add("combinator-added", f"{ptr}/{key}", f"new anyOf with {len(hl)} branches")
            elif key == "oneOf" and key not in b and key in h and not (len(hl) == 1 and is_true(hl[0])):
                # An always-true branch does not help oneOf: a value matching two branches fails.
                self.add("combinator-added", f"{ptr}/{key}", f"new oneOf with {len(hl)} branches")
            elif key != "allOf" and key in b and key in h and len(hl) < len(bl):
                self.add("branch-removed", f"{ptr}/{key}", f"{key} {len(bl)} -> {len(hl)} branches")
            for i, (bs, hs) in enumerate(zip(bl, hl, strict=False)):
                self.walk(bs, hs, f"{ptr}/{key}/{i}")


def compare(base, head) -> list[Finding]:
    """Findings for a JSON Schema document, base -> head. head None: the document is gone."""
    if head is None:
        return [Finding("schema-removed", "/", "the schema was removed")]
    w = Walker()
    w.walk(base, head, "")
    return w.findings


def openapi_schemas(doc) -> dict:
    comps = doc.get("components") if isinstance(doc, dict) else None
    schemas = comps.get("schemas") if isinstance(comps, dict) else None
    if isinstance(schemas, dict):
        return schemas
    defs = doc.get("definitions") if isinstance(doc, dict) else None  # Swagger 2
    return defs if isinstance(defs, dict) else {}


def operations(doc) -> list[tuple[str, str, dict]]:
    """(name "METHOD /path", JSON pointer, operation) for paths and webhooks, 3.2 additionalOperations too."""
    out = []
    for section in ("paths", "webhooks"):
        for path, item in dict_at(doc, section).items() if isinstance(doc, dict) else []:
            if not isinstance(item, dict):
                continue
            ptr = f"/{section}/{esc(path)}"
            for method in HTTP_METHODS:
                if isinstance(item.get(method), dict):
                    out.append((f"{method.upper()} {path}", f"{ptr}/{method}", item[method]))
            for method, op in dict_at(item, "additionalOperations").items():
                if isinstance(op, dict):
                    out.append((f"{method} {path}", f"{ptr}/additionalOperations/{esc(method)}", op))
    return out


def resolve(doc, s):
    """Follow local `#/...` references (a requestBody, a response, a schema) to their target."""
    seen = 0
    while isinstance(s, dict) and isinstance(s.get("$ref"), str) and s["$ref"].startswith("#/") and seen < 32:
        node = doc
        for part in s["$ref"][2:].split("/"):
            part = part.replace("~1", "/").replace("~0", "~")
            node = node.get(part) if isinstance(node, dict) else None
        s, seen = node, seen + 1
    return s if isinstance(s, dict) else None


def inline_schemas(doc) -> dict[str, dict]:
    """Pointer -> schema for each inline request and response payload schema, also behind a
    referenced requestBody or response (a bare schema $ref is components.schemas' business)."""
    out = {}
    for _, method_ptr, op in operations(doc):
        holders = [("requestBody", resolve(doc, op.get("requestBody")))]
        holders += [(f"responses/{esc(str(code))}", resolve(doc, r)) for code, r in dict_at(op, "responses").items()]
        for where, holder in holders:
            for media, m in dict_at(holder or {}, "content").items():
                m = resolve(doc, m)
                sch = m.get("schema") if isinstance(m, dict) else None
                if isinstance(sch, dict) and not (set(sch) <= {"$ref", "description"} and "$ref" in sch):
                    out[f"{method_ptr}/{where}/content/{esc(media)}/schema"] = sch
    return out


def compare_openapi(base, head) -> list[Finding]:
    """Gate 8 on the payload schemas of an OpenAPI document: `components.schemas` entry by entry,
    and each inline request and response schema that both documents have."""
    if head is None:
        return [Finding("schema-removed", "/", "the OpenAPI document was removed")]
    bs, hs = openapi_schemas(base), openapi_schemas(head)
    w = Walker()
    for name, sub in bs.items():
        p = f"/components/schemas/{esc(name)}"
        if name not in hs:
            w.add("definition-removed", p, f"schema {name!r} removed")
        else:
            w.walk(sub, hs[name], p)
    hi = inline_schemas(head)
    for p, sub in inline_schemas(base).items():
        if p in hi:  # a removed operation or response is oasdiff's finding
            w.walk(sub, hi[p], p)
    return w.findings


# --- mutations (design §15.2, "Mutations") --------------------------------------------------------


def subschemas(s, ptr: str = ""):
    """(pointer, schema) for every object schema in a document, outermost first."""
    if not isinstance(s, dict):
        return
    yield ptr, s
    for key in ("properties", *DEF_MAPS):
        for name, sub in dict_at(s, key).items():
            yield from subschemas(sub, f"{ptr}/{key}/{esc(name)}")
    for name, sub in dict_at(dict_at(s, "components"), "schemas").items():
        yield from subschemas(sub, f"/components/schemas/{esc(name)}")
    for key in ("items", "additionalProperties"):
        if dict_at(s, key):
            yield from subschemas(dict_at(s, key), f"{ptr}/{key}")
    for key in ("allOf", "anyOf", "oneOf", "prefixItems"):
        for i, sub in enumerate(list_at(s, key)):
            yield from subschemas(sub, f"{ptr}/{key}/{i}")


def _first(doc, pred) -> dict | None:
    return next((s for _, s in subschemas(doc) if pred(s)), None)


def _optional(s: dict) -> list[str]:
    req = list_at(s, "required")
    return [p for p in dict_at(s, "properties") if p not in req]


def mutate(doc, name: str):
    """A copy of doc with one schema mutation applied, or None when nothing in doc fits it.
    The names are the steering's schema mutations; each must fail schema-compat."""
    doc = copy.deepcopy(doc)
    if name == "remove-property":
        s = _first(doc, lambda s: bool(dict_at(s, "properties")))
        if s is None:
            return None
        props = dict_at(s, "properties")
        props.pop(next(iter(props)))
        return doc
    if name == "narrow-type":
        s = _first(doc, lambda s: s.get("type") in ("string", "integer", "number", "boolean", "array"))
        if s is None:
            return None
        s["type"] = "boolean" if s["type"] != "boolean" else "string"
        return doc
    if name == "add-required":
        s = _first(doc, lambda s: bool(_optional(s)))
        if s is None:
            return None
        s["required"] = [*list_at(s, "required"), _optional(s)[0]]
        return doc
    if name == "sealed-add-optional":
        s = _first(doc, sealed)
        if s is None:
            return None
        s.setdefault("properties", {})["ciwfMutation"] = {"type": "string"}
        return doc
    raise ValueError(f"unknown mutation {name}")


SCHEMA_MUTATIONS = ("remove-property", "narrow-type", "add-required", "sealed-add-optional")


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: python -m ciwf.schema_compat <base.json> <head.json>", file=sys.stderr)
        return 2
    try:
        with open(argv[0], encoding="utf-8") as f:
            base = json.load(f, parse_float=Decimal)
        with open(argv[1], encoding="utf-8") as f:
            head = json.load(f, parse_float=Decimal)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"schema_compat: {exc}", file=sys.stderr)
        return 2
    is_oas = isinstance(head, dict) and ("openapi" in head or "swagger" in head)
    findings = compare_openapi(base, head) if is_oas else compare(base, head)
    for x in findings:
        print(f"{x.rule}\t{x.pointer}\t{x.message}")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
