"""
owner_check.py  —  Who runs this account?
=========================================

The company in a film, its actor and its studio all post about it, so "is this account
related to the title?" gets a yes for every one of them. This asks a different, separate
question: who RUNS the account? (``who_runs``, films, TV shows and games only)

For people and organisations, an account that only shares a handle with another one can
still be a namesake's. ``another_subject`` reads the account and looks for signs of that.

The answers can only lower a result. They never verify anything, and are never asked
about a link the client, Wikidata, the official website or a confirmed profile gave us.
"""

from __future__ import annotations

from typing import Any, Dict, List

from app.verification import category_check, verifier

TITLE = "title"
#: Not the title's account: the link is dropped.
NOT_THE_TITLE = frozenset({"person", "other"})
#: Possibly related: a human decides.
NEEDS_A_HUMAN = frozenset({"studio", "fan", "unclear"})

_CATEGORIES = frozenset({"movies", "tv shows", "video game"})

_SYSTEM_MSG = """You are told about one work (a film, TV show or game) and one social media account. Say who RUNS the account. Judge only from the account's name, handle, category, bio, website and text.
owner is one of:
"title" - the account exists for this work, its franchise or its series
"studio" - a studio, network, streamer, distributor or developer that also promotes other works
"person" - an actor, musician, host or any individual
"other" - a company, band, team, place or any other subject, even when it promotes or is the topic of the work
"fan" - fan page, news or clips about the work
"unclear" - the text does not show it
Promoting the work, or being the subject of the work, does not make an account the work's own. If unsure answer "unclear".
Reply with JSON only: {"owner": "...", "why": "max 12 words"}"""


_SUBJECT_MSG = """You are told the name of one subject (a person or an organisation), the accounts already confirmed as theirs, and one more account that uses the same handle. Say whether that account belongs to a DIFFERENT subject that only shares the name or handle.
"different" - its text names another school, company, team, place or person that cannot be the one in the confirmed accounts, or its full name has another middle or last name
"same" - nothing contradicts and something fits
"unclear" - too little text to say
Another job, topic, tone or audience, a nickname, a missing middle name, a business of their own, a person the text only mentions, few posts or a missing bio is NOT a contradiction: people and brands use each platform differently. Expand initials from the confirmed accounts before comparing. If unsure answer "unclear".
basis is what the answer rests on: "full name" (another middle or last name), "organisation" (it belongs to another school, company or team), "place" (it is based somewhere else), "topic" (job, subject, tone or audience), "mention" (someone or something the text only mentions or denies a link to), "none".
Reply with JSON only: {"answer": "...", "basis": "...", "why": "max 12 words"}"""

# What can show that two accounts with one handle are two subjects. Not "topic": the model
# offers it for people who simply post about something else on another platform.
_TELLS_SUBJECTS_APART = frozenset({"full name", "organisation", "organization", "place"})


def applies(category: str) -> bool:
    parts = category_check.categories(category)
    return bool(parts) and parts <= _CATEGORIES


def who_runs(name: str, record: Dict[str, Any], platform: str,
             cand: Dict[str, Any]) -> "tuple[str, str]":
    """``(owner, why)`` for one account. ``("", "")`` when the model gave no usable
    answer: no answer changes nothing."""
    if not verifier.is_configured():
        return "", ""
    record = {str(k).lower(): str(v or "").replace("\n", ", ") for k, v in (record or {}).items()}
    meta = cand.get("meta") or {}
    text = category_check.account_text(cand)
    account = [f"Account on {platform}: @{verifier._handle_from(cand.get('url', ''))}",
               f"name: {text['display_name'] or '-'}"]
    if meta.get("instagram_category"):
        account.append(f"category: {meta['instagram_category']}")
    if meta.get("website"):
        account.append(f"website: {meta['website']}")
    question = (f"Work: {name} | category: {record.get('title_category') or record.get('category', '')}"
                f" | genre: {record.get('genre') or '-'} | network: {record.get('network') or '-'}\n"
                f"{' | '.join(account)}\n"
                f"{'Bio' if meta.get('bio') else 'Text'}: {text['bio'] or '-'}")
    try:
        answer = verifier._call_llm(_SYSTEM_MSG, question)
    except Exception as exc:  # noqa: BLE001 — a failed question must not fail the row
        print(f"  [OWNER] {platform} no answer ({exc.__class__.__name__})")
        return "", ""
    owner = str(answer.get("owner") or "").strip().lower()
    why = str(answer.get("why") or "").strip()[:120]
    if owner != TITLE and owner not in NOT_THE_TITLE | NEEDS_A_HUMAN:
        return "", ""
    print(f"  [OWNER] {platform} {cand.get('url', '')} -> {owner}: {why}")
    return owner, why


def another_subject(name: str, confirmed: List[str], platform: str,
                    cand: Dict[str, Any]) -> str:
    """Why this account belongs to someone else with the same name or handle, or ""
    when nothing shows that. It is compared with the confirmed accounts only: the client's
    category ("Internet Personality") is too broad to contradict a police officer's bio. No
    answer from the model changes nothing."""
    text = category_check.account_text(cand)
    if not confirmed or not verifier.is_configured() or not (text["display_name"] or text["bio"]):
        return ""
    accounts = "; ".join(confirmed)
    question = (f"Subject: {name}\nConfirmed accounts: {accounts}\n"
                f"Account on {platform}: @{verifier._handle_from(cand.get('url', ''))} | "
                f"name: {text['display_name'] or '-'}\nText: {text['bio'] or '-'}")
    try:
        answer = verifier._call_llm(_SUBJECT_MSG, question)
    except Exception as exc:  # noqa: BLE001 — a failed question must not fail the row
        print(f"  [SAME SUBJECT] {platform} no answer ({exc.__class__.__name__})")
        return ""
    verdict = str(answer.get("answer") or "").strip().lower()
    basis = str(answer.get("basis") or "").strip().lower()
    why = str(answer.get("why") or "").strip()[:120]
    print(f"  [SAME SUBJECT] {platform} {cand.get('url', '')} -> {verdict} ({basis}): {why}")
    if verdict != "different" or basis not in _TELLS_SUBJECTS_APART:
        return ""
    return why or "it describes someone else"
