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
    # Only a pull_request event makes a release PR. Other events (a review, pull_request_target, a merge
    # group) may carry the same pull_request object, and still never count.
    event = gha.env("GITHUB_EVENT_NAME")
    if event != "pull_request":
        gha.write_outputs({"release-pr": "false"})
        print(f"release PR: false ({event or 'no event'} is not pull_request)")
        return 0
    path = gha.env("GITHUB_EVENT_PATH")
    if not path or not os.path.isfile(path):
        raise CiwfError(f"release PR: no event payload at GITHUB_EVENT_PATH '{path}'")
    with open(path, encoding="utf-8") as f:
        payload = json.load(f)
    pr = payload.get("pull_request") if isinstance(payload, dict) else None
    # A pull_request payload without the head ref or the author cannot be judged; reading it as "no
    # release PR" would waive the release-PR rules.
    if not isinstance(pr, dict):
        raise CiwfError("release PR: the pull_request event payload has no pull_request object")
    head = pr.get("head")
    if not isinstance(head, dict) or not isinstance(head.get("ref"), str) or not head["ref"]:
        raise CiwfError("release PR: the pull_request payload has no head ref")
    user = pr.get("user")
    if not isinstance(user, dict) or not isinstance(user.get("login"), str) or not user["login"]:
        raise CiwfError("release PR: the pull_request payload has no author login")
    release = is_release_pr(
        pr,
        gha.env("CIWF_BOT_LOGIN"),
        gha.env("CIWF_RELEASE_PR_HEAD_REF"),
        notice="heavy-gate: release-please branch, but bot-login is empty; no release-PR rules apply",
    )
    gha.write_outputs({"release-pr": "true" if release else "false"})
    print(f"release PR: {'true' if release else 'false'}")
    return 0


if __name__ == "__main__":
    gha.run_main(main)
