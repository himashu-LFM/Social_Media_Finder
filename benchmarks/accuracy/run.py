"""
Accuracy benchmark: does a change make the tool better or worse?

    python benchmarks/accuracy/run.py                 before a commit: free, offline, about a minute
    python benchmarks/accuracy/run.py --fetch         also fetch answers the change newly needs
    python benchmarks/accuracy/run.py --fresh         ask everything except Google again
    python benchmarks/accuracy/run.py --accept        make this result the new baseline

Exit code 1 means something got worse than the baseline. See README.md.
"""
from __future__ import annotations

import argparse
import collections
import contextlib
import io
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Dict, List

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path[:0] = [str(ROOT), str(HERE)]

from answers import GOOGLE, MODEL, Answers  # noqa: E402

PLATFORMS = ("Instagram", "Facebook", "YouTube", "TikTok", "X")
INPUT_COLUMN = {"Instagram": "instagram_user", "Facebook": "facebook_page",
                "YouTube": "youtube_channel_username", "TikTok": "tiktok_user",
                "X": "twitter_handle"}
VERIFIED, MANUAL = "Verified", "Manual"

# The settings that decide the answers are fixed here, so everyone gets the same result.
# The Apify profile search is off: its runs have failed since 15 Dec 2026.
SETTINGS = {"OPENAI_CHAT_MODEL": "gpt-4o-mini", "APIFY_ACTOR_ID": "",
            "APIFY_INSTAGRAM_ACTOR_ID": "data-slayer~instagram-user-info-scraper-cookieless",
            "APIFY_INSTAGRAM_INPUT": '{"usernames": ["{username}"], "mode": "basic"}',
            "APIFY_TIMEOUT_SECONDS": "120", "DATABASE_URL": "", "SMTP_HOST": ""}
KEYS = ("SERPER_API_KEY", "OPENAI_API_KEY", "APIFY_TOKEN")


# ── scoring ───────────────────────────────────────────────────────────────────
def handle(value: str, platform: str) -> str:
    """The account part of a link, lower case: one spelling for one account."""
    value = str(value or "").split("|")[0].strip().rstrip("/")
    value = re.sub(r"^https?://(www\.|m\.)?[^/]+/", "", value.split("?id=")[-1].split("?")[0])
    value = re.sub(r"^(channel|c|user|people/[^/]+)/", "", value, flags=re.I)
    return value.split("/")[0].lstrip("@").lower()


def judge(case: dict, platform: str, link: str) -> str:
    """right / banned / other / unknown / missing / blank for one cell."""
    found, own = handle(link, platform), case["answers"].get(platform, [])
    if found and found in case.get("must_not", {}).get(platform, []):
        return "banned"
    if found and found in own:
        return "right"
    if found and found in case.get("studio", []) and platform == "YouTube":
        return "right"
    if found:
        return "other" if own else "unknown"
    return "missing" if own else "blank"


def cells(cases: List[dict], results: List[dict]) -> Dict[str, dict]:
    out = {}
    for case, row in zip(cases, results):
        for p in PLATFORMS:
            out[f"{case['id']} | {case['name']} | {p}"] = {
                "link": row[p]["link"], "status": row[p]["status"],
                "result": judge(case, p, row[p]["link"]), "reason": row[p]["reason"]}
    return out


def compare(cases: List[dict], old: Dict[str, dict], new: Dict[str, dict]) -> "tuple[list, list]":
    """(what got worse, every other change), one readable line each."""
    given = {f"{c['id']} | {c['name']} | {p}": handle(c["row"].get(INPUT_COLUMN[p], ""), p)
             for c in cases for p in PLATFORMS if "|" not in c["row"].get(INPUT_COLUMN[p], "")}
    worse, changed = [], []
    for key, now in new.items():
        was = old.get(key)
        if was is None:
            if now["result"] == "banned":
                worse.append((key, "a link that must not appear", None, now))
            continue
        p = key.rsplit(" | ", 1)[1]
        now_h, was_h = handle(now["link"], p), handle(was["link"], p)
        if (now_h, now["status"]) == (was_h, was["status"]):
            continue
        why = ""
        if now["result"] == "banned" and was["result"] != "banned":
            why = "a link that must not appear is back"
        elif given.get(key) and was_h == given[key] != now_h and was["result"] != "banned":
            why = "the client's link was lost"
        elif was["result"] == "right" and now["result"] != "right":
            why = "a right link was lost"
        elif was["result"] == now["result"] == "right" and was["status"] == VERIFIED:
            why = "a right link is no longer Verified"
        elif (now["result"] in ("other", "banned", "unknown") and now["status"] == VERIFIED):
            why = "a new Verified link that is not in the answers"
        (worse if why else changed).append((key, why, was, now))
    return worse, changed


def totals(found: Dict[str, dict]) -> Dict[str, int]:
    count = collections.Counter((c["result"], c["status"]) for c in found.values() if c["link"])
    known = sum(c["result"] in ("right", "other", "missing") for c in found.values())
    return {"right, Verified": count["right", VERIFIED], "right, Manual": count["right", MANUAL],
            "another account, Verified": count["other", VERIFIED],
            "another account, Manual": count["other", MANUAL],
            "no answer known, Verified": count["unknown", VERIFIED],
            "no answer known, Manual": count["unknown", MANUAL],
            "must not appear, but did": sum(c["result"] == "banned" for c in found.values()),
            "not found though it exists": sum(c["result"] == "missing" for c in found.values()),
            "cells with a known answer": known}


# ── running the tool ──────────────────────────────────────────────────────────
def run_tool(cases: List[dict], log: io.TextIOBase) -> List[dict]:
    import pandas as pd
    from app.output import excel
    from app.pipeline import orchestrator

    columns = list(dict.fromkeys(c for case in cases for c in case["row"]))
    frame = pd.DataFrame([case["row"] for case in cases], columns=columns).fillna("")
    with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(log):
        path = Path(tmp) / "input.xlsx"
        frame.to_excel(path, index=False)
        table = excel.load_talent_table_from_path(path)
        done = orchestrator.run_pipeline_on_dataframe(table)
    if len(done) != len(cases):
        raise SystemExit(f"{len(cases)} cases went in, {len(done)} came out")
    short = lambda s: str(s or "").replace(" Review Needed", "")  # noqa: E731
    return [{p: {"link": str(r[excel.link_col(p)] or ""), "status": short(r[excel.status_col(p)]),
                 "reason": str(r[excel.reason_col(p)] or "")[:300]} for p in PLATFORMS}
            for _, r in done.iterrows()]


def show(title: str, lines: list) -> None:
    print(f"\n{title}: {len(lines)}")
    for key, why, was, now in lines:
        side = lambda c: f"{c['link'] or '(blank)'} [{c['status']}]" if c else "-"  # noqa: E731
        print(f"  {key}{': ' + why if why else ''}\n      before {side(was)}\n      now    {side(now)}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--fetch", action="store_true", help="fetch and save missing answers (uses the keys in .env)")
    ap.add_argument("--fresh", action="store_true", help="ask everything except Google again")
    ap.add_argument("--max-google", type=int, default=100,
                    help="most Google searches one run may pay for (default 100)")
    ap.add_argument("--accept", action="store_true", help="save this result as the new baseline")
    ap.add_argument("--only", default="", help="only cases whose name contains this text")
    ap.add_argument("--waiting", action="store_true",
                    help="include the cases whose Google answers are not saved yet")
    ap.add_argument("--log", default="", help="write the tool's own log here")
    args = ap.parse_args()
    if args.accept and (args.only or args.fresh or args.waiting):
        ap.error("--accept needs exactly the saved set")

    os.environ.update(SETTINGS)
    if args.fetch or args.fresh:
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env")
    else:
        os.environ.update({k: "replay" for k in KEYS})
        time.sleep = lambda _s: None  # nothing to wait for
    cases = [c for c in json.loads((HERE / "cases.json").read_text())
             if args.only.lower() in c["name"].lower()]
    waiting = [c for c in cases if c.get("waiting")]
    if not args.waiting:
        cases = [c for c in cases if not c.get("waiting")]
        if waiting:
            print(f"{len(waiting)} cases skipped: {waiting[0]['waiting']} (see README.md)")
    answers = Answers(HERE / "answers.jsonl.xz", fetch=args.fetch or args.fresh, fresh=args.fresh, max_google=args.max_google)
    answers.install()
    started, log = time.time(), io.StringIO()
    try:
        results = run_tool(cases, log)
    finally:
        if args.log:
            Path(args.log).write_text(log.getvalue())
        if answers.calls:
            print("fetched:", dict(answers.calls))
            answers.save()
    found = cells(cases, results)
    baseline_file = HERE / "baseline.json"
    old = json.loads(baseline_file.read_text()) if baseline_file.exists() else {}
    before, now = totals({k: v for k, v in old.items() if k in found}), totals(found)
    print(f"\n{len(cases)} cases, {time.time() - started:.0f} s\n\n{'':32}{'before':>8}{'now':>8}")
    for name in now:
        print(f"{name:32}{before[name] if old else '-':>8}{now[name]:>8}")

    worse, changed = compare(cases, old, found)
    show("WORSE", worse)
    show("Other changes", changed)
    wanted = [f"  {c['name']} | {p}: {why}" for c in cases for p, want in c.get("must", {}).items()
              for cell in [found[f"{c['id']} | {c['name']} | {p}"]]
              for why in [f"should be {want[0]} [{want[1]}], is {cell['link'] or '(blank)'} [{cell['status']}]"]
              if (handle(cell["link"], p), cell["status"]) != tuple(want)]
    banned = [f"  {k}: {v['link']} [{v['status']}]" for k, v in found.items() if v["result"] == "banned"]
    print("\nReviewed cases still not right:", len(wanted) + len(banned), *wanted, *banned, sep="\n")
    if answers.missing:
        kinds = collections.Counter(
            "Google" if GOOGLE in m else "model" if any(h in m for h in MODEL) else "other"
            for m in answers.missing)
        print(f"\nNOT COMPLETE: {len(answers.missing)} answers were never saved {dict(kinds)}."
              f"\nRun again with --fetch.")
    if args.accept:
        if answers.missing:
            print("Baseline NOT saved: the run is not complete.")
            return 1
        baseline_file.write_text(json.dumps(found, indent=1, ensure_ascii=False, sort_keys=True) + "\n")
        print("\nBaseline saved.")
        return 0
    print("\nRESULT:", "WORSE than the baseline" if worse else
          "not complete" if answers.missing else "nothing got worse")
    return 1 if worse or answers.missing else 0


if __name__ == "__main__":
    sys.exit(main())
