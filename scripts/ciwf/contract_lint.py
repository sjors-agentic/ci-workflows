"""Contract document checks that no pinned tool covers (design §15.2): the OpenAPI status-key and
`jsonSchemaDialect` check, the pattern-dialect lint, the HTTP mutations, the OpenRPC method and MCP
tool comparisons, and the allow-file.

Each function is pure, so tests/test_contract_lint.py drives it with documents.
"""

from __future__ import annotations

import copy
import datetime as dt
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from urllib.parse import urlparse

from ciwf import schema_compat as sc
from ciwf.gha import CiwfError

HTTP_METHODS = ("get", "put", "post", "delete", "options", "head", "patch", "trace", "query")
STATUS_KEY = re.compile(r"^(default|[1-5]XX|[1-5][0-9][0-9])$")
SCHEMA_MAPS = ("properties", "$defs", "definitions", "patternProperties", "dependentSchemas")
SCHEMA_ONE = ("items", "additionalProperties", "unevaluatedProperties", "not", "if", "then", "else", "contains", "propertyNames")
SCHEMA_LISTS = ("allOf", "anyOf", "oneOf", "prefixItems")


# --- OpenAPI gate 4 extras ------------------------------------------------------------------------


def operations(doc: dict) -> Iterator[tuple[str, dict]]:
    """("METHOD /path", operation) for every operation in paths and webhooks (3.2 additionalOperations too)."""
    for section in ("paths", "webhooks"):
        items = doc.get(section)
        if not isinstance(items, dict):
            continue
        for path, item in items.items():
            if not isinstance(item, dict):
                continue
            for method in HTTP_METHODS:
                if isinstance(item.get(method), dict):
                    yield f"{method.upper()} {path}", item[method]
            extra = item.get("additionalOperations")
            if isinstance(extra, dict):
                for method, op in extra.items():
                    if isinstance(op, dict):
                        yield f"{method} {path}", op


def status_key_findings(doc: dict) -> list[str]:
    """Response keys must be default, 1XX-5XX or 100-599 (x-* skipped); jsonSchemaDialect an absolute URI."""
    out = []
    for name, op in operations(doc):
        responses = op.get("responses")
        if not isinstance(responses, dict):
            continue
        for key in responses:
            k = str(key)
            if not k.startswith("x-") and not STATUS_KEY.match(k):
                out.append(f"{name}: response key {k!r} is not default, 1XX-5XX or a status code 100-599")
    dialect = doc.get("jsonSchemaDialect")
    if dialect is not None and not (
        isinstance(dialect, str) and urlparse(dialect).scheme and urlparse(dialect).netloc + urlparse(dialect).path
    ):
        out.append(f"jsonSchemaDialect {dialect!r} is not an absolute URI")
    return out


# --- pattern dialect (gate 7; quality-code-design contracts.md, "Pattern dialect") ----------------


SHORTHAND = re.compile(r"(?<!\\)(?:\\\\)*\\([dDwWsSbB])")
LOOKAROUND = re.compile(r"\(\?<?[=!]")
BACKREF = re.compile(r"(?<!\\)(?:\\\\)*\\([1-9]|k<)")


def top_level_alternation(body: str) -> bool:
    depth, i, in_class = 0, 0, False
    while i < len(body):
        c = body[i]
        if c == "\\":
            i += 2
            continue
        if in_class:
            in_class = c != "]"
        elif c == "[":
            in_class = True
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
        elif c == "|" and depth == 0:
            return True
        i += 1
    return False


def pattern_problems(pattern: str) -> list[str]:
    out = []
    m = SHORTHAND.search(pattern)
    if m:
        out.append(f"shorthand class \\{m.group(1)} (spell the class out, for example [0-9])")
    if LOOKAROUND.search(pattern):
        out.append("lookaround")
    if BACKREF.search(pattern):
        out.append("backreference")
    if not (pattern.startswith("^") and pattern.endswith("$") and not pattern.endswith("\\$")):
        out.append("not anchored as a whole (^...$)")
    elif top_level_alternation(pattern[1:-1]):
        out.append("top-level alternation; anchor it as ^(?:a|b)$")
    return out


def walk_schema(s, ptr: str) -> Iterator[tuple[str, dict]]:
    if not isinstance(s, dict):
        return
    yield ptr, s
    for key in SCHEMA_MAPS:
        sub = s.get(key)
        if isinstance(sub, dict):
            for name, child in sub.items():
                yield from walk_schema(child, f"{ptr}/{key}/{sc.esc(str(name))}")
    for key in SCHEMA_ONE:
        yield from walk_schema(s.get(key), f"{ptr}/{key}")
    for key in SCHEMA_LISTS:
        sub = s.get(key)
        if isinstance(sub, list):
            for i, child in enumerate(sub):
                yield from walk_schema(child, f"{ptr}/{key}/{i}")


def openapi_schema_roots(doc: dict) -> Iterator[tuple[str, dict]]:
    for name, s in sc.openapi_schemas(doc).items():
        yield f"/components/schemas/{sc.esc(str(name))}", s

    def find(node, ptr: str):
        if isinstance(node, dict):
            for k, v in node.items():
                p = f"{ptr}/{sc.esc(str(k))}"
                if k == "schema" and isinstance(v, dict):
                    yield p, v
                else:
                    yield from find(v, p)
        elif isinstance(node, list):
            for i, v in enumerate(node):
                yield from find(v, f"{ptr}/{i}")

    for section in ("paths", "webhooks"):
        yield from find(doc.get(section), f"/{section}")


def pattern_findings(roots: Iterator[tuple[str, dict]]) -> list[str]:
    out = []
    for root_ptr, root in roots:
        for ptr, s in walk_schema(root, root_ptr):
            pats = [(ptr, s["pattern"])] if isinstance(s.get("pattern"), str) else []
            if isinstance(s.get("patternProperties"), dict):
                pats += [(f"{ptr}/patternProperties", k) for k in s["patternProperties"]]
            for p, pat in pats:
                out += [f"{p or '/'}: pattern {pat!r}: {why}" for why in pattern_problems(pat)]
    return out


# --- HTTP mutations (toolchain-api, "Breaking changes (HTTP)") ------------------------------------


HTTP_MUTATIONS = (
    "new-required-request-property",
    "request-property-max-decreased",
    "response-property-enum-value-added",
    "request-property-removed",
    "sealed-add-optional",
)


def resolve(doc: dict, s):
    seen = 0
    while isinstance(s, dict) and isinstance(s.get("$ref"), str) and s["$ref"].startswith("#/") and seen < 32:
        node = doc
        for part in s["$ref"][2:].split("/"):
            part = part.replace("~1", "/").replace("~0", "~")
            node = node.get(part) if isinstance(node, dict) else None
        s, seen = node, seen + 1
    return s if isinstance(s, dict) else None


def body_schemas(doc: dict, where: str) -> Iterator[dict]:
    """Resolved JSON schemas of request bodies (where=request) or responses (where=response)."""
    for _, op in operations(doc):
        holders = []
        if where == "request":
            rb = resolve(doc, op.get("requestBody"))
            holders = [rb] if rb else []
        else:
            responses = op.get("responses")
            holders = [resolve(doc, r) for r in responses.values()] if isinstance(responses, dict) else []
        for h in holders:
            content = h.get("content") if isinstance(h, dict) else None
            if not isinstance(content, dict):
                continue
            for media in content.values():
                s = resolve(doc, media.get("schema")) if isinstance(media, dict) else None
                if s:
                    yield s


def _object_with(doc: dict, where: str, pred) -> tuple[dict, str] | None:
    for s in body_schemas(doc, where):
        for name, prop in sc.dict_at(s, "properties").items():
            if pred(resolve(doc, prop) or {}, name, s):
                return s, name
    return None


def mutate_http(doc: dict, name: str):
    """A copy of an OpenAPI document with one HTTP mutation, or None when nothing fits."""
    doc = copy.deepcopy(doc)
    if name == "new-required-request-property":
        s = next(body_schemas(doc, "request"), None)
        if s is None:
            return None
        s.setdefault("properties", {})["ciwfMutation"] = {"type": "string"}
        s["required"] = [*sc.list_at(s, "required"), "ciwfMutation"]
        return doc
    if name == "request-property-max-decreased":
        hit = _object_with(doc, "request", lambda p, *_: sc.num(p.get("maximum")) is not None)
        if hit is None:
            return None
        prop = resolve(doc, hit[0]["properties"][hit[1]]) or {}
        prop["maximum"] = prop["maximum"] - 1
        return doc
    if name == "response-property-enum-value-added":
        hit = _object_with(doc, "response", lambda p, *_: isinstance(p.get("enum"), list))
        if hit is None:
            return None
        prop = resolve(doc, hit[0]["properties"][hit[1]]) or {}
        prop["enum"] = [*prop["enum"], "ciwf-mutation"]
        return doc
    if name == "request-property-removed":
        hit = _object_with(doc, "request", lambda _p, n, s: n not in sc.list_at(s, "required"))
        if hit is None:
            return None
        del hit[0]["properties"][hit[1]]
        return doc
    if name == "sealed-add-optional":
        return sc.mutate(doc, "sealed-add-optional")
    raise ValueError(f"unknown mutation {name}")


# --- OpenRPC and MCP (jsonrpc kind) ---------------------------------------------------------------


def prefixed(findings: list[sc.Finding], ptr: str) -> list[sc.Finding]:
    return [sc.Finding(f.rule, ptr + f.pointer.rstrip("/"), f.message) for f in findings]


def openrpc_methods(doc) -> dict[str, dict]:
    out = {}
    for m in doc.get("methods", []) if isinstance(doc, dict) else []:
        m = resolve(doc, m) or {}
        if not isinstance(m.get("name"), str):
            continue
        params = {}
        for p in m.get("params", []):
            p = resolve(doc, p) or {}
            if isinstance(p.get("name"), str):
                params[p["name"]] = {"schema": p.get("schema", {}), "required": bool(p.get("required"))}
        result = resolve(doc, m.get("result")) or {}
        out[m["name"]] = {"params": params, "result": result.get("schema", {})}
    return out


def compare_openrpc(base, head) -> list[sc.Finding]:
    """Gate 8 on each method's params and result schemas, plus `components.schemas`."""
    if head is None:
        return [sc.Finding("schema-removed", "/", "the OpenRPC document was removed")]
    bm, hm = openrpc_methods(base), openrpc_methods(head)
    out: list[sc.Finding] = []
    for name, m in bm.items():
        ptr = f"/methods/{sc.esc(name)}"
        if name not in hm:
            out.append(sc.Finding("method-removed", ptr, f"method {name!r} removed"))
            continue
        for pname, p in m["params"].items():
            hp = hm[name]["params"].get(pname)
            if hp is None:
                out.append(sc.Finding("property-removed", f"{ptr}/params/{sc.esc(pname)}", f"param {pname!r} removed"))
                continue
            out += prefixed(sc.compare(p["schema"], hp["schema"]), f"{ptr}/params/{sc.esc(pname)}")
        for pname, hp in hm[name]["params"].items():
            if hp["required"] and not (m["params"].get(pname) or {}).get("required"):
                out.append(sc.Finding("required-added", f"{ptr}/params/{sc.esc(pname)}", f"param {pname!r} is now required"))
        out += prefixed(sc.compare(m["result"], hm[name]["result"]), f"{ptr}/result")
    out += sc.compare_openapi(base, head)
    return out


def mcp_tools(doc) -> dict[str, dict]:
    tools = doc.get("tools") if isinstance(doc, dict) else doc
    if isinstance(doc, dict) and isinstance(doc.get("result"), dict):  # a raw JSON-RPC reply
        tools = doc["result"].get("tools")
    return {t["name"]: t for t in tools or [] if isinstance(t, dict) and isinstance(t.get("name"), str)}


def compare_mcp(base, head) -> list[sc.Finding]:
    """A removed tool, or a tightened input or output schema, is breaking (toolchain-api, MCP servers)."""
    if head is None:
        return [sc.Finding("schema-removed", "/", "the tools/list snapshot was removed")]
    bt, ht = mcp_tools(base), mcp_tools(head)
    out = []
    for name, t in bt.items():
        ptr = f"/tools/{sc.esc(name)}"
        if name not in ht:
            out.append(sc.Finding("tool-removed", ptr, f"tool {name!r} removed"))
            continue
        for key in ("inputSchema", "outputSchema"):
            if key in t or key in ht[name]:
                out += prefixed(sc.compare(t.get(key, {}), ht[name].get(key, {})), f"{ptr}/{key}")
    return out


# --- the allow-file --------------------------------------------------------------------------------


EXEMPT_RULES = ("conformance-exempt", "renamed")
ENTRY_KEYS = {"schema", "operation", "pointer", "rule", "reason", "version", "expires", "to"}


@dataclass
class Allow:
    entries: list[dict] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    used: set[int] = field(default_factory=set)

    def match(self, target: str, rule: str, pointer: str = "", operation: str = "") -> dict | None:
        for i, e in enumerate(self.entries):
            if e["rule"] != rule:
                continue
            if operation and e.get("operation") and e["operation"] != operation:
                continue
            if e.get("schema") and e["schema"] != target:
                continue
            if not e.get("schema") and not (operation and e.get("operation")):
                continue
            if e.get("pointer") and not (pointer == e["pointer"] or pointer.startswith(e["pointer"].rstrip("/") + "/")):
                continue
            self.used.add(i)
            return e
        return None

    def rename(self, old: str) -> str | None:
        e = self.match(old, "renamed")
        return e["to"] if e else None


def load_allow(doc, today: dt.date) -> Allow:
    """doc: the parsed allow-file. An entry without a reason, or without a new version for a break,
    is an error; an expired entry stays inactive and is reported."""
    out = Allow()
    if doc in (None, {}):
        return out
    entries = doc.get("allow") if isinstance(doc, dict) else None
    if not isinstance(entries, list):
        raise CiwfError("allow-file: expected a mapping with an `allow` list")
    for i, e in enumerate(entries, 1):
        where = f"allow-file entry {i}"
        if not isinstance(e, dict):
            out.errors.append(f"{where}: not a mapping")
            continue
        unknown = set(e) - ENTRY_KEYS
        if unknown:
            out.errors.append(f"{where}: unknown keys {', '.join(sorted(unknown))}")
            continue
        if not str(e.get("rule") or "").strip():
            out.errors.append(f"{where}: no rule")
            continue
        if not str(e.get("reason") or "").strip():
            out.errors.append(f"{where} ({e['rule']}): no reason")
            continue
        if not (e.get("schema") or e.get("operation")):
            out.errors.append(f"{where} ({e['rule']}): names no schema or operation")
            continue
        if e["rule"] not in EXEMPT_RULES and not str(e.get("version") or "").strip():
            out.errors.append(f"{where} ({e['rule']}): no new version")
            continue
        if e["rule"] == "renamed" and not e.get("to"):
            out.errors.append(f"{where}: a rename needs `to`")
            continue
        if e.get("expires") is not None:
            try:
                expires = e["expires"] if isinstance(e["expires"], dt.date) else dt.date.fromisoformat(str(e["expires"]))
            except ValueError:
                out.errors.append(f"{where}: expires {e['expires']!r} is not a YYYY-MM-DD date")
                continue
            if expires < today:
                out.notes.append(
                    f"{where} ({e['rule']} {e.get('schema') or e.get('operation')}) expired on {expires}; it no longer applies"
                )
                continue
        out.entries.append({k: str(v) if k != "expires" else v for k, v in e.items()})
    return out
