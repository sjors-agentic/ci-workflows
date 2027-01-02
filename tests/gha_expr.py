"""Evaluate the GitHub Actions expressions of a workflow's `if:`, `name:` and `env:` values in tests.

It covers what these workflows use: string, boolean and null literals, context paths (`inputs.pr-title`,
`github.event.action`, `needs.check.outputs.run`), the status functions, `format()`, `!`, `==`, `!=`, `&&` and `||`,
and parentheses. `&&` and `||` return an operand, as GitHub's do. `ctx` maps a dotted path to its value;
a path it lacks is null.
"""

from __future__ import annotations

import re
from typing import Any

_TOKEN = re.compile(r"\s*(?:(?P<str>'(?:[^']|'')*')|(?P<op>&&|\|\||==|!=|!|\(|\)|,)|(?P<word>[A-Za-z_][\w.-]*))")
_STATUS = {"always": True, "success": True, "cancelled": False, "failure": False}


def _tokens(expr: str) -> list[str]:
    out, pos, expr = [], 0, expr.strip()
    while pos < len(expr):
        m = _TOKEN.match(expr, pos)
        if not m or m.end() == pos:
            raise ValueError(f"cannot read {expr[pos:]!r}")
        out.append(m.group(m.lastgroup or ""))
        pos = m.end()
    return out


def _truthy(v: Any) -> bool:
    return v not in (False, None, "", 0)


def evaluate(expr: str, ctx: dict[str, Any]) -> Any:
    """One expression, without the `${{ }}` delimiters."""
    toks = _tokens(expr)
    i = 0

    def peek() -> str | None:
        return toks[i] if i < len(toks) else None

    def take() -> str:
        nonlocal i
        i += 1
        return toks[i - 1]

    def primary() -> Any:
        t = take()
        if t == "(":
            v = or_()
            assert take() == ")"
            return v
        if t == "!":
            return not _truthy(primary())
        if t.startswith("'"):
            return t[1:-1].replace("''", "'")
        if t in ("true", "false"):
            return t == "true"
        if t == "null":
            return None
        if peek() == "(":
            take()
            if t == "format":
                args = [or_()]
                while peek() == ",":
                    take()
                    args.append(or_())
                assert take() == ")"
                return str(args[0]).format(*args[1:])
            assert take() == ")", f"{t}() takes no arguments here"
            return _STATUS[t]
        return ctx.get(t)

    def cmp() -> Any:
        v = primary()
        while peek() in ("==", "!="):
            op, w = take(), primary()
            same = str(v).lower() == str(w).lower() if isinstance(v, str) and isinstance(w, str) else v == w
            v = same if op == "==" else not same
        return v

    def and_() -> Any:
        v = cmp()
        while peek() == "&&":
            take()
            w = cmp()
            v = w if _truthy(v) else v
        return v

    def or_() -> Any:
        v = and_()
        while peek() == "||":
            take()
            w = and_()
            v = v if _truthy(v) else w
        return v

    value = or_()
    assert i == len(toks), f"unread tokens in {expr!r}: {toks[i:]}"
    return value


def render(value: Any, ctx: dict[str, Any]) -> Any:
    """A `name:` or `env:` value: a lone `${{ }}` keeps its value, embedded ones become text."""
    if not isinstance(value, str) or "${{" not in value:
        return value
    whole = re.fullmatch(r"\$\{\{(.*?)\}\}", value.strip(), re.DOTALL)
    if whole:
        return evaluate(whole[1], ctx)

    def text(m: re.Match[str]) -> str:
        v = evaluate(m[1], ctx)
        return str(v).lower() if isinstance(v, bool) else str(v)

    return re.sub(r"\$\{\{(.*?)\}\}", text, value)


def condition(value: Any, ctx: dict[str, Any]) -> bool:
    """An `if:` value, with or without `${{ }}`; a missing `if:` runs."""
    if value is None:
        return True
    if isinstance(value, bool):
        return value
    m = re.fullmatch(r"\s*\$\{\{(.*)\}\}\s*", value, re.DOTALL)
    return _truthy(evaluate(m[1] if m else value, ctx))
