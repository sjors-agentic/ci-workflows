"""scripts/embed.py: the input guard of `# >>> snippet <name> <input>=<value>`."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import embed

REF = "${{ inputs.exact-head }}"


def write_snippet(tmp_path, header: str, body: str) -> None:
    (tmp_path / "demo.yml").write_text(f"---\n{header}\n\n{body}\n", encoding="utf-8")


def test_a_snippet_input_named_only_in_the_dropped_header_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(embed, "SNIPPETS", tmp_path)
    write_snippet(tmp_path, f"# reads {REF}", "- run: echo hi")
    with pytest.raises(SystemExit, match="does not read"):
        embed.snippet("demo", "  ", "exact-head", "false")


def test_a_snippet_input_read_by_the_emitted_step_is_replaced_by_the_value(tmp_path, monkeypatch):
    monkeypatch.setattr(embed, "SNIPPETS", tmp_path)
    write_snippet(tmp_path, f"# reads {REF}", f"- run: echo {REF}")
    assert embed.snippet("demo", "  ", "exact-head", "false") == ["  - run: echo false"]
