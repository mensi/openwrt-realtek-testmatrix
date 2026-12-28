from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

_VERDICT_MAP = {
    "PASS": "P",
    "FAIL": "F",
    "SKIP": "S",
    "ABORT": "A",
}
_CASE_ID_RE = re.compile(r"^([A-Za-z]?\d+[a-z]?)(?:[.:]|\s)")


def build_case_verdict_map(cases: list[Any]) -> dict[str, str]:
    """Extract a compact {case_name: 'P'|'F'|'S'|'A'} map, omitting NOTE lines."""
    out: dict[str, str] = {}
    for c in cases or ():
        if isinstance(c, dict):
            verdict = str(c.get("verdict") or "").upper()
            name = str(c.get("name") or "")
        else:
            verdict = str(getattr(c, "verdict", "") or "").upper()
            name = str(getattr(c, "name", "") or "")
        code = _VERDICT_MAP.get(verdict)
        if code and name:
            out[name] = code
    return out


def _unique_prefix_index(names: Any) -> dict[str, str]:
    """Map case ID prefixes that appear exactly once across all names in a map."""
    by_prefix: dict[str, list[str]] = {}
    for name in names:
        m = _CASE_ID_RE.match(name)
        if m:
            by_prefix.setdefault(m.group(1), []).append(name)
    return {pfx: hits[0] for pfx, hits in by_prefix.items() if len(hits) == 1}


def diff_case_maps(
    curr_cases: dict[str, str] | None,
    base_cases: dict[str, str] | None,
) -> dict[str, int] | None:
    """Compare per-case verdict maps between current and baseline runs.

    Matches cases by exact name first, then by unique leading case ID prefix
    (e.g. '11c.') computed over all keys so repeated prefixes like 'K.' never
    mis-align. Returns None when no common cases can be matched.
    """
    if not curr_cases or not base_cases:
        return None

    pairs: list[tuple[str, str]] = []
    matched_curr: set[str] = set()
    matched_base: set[str] = set()

    for name, cv in curr_cases.items():
        bv = base_cases.get(name)
        if bv is not None:
            pairs.append((cv, bv))
            matched_curr.add(name)
            matched_base.add(name)

    curr_pfx = _unique_prefix_index(curr_cases.keys())
    base_pfx = _unique_prefix_index(base_cases.keys())
    for pfx, cname in curr_pfx.items():
        if cname in matched_curr:
            continue
        bname = base_pfx.get(pfx)
        if bname is not None and bname not in matched_base:
            pairs.append((curr_cases[cname], base_cases[bname]))
            matched_curr.add(cname)
            matched_base.add(bname)

    if not pairs:
        return None

    reg = 0
    imp = 0
    for cv, bv in pairs:
        if bv == "P" and cv in ("F", "A"):
            reg += 1
        elif bv in ("F", "A") and cv == "P":
            imp += 1

    new_f = 0
    new_p = 0
    for name, cv in curr_cases.items():
        if name in matched_curr:
            continue
        if cv in ("F", "A"):
            new_f += 1
        elif cv == "P":
            new_p += 1

    return {"c": len(pairs), "r": reg, "i": imp, "nf": new_f, "np": new_p}


def needs_case_diff(curr: dict[str, Any] | None, base: dict[str, Any] | None) -> bool:
    """Return True only when a (curr, base) pair may have a case-level delta."""
    if not curr or not base:
        return False
    cs = curr.get("s")
    bs = base.get("s")
    if cs not in ("ok", "fail") or bs not in ("ok", "fail"):
        return False
    if cs == "ok" and (curr.get("f") or 0) == 0 and bs == "ok" and (base.get("f") or 0) == 0:
        return False
    return True


def load_case_maps(
    conn: sqlite3.Connection,
    report_ids: set[str],
    test_id: str | None = None,
) -> dict[tuple[str, str], dict[str, str]]:
    """Fetch stored case verdict maps for the requested report IDs in one query."""
    if not report_ids:
        return {}
    rid_list = sorted(report_ids)
    ph = ",".join("?" for _ in rid_list)
    params: list[Any] = list(rid_list)
    test_filter = ""
    if test_id is not None:
        test_filter = " AND test_id = ?"
        params.append(test_id)

    rows = conn.execute(
        f"SELECT report_id, test_id, cases_json FROM report_test_cases WHERE report_id IN ({ph}){test_filter}",
        params,
    ).fetchall()
    out: dict[tuple[str, str], dict[str, str]] = {}
    for row in rows:
        try:
            parsed = json.loads(row["cases_json"])
        except (ValueError, TypeError):
            continue
        if isinstance(parsed, dict) and parsed:
            out[(row["report_id"], row["test_id"])] = parsed
    return out
