"""Pin check for security.yml: action and reusable-workflow refs, and container base images.

A `uses:` must be a local path (`./...`), a self-repository reference (`$/...`, which takes no `@ref`),
`docker://...@sha256:<64 hex>` or `owner/repo[/path]@<40 hex>`.
A Dockerfile `FROM` must end in `@sha256:<64 hex>` once `scratch` and earlier stage names are set
aside. Simple ARG defaults are substituted; an image that still holds a variable is `unverified`,
never counted as pinned (review P2).
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass

from ciwf import ecosystems, gha, languages

# A quoted `uses` value, read to its closing quote so that a space inside it cannot hide an `@ref`.
_QUOTED = r""""(?:\\.|[^"\\])*"|'(?:''|[^'])*'"""
# A `uses` key, bare or quoted, as a mapping key or the first key of a sequence item.
_USES = re.compile(r"""^\s*(?:-\s+)?(?P<q>["']?)uses(?P=q)\s*:\s*(?P<ref>""" + _QUOTED + r"""|[^\s#,}\]]+)""")
# A `uses` key with no value on its line, or with a block scalar: `uses:` / `uses: >-`.
_EMPTY_USES = re.compile(r"""^\s*(?:-\s+)?(?P<q>["']?)uses(?P=q)\s*:\s*(?:[|>][-+0-9]*)?\s*$""")
# A `uses` key inside a flow mapping: `- {uses: actions/checkout@v4, with: {...}}`.
_FLOW_USES = re.compile(r"""[{,]\s*(?P<q>["']?)uses(?P=q)\s*:\s*(?P<ref>""" + _QUOTED + r"""|[^\s,}#]+)""")
# A flow-mapping `uses` key whose value continues on the next line: `- {name: x, uses:`.
_FLOW_EMPTY_USES = re.compile(r"""[{,]\s*(?P<q>["']?)uses(?P=q)\s*:\s*$""")
# A key (or sequence item) whose value starts a block scalar: `run: |`, `- >-`, `script: |2`.
_BLOCK = re.compile(
    r"""^(?P<indent>\s*)(?P<dash>(?:-\s+)*)(?P<key>(?:["'][^"']*["']|[^\s#'"][^:#]*?)\s*:\s*)?[|>][-+0-9]*\s*(?:#.*)?$"""
)
_SHA = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")
_DIGEST = re.compile(r"@sha256:[0-9a-f]{64}$")
_ARG = re.compile(r"^\s*ARG\s+([A-Za-z_][A-Za-z0-9_]*)(?:=(\S*))?", re.IGNORECASE)
_FROM = re.compile(r"^\s*FROM\s+(.*)$", re.IGNORECASE)
EXPRESSION = "$" + "{{"  # split so embed.py can inline this file into a run block
_VAR = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)(?::?-([^}]*))?\}|([A-Za-z_][A-Za-z0-9_]*))")


@dataclass
class Issue:
    file: str
    line: int
    ref: str
    status: str  # unpinned | unverified
    message: str


def _outside_block_scalars(text: str):
    """Yield (line number, line) for lines outside YAML block scalars (`run: |` bodies).

    The standard library has no YAML parser, so this tracks indentation: a block scalar's body is
    every following line indented deeper than the node that owns it (blank lines included). For a
    key on a sequence line (`- name: >-`) that node is the key, so a sibling key such as `uses:`
    at the key's column ends the body.
    """
    block_indent = None
    for no, line in enumerate(text.splitlines(), 1):
        indent = len(line) - len(line.lstrip())
        if block_indent is not None:
            if not line.strip() or indent > block_indent:
                continue
            block_indent = None
        m = _BLOCK.match(line)
        if m:
            owner = len(m.group("indent"))
            if m.group("key"):
                owner += len(m.group("dash"))
            block_indent = owner
        yield no, line  # the opening line itself is a key, so `uses: >-` is still seen


def _strip_comment(line: str) -> str:
    """Drop a YAML comment: a `#` at the line start or after whitespace, outside quotes.

    A quote opens a quoted scalar only where a scalar starts: at the line start, after whitespace
    or a flow indicator (`[`, `{`, `,`), or right after the colon of a quoted key
    (`{"name":"x"}`). Inside a plain scalar such as `name: project's deps` it is a literal
    character. `''` inside single quotes and a backslash escape inside double quotes do not
    close the scalar.
    """
    quote = ""
    closed = -1  # index of the last closing quote
    i = 0
    while i < len(line):
        ch = line[i]
        prev = line[i - 1] if i else " "
        if quote == "'":
            if ch == "'":
                if line[i + 1 : i + 2] == "'":
                    i += 1
                else:
                    quote, closed = "", i
        elif quote == '"':
            if ch == "\\":
                i += 1
            elif ch == '"':
                quote, closed = "", i
        elif ch in "'\"" and (prev.isspace() or prev in "[{," or (prev == ":" and closed == i - 2)):
            quote = ch
        elif ch == "#" and prev.isspace():
            return line[:i]
        i += 1
    return line


def check_uses(path: str, text: str) -> list[Issue]:
    issues = []
    for no, line in _outside_block_scalars(text):
        line = _strip_comment(line)
        empty = _EMPTY_USES.match(line) or _FLOW_EMPTY_USES.search(line)
        if empty:
            # `uses: |`, `uses: >-` or a value on the next line: valid YAML this scanner cannot
            # read, so it is reported as unverified, never as pinned.
            issues.append(
                Issue(
                    path,
                    no,
                    "uses",
                    "unverified",
                    "a multi-line `uses:` value cannot be checked; write the reference on one line",
                )
            )
            continue
        block = _USES.match(line)
        for m in [block] if block else _FLOW_USES.finditer(line):
            issue = _check_ref(path, no, m.group("ref").strip("'\""))
            if issue:
                issues.append(issue)
    return issues


def _check_ref(path: str, no: int, ref: str) -> Issue | None:
    # Before the expression exemption: `$/x@${{ ... }}` carries the `@ref` that `$/` refuses.
    if ref.startswith("$/"):
        if "@" not in ref:
            return None
        message = f"{ref}: a `$/` reference takes no `@ref`; it always resolves to the running commit"
        return Issue(path, no, ref, "unpinned", message)
    if ref.startswith("./") or EXPRESSION in ref:
        return None
    if ref.startswith("docker://"):
        if _DIGEST.search(ref):
            return None
        return Issue(path, no, ref, "unpinned", f"{ref} is not pinned by digest (docker://image@sha256:...)")
    if _SHA.match(ref):
        return None
    return Issue(path, no, ref, "unpinned", f"{ref} is not pinned to a full 40-character commit SHA")


def _substitute(image: str, args: dict[str, str | None]) -> str | None:
    unresolved = False

    def repl(m: re.Match) -> str:
        nonlocal unresolved
        name = m.group(1) or m.group(3)
        value = args.get(name)
        if value is None:
            value = m.group(2)
        if value is None:
            unresolved = True
            return m.group(0)
        return value

    out = _VAR.sub(repl, image)
    return None if unresolved else out


def check_dockerfile(path: str, text: str) -> list[Issue]:
    issues, stages, args = [], set(), {}
    seen_from = False
    for no, line in enumerate(text.replace("\\\n", " ").splitlines(), 1):
        arg = _ARG.match(line)
        if arg and not seen_from:
            args[arg.group(1)] = arg.group(2)
            continue
        m = _FROM.match(line)
        if not m:
            continue
        seen_from = True
        words = [w for w in m.group(1).split() if not w.startswith("--")]
        if not words:
            continue
        raw = words[0]
        alias = words[2].lower() if len(words) >= 3 and words[1].lower() == "as" else None
        image = _substitute(raw, args)
        if image is None:
            issues.append(
                Issue(
                    path,
                    no,
                    raw,
                    "unverified",
                    f"base image '{raw}' uses a build argument with no default; pin the default by digest",
                )
            )
        elif image.lower() == "scratch" or image.lower() in stages:
            pass
        elif not _DIGEST.search(image):
            issues.append(Issue(path, no, image, "unpinned", f"base image '{image}' is not pinned by digest (image@sha256:...)"))
        if alias:
            stages.add(alias)  # added after the check: a stage cannot be its own base
    return issues


def scan(root: str, excludes: list[str], use_actions: bool = True, use_docker: bool = True) -> list[Issue]:
    files = languages.list_files(root, excludes)
    issues: list[Issue] = []
    for rel in files:
        path = gha.from_root(rel, root)
        is_workflow = ecosystems.matches_any(ecosystems.DETECT["actions"], rel)
        is_docker = ecosystems.matches_any(ecosystems.DETECT["docker"], rel)
        if not ((use_actions and is_workflow) or (use_docker and is_docker)):
            continue
        with open(path, encoding="utf-8", errors="replace") as f:
            text = f.read()
        issues += check_uses(path, text) if is_workflow else check_dockerfile(path, text)
    return issues


def main() -> int:
    root = gha.normalize_root(gha.env("CIWF_ROOT", "."))
    excludes = languages.parse_excludes(os.environ.get("CIWF_EXCLUDE_PATHS", ""))
    langs = json.loads(gha.env("CIWF_LANGUAGES_RESOLVED", '["actions","docker"]'))
    issues = scan(root, excludes, "actions" in langs, "docker" in langs)
    for i in issues:
        gha.annotate("error", i.message, file=i.file, line=i.line)
    report = gha.env("CIWF_REPORT")
    if report:
        with open(report, "w", encoding="utf-8") as f:
            json.dump([asdict(i) for i in issues], f, indent=1)
    print(f"pin check: {len(issues)} issue(s)")
    return 1 if issues and not report else 0


if __name__ == "__main__":
    gha.run_main(main)
