"""Branch and tag globs, as GitHub rulesets and environment policies match them."""

from __future__ import annotations

import fnmatch
import re


def glob_match(pattern: str, name: str) -> bool:
    """fnmatch with FNM_PATHNAME, as rulesets and environment policies evaluate: `*` never crosses `/`."""
    regex = []
    i = 0
    while i < len(pattern):
        ch = pattern[i]
        if ch == "*":
            if pattern[i : i + 2] == "**":
                regex.append(".*")
                i += 2
                continue
            regex.append("[^/]*")
        elif ch == "?":
            regex.append("[^/]")
        elif ch == "[":
            end = pattern.find("]", i + 1)
            if end < 0:
                regex.append(re.escape(ch))
            else:
                regex.append(fnmatch.translate(pattern[i : end + 1])[4:-3])
                i = end + 1
                continue
        else:
            regex.append(re.escape(ch))
        i += 1
    return re.fullmatch("".join(regex), name) is not None
