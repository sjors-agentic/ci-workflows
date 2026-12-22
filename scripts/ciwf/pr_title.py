"""pr-title.yml: check a PR title against Conventional Commits, `type(scope)!: subject`.

The scope may not contain whitespace or parentheses (benchhand-next pr-title.yml:30-35); the
scope pattern narrows it further.
"""

from __future__ import annotations

import re

from ciwf import gha
from ciwf.gha import CiwfError

PR_EVENTS = ("pull_request", "pull_request_target")
DEFAULT_TYPES = "feat fix perf refactor docs chore test ci build style revert"
_TITLE = re.compile(r"^(?P<type>[A-Za-z]+)(?:\((?P<scope>[^()]*)\))?(?P<bang>!)?: (?P<subject>.*)$")


def check(title: str, *, types: str = DEFAULT_TYPES, scope_pattern: str = r"[a-z0-9._/-]+",
          require_scope: bool = False, allow_breaking: bool = True, max_length: int = 0) -> list[str]:  # fmt: skip
    allowed = types.split()
    try:
        scope_re = re.compile(scope_pattern)
    except re.error as exc:
        raise CiwfError(f"scope-pattern is not a valid regular expression: {exc}") from exc
    m = _TITLE.match(title)
    if not m:
        return [f"title must look like 'type(scope): subject' or 'type: subject' with one of: {', '.join(allowed)}"]
    errors = []
    if m["type"] not in allowed:
        errors.append(f"type '{m['type']}' is not one of: {', '.join(allowed)}")
    scope = m["scope"]
    if scope is None:
        if require_scope:
            errors.append("a scope is required: type(scope): subject")
    elif not scope or re.search(r"\s", scope) or not scope_re.fullmatch(scope):
        errors.append(f"scope '{scope}' must match {scope_pattern} with no whitespace")
    if m["bang"] and not allow_breaking:
        errors.append("breaking changes (!) are not allowed here")
    subject = m["subject"]
    if not subject.strip() or subject != subject.strip():
        errors.append("the subject must be non-empty with no leading or trailing whitespace")
    if max_length and len(title) > max_length:
        errors.append(f"title is {len(title)} characters; the limit is {max_length}")
    return errors


def main() -> int:
    override = gha.env("CIWF_TITLE_OVERRIDE")
    event = gha.env("CIWF_EVENT")
    # Only an event with a pull request payload carries a title: pull_request, pull_request_target
    # and also pull_request_review and pull_request_review_comment. The others (merge_group,
    # push, schedule, workflow_dispatch) have none, and the title was checked on the PR. A known
    # PR event is always checked, so a missing title there fails. A self-test title override is
    # checked on every event, so the merge queue and main runs of the self-test still prove that
    # a bad title fails.
    has_pr = gha.env_bool("CIWF_HAS_PR")
    if event not in PR_EVENTS and not has_pr and not override:
        gha.annotate("notice", f"{event}: no pull request title to check; the title was checked on the PR")
        gha.write_outputs({"verdict": "pass"})
        return 0
    title = override or gha.env("CIWF_TITLE")
    try:
        max_length = int(gha.env("CIWF_MAX_LENGTH", "0") or 0)
    except ValueError as exc:
        raise CiwfError("max-length must be a number") from exc
    errors = check(
        title,
        types=gha.env("CIWF_TYPES") or DEFAULT_TYPES,
        scope_pattern=gha.env("CIWF_SCOPE_PATTERN") or r"[a-z0-9._/-]+",
        require_scope=gha.env_bool("CIWF_REQUIRE_SCOPE"),
        allow_breaking=gha.env_bool("CIWF_ALLOW_BREAKING", True),
        max_length=max_length,
    )
    gha.write_outputs({"verdict": "fail" if errors else "pass"})
    for e in errors:
        gha.annotate("error", f"PR title: {e}")
    print(f"title: {title!r}: {'fail' if errors else 'pass'}")
    return 1 if errors and gha.env_bool("CIWF_ENFORCE", True) else 0


if __name__ == "__main__":
    gha.run_main(main)
