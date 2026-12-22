"""Whether a run is a release-please PR: one predicate for plan.yml (the release-PR lanes and the heavy
tier) and ci-gate.yml's heavy-gate (the release-PR rules, docs/ci-gate.md#heavy-gate), so the two never
disagree about the same pull request.

    python -m ciwf.release_pr   # ci-gate.yml: writes release-pr=true|false; fails when it cannot judge
"""

from __future__ import annotations

import json
import os
from typing import Any

from ciwf import gha
from ciwf.gha import CiwfError
from ciwf.globs import glob_match

DEFAULT_RELEASE_HEAD_REF = "release-please--*"


def is_release_pr(pr: dict[str, Any], bot_login: str, head_ref: str, *, notice: str = "") -> bool:
    """A release-please PR: its branch matches head_ref (the families file's release-pr.head-ref; blank
    means the default), and its author is bot_login (design §17.2: the author is more exact than the
    branch name). Both values are trimmed. With bot_login blank no PR counts, and `notice` is printed."""
    if not pr:
        return False
    if not glob_match(head_ref.strip() or DEFAULT_RELEASE_HEAD_REF, (pr.get("head") or {}).get("ref", "")):
        return False
    login = bot_login.strip()
    if not login:
        if notice:
            gha.annotate("notice", notice)
        return False
    return (pr.get("user") or {}).get("login", "") == login


def main() -> int:
    path = gha.env("GITHUB_EVENT_PATH")
    if not path or not os.path.isfile(path):
        raise CiwfError(f"release PR: no event payload at GITHUB_EVENT_PATH '{path}'")
    with open(path, encoding="utf-8") as f:
        payload = json.load(f)
    if not isinstance(payload, dict):
        raise CiwfError("release PR: the event payload is not a JSON object")
    release = is_release_pr(
        payload.get("pull_request") or {},
        gha.env("CIWF_BOT_LOGIN"),
        gha.env("CIWF_RELEASE_PR_HEAD_REF"),
        notice="heavy-gate: release-please branch, but bot-login is empty; no release-PR rules apply",
    )
    gha.write_outputs({"release-pr": "true" if release else "false"})
    print(f"release PR: {'true' if release else 'false'}")
    return 0


if __name__ == "__main__":
    gha.run_main(main)
