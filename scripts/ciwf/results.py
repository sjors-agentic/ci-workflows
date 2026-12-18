"""Result helpers shared by supply-chain and security: findings, zizmor SARIF and the verdict rule."""

from __future__ import annotations

import json
import os

ZIZMOR_RANK = {"informational": 0, "low": 1, "medium": 2, "high": 3}
ZIZMOR_FLOOR = {"low": 1, "moderate": 2, "high": 3, "critical": 3}  # zizmor has no critical


class ParseError(Exception):
    pass


def finding(ids, source, title, severity=None) -> dict:
    ids = [i for i in dict.fromkeys(ids) if i]
    return {"ids": ids, "source": source, "title": title, "severity": severity}


def load_json(path: str):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError) as exc:
        raise ParseError(f"unreadable output {os.path.basename(path)}: {exc}") from exc


def read_zizmor_sarif(path: str) -> tuple[list[dict], str | None]:
    """-> (findings, error). A missing or malformed report is an error, never 0 findings (review P1-3)."""
    try:
        data = load_json(path)
        run = data["runs"][0]
        if data.get("version") != "2.1.0" or run["tool"]["driver"]["name"] != "zizmor":
            return [], "zizmor output is not zizmor SARIF 2.1.0"
        out = []
        for r in run.get("results", []):
            loc = (r.get("locations") or [{}])[0].get("physicalLocation", {}).get("artifactLocation", {}).get("uri", "")
            sev = str(r.get("properties", {}).get("zizmor/severity", "high")).lower()
            msg = r.get("message", {}).get("text", "")
            out.append(finding([r.get("ruleId", "zizmor")], loc, msg, ZIZMOR_RANK.get(sev, 3)))
        return out, None
    except ParseError as exc:
        return [], str(exc)
    except (KeyError, IndexError, TypeError) as exc:
        return [], f"zizmor SARIF lacks {exc}"


def verdict(results: dict[str, dict]) -> tuple[str, list[str]]:
    failed = [n for n, r in results.items() if r["status"] == "error" or (r["count"] and not r["report_only"])]
    if any(r["status"] == "error" for r in results.values()):
        return "error", failed
    if failed:
        return "fail", failed
    if any(r["status"] == "ran" for r in results.values()):
        return "pass", failed
    return "empty", failed
