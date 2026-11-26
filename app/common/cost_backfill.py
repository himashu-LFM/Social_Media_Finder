"""
cost_backfill.py  —  real vendor-dashboard cost figures shown on the Costs page
before in-tool tracking produced its own history.

These are REAL figures read off each vendor's own dashboard (Serper credit usage,
OpenAI billing), not estimates or guesses — but they did not flow through our
pipeline, so they carry no per-run attribution. They are surfaced as per-day
entries (and clearly-labelled pseudo-rows) so the dashboard reflects the month's
actual spend while live tracking ramps up. Drop the JSON (or empty its ``days``)
to remove the backfill entirely.

The dollar figures are stored frozen in the JSON, not re-priced from the live
pricing env: a plan change going forward must not rewrite what November actually
cost.
"""

from __future__ import annotations

import json
import os
from functools import lru_cache
from typing import Any, Dict, List, Optional

_PATH = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "cost_data", "cost_backfill.json"))


@lru_cache(maxsize=1)
def _load() -> Dict[str, Any]:
    try:
        with open(_PATH, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {"days": [], "note": ""}


def note() -> str:
    return str(_load().get("note", ""))


def _days() -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for d in _load().get("days", []):
        serper = float(d.get("serper_usd", 0) or 0)
        apify = float(d.get("apify_usd", 0) or 0)
        llm = float(d.get("llm_usd", 0) or 0)
        out.append({
            "day": str(d.get("day", "")),
            "serper_usd": round(serper, 6),
            "apify_usd": round(apify, 6),
            "llm_usd": round(llm, 6),
            "total_usd": round(serper + apify + llm, 6),
            "serper_credits": int(d.get("serper_credits", 0) or 0),
        })
    return [d for d in out if d["day"]]


def enabled() -> bool:
    return bool(_days())


def monthly_apify() -> Optional[Dict[str, Any]]:
    """The Apify monthly actor totals, when the vendor gave no daily split.

    Returns ``None`` when absent. ``from``/``to`` bound the month the figure
    covers so the UI can decide whether the selected date range is wide enough to
    include a month-level number (it would be wrong to count it inside a sub-week
    range it can't be attributed to)."""
    m = _load().get("monthly", {}).get("apify")
    if not m:
        return None
    actors = [{"label": str(a.get("label", "Apify")),
               "usd": round(float(a.get("usd", 0) or 0), 6)}
              for a in m.get("actors", [])]
    total = round(sum(a["usd"] for a in actors), 6)
    if total <= 0:
        return None
    return {"usd": total, "from": m.get("from"), "to": m.get("to"),
            "note": str(m.get("note", "")), "actors": actors}


def merge_into_summary(agg: Dict[str, Any]) -> Dict[str, Any]:
    """Fold the backfill days into an ``aggregate_costs`` result (by_day, totals,
    by_resource). A backfill day that shares a date with a tracked run is summed.
    The Apify monthly total is attached separately (``monthly_apify``) — never
    into ``by_day`` — because it has no daily attribution."""
    days = _days()
    result = agg

    if days:
        by_day: Dict[str, Dict[str, Any]] = {
            r["day"]: dict(r) for r in agg.get("by_day", [])}
        for d in days:
            cur = by_day.get(d["day"])
            if cur:
                for k in ("serper_usd", "apify_usd", "llm_usd", "total_usd"):
                    cur[k] = round((cur.get(k) or 0) + d[k], 6)
            else:
                by_day[d["day"]] = {"day": d["day"], "serper_usd": d["serper_usd"],
                                    "apify_usd": d["apify_usd"], "llm_usd": d["llm_usd"],
                                    "total_usd": d["total_usd"]}

        t = dict(agg.get("totals", {}))
        add = {r: sum(d[f"{r}_usd"] for d in days) for r in ("serper", "apify", "llm")}
        for r in ("serper", "apify", "llm"):
            t[f"{r}_usd"] = round((t.get(f"{r}_usd") or 0) + add[r], 6)
        t["total_usd"] = round((t.get("total_usd") or 0) + sum(add.values()), 6)

        result = {
            "totals": t,
            "by_day": sorted(by_day.values(), key=lambda r: r["day"]),
            "by_resource": {"serper": t["serper_usd"], "apify": t["apify_usd"],
                            "llm": t["llm_usd"]},
        }

    ma = monthly_apify()
    if ma:
        result = dict(result)
        result["monthly_apify"] = ma
    return result


def rows() -> List[Dict[str, Any]]:
    """Per-day pseudo-rows for the cost table — clearly marked as backfill, not runs."""
    out: List[Dict[str, Any]] = []
    for d in _days():
        out.append({
            "id": f"backfill-{d['day']}",
            "status": "backfill",
            "source_filename": "Vendor dashboards (Serper + OpenAI)",
            "created_at": f"{d['day']}T12:00:00+00:00",
            "name_count": None,
            "total_cost_usd": d["total_usd"],
            "serper_usd": d["serper_usd"],
            "apify_usd": d["apify_usd"],
            "llm_usd": d["llm_usd"],
            "started_by_name": None,
            "started_by_email": None,
            "backfill": True,
        })
    return out


def monthly_rows() -> List[Dict[str, Any]]:
    """Table rows for the Apify monthly actor totals — one per actor, flagged
    ``monthly`` so the UI shows them only when the selected range covers the
    whole month (they can't be attributed to a narrower window)."""
    m = monthly_apify()
    if not m:
        return []
    month = str(m.get("from") or "")[:7]
    out: List[Dict[str, Any]] = []
    for a in m["actors"]:
        out.append({
            "id": f"apify-monthly-{a['label']}",
            "status": "backfill",
            "source_filename": f"{a['label']} — {month} monthly total",
            "created_at": f"{m['to']}T12:00:00+00:00",
            "name_count": None,
            "total_cost_usd": a["usd"],
            "serper_usd": 0.0,
            "apify_usd": a["usd"],
            "llm_usd": 0.0,
            "started_by_name": None,
            "started_by_email": None,
            "backfill": True,
            "monthly": True,
        })
    return out
