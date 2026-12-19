"""no-ai-attribution: fail a commit message that names an AI agent as an author.

The human is the author of record, so a message must not carry an agent co-author trailer, a
"generated with <agent>" signature, an agent signature URL or an "AI-generated" qualifier.
Mentions of a tool in ordinary prose ("fix the claude client wrapper") pass: every pattern needs
authorship-shaped context.

Patterns ported from srobroek/agentic-packages
`packages/hooks-attribution-guard/scripts/attribution-guard.py` (Apache-2.0, same copyright
holder), reduced to a message file: the shell-command anchors are gone.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

AGENTS = r"""\b(?:
    claude | anthropic | codex | openai | gpt-?[0-9] | chatgpt | copilot | cursor | devin | cognition
  | aider | gemini | bard | google[ -]?ai | openhands | all-hands | windsurf | codeium | continue\.dev
  | sourcegraph | cody | tabnine | replit[ -]?agent | jules | goose | cline | roo[ -]?code
  | amazon[ -]?q | codewhisperer | kiro
  | llm | language[ -]model | ai[ -]agent | an?[ -]ai | ai(?![a-z])
)"""
TRAILER_KEYS = (
    r"(?:co-?authored-?by|signed-?off-?by|assisted-?by|generated-?by"
    r"|authored-?by|created-?by|committed-?by|on-?behalf-?of)"
)
_LEAD = r"^[\x20\t\"'*\#>\-\U0001F916]*"
_GENERATED = rf"(?:generated|written|authored|created|produced|co-created)\s+(?:with|by|using)\s+(?:the\s+|a\s+|an\s+)?{AGENTS}"

PATTERNS: list[tuple[str, str]] = [
    (rf"^[\x20\t]*{TRAILER_KEYS}\s*:[^\n]*{AGENTS}", "a trailer naming an AI agent"),
    (
        (
            rf"^[\x20\t]*{TRAILER_KEYS}\s*:[^\n]*<[^>]*(?:noreply@anthropic|@openai\.|@cursor\.|@cognition|@aider\.|"
            rf"@all-hands|@codeium|(?:\[bot\]|-bot)@users\.noreply\.github\.com)"
        ),
        "a trailer pointing at an AI agent address",
    ),
    (rf"{_LEAD}{_GENERATED}", "a generated-with signature line"),
    (rf"{_GENERATED}[\x20\t\.\!\"'\)]*$", "a generated-with phrase closing a line"),
    (
        (
            r"claude\.com/claude-code|claude\.ai/code|cursor\.(?:com|sh)/|github\.com/features/copilot|devin\.ai|"
            r"aider\.chat|codeium\.com"
        ),
        "an AI agent signature URL",
    ),
    (rf"{_LEAD}(?:ai|llm|agent|bot|machine)-(?:assisted|generated|authored|written|committed)\b", "an AI authorship qualifier"),
    (r"\U0001F916[^\n]{0,40}(?:generated|assisted|authored|written|created)", "a robot-emoji signature"),
]
_COMPILED = [(re.compile(p, re.IGNORECASE | re.MULTILINE | re.VERBOSE), label) for p, label in PATTERNS]
_SCISSORS = "# ------------------------ >8 ------------------------"


def message_body(text: str) -> str:
    """The message as git keeps it: no comment lines, nothing below the scissors line."""
    text = text.split(_SCISSORS, 1)[0]
    return "\n".join(line for line in text.splitlines() if not line.startswith("#"))


def findings(text: str) -> list[tuple[int, str, str]]:
    body = message_body(text)
    found = []
    for pattern, label in _COMPILED:
        for m in pattern.finditer(body):
            line_no = body.count("\n", 0, m.start()) + 1
            found.append((line_no, label, body.splitlines()[line_no - 1].strip()))
    return sorted(set(found))


def main(argv: list[str]) -> int:
    if not argv:
        print("no-ai-attribution: pass the commit message file (stages: [commit-msg])", file=sys.stderr)
        return 2
    text = Path(argv[0]).read_text(encoding="utf-8", errors="replace")
    hits = findings(text)
    for line_no, label, line in hits:
        print(f"{argv[0]}:{line_no}: {label}: {line}", file=sys.stderr)
    if hits:
        print(
            "no-ai-attribution: the human is the author of record. Remove the agent trailer, signature or "
            "qualifier, then commit again.",
            file=sys.stderr,
        )
        return 1
    return 0
