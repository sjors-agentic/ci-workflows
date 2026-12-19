"""close-keywords: give every issue in a close list its own keyword.

GitHub binds a closing keyword to the first reference of a list only, so `Closes #37, #38` closes
#37 and leaves #38 open. The commit-msg hook rewrites the message to `Closes #37, closes #38`.

Ported from srobroek/agentic-packages `packages/hooks-close-keywords/scripts/close_keywords.py`
(Apache-2.0, same copyright holder). Scope is narrow on purpose: only a list that directly follows
a keyword is rewritten; separators are `,`, ` and ` and `, and `; references are `#N`,
`owner/repo#N` and `GH-N`. The rewrite is idempotent.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

KEYWORDS = frozenset({"close", "closes", "closed", "fix", "fixes", "fixed", "resolve", "resolves", "resolved"})

_WORD = re.compile(r"[A-Za-z]+")
_SPACE = re.compile(r"[^\S\n]+")
_REF = re.compile(r"(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)?#[0-9]+|GH-[0-9]+", re.IGNORECASE)
# Longest form first, so `, and ` is not read as a bare `,`.
_SEPARATORS = (
    re.compile(r"[^\S\n]*,[^\S\n]+and[^\S\n]+"),
    re.compile(r"[^\S\n]+and[^\S\n]+"),
    re.compile(r"[^\S\n]*,[^\S\n]*"),
)


def _match_at(pattern: re.Pattern[str], text: str, pos: int) -> str | None:
    m = pattern.match(text, pos)
    return m.group(0) if m else None


def _separator_at(text: str, pos: int) -> str | None:
    for pattern in _SEPARATORS:
        found = _match_at(pattern, text, pos)
        if found:
            return found
    return None


def normalize_line(line: str) -> str:
    out: list[str] = []
    pos = 0
    while pos < len(line):
        # A keyword counts only on a word boundary: `closet #1, #2` is prose.
        at_boundary = not out or not (out[-1][-1:].isalnum() or out[-1].endswith("_"))
        word = _match_at(_WORD, line, pos) if at_boundary else None
        if word is None:
            out.append(line[pos])
            pos += 1
            continue
        after = pos + len(word)
        space = _match_at(_SPACE, line, after) or ""
        first = _match_at(_REF, line, after + len(space)) if word.lower() in KEYWORDS else None
        if first is None:
            out.append(word)
            pos = after
            continue
        keyword = word.lower()
        out.append(word + space + first)
        pos = after + len(space) + len(first)
        while (sep := _separator_at(line, pos)) is not None:
            ref = _match_at(_REF, line, pos + len(sep))
            if ref is None:
                # A separator followed by anything but a reference ends the list; this is what
                # leaves `closes #1, closes #2` alone.
                break
            out.append(f"{sep}{keyword} {ref}")
            pos += len(sep) + len(ref)
    return "".join(out)


def normalize(text: str) -> str:
    return "\n".join(normalize_line(line) for line in text.split("\n"))


def main(argv: list[str]) -> int:
    """Rewrite the commit message file in place. Never fails a commit: a rewrite is not an error."""
    if not argv or not Path(argv[0]).is_file():
        return 0
    path = Path(argv[0])
    # newline="" keeps CRLF messages byte-identical outside the rewritten lists.
    with path.open(encoding="utf-8", errors="surrogateescape", newline="") as fh:
        original = fh.read()
    fixed = normalize(original)
    if fixed != original:
        with path.open("w", encoding="utf-8", errors="surrogateescape", newline="") as fh:
            fh.write(fixed)
        print("close-keywords: gave every issue in the close list its own keyword, so each one closes.", file=sys.stderr)
    return 0
