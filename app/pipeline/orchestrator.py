"""
verification_pipeline.py  —  Talent social-profile verification orchestrator
=============================================================================

Workflow per talent (Serper-primary, Apify-backup):

    Excel row (Talent Name + optional Wikipedia URL + any extra metadata)
      1. Wikipedia/Wikidata -> rich ground-truth profile   (wikipedia_service)
      2. Serper (PRIMARY)   -> "<name> site:<domain>" search, TOP profile /
                               YouTube-channel result per platform, with snippet
      3. LLM                -> Verified / Wrong / Manual Review / Not Found
                               with confidence + reason        (verification_service)
      4. Apify (BACKUP)     -> only for platforms that came back Wrong / Not Found
                               / Manual Review. For Manual Review, if Apify returns
                               the SAME url as Serper -> Verified (cross-source
                               agreement); otherwise the Apify link is Serper-
                               searched for context and re-verified by the LLM.
                               The better of the two results is kept.
      5. results written to the row                            (excel_service schema)

Exposes the interface the FastAPI layer consumes:
    PLATFORMS, SERPER_API_KEY,
    load_talent_table_from_path, run_pipeline_for_names,
    run_pipeline_on_dataframe, save_output

Design notes:
  • Serper is the PRIMARY link source (one "site:" search per platform); Apify is
    the BACKUP, batched across ONLY the talents that had a non-Verified platform,
    so it scales to hundreds of rows without a per-row actor run.
  • Two global phases keep Apify batched: Phase A verifies every row's Serper
    links concurrently; Phase B runs one batched Apify pass for the failing
    talents, then re-verifies just their failing platforms.
  • Per-talent and per-platform failures are isolated — the run always continues.
"""

from __future__ import annotations

import os
import re
from concurrent.futures import as_completed

from app.common.concurrency import CtxThreadPoolExecutor
from app.common.names import core_name, name_words, shares_a_name, squash
from dataclasses import replace
from typing import Any, Callable, Collection, Dict, List, Optional
from urllib.parse import unquote, urlparse

import pandas as pd

from app.discovery import aggregators
from app.discovery import apify as apify_service
from app.output import excel as excel_service
from app.output import profile_metadata
from app.discovery import serper as serper_service
from app.discovery import bio_links as bio_link_service
from app.pipeline import options as search_options
from app.platforms import social_urls
from app.verification import category_check
from app.verification import owner_check
from app.verification import verifier as verification_service
from app.identity import wikipedia as wikipedia_service
from app.verification.verifier import (
    STATUS_MANUAL,
    STATUS_NOT_FOUND,
    STATUS_STOPPED,
    STATUS_VERIFIED,
    STATUS_WRONG,
    VerificationResult,
)

# Re-exported for api_server compatibility.
PLATFORMS: Dict[str, List[str]] = social_urls.PLATFORMS
SERPER_API_KEY = serper_service.SERPER_API_KEY

# A Verified platform is final; anything else (Wrong / Manual / Not Found) is
# eligible for the Apify backup pass.
_GOOD_STATUSES = {STATUS_VERIFIED}

# Ordering used to keep the better of two verification results.
_STATUS_RANK = {
    STATUS_NOT_FOUND: 0,
    STATUS_WRONG: 1,
    STATUS_MANUAL: 2,
    STATUS_VERIFIED: 3,
}

# Statuses whose confidence counts toward the overall per-talent score.
_USABLE_STATUSES = {STATUS_VERIFIED, STATUS_MANUAL}

# Platforms where the direct OG-tag page fetch actually works. TikTok and X
# return nothing, so they are skipped. Instagram is included because although it
# withholds the bio, its og:description carries follower/following/post counts
# and og:title carries the display name — which is exactly what separates a real
# account from a fan page or an empty impostor with the same name.
_OG_FETCH_PLATFORMS = {"Facebook", "YouTube", "Instagram"}

# Platforms whose client-supplied handle is trusted as-is (Verified, no re-check).
# The tester treats only the Instagram and YouTube columns of the BDR as the source
# of truth; Facebook / X / TikTok values are re-verified like any discovered link,
# so a wrong handle or fan page sitting in the input file can still be caught.
_TRUSTED_INPUT_PLATFORMS = {"Instagram", "YouTube"}

# Candidates fetched per platform from Serper. Was 1, which made namesake
# collisions invisible: the model could not weigh three same-named accounts
# because it only ever saw one of them. Env-overridable.
SERPER_CANDIDATES_PER_PLATFORM = max(
    1, int(os.environ.get("SERPER_CANDIDATES_PER_PLATFORM", "4"))
)

# Wikipedia flow: how many of Google's top-ranked results to examine per platform.
# A genuine profile almost always ranks in the first three; looking deeper mostly
# surfaces namesakes. (Serper's site-search is the "<name> site:<domain>" query.)
SERPER_WIKI_TOP_RESULTS = max(
    1, int(os.environ.get("SERPER_WIKI_TOP_RESULTS", "3"))
)

# When several live accounts all claim the same identity, prefer surfacing the
# choice to an analyst over silently picking one. Set to "0" to disable.
AMBIGUITY_GUARD = os.environ.get("AMBIGUITY_GUARD", "1").strip() not in ("0", "false", "no")

# Max concurrent per-platform verifications within a single talent row.
_MAX_PLATFORM_WORKERS = 5

# Max talent rows processed concurrently. Tune to your API plan (higher = faster
# but more requests/min → risk of rate limits). Env-overridable.
PIPELINE_ROW_WORKERS = max(1, int(os.environ.get("PIPELINE_ROW_WORKERS", "4")))

# Delegated so callers can use the pipeline as a single import.
load_talent_table_from_path = excel_service.load_talent_table_from_path
save_output = excel_service.save_output

# Reason written to any platform/row that was skipped because the operator
# stopped the run. Kept inside the existing 4 statuses (Not Found) so the export
# schema and the UI legend stay unchanged.
CANCELLED_REASON = "Run stopped by user before this platform was searched."
# Seeded on a row the pipeline has not reached yet, so a mid-run checkpoint or a
# crash-rebuilt export carries an explanation next to its "Not Checked" status rather
# than a bare blank cell. Overwritten the moment the row is actually verified.
NOT_REACHED_REASON = "Not checked — the run ended before this row was processed."


def _is_cancelled(should_cancel: Optional[Callable[[], bool]]) -> bool:
    """True when the caller has asked the run to stop. Never raises."""
    if should_cancel is None:
        return False
    try:
        return bool(should_cancel())
    except Exception:  # noqa: BLE001 — a broken callback must not abort the run
        return False


# ────────────────────────────────────────────────────────────────────────────
#  Candidate gathering
# ────────────────────────────────────────────────────────────────────────────

def _add_candidate(candidates: List[dict], seen: set, platform: str, url: str,
                   source: str, meta: Optional[dict] = None) -> None:
    """Append a validated, de-duplicated candidate to the working list.

    On a duplicate URL, merge the newcomer's evidence into the stored candidate
    (fill-only, never overwrite) so a client handle that Serper also found keeps
    that evidence instead of facing the evidence floor empty (gap #1).
    """
    if not url or social_urls.platform_from_url(url) != platform:
        return
    if not social_urls.is_valid_profile_url(url, platform):
        return
    norm = social_urls.normalize_profile_url(url, platform)
    new_meta = dict(meta or {})
    if norm in seen:
        if new_meta:
            existing = next((c for c in candidates if c["url"] == norm), None)
            if existing is not None:
                dst = existing.setdefault("meta", {})
                for key, value in new_meta.items():
                    if value in ("", None, [], {}):
                        continue
                    if dst.get(key) in ("", None, [], {}):
                        dst[key] = value
        return
    seen.add(norm)
    candidates.append({"url": norm, "source": source, "meta": new_meta})


def _serper_primary_candidate(
    talent: str, platform: str,
    options: search_options.SearchOptions = search_options.DEFAULT,
    category: str = "", subcategory: str = "",
) -> tuple[List[dict], bool]:
    """
    PRIMARY discovery: a Serper "<name> site:<platform-domain>" search, returning
    the TOP valid profile (or YouTube channel) result only — with its snippet.

    Returns ``(candidates, errored)``: ``errored`` is True when Serper itself
    failed (quota/auth/connection) so the caller can distinguish a genuine
    "no profile" from a failed search.
    """
    try:
        return serper_service.discover_by_site(
            talent, platform, top_n=SERPER_CANDIDATES_PER_PLATFORM,
            query_template=options.template,
            category=category, subcategory=subcategory,
            max_results=SERPER_WIKI_TOP_RESULTS,
        ), False
    except RuntimeError as exc:
        print(f"  [PIPELINE] Serper site-search unavailable for {platform}/{talent}: {exc}")
        return [], True


def _apify_only_candidates(
    platform: str, apify_candidates: Dict[str, List[dict]],
) -> List[dict]:
    """BACKUP source: Apify-discovered candidates for one platform (validated)."""
    candidates: List[dict] = []
    seen: set = set()
    for cand in apify_candidates.get(platform, []):
        _add_candidate(candidates, seen, platform, cand.get("url", ""),
                       cand.get("source", "apify"), cand.get("meta"))
    return candidates


# Instagram accounts found by the tool that are read with Apify, per row.
_INSTAGRAM_READ_LIMIT = 3


def _read_found_instagram(candidates: List[dict], talent: str) -> None:
    """Attach the likeliest accounts' own name, bio, privacy and category, in place."""
    unread = [c for c in candidates
              if c.get("url") and not c.get("_ig_read") and not (
                  c.get("source") == "apify" and (c.get("meta") or {}).get("bio"))]
    if talent:
        unread.sort(key=lambda c: not _name_plausible(c, talent))      # stable
    chosen = unread[:_INSTAGRAM_READ_LIMIT]
    read = apify_service.instagram_profiles([c["url"] for c in chosen]) if chosen else {}
    for cand in chosen:
        cand["_ig_read"] = True
        own = {k: v for k, v in (read.get(cand["url"]) or {}).items() if v not in ("", None)}
        if own:
            cand["meta"] = {**(cand.get("meta") or {}), **own}
            cand["meta"].pop("private_unknown", None)


def _enrich_candidates(candidates: List[dict], platform: str, talent: str = "") -> None:
    """
    Attach evidence to each candidate before verification:
      • Serper context (search the link -> title/snippet) for links that did NOT
        already come from a Serper search (i.e. Apify links)
      • fetched public profile metadata (OG tags) as a supplement (FB/YouTube)
    Both merge into candidate['meta']; already-enriched candidates are skipped.
    """
    for cand in candidates:
        if cand.get("_enriched"):
            continue
        # Serper context for links that didn't come from a Serper search (Apify).
        if cand.get("source") != "serper":
            try:
                ctx = serper_service.context_for_url(cand.get("url", ""))
            except RuntimeError as exc:
                print(f"  [PIPELINE] Serper context unavailable: {exc}")
                ctx = {}
            if ctx:
                merged = dict(ctx)
                merged.update({k: v for k, v in cand["meta"].items() if v not in ("", None)})
                cand["meta"] = merged
        cand["_enriched"] = True
    # Supplement with OG-tag profile metadata where it works — Facebook, YouTube and
    # Instagram expose OG tags (verified badge / bio / followers / private flag) to
    # the OG-scraper UA. TikTok and X return nothing, so we skip the wasted fetch.
    if platform in _OG_FETCH_PLATFORMS:
        profile_metadata.enrich_candidates(candidates, platform)
    if platform == "Instagram":
        _read_found_instagram(candidates, talent)


def _drop_missing_profiles(candidates: List[dict], platform: str) -> List[dict]:
    """
    Remove candidates the platform itself reports as non-existent.

    A guessed/stale handle can otherwise pick up plausible-looking Serper context —
    Google returns pages about the subject for a URL that was never created, or
    for a dead Facebook vanity — and get Verified. YouTube and X give a clean 404;
    Facebook (which 200s for everything) is judged by its OpenGraph liveness. Each
    check is conservative, so only a candidate we are certain is dead is dropped;
    all other platforms pass through untouched.

    A client-supplied Facebook page is kept: the check misses some live pages.
    """
    kept: List[dict] = []
    for cand in candidates:
        url = cand.get("url", "")
        if profile_metadata.profile_is_missing(url, platform):
            if platform == "Facebook" and cand.get("source") == "input":
                print(f"  [DEAD] Facebook page could not be confirmed, client link kept: {url}")
                kept.append(cand)
                continue
            print(f"  [DEAD] {platform} candidate does not exist — dropped: {url}")
            continue
        kept.append(cand)
    return kept


# Flag set on a kept private Instagram candidate so a verdict that chooses it is
# routed to Manual Review rather than auto-Verified.
_PRIVATE_REVIEW_FLAG = "_private_needs_review"


def _filter_private_instagram(candidates: List[dict], platform: str) -> List[dict]:
    """
    Instagram only. Discard a DISCOVERED private account (usually a namesake); keep
    but flag for Manual Review a private account that is verified or client-supplied.
    A blocked fetch leaves no ``private`` flag, so the account is kept (conservative).
    """
    if platform != "Instagram":
        return candidates
    kept: List[dict] = []
    for cand in candidates:
        meta = cand.get("meta") or {}
        if meta.get("private"):
            if meta.get("verified") or cand.get("source") == "input":
                cand[_PRIVATE_REVIEW_FLAG] = True
                kept.append(cand)
            else:
                print(f"  [PRIVATE] Instagram discovered private account — dropped: {cand.get('url','')}")
                continue
        else:
            kept.append(cand)
    return kept


def _route_private_to_manual(result: VerificationResult,
                             candidates: List[dict]) -> VerificationResult:
    """
    Downgrade a verdict to Manual Review when the chosen Instagram candidate is a
    kept private account (verified or client-supplied). A 'wrong' verdict stands.
    """
    if not result.best_candidate or result.status == STATUS_WRONG:
        return result
    chosen = next((c for c in candidates if c.get("url") == result.best_candidate), None)
    if chosen and chosen.get(_PRIVATE_REVIEW_FLAG):
        result.status = STATUS_MANUAL
        result.held = True            # deliberate hold — never re-promote in corroboration
        result.confidence = min(result.confidence or 60, 60)
        if "private" not in (result.reason or "").lower():
            result.reason = ("The account is private, so its content can't be confirmed "
                             "or tracked — manual review needed. " + (result.reason or "")).strip()
    return result


# Display preference for a YouTube URL: a readable @handle beats a legacy
# /user//c name, which beats a bare /channel/UC... id. De-dupe keys on the channel
# id but OUTPUTS the most human-friendly form, so the result matches handle-style
# references and reads cleanly (a /channel/UC... is only used when nothing else exists).
def _yt_display_rank(url: str) -> int:
    s = (url or "").lower()
    if "youtube.com/@" in s:
        return 0
    if "/user/" in s or "/c/" in s:
        return 1
    if "/channel/" in s:
        return 2
    return 3


def _collapse_youtube_duplicates(candidates: List[dict]) -> List[dict]:
    """
    Merge YouTube candidates with the SAME channel id (UC...) so two URL forms of one
    channel (``/@handle`` and ``/channel/UC...``) don't compete as separate accounts.
    The kept candidate keeps the first one's discovery source and the union of their
    evidence, but its URL is the most human-friendly form among them (``/@handle``
    preferred; a ``/channel/UC...`` only when no handle form was found). Candidates
    with no resolved channel id pass through unchanged.
    """
    order: List[tuple] = []          # ("solo", cand) | ("group", cid)
    groups: Dict[str, List[dict]] = {}
    for cand in candidates:
        cid = (cand.get("meta") or {}).get("channel_id")
        if not cid:
            order.append(("solo", cand))
            continue
        if cid not in groups:
            groups[cid] = []
            order.append(("group", cid))
        groups[cid].append(cand)

    out: List[dict] = []
    for kind, ref in order:
        if kind == "solo":
            out.append(ref)
            continue
        grp = groups[ref]
        base = dict(grp[0])                       # first candidate: keep its source/priority
        base["meta"] = dict(grp[0].get("meta") or {})
        for cand in grp[1:]:
            for k, v in (cand.get("meta") or {}).items():
                if v not in ("", None):
                    base["meta"].setdefault(k, v)
        urls = [c.get("url", "") for c in grp if c.get("url")]
        best = min(urls, key=_yt_display_rank) if urls else ""
        if _yt_display_rank(best) >= 2:           # only a bare /channel/ form available
            best = social_urls.profile_url_from_handle(ref, "YouTube") or best
        base["url"] = best
        if len(grp) > 1:
            print(f"  [YT-DEDUPE] channel {ref}: {len(grp)} forms -> {best}")
        out.append(base)
    return out


def _missing_reason(platform: str) -> str:
    if platform == "Facebook":
        return "Facebook shows no such page for the candidate link(s)."
    if platform == "Instagram":
        return "Instagram reports that the candidate profile(s) do not exist."
    return "Candidate profile(s) returned HTTP 404 — the handle does not exist."


def _chosen_candidate(result: VerificationResult, candidates: List[dict]) -> Optional[dict]:
    if not result.best_candidate:
        return None
    return next((c for c in candidates if c.get("url") == result.best_candidate), None)


def _hold_for_human(result: VerificationResult, why: str, confidence: int) -> VerificationResult:
    """Manual Review that cross-platform corroboration must not undo."""
    result.status = STATUS_MANUAL
    result.held = True
    result.confidence = min(result.confidence or confidence, confidence)
    result.reason = f"{why} {result.reason or ''}".strip()
    return result


def _hold_unread_instagram(result: VerificationResult, candidates: List[dict],
                           platform: str) -> VerificationResult:
    """An unopened Instagram page may be private, so a found account is not Verified on it."""
    if platform != "Instagram" or result.status != STATUS_VERIFIED:
        return result
    chosen = _chosen_candidate(result, candidates)
    if (chosen and chosen.get("source") != "input"
            and (chosen.get("meta") or {}).get("private_unknown")):
        return _hold_for_human(result, "Private status could not be checked.", 70)
    return result


def _hold_unconfirmed_client_page(result: VerificationResult, candidates: List[dict],
                                  platform: str) -> VerificationResult:
    """Keep the client's Facebook page that could not be confirmed, for a human to check."""
    if platform != "Facebook" or result.status == STATUS_WRONG:
        return result
    chosen = _chosen_candidate(result, candidates)
    if (chosen and chosen.get("source") == "input"
            and profile_metadata.profile_is_missing(chosen["url"], platform)):
        return _hold_for_human(
            result, "The Facebook page supplied by the client could not be confirmed.", 50)
    return result


def _clear_own_wrong_link(result: VerificationResult,
                          candidates: List[dict]) -> VerificationResult:
    """Report a link the tool itself found and judged Wrong as Not Found."""
    if result.status != STATUS_WRONG or not result.best_candidate:
        return result
    chosen = _chosen_candidate(result, candidates) or {}
    if chosen.get("source") == "input" or (chosen.get("meta") or {}).get("supplied_in_client_record"):
        return result
    result.reason = (f"Only an unrelated profile was found ({result.best_candidate}): "
                     + (result.reason or "")).strip()
    result.status = STATUS_NOT_FOUND
    result.best_candidate = ""
    result.source = ""
    return result


def _verify(platform: str, wiki_meta: wikipedia_service.WikiMetadata,
            candidates: List[dict],
            options: search_options.SearchOptions = search_options.DEFAULT,
            ) -> VerificationResult:
    if not candidates:
        return VerificationResult(platform=platform, status=STATUS_NOT_FOUND,
                                  reason="No candidate links to verify.")
    candidates = _drop_missing_profiles(candidates, platform)
    if not candidates:
        return VerificationResult(
            platform=platform, status=STATUS_NOT_FOUND,
            reason=_missing_reason(platform),
        )
    _enrich_candidates(candidates, platform)
    candidates = _filter_private_instagram(candidates, platform)
    if not candidates:
        return VerificationResult(
            platform=platform, status=STATUS_NOT_FOUND,
            reason=("The only Instagram profile(s) found are private accounts, which "
                    "cannot be tracked — discarded."),
        )
    if platform == "YouTube":
        candidates = _collapse_youtube_duplicates(candidates)
    result = verification_service.verify_platform(
        platform, wiki_meta.to_prompt_dict(), candidates,
        is_person=wiki_meta.is_person, thin_gate=options.thin_gate,
    )
    result = _guard_ambiguous_identity(
        result, candidates, wiki_meta.name or wiki_meta.talent, platform
    )
    result = _guard_subentity(
        result, candidates, wiki_meta.name or wiki_meta.talent, platform
    )
    result = _route_private_to_manual(result, candidates)
    # Label where the chosen link came from, for the "<Platform> Source" column.
    _label_verify_source(result, candidates)
    result = _clear_own_wrong_link(result, candidates)
    result = _hold_unread_instagram(result, candidates, platform)
    result = _hold_unconfirmed_client_page(result, candidates, platform)
    return _check_owner(
        result, candidates, platform, wiki_meta.name or wiki_meta.talent,
        wiki_meta.input_metadata,
        lambda rest: _verify(platform, wiki_meta, rest, options))


def _check_owner(result: VerificationResult, candidates: List[dict], platform: str,
                 name: str, record: Optional[Dict[str, str]],
                 decide_again: Callable[[List[dict]], VerificationResult],
                 ) -> VerificationResult:
    """Films, shows and games: a found link must be run by the title itself."""
    if (result.status not in (STATUS_VERIFIED, STATUS_MANUAL)
            or not owner_check.applies(_row_taxonomy(record)[0])):
        return result
    chosen = _chosen_candidate(result, candidates)
    if chosen is None or category_check.is_vouched_for(chosen):
        return result
    owner, why = owner_check.who_runs(name, record or {}, platform, chosen)
    if owner in owner_check.NOT_THE_TITLE:
        rest = [c for c in candidates if c is not chosen]
        again = decide_again(rest) if rest else None
        if again is not None and again.best_candidate:
            return again
        return VerificationResult(
            platform=platform, status=STATUS_NOT_FOUND,
            reason=(f"The account found is not the title's own ({why}): "
                    f"{result.best_candidate}"))
    if owner in owner_check.NEEDS_A_HUMAN and (
            result.status == STATUS_VERIFIED or owner != "unclear"):
        return _hold_for_human(
            result, f"The account may not be the title's own ({owner}: {why}).", 70)
    return result


# Candidate ``source`` tag (set at discovery) -> human-readable Source label.
_VERIFY_SOURCE_LABELS = {
    "input": "Input file + LLM",
    "wikidata": "Wikidata + LLM",
    "official_website": "Official website + LLM",
    "serper": "Serper + LLM",
    "apify": "Apify + LLM",
    "handle_fanout": "Input handle reused + LLM",
    "bio": "Bio link + LLM",
}


def _label_verify_source(result: VerificationResult, candidates: List[dict]) -> None:
    """Set ``result.source`` from the discovery origin of the chosen candidate."""
    if not result.best_candidate:
        return
    for cand in candidates:
        if cand.get("url") == result.best_candidate:
            tag = cand.get("source", "")
            result.source = _VERIFY_SOURCE_LABELS.get(tag, "Serper + LLM")
            return
    result.source = "Serper + LLM"


def _score(result: VerificationResult) -> tuple:
    return (_STATUS_RANK.get(result.status, 0), result.confidence)


def _name_tokens(text: str) -> set:
    return {t for t in name_words(text) if len(t) > 1}


def _claims_identity(cand: dict, talent: str) -> bool:
    """
    True when a candidate's own displayed identity carries the full talent name.

    Reads the display name / page title, NOT the handle — a handle can be any
    string, but an account presenting itself as "Toby Kebbell" is competing for
    the same identity regardless of how its URL is spelled.
    """
    meta = cand.get("meta") or {}
    shown = " ".join(str(meta.get(k, "")) for k in
                     ("display_name", "serper_title", "title", "knowledge_graph"))
    wanted = _name_tokens(talent)
    return bool(wanted) and wanted.issubset(_name_tokens(shown))


def _describe(cand: dict) -> str:
    """One-line candidate summary for the analyst-facing Reason column."""
    meta = cand.get("meta") or {}
    bits = [str(meta[k]) for k in ("followers", "subscribers") if meta.get(k)]
    if meta.get("posts"):
        bits.append(f"{meta['posts']} posts")
    stats = f" ({', '.join(bits)})" if bits else ""
    return f"{cand.get('url', '')}{stats}"


def _guard_ambiguous_identity(
    result: VerificationResult, candidates: List[dict], talent: str, platform: str,
) -> VerificationResult:
    """
    Refuse to silently pick between several live accounts of the same name.

    Namesakes, fan pages and impostors are the dominant precision failure here:
    "Toby Kebbell" has three live Instagram accounts all displaying that exact
    name. Picking one and stamping it Verified hides a judgement an analyst
    should make, so when two or more candidates claim the identity we downgrade
    to Manual Review and list every contender WITH its follower counts — which
    is usually enough for a human to decide in seconds.
    """
    if not AMBIGUITY_GUARD or result.status != STATUS_VERIFIED or not result.best_candidate:
        return result
    rivals = [c for c in candidates
              if c.get("url") != result.best_candidate and _claims_identity(c, talent)]
    if not rivals:
        return result
    chosen = next((c for c in candidates if c.get("url") == result.best_candidate), None)
    options = " | ".join(_describe(c) for c in ([chosen] if chosen else []) + rivals)
    print(f"  [AMBIGUOUS] {platform} | {talent}: {len(rivals) + 1} accounts claim this "
          f"identity — routed to manual review")
    return VerificationResult(
        platform=platform,
        best_candidate=result.best_candidate,
        status=STATUS_MANUAL,
        confidence=min(result.confidence, 75),
        reason=(f"{len(rivals) + 1} live accounts present themselves as '{talent}' on "
                f"{platform}; picking one automatically risks a fan page or namesake. "
                f"Candidates: {options}. Model's preference: {result.best_candidate}. "
                + (result.reason or "")).strip(),
        evidence=result.evidence,
        rejected=result.rejected,
        decision=result.decision,
    )


# ── Sub-entity (campus / branch) guard — gap #4 ──────────────────────────────
# Stops a campus ("Rutgers University (Camden)", "... - SUNY") from resolving to
# its parent/system account: on a VERIFIED result it re-points to the account that
# carries the campus signal, else routes to Manual. Educational, separator-style
# names only; concatenated sub-brands ("NYU Tisch") are out of scope for v1.

# A trailing "- SUNY" marks a sub-unit of a system; an unknown tag like "- DAR" does not.
_UNIVERSITY_SYSTEMS = frozenset({"suny", "cuny", "csu", "cu"})

# The guard engages only for names containing one of these institution words.
_INSTITUTION_WORDS = frozenset({
    "university", "college", "institute", "school", "academy",
    "polytechnic", "seminary", "conservatory",
})
# Wikipedia disambiguation parentheticals describe WHAT a thing is (a film, a band),
# not a campus/branch — so "Old School (film)" must not read "(film)" as a campus
# qualifier (the institution word "school" would otherwise open the gate).
_DISAMBIG_PARENS = frozenset({
    "film", "movie", "tv", "television", "series", "miniseries", "sitcom",
    "album", "song", "single", "ep", "mixtape", "soundtrack", "band", "group",
    "duo", "musician", "singer", "rapper", "dj", "producer", "novel", "book",
    "comics", "character", "video", "game", "franchise", "company", "brand", "podcast",
})

# Generic tokens dropped when reducing a campus name to its distinctive part.
_ORG_GENERIC_TOKENS = frozenset({"university", "college", "of", "the", "at", "and"})


def _sig_tokens(text: str) -> set:
    """Lower-cased, accent-free alphanumeric tokens of length > 1."""
    return {t for t in name_words(text) if len(t) > 1}


def _subentity_identity(talent: str) -> "tuple[set, str]":
    """
    ``(qualifier_tokens, full_acronym)`` for an educational campus/branch, else
    ``(set(), "")``. Qualifier source by priority: parentheses, an EN/EM-dash tail
    (the Wikidata campus form, ``Rutgers University–Camden``), comma, the word ``at``,
    or — with a known hyphen system suffix (``- SUNY``) — the base's own tokens; an
    unknown trailing hyphen tag (``- DAR``) is dropped. Acronym is the campus initialism
    (``ucla``/``sbu``) a handle may match instead of the tokens.
    """
    name = (talent or "").strip()
    if not (set(re.findall(r"[a-z0-9]+", name.lower())) & _INSTITUTION_WORDS):
        return set(), ""

    paren = re.search(r"\(([^)]+)\)", name)
    qualifier = _sig_tokens(paren.group(1)) if paren else set()
    # A disambiguation tag ('(film)', '(TV series)') is not a campus qualifier.
    if qualifier and qualifier <= _DISAMBIG_PARENS:
        qualifier = set()
    base = re.sub(r"\([^)]*\)", " ", name)

    # Trailing campus/branch suffix. Wikidata writes a campus with an EN/EM-dash
    # ("Rutgers University–Camden") and the tail there IS the campus (this is the form
    # the guard sees on a Wikipedia row, via wiki_meta.name). A client row instead uses
    # a hyphen before a known system ("- SUNY" -> keep the base's tokens) or a dataset
    # tag ("- DAR" -> drop).
    suffix_is_system = False
    tail_m = re.search(r"([-–—])\s*([A-Za-z0-9&.][A-Za-z0-9&. ]*?)\s*$", base)
    if tail_m:
        sep, tail_raw = tail_m.group(1), tail_m.group(2)
        base = base[:tail_m.start()]
        if sep in "–—":
            if not qualifier:
                qualifier = {t for t in _sig_tokens(tail_raw)
                             if t not in _ORG_GENERIC_TOKENS}
        else:
            suffix_is_system = re.sub(r"[^a-z0-9]", "", tail_raw.lower()) in _UNIVERSITY_SYSTEMS

    if not qualifier and "," in base:
        qualifier = _sig_tokens(base.split(",", 1)[1])
    if not qualifier:
        at_m = re.search(r"\bat\b", base.lower())
        if at_m:
            qualifier = {t for t in _sig_tokens(base[at_m.end():])
                         if t not in _ORG_GENERIC_TOKENS}
    if not qualifier and suffix_is_system:
        qualifier = {t for t in _sig_tokens(base) if t not in _ORG_GENERIC_TOKENS}

    if not qualifier:
        return set(), ""

    # Full acronym: initials of the whole campus name, keeping parenthetical content
    # and an en-dash campus ("Rutgers University–Camden" -> "ruc") but dropping a
    # trailing HYPHEN system/tag suffix ("... Santa Barbara - DAR" -> "ucsb").
    clean = re.sub(r"[()]", " ", name)
    clean = re.sub(r"-\s*[A-Za-z0-9&.]+\s*$", " ", clean)
    acro_tokens = [t for t in re.findall(r"[a-z0-9]+", clean.lower())
                   if t not in {"of", "the", "at", "and"}]
    acronym = "".join(t[0] for t in acro_tokens if t)
    return qualifier, acronym


def _guard_subentity(
    result: VerificationResult, candidates: List[dict], talent: str, platform: str,
) -> VerificationResult:
    """
    Keep an educational sub-entity from resolving to its parent/system/sibling.

    No-op unless VERIFIED and ``talent`` names a campus. The chosen account must
    carry the campus signal (qualifier token in handle/display name, or the campus
    acronym); if it doesn't, the cell is downgraded to Manual Review (a candidate
    that does carry the signal is named in the reason as a lead). It only ever
    downgrades — never re-points to a VERIFIED the LLM didn't choose.
    """
    if result.status != STATUS_VERIFIED or not result.best_candidate:
        return result
    qualifier, acronym = _subentity_identity(talent)
    if not qualifier:
        return result

    def _evidence(cand: dict) -> str:
        meta = cand.get("meta") or {}
        handle = re.sub(r"[^a-z0-9]", "", _handle_from_url(cand.get("url", "")).lower())
        handles = {handle} if handle else set()
        shown = _name_tokens(" ".join(str(meta.get(k, "")) for k in
                             ("display_name", "serper_title", "title", "knowledge_graph")))
        # Substring match on the handle only for distinctive (>= 5-char) tokens, so a
        # short qualifier ('los', 'park') can't match a coincidental substring
        # ('sparkle'); short tokens still count as a whole token in the shown name.
        handle_hit = any(q in h for h in handles for q in qualifier if len(q) >= 5)
        if (qualifier & shown) or handle_hit:
            return "explicit"
        if acronym and len(acronym) >= 3 and any(h == acronym for h in handles):
            return "acronym"
        return ""

    chosen = next((c for c in candidates if c.get("url") == result.best_candidate), None)
    if chosen is not None and _evidence(chosen):
        return result

    qdesc = " ".join(sorted(qualifier))

    def _rank(cand: dict) -> tuple:
        order = {"explicit": 0, "acronym": 1}
        indep = 0 if cand.get("source") not in ("input", "handle_fanout") else 1
        return (order.get(_evidence(cand), 9), indep)

    # A guard only ever DOWNGRADES. It must not re-point to a candidate the LLM did
    # not choose and mark it Verified — that would skip the evidence floor, the fan/
    # parody override and the ambiguity guard, and could bless a namesake/parody that
    # merely carries the campus token (e.g. "rutgerscamdenparody"). If another
    # candidate does carry the campus signal, name it in the reason so the analyst can
    # check it, but the cell goes to Manual Review, not Verified.
    better = sorted((c for c in candidates if _evidence(c)), key=_rank)
    hint = (f" A candidate that matches the campus was found ({better[0].get('url')}) — "
            f"confirm it." if better else "")
    print(f"  [SUB-ENTITY] {platform} | {talent}: chosen account presents as the parent/"
          f"system, not the '{qdesc}' campus -> manual review")
    return replace(
        result, status=STATUS_MANUAL, held=True, confidence=min(result.confidence, 70),
        decision="manual_review",
        reason=(f"Subject is the '{qdesc}' campus/branch, but the chosen account presents "
                f"as the parent or system — confirm it is the specific campus, not the "
                f"parent.{hint} " + (result.reason or "")).strip(),
    )


# ────────────────────────────────────────────────────────────────────────────
#  Per-platform resolution: Serper primary (Phase 1) + Apify backup (Phase 2)
# ────────────────────────────────────────────────────────────────────────────

# Minimum handle length before we will reuse it on another platform. Short
# slugs ("nba", "abc") collide with unrelated accounts far too often.
_MIN_FANOUT_SLUG_LEN = 5


def _fanout_slugs(input_handles: Dict[str, str]) -> List[str]:
    """
    Distinct handle slugs taken from the client's own recorded profiles.

    Actors and brands overwhelmingly reuse one handle across platforms, so a
    handle the client already has on file for Instagram is a strong direct
    candidate for X / TikTok / YouTube — no search required.
    """
    slugs: List[str] = []
    for platform, url in (input_handles or {}).items():
        slug = social_urls.handle_from_url(url, platform)
        if len(slug) >= _MIN_FANOUT_SLUG_LEN and slug.lower() not in [s.lower() for s in slugs]:
            slugs.append(slug)
    return slugs


# A handle short enough to collide by chance ("uno", "ampm") proves nothing;
# a distinctive one ("mettya_bizin") is very unlikely to be two different people.
_MIN_ANCHOR_HANDLE_LEN = max(4, int(os.environ.get("MIN_ANCHOR_HANDLE_LEN", "6")))


def _tag_anchor_handle_matches(candidates: List[dict], fanout_slugs: List[str],
                               options: search_options.SearchOptions) -> None:
    """
    Flag candidates that reuse a handle the client already confirmed elsewhere.

    Musicians register one handle across every platform, so given a
    client-supplied ``instagram.com/mettya_bizin``, a Facebook page at
    ``/mettya_bizin`` is corroboration rather than coincidence. Without this,
    X and TikTok — which expose almost no metadata to an anonymous fetch — can
    never clear the evidence gate and every such cell lands in Manual Review,
    which is exactly what happened on the first non-Wikipedia run.

    Custom mode only, and it only ever ADDS evidence: the LLM still adjudicates
    and every authenticity guard still applies, so a squatter reusing a handle
    gets caught by the same checks as before.
    """
    if not options.is_custom or not fanout_slugs:
        return
    anchors = {s.lower() for s in fanout_slugs if len(s) >= _MIN_ANCHOR_HANDLE_LEN}
    if not anchors:
        return
    for cand in candidates:
        handle = _handle_from_url(cand.get("url", ""))
        if handle and handle.lower() in anchors:
            cand.setdefault("meta", {})["anchor_handle_match"] = handle


def _same_profile(a: str, b: str, platform: str) -> bool:
    """Same account, regardless of scheme, www, or a trailing slash."""
    ha = social_urls.handle_from_url(a, platform).lstrip("@").lower()
    hb = social_urls.handle_from_url(b, platform).lstrip("@").lower()
    return bool(ha) and ha == hb


def _tag_backlinks(candidates: List[dict], input_handles: Dict[str, str],
                   options: search_options.SearchOptions) -> None:
    """
    Flag candidates that link BACK to a profile the client supplied.

    The client's Instagram handle is the one fact about this subject that no
    search engine could have guessed. A YouTube channel whose page independently
    lists that exact handle is corroborating itself against OUR ground truth, not
    merely against its own claims — the strongest signal available on a subject
    with no Wikipedia page.

    It is evidence, not a verdict. A tribute channel can also link the artist's
    real Instagram, which is exactly the "about them, not them" trap that caused
    the earlier false positives, so the LLM and every authenticity guard still
    run. What changes is that the candidate now clears the evidence gate.

    Runs in every mode (gap #1): a back-link to the client's own profile is
    independent evidence. ``options`` kept for signature stability.
    """
    if not input_handles:
        return
    for cand in candidates:
        published = (cand.get("meta") or {}).get("profile_links") or {}
        if not isinstance(published, dict):
            continue
        for platform, client_url in input_handles.items():
            listed = published.get(platform)
            if not listed or not client_url:
                continue
            # Compare handles, not URLs: normalize_profile_url canonicalises the
            # host only for X, so "http://instagram.com/x/" and
            # "https://www.instagram.com/x" are different strings for the same
            # account and a real back-link would be missed.
            if _same_profile(listed, client_url, platform):
                cand["meta"]["backlink_to_client_profile"] = client_url
                print(f"  [BACKLINK] {cand.get('url','')[:56]}… links back to "
                      f"the client's {platform} — treating as strong evidence.")
                break


def _adopt_backlink_discoveries(
    talent: str,
    results: Dict[str, VerificationResult],
    input_handles: Dict[str, str],
    decisions: Optional[Dict[str, Dict[str, str]]],
    options: search_options.SearchOptions,
) -> Dict[str, VerificationResult]:
    """
    Once a back-linked candidate is CONFIRMED, adopt the rest of its bio links.

    The chain is: the client gave us Instagram → a YouTube channel published that
    exact Instagram → the LLM and the guards agreed the channel is genuine →
    therefore the other platforms that same channel lists are first-party too.
    Each step is checked; only the last one is inherited.

    Fills empty cells only. A platform the pipeline already Verified, a cell held for a
    human and a platform where the client gave another link keep their own result, so
    this can add coverage but never overwrite a finding.
    """
    if not options.is_custom:
        return results

    rejected = {u for u in ((decisions or {}).get("rejected") or {}).values() if u}
    out = dict(results)

    for platform, result in results.items():
        if result.status != STATUS_VERIFIED or not result.best_candidate:
            continue
        meta = getattr(result, "source_meta", None) or {}
        if not meta.get("backlink_to_client_profile"):
            continue
        for other, url in (meta.get("profile_links") or {}).items():
            if other == platform or other not in PLATFORMS:
                continue
            if out.get(other) and out[other].status in _GOOD_STATUSES:
                continue          # never overwrite a finding we already trust
            if out.get(other) and out[other].held and out[other].best_candidate:
                continue          # a human was asked to look at this one
            if _conflicts_with_client_link(other, url, input_handles or {}):
                continue
            if url in rejected:
                continue          # an analyst's rejection outranks the bio
            out[other] = VerificationResult(
                platform=other, best_candidate=url, status=STATUS_VERIFIED,
                confidence=95,
                source=f"Bio backlink (via {platform})",
                reason=(f"Published by {result.best_candidate}, which was confirmed "
                        f"for this subject and links back to the client-supplied "
                        f"profile — so its other listed links are first-party."),
                evidence=[f"{result.best_candidate} publishes {url}"],
                decision="verified",
            )
            print(f"  [BACKLINK] '{talent}' {other} adopted from the confirmed "
                  f"{platform} profile: {url}")
    return out


def _analyst_result(platform: str, url: str) -> VerificationResult:
    """A decision a human already made. Outranks anything the pipeline can infer."""
    return VerificationResult(
        platform=platform, best_candidate=url, status=STATUS_VERIFIED, confidence=100,
        source="Analyst (saved decision)",
        reason="Confirmed by an analyst in a previous run (verified_url).",
        decision="verified",
    )


def _resolve_platform_serper(
    talent: str,
    platform: str,
    wiki_meta: wikipedia_service.WikiMetadata,
    known_url: str = "",
    fanout_slugs: Optional[List[str]] = None,
    decisions: Optional[Dict[str, Dict[str, str]]] = None,
    options: search_options.SearchOptions = search_options.DEFAULT,
    category: str = "",
    subcategory: str = "",
    input_handles_for_backlink: Optional[Dict[str, str]] = None,
) -> VerificationResult:
    """
    Phase 1 — assemble candidates for one platform and verify them together.

    Candidate order (all are judged by the LLM; none is auto-accepted):
      1. the profile the CLIENT already has on file for this platform
      2. the profile Wikidata DECLARES for this platform (P2003/P2397/… — plus
         any link scraped from the official website; the authoritative sources,
         without which a YouTube channel Wikidata names outright could never be
         picked, since "<name> site:youtube.com" mostly returns videos)
      3. the top Serper "<name> site:<domain>" result
    We do NOT synthesise a candidate by reusing a handle from another platform:
    manufacturing an unverified URL yields confident wrong links for individuals.
    Nothing found across 1-3 ⇒ Not Found, not a guess.
    """
    decisions = decisions or {}
    # A human already ruled on this cell — return it and spend nothing. This is
    # the whole point of persisting decisions: one analyst's work makes every
    # later run of the same talent cheaper AND more accurate.
    confirmed = (decisions.get("verified") or {}).get(platform)
    if confirmed:
        print(f"  [DECISION] {platform} | {talent} -> served from verified_url (no API spend)")
        return _analyst_result(platform, confirmed)

    # A human rejected these — never surface them again, on any run.
    rejected = {u for u in [(decisions.get("rejected") or {}).get(platform)] if u}

    serper_candidates, errored = _serper_primary_candidate(
        talent, platform, options, category, subcategory)

    candidates: List[dict] = []
    seen: set = set()
    if known_url:
        _add_candidate(candidates, seen, platform, known_url, "input",
                       {"supplied_in_client_record": True})
    # The profile Wikidata declares for this platform (P2003/P2397/P2002/…), added
    # as a candidate (validated, not trusted) so the LLM can choose it.
    wikidata_url = (getattr(wiki_meta, "social_links", None) or {}).get(platform, "")
    if wikidata_url:
        _add_candidate(candidates, seen, platform, wikidata_url, "wikidata",
                       {"declared_by_wikidata": True})
    # First-party fallback: a DIFFERENT handle the official website listed, so if the
    # Wikidata one is dead/wrong (dropped by the existence check) the site's can win.
    website_url = (getattr(wiki_meta, "website_social_links", None) or {}).get(platform, "")
    if website_url:
        _add_candidate(candidates, seen, platform, website_url, "official_website",
                       {"declared_by_official_website": True})
    if platform in getattr(wiki_meta, "on_official_website", ()):
        website_url = wikidata_url
    for cand in candidates:
        cand["on_official_website"] = bool(website_url) and _same_profile(
            cand["url"], website_url, platform)
    for cand in serper_candidates:
        _add_candidate(candidates, seen, platform, cand.get("url", ""),
                       cand.get("source", "serper"), cand.get("meta"))

    # We do NOT synthesise a candidate by reusing a handle from another platform —
    # a manufactured URL the pipeline never found becomes a confident wrong link.
    # ``fanout_slugs`` is still used below as EVIDENCE to corroborate a real hit.

    # Drop anything an analyst has already rejected, comparing on the normalised
    # URL so a trailing slash or scheme difference can't smuggle it back in.
    if rejected:
        norm_rejected = {social_urls.normalize_profile_url(u, platform).lower() for u in rejected}
        before = len(candidates)
        candidates = [c for c in candidates
                      if social_urls.normalize_profile_url(c["url"], platform).lower()
                      not in norm_rejected]
        if len(candidates) < before:
            print(f"  [DECISION] {platform} | {talent} -> dropped "
                  f"{before - len(candidates)} previously rejected candidate(s)")

    if not candidates:
        reason = (
            "Serper search errored (connection/rate limit) — result unconfirmed, "
            "not a definite absence; Apify backup will be tried."
            if errored else "No profile found via Serper search."
        )
        return VerificationResult(platform=platform, status=STATUS_NOT_FOUND, reason=reason)

    _tag_anchor_handle_matches(candidates, fanout_slugs or [], options)
    # Enrich BEFORE back-link tagging: _tag_backlinks reads meta['profile_links'],
    # which enrichment populates. (_verify re-enriches, but skips already-enriched
    # candidates, so this is one fetch, not two.)
    _enrich_candidates(candidates, platform)
    _tag_backlinks(candidates, input_handles_for_backlink or {}, options)
    result = _verify(platform, wiki_meta, candidates, options)
    # Lever #1: the client's OWN handle is their declared source of truth — do not
    # let a different (official/campaign) account override it when the supplied
    # handle itself checks out. Re-verified platforms (FB/X/TikTok) only.
    return _prefer_supplied_handle(result, platform, known_url, candidates,
                                   wiki_meta, options)


def _prefer_supplied_handle(
    result: VerificationResult, platform: str, known_url: str,
    candidates: List[dict], wiki_meta: wikipedia_service.WikiMetadata,
    options: search_options.SearchOptions,
) -> VerificationResult:
    """
    Keep the client's SUPPLIED handle over a DIFFERENT discovered one — but only
    when the supplied handle itself verifies (live + name-match, judged by the same
    ``_verify`` guards and the evidence it already carries). The input file's handle
    is the client's declared truth, so a different-but-also-valid 'official' account
    must not silently replace it. When the supplied handle cannot be confirmed
    (dead / wrong / a different person), the discovered result stands — a stale or
    wrong supplied handle is never forced through, so this can only move a cell
    toward the client's own answer, never away from a confirmed one.

    Scope: the RE-VERIFIED platforms only (Facebook / X / TikTok). Instagram and
    YouTube are confirmed as trusted anchors in Phase 0 and are untouched here.
    """
    if platform in _TRUSTED_INPUT_PLATFORMS or not known_url:
        return result
    supplied = social_urls.normalize_profile_url(known_url, platform).lower()
    chosen = social_urls.normalize_profile_url(result.best_candidate or "", platform).lower()
    if chosen == supplied:
        return result          # verification already landed on the client's handle
    input_cand = next(
        (c for c in candidates
         if social_urls.normalize_profile_url(c.get("url", ""), platform).lower() == supplied),
        None,
    )
    if input_cand is None:
        return result          # supplied handle isn't a live candidate (dropped/rejected)
    # Judge the supplied handle ALONE, with the evidence it already carries.
    verdict = _verify(platform, wiki_meta, [input_cand], options)
    if verdict.status != STATUS_VERIFIED:
        return result          # supplied handle not confirmable -> keep discovery's pick
    # That _verify saw only the single supplied candidate, so _guard_ambiguous_identity
    # could not fire (it needs rivals). Re-run it against the FULL candidate list: if
    # several live accounts claim this identity, the client's handle must stay Manual,
    # not be promoted past the ambiguity the row was flagged for.
    verdict = _guard_ambiguous_identity(
        verdict, candidates, wiki_meta.name or wiki_meta.talent, platform)
    if verdict.status != STATUS_VERIFIED:
        return result          # ambiguous among live rivals -> keep discovery's pick
    print(f"  [INPUT-PREFERRED] {platform} | {wiki_meta.name or ''} -> kept client handle "
          f"'{known_url}' over discovered '{result.best_candidate}'")
    return VerificationResult(
        platform=platform, best_candidate=verdict.best_candidate or known_url,
        status=STATUS_VERIFIED, confidence=verdict.confidence or 90,
        decision="verified", source="Input file (client handle kept)",
        reason=("The client supplied this handle and it verifies as the talent, so it "
                "is kept over a different discovered account."),
    )


def _is_the_clients_link(result: VerificationResult) -> bool:
    return bool(result.best_candidate) and (result.source or "").startswith("Input file")


def _needs_apify_backup(result: VerificationResult) -> bool:
    return (result.status not in _GOOD_STATUSES
            and not (result.held and result.best_candidate))


def _apify_backup_platform(
    talent: str,
    platform: str,
    wiki_meta: wikipedia_service.WikiMetadata,
    phase1: VerificationResult,
    apify_candidates: Dict[str, List[dict]],
    options: search_options.SearchOptions = search_options.DEFAULT,
) -> VerificationResult:
    """
    Phase 2 (BACKUP) — runs only when Serper's result was NOT Verified.

    Verifies the Apify candidate(s) via the same sub-pipeline (Serper-search the
    link for its snippet -> hand it to the LLM against the ground truth) and keeps
    whichever of {Serper result, Apify result} scores higher. Every verdict is the
    LLM's — no result is hardcoded (a candidate is never auto-Verified just because
    Serper and Apify happened to return the same link; the LLM still decides).
    """
    apify_cands = _apify_only_candidates(platform, apify_candidates)
    if not apify_cands:
        return phase1  # no Apify link to fall back on — keep Serper's result

    # Cross-source agreement is EVIDENCE, not a verdict: if Apify independently
    # returned the SAME link Serper already surfaced, flag it so the LLM can weigh
    # the agreement (it raises confidence the link is genuine) — but the LLM still
    # decides whether it's actually this person against the ground truth.
    serper_url = phase1.best_candidate
    if serper_url:
        for cand in apify_cands:
            if cand["url"] == serper_url:
                cand["meta"]["found_by_serper_and_apify"] = True
                print(f"  [AGREE] {platform} | {talent} -> Serper & Apify returned the same link")

    print(f"  [BACKUP] {platform} | {talent} -> Apify ('{phase1.status}' from Serper)")
    apify_result = _verify(platform, wiki_meta, apify_cands, options)
    # Apify may confirm a client's link but never swap it.
    if (phase1.status == STATUS_MANUAL and _is_the_clients_link(phase1)
            and not _same_profile(apify_result.best_candidate or "", serper_url, platform)):
        return phase1
    # Keep the better of the two LLM verdicts.
    return apify_result if _score(apify_result) >= _score(phase1) else phase1


# ────────────────────────────────────────────────────────────────────────────
#  Per-row phases
# ────────────────────────────────────────────────────────────────────────────

def _row_taxonomy(input_metadata: Optional[Dict[str, str]]) -> tuple[str, str]:
    """
    The client's own category/subcategory for a row, for {category}/{subcategory}
    in a custom query. Reuses wikipedia_service's key aliases so a template sees
    exactly the taxonomy the rest of the pipeline reasoned about.
    """
    meta = input_metadata or {}
    return (
        wikipedia_service._meta_get(meta, "title_category", "category", "brand_type"),
        wikipedia_service._meta_get(meta, "title_sub_category", "sub_category", "subcategory"),
    )


# ────────────────────────────────────────────────────────────────────────────
#  Phase 0 — first-party bio links (custom mode only)
# ────────────────────────────────────────────────────────────────────────────

_UNOPENED_INPUT_SOURCE = "Input file (page not opened)"


def _unopened_input_result(platform: str, url: str) -> VerificationResult:
    """The client's own handle, whose page no reader could open: kept, but not Verified."""
    return VerificationResult(
        platform=platform, best_candidate=url, status=STATUS_MANUAL, held=True,
        confidence=50, decision="manual_review", source=_UNOPENED_INPUT_SOURCE,
        reason=("Supplied by the client, but the page could not be opened to check it — "
                "manual review needed."),
    )


def _is_an_anchor(result: Optional[VerificationResult]) -> bool:
    """May this client handle help confirm the rest of the row?"""
    return bool(result and result.best_candidate
                and (result.status == STATUS_VERIFIED
                     or result.source == _UNOPENED_INPUT_SOURCE))


def _confirmed_handles(resolved: Dict[str, VerificationResult]) -> Dict[str, str]:
    """Handles that may corroborate the rest of the row; a flagged one is excluded."""
    return {
        platform: result.best_candidate
        for platform, result in (resolved or {}).items()
        if _is_an_anchor(result)
    }


def _read_input_profile(platform: str, url: str) -> "tuple[Optional[dict], bool]":
    """
    Read a supplied profile's OWN name/bio, for confirming it belongs to the talent.

    Returns ``(meta, flag_worthy)``:
      * ``(meta, True)``  — a name/bio was read; the caller validates it.
      * ``(None, True)``  — the handle is POSITIVELY confirmed bad (doesn't exist);
                            the caller flags it for review.
      * ``(None, False)`` — no reader could open the page. That says nothing against
                            the handle, but it is not Verified unseen.
    """
    if platform == "Instagram":
        # Apify first; the public page second, for the days the actor fails.
        meta = apify_service.instagram_profile(url) or {}
        if not (meta.get("display_name") or meta.get("bio")):
            meta = profile_metadata.fetch_profile_metadata(url, "Instagram") or {}
        if meta.get("display_name") or meta.get("bio"):
            return meta, True
        return None, False
    if platform == "YouTube":
        meta = profile_metadata.fetch_profile_metadata(url, "YouTube") or {}
        if meta.get("display_name") or meta.get("bio"):
            return meta, True
        try:
            missing = profile_metadata.profile_is_missing(url, "YouTube")
        except Exception:  # noqa: BLE001 — a probe failure is not evidence of a bad handle
            missing = False
        return (None, True) if missing else (None, False)
    return None, False


def _input_surname_mismatch(meta: dict, url: str,
                            wiki_meta: wikipedia_service.WikiMetadata,
                            talent: str) -> bool:
    """
    Wrong-person guard for a supplied PERSON handle: a real profile carries the
    talent's SURNAME somewhere (display name, username, bio, or handle). If it
    appears in none, it's likely a different person (e.g. "Stephanie Miller"
    supplied as 'stephclairesmith' -> "Steph Claire Smith"). People with a
    multi-token name only; callers apply it to Instagram only.
    """
    if not getattr(wiki_meta, "is_person", True):
        return False
    toks = [t for t in re.findall(r"[a-z0-9]+", (talent or "").lower()) if len(t) >= 3]
    if len(toks) < 2:
        return False                              # single-token name: nothing to check
    surname = toks[-1]
    hay = re.sub(r"[^a-z0-9]", "",
                 f"{meta.get('display_name', '')} {meta.get('username', '')} "
                 f"{meta.get('bio', '')} {url}".lower())
    return surname not in hay


def _validate_input_handle(
    platform: str, url: str, wiki_meta: wikipedia_service.WikiMetadata,
    options: search_options.SearchOptions,
    talent: str = "",
) -> VerificationResult:
    """
    Confirm a supplied Instagram/YouTube handle really belongs to the talent: read
    the profile's name/bio and let the LLM compare it to the ground truth. A match
    stays Verified; a different-named or unopened profile is flagged Manual Review
    (keeping the URL).
    """
    meta, flag_worthy = _read_input_profile(platform, url)
    if meta is None:
        if not flag_worthy:
            return _unopened_input_result(platform, url)
        return VerificationResult(  # positively confirmed bad (e.g. 404)
            platform=platform, best_candidate=url, status=STATUS_MANUAL, held=True,
            confidence=0, decision="manual_review", source="Input file (unconfirmed)",
            reason=("The supplied profile could not be confirmed (it may not exist) — "
                    "manual review needed."),
        )
    # A validated YouTube input handle is kept in its given @handle / user form (more
    # readable, and it matches handle-style references); de-duplication against
    # discovery happens by channel id in _collapse_youtube_duplicates, so we no longer
    # rewrite it to the /channel/UC... form here.
    # A private Instagram account can't be read (no name/bio to confirm against), but a
    # client-supplied one isn't discarded — it goes to Manual Review for a human to check.
    if platform == "Instagram" and meta.get("private"):
        return VerificationResult(
            platform=platform, best_candidate=url, status=STATUS_MANUAL, held=True,
            confidence=60, decision="manual_review", source="Input file (private account)",
            reason=("The account is private, so its content can't be confirmed or "
                    "tracked — manual review needed."),
        )
    # Surname guard before the LLM, which a shared first name can talk past.
    # Instagram only (a YouTube channel often drops the surname in a show name).
    if platform == "Instagram" and talent and _input_surname_mismatch(meta, url, wiki_meta, talent):
        shown = str(meta.get("display_name") or "")[:60]
        return VerificationResult(
            platform=platform, best_candidate=url, status=STATUS_MANUAL, held=True,
            confidence=0, decision="manual_review", source="Input file (unverified)",
            reason=(f"The supplied profile's name ('{shown}') does not include the "
                    "talent's surname — likely a different person; manual review needed."),
        )
    # A channel that never mentions the name is another person's. Titles are exempt:
    # clients give the studio's channel there.
    if (platform == "YouTube"
            and not (category_check.categories(_row_taxonomy(wiki_meta.input_metadata)[0])
                     & category_check.WORK_CATEGORIES)
            and not any(shares_a_name(n, str(meta.get("display_name") or ""),
                                      str(meta.get("bio") or ""),
                                      social_urls.handle_from_url(url, platform))
                        for n in {talent, wiki_meta.name, wiki_meta.talent} if n)
            # The whole alias must match: some are a bare first name.
            and not any(_is_named_after(str(meta.get("display_name") or ""),
                                        social_urls.handle_from_url(url, platform), alias)
                        for alias in wiki_meta.aliases)):
        shown = str(meta.get("display_name") or "")[:60]
        return VerificationResult(
            platform=platform, best_candidate=url, status=STATUS_MANUAL, held=True,
            confidence=0, decision="manual_review", source="Input file (unverified)",
            reason=(f"The supplied channel ('{shown}') does not mention the name anywhere — "
                    "likely a different one; manual review needed."),
        )
    cand = {
        "url": url, "source": "input", "_enriched": True,
        "meta": {k: v for k, v in meta.items() if v},
    }
    # We already read the profile's own name/bio, so compare directly — no 404
    # probe or OG re-fetch of the same URL. Evidence gate (not strict): the client
    # supplied this handle AND we read its real profile, so a name MATCH is enough
    # to keep trusting it; the LLM still rejects a different-named profile and the
    # authenticity guards still fire.
    result = verification_service.verify_platform(
        platform, wiki_meta.to_prompt_dict(), [cand],
        is_person=wiki_meta.is_person, thin_gate=verification_service.GATE_EVIDENCE,
    )
    if result.status == STATUS_VERIFIED:
        return VerificationResult(
            platform=platform, best_candidate=url, status=STATUS_VERIFIED,
            confidence=100, decision="verified", source="Input file (name-checked)",
            reason="Supplied by the client; the profile's name matches the talent.",
        )
    shown = str(meta.get("display_name") or "")[:60]
    return VerificationResult(
        platform=platform, best_candidate=url, status=STATUS_MANUAL, confidence=0,
        decision="manual_review", source="Input file (unverified)",
        reason=(f"The supplied profile ('{shown}') could not be confirmed as this "
                "talent — manual review needed. " + (result.reason or "")).strip(),
    )


def _is_named_after(shown: str, handle: str, name: str) -> bool:
    """Every word of the name is in the account's name, or in its handle."""
    words = [w for w in name_words(core_name(name)) if w not in ("the", "and", "of", "a")]
    squashed = re.sub(r"[^a-z0-9]", "", handle.lower())
    if not words:
        return False
    in_the_handle = len("".join(words)) >= 4 and all(w in squashed for w in words)
    return set(words) <= set(name_words(shown)) or in_the_handle


# Words around a name that do not make it another account.
_NAME_FILLER = frozenset({"news", "real", "dr", "mr", "mrs", "ms", "jr", "sr", "ii", "iii"})
_HANDLE_FILLER_RE = re.compile(
    r"(?:the|real|official|iam|im|its|mrs?|ms|dr|jr|sr|tv|news|hq|page|channel|movie|film|"
    r"show|series|podcast|game|usa?|uk|\d)*")


def _is_named_exactly(shown: str, handle: str, name: str) -> bool:
    """Named after the subject and nothing more, unlike "MrBeast Gaming"."""
    if not _is_named_after(shown, handle, name):
        return False
    core = core_name(name)
    if shown:
        return set(category_check.extra_words(core, shown)) <= _NAME_FILLER
    rest = squash(handle)
    for word in sorted(name_words(core), key=len, reverse=True):
        rest = rest.replace(word, "", 1)
    return bool(_HANDLE_FILLER_RE.fullmatch(rest))


def _live_bio_link_name(platform: str, url: str) -> Optional[str]:
    """The linked page's name, "" when live without one, None when dead or unreadable."""
    if profile_metadata.profile_is_missing(url, platform):
        return None
    if platform == "X":
        return ""                       # a missing X account answers 404, checked above
    if platform == "Instagram":
        meta, _ = _read_input_profile(platform, url)
        meta = meta or {}
        return None if meta.get("private") else meta.get("display_name")
    if platform in ("Facebook", "YouTube"):
        return (profile_metadata.fetch_profile_metadata(url, platform) or {}).get("display_name")
    return None                         # TikTok does not say whether an account exists


def _validate_bio_candidate(
    platform: str, url: str, wiki_meta: wikipedia_service.WikiMetadata,
    anchor_platform: str, anchor_url: str,
    options: search_options.SearchOptions,
) -> Optional[VerificationResult]:
    """
    Check a profile the client's own confirmed page links to. Live and named exactly as
    the subject is enough: the owner published it. Anything else is judged like a search hit.

    The link was published by the client's own trusted profile, so it is first-party
    evidence — recorded as such so a genuine account is not lost to thin metadata —
    but it is still run through the same adjudication a search hit gets (name and
    category match, plus the fan/unofficial/tribute screen). Returns the Verified
    result to adopt, or ``None`` when it does not validate, so the caller lets the
    platform fall through to ordinary search.
    """
    shown = _live_bio_link_name(platform, url)
    if (shown is not None
            and _is_named_exactly(shown, social_urls.handle_from_url(url, platform),
                                  wiki_meta.name or wiki_meta.talent)
            and not verification_service.declares_non_official(url, shown)):
        return VerificationResult(
            platform=platform, best_candidate=url, status=STATUS_VERIFIED, confidence=95,
            decision="verified", source=f"{anchor_platform} bio",
            reason=(f"Linked from the client's own {anchor_platform} page ({anchor_url}); "
                    "the page is live and carries the same name."),
        )
    cand = {
        "url": url,
        "source": "bio",
        "meta": {
            # First-party: the client's own verified profile links to this one.
            "backlink_to_client_profile": anchor_url,
        },
    }
    result = _verify(platform, wiki_meta, [cand], options)
    if result.status != STATUS_VERIFIED:
        print(f"  [BIO-LINKS] {platform} {url} not adopted "
              f"({result.status}) — falls through to search.")
        return None
    result.source = f"{anchor_platform} bio + LLM"
    return result


def _conflicts_with_client_link(platform: str, url: str, input_handles: Dict[str, str]) -> bool:
    """The client gave another link for this platform."""
    given = input_handles.get(platform, "")
    return bool(given) and not _same_profile(given, url, platform)


def _confirm_instagram_from_youtube(
    results: Dict[str, VerificationResult], name: str, category: str,
) -> Dict[str, VerificationResult]:
    """Verify a doubtful Instagram account that the row's Verified YouTube channel links to."""
    instagram, youtube = results.get("Instagram"), results.get("YouTube")
    if (not instagram or not youtube or instagram.status != STATUS_MANUAL
            or not instagram.best_candidate or youtube.status != STATUS_VERIFIED):
        return results
    channel = profile_metadata.fetch_profile_metadata(youtube.best_candidate, "YouTube") or {}
    listed = (channel.get("profile_links") or {}).get("Instagram", "")
    if not listed or not _same_profile(listed, instagram.best_candidate, "Instagram"):
        return results
    account, _ = _read_input_profile("Instagram", instagram.best_candidate)
    if not account or account.get("private") or account.get("private_unknown"):
        return results
    if (category_check.categories(category) & category_check.WORK_CATEGORIES
            and category_check.names_no_title_word(
                name, {"url": youtube.best_candidate, "meta": channel})):
        return results
    print(f"  [YOUTUBE->INSTAGRAM] '{name}': {instagram.best_candidate} confirmed by "
          f"{youtube.best_candidate}")
    return {**results, "Instagram": replace(
        instagram, status=STATUS_VERIFIED, held=False, confidence=95, decision="verified",
        reason=(f"The Verified YouTube channel ({youtube.best_candidate}) links to this "
                "account."))}


def _row_bio_link_phase(
    talent: str,
    input_handles: Optional[Dict[str, str]] = None,
    decisions: Optional[Dict[str, Dict[str, str]]] = None,
    options: search_options.SearchOptions = search_options.DEFAULT,
    should_cancel: Optional[Callable[[], bool]] = None,
    wiki_meta: Optional[wikipedia_service.WikiMetadata] = None,
    input_metadata: Optional[Dict[str, str]] = None,
) -> Dict[str, VerificationResult]:
    """
    Confirm the client's anchor handle(s) and adopt the platforms they link to.

    The client's Instagram/YouTube handles are each CONFIRMED to belong to the
    talent (read the profile's own name, compare to name + category) before being
    trusted — a different-named handle is flagged, not trusted. The row is then
    sourced ONLY from an anchor that was confirmed: a flagged handle does not seed
    the other platforms. Every OTHER profile sourced from a confirmed bio is itself
    validated before being adopted; one that doesn't validate is dropped so the
    platform falls through to ordinary search.

    ``wiki_meta`` is the ground truth to validate against; when absent a thin one
    (name + category from ``input_metadata``) is built.
    """
    if _is_cancelled(should_cancel):
        return {}

    input_handles = input_handles or {}
    gt = wiki_meta or _thin_ground_truth(talent, input_metadata, input_handles)
    rejected = {
        url for url in ((decisions or {}).get("rejected") or {}).values() if url
    }
    adopted: Dict[str, VerificationResult] = {}

    # Client IG/YouTube handles are the declared source of truth but not trusted
    # blindly: each is confirmed to belong to the talent before adoption (a mismatch
    # -> Manual). FB/X/TikTok input handles are re-verified in the Serper phases.
    for platform, url in input_handles.items():
        if platform in _TRUSTED_INPUT_PLATFORMS and url and url not in rejected:
            adopted[platform] = _validate_input_handle(platform, url, gt, options, talent)
    adopted = _confirm_instagram_from_youtube(
        adopted, gt.name or talent, _row_taxonomy(input_metadata)[0])

    # Source the rest of the row ONLY from an anchor we confirmed belongs to the
    # talent — a flagged (Manual Review) Instagram/YouTube handle must not seed the
    # other platforms. One whose page did not open still does (see _is_an_anchor).
    anchor_handles = {
        p: input_handles[p] for p in _TRUSTED_INPUT_PLATFORMS
        if input_handles.get(p) and _is_an_anchor(adopted.get(p))
    }

    # Read the anchor profile(s) — Instagram FIRST (Scenario 1), then YouTube for the
    # platforms Instagram did not fill (Scenario 2). Both anchors are read (not just
    # the first that yields links): Instagram often publishes nothing to an anonymous
    # reader, and each may list platforms the other omits. The FIRST anchor to
    # publish a given platform wins, so Instagram's copy beats YouTube's.
    candidates = bio_link_service.anchors(anchor_handles)
    found: Dict[str, tuple] = {}  # platform -> (url, anchor_platform, anchor_url)
    for anchor_platform, anchor_url in candidates:
        # Stop once every platform is settled — no point reading a second bio.
        if all(p in adopted or p in found for p in PLATFORMS):
            break
        try:
            harvested = bio_link_service.harvest(anchor_url, anchor_platform)
        except Exception as exc:  # noqa: BLE001 — a bad harvest costs spend, not correctness
            print(f"  [BIO-LINKS] harvest failed for '{talent}': {exc.__class__.__name__}")
            continue
        for platform, url in (harvested or {}).items():
            if platform not in PLATFORMS or platform in adopted or platform in found:
                continue  # a client handle, or an earlier anchor, already has it
            if _conflicts_with_client_link(platform, url, input_handles):
                continue
            found[platform] = (url, anchor_platform, anchor_url)

    for platform, (url, anchor_platform, anchor_url) in found.items():
        if platform in adopted:
            continue  # a client-supplied handle always wins over the bio's copy
        # An analyst who rejected this URL outranks the bio that published it.
        if url in rejected:
            print(f"  [BIO-LINKS] {platform} {url} skipped — previously rejected by an analyst.")
            continue
        # Validate the sourced profile against name + category before trusting it.
        # A pass is adopted (Verified); a fail is dropped so the platform falls
        # through to ordinary search.
        result = _validate_bio_candidate(platform, url, gt, anchor_platform, anchor_url, options)
        if result is not None:
            adopted[platform] = result

    if adopted:
        print(f"  [BIO-LINKS] '{talent}': {len(adopted)} platform(s) resolved "
              f"-> {', '.join(sorted(adopted))}")

    # An anonymous IG read returns almost nothing, so when a platform is still
    # missing read the IG bio with the paid cookie-backed Apify actor (runs last,
    # only for the gaps); its links are validated like the free bio links.
    ig_url = anchor_handles.get("Instagram", "")
    missing = [p for p in PLATFORMS if p not in adopted]
    if ig_url and missing and apify_service.instagram_configured():
        try:
            via_apify = apify_service.instagram_bio_links(ig_url)
        except Exception as exc:  # noqa: BLE001 — a bad read costs spend, not correctness
            print(f"  [APIFY-IG] read failed for '{talent}': {exc.__class__.__name__}")
            via_apify = {}
        added = []
        for platform, url in via_apify.items():
            if (platform not in PLATFORMS or platform in adopted or url in rejected
                    or _conflicts_with_client_link(platform, url, input_handles)):
                continue
            result = _validate_bio_candidate(platform, url, gt, "Instagram", ig_url, options)
            if result is not None:
                adopted[platform] = result
                added.append(platform)
        if added:
            print(f"  [APIFY-IG] '{talent}': {len(added)} platform(s) from the "
                  f"Instagram bio -> {', '.join(sorted(added))}")

    return adopted


# ────────────────────────────────────────────────────────────────────────────
#  Custom-mode discovery helpers
# ────────────────────────────────────────────────────────────────────────────

# Confidence written when a no-Wikipedia Serper hit is corroborated (its profile
# links back to a known handle, or it reuses a distinctive known handle). Sits
# below the wiki-verified tier and well above a bare Manual Review.
_CORROBORATED_CONFIDENCE = 88


def _corroboration_signal(
    cand: dict, known_profiles: Dict[str, str], anchor_slugs: List[str],
) -> str:
    """
    Deterministic corroboration for a no-Wikipedia candidate — no LLM.

    Returns a short reason when the candidate is self-evidencing, else "". Two
    independent signals:
      • back-link  — the candidate's own profile page links to a handle we already
        know for this subject on another platform (read during enrichment; only
        Facebook/YouTube/Instagram expose it).
      • anchor handle — the candidate reuses a distinctive handle we already know
        for this subject elsewhere (every platform; no fetch needed).
    ``known_profiles`` is the client's supplied handles plus anything already
    Verified this row (e.g. a link harvested from the client's YouTube bio).
    """
    meta = cand.get("meta") or {}
    published = meta.get("profile_links") or {}
    if isinstance(published, dict):
        for other, known_url in (known_profiles or {}).items():
            listed = published.get(other)
            if listed and known_url and _same_profile(listed, known_url, other):
                return (f"Its page links back to the known {other} profile "
                        f"({known_url}) — first-party corroboration.")
    # Handle reuse is evidence ONLY for a profile an independent search surfaced.
    # A fanout URL we synthesised from the known handle reuses it by construction,
    # so treating that as corroboration would be circular — and would auto-write a
    # guessed handle we never confirmed exists.
    if cand.get("source") != "handle_fanout":
        handle = _handle_from_url(cand.get("url", "")).lower()
        if handle and len(handle) >= _MIN_ANCHOR_HANDLE_LEN:
            anchors = {s.lower() for s in anchor_slugs if len(s) >= _MIN_ANCHOR_HANDLE_LEN}
            if handle in anchors:
                return (f"An independently-found profile reuses the distinctive handle "
                        f"'{handle}' already on file for this subject elsewhere.")
    return ""


def _contradicts_known_profiles(cand: dict, known_profiles: Dict[str, str]) -> str:
    """
    DIS-corroboration (the opposite of ``_corroboration_signal``): the candidate's
    own page links to a DIFFERENT account than the CONFIRMED one on file for this
    subject on that platform — strong evidence of a namesake (e.g. a YouTube
    '@bradalexander' whose bio points at a different Brad Alexander's Instagram).
    Compares only where both sides have a handle; an ``input`` candidate is exempt
    (the client asserted it, so it's re-verified, not dropped on its own bio).
    Returns a reason, or "".
    """
    if cand.get("source") == "input":
        return ""
    published = (cand.get("meta") or {}).get("profile_links") or {}
    if not isinstance(published, dict):
        return ""
    for platform, known_url in (known_profiles or {}).items():
        listed = published.get(platform)
        if listed and known_url and not _same_profile(listed, known_url, platform):
            return (f"Its own page links to a different {platform} account ({listed}) "
                    f"than the one on file for this subject ({known_url}) — a different "
                    f"person.")
    return ""


def _name_match_signal(cand: dict, talent: str) -> str:
    """
    High-precision name evidence: the profile's HANDLE, reduced to alphanumerics,
    exactly equals the name reduced to alphanumerics (e.g. ``@hollywainwright`` for
    "Holly Wainwright"). Handles are unique per platform, so a handle equal to the
    name is unlikely to be a namesake (unlike a mere display-name match). Only an
    independently-discovered profile qualifies — ``handle_fanout`` (circular) and
    ``input`` (the client's own assertion) are excluded.
    """
    if cand.get("source") in ("handle_fanout", "input"):
        return ""
    name_compact = re.sub(r"[^a-z0-9]", "", (talent or "").lower())
    if len(name_compact) < _MIN_ANCHOR_HANDLE_LEN:
        return ""   # a short name ("abc", "nba") collides by chance — not evidence
    handle = _handle_from_url(cand.get("url", ""))
    if handle and re.sub(r"[^a-z0-9]", "", handle) == name_compact:
        return (f"The profile handle '{handle}' is exactly the subject's name — a "
                f"unique-per-platform handle equal to the name is first-party identity.")
    return ""


_CROSS_PLATFORM_SOURCE = "Serper + cross-platform agreement (no Wikipedia)"


def _name_plausible(cand: dict, talent: str) -> bool:
    """
    Loose check that a candidate could belong to the subject: True when the handle
    carries a distinctive (>= 4-char) token of the name, or the displayed name
    carries the full name. Used on a no-Wikipedia platform with nothing to
    corroborate against, to decide whether an uncorroborated hit is worth Manual
    Review or is just a namesake the broad search swept in (Not Found). Generous by
    design — it only strips the clearly-unrelated, not plausible accounts.
    """
    tokens = {t for t in _name_tokens(talent) if len(t) >= 4}
    handle_compact = re.sub(r"[^a-z0-9]", "", _handle_from_url(cand.get("url", "")))
    if handle_compact and any(tok in handle_compact for tok in tokens):
        return True
    return _claims_identity(cand, talent)


def _gather_serper_candidates(
    talent: str, platform: str, anchor_slugs: List[str],
    profession: str, template: str, rejected: set, prompt: str = "",
    client_url: str = "",
) -> tuple[List[dict], bool, bool]:
    """
    Discover no-Wikipedia candidates for one platform (Serper + handle fanout),
    drop analyst-rejected ones, and enrich for back-link detection. Makes NO
    decision — that happens once every platform's candidates are known. Returns
    ``(candidates, searched, errored)``.

    ``client_url`` is a client-supplied handle for a non-trusted platform, added as
    an ``input`` candidate so it can be corroborated or surfaced for Manual Review
    rather than dropped. It never drives cross-platform agreement.
    """
    searched = serper_service.is_configured()
    errored = False
    raw: List[dict] = []
    if searched:
        try:
            raw = serper_service.discover_by_site(
                talent, platform, top_n=SERPER_CANDIDATES_PER_PLATFORM,
                query_template=template, category=profession, prompt=prompt,
            )
        except Exception as exc:  # noqa: BLE001 — never abort the row on Serper failure
            print(f"  [PIPELINE] Serper (no-wiki) failed for '{talent}'/{platform}: {exc}")
            errored = True

    candidates: List[dict] = []
    seen: set = set()
    if client_url:
        _add_candidate(candidates, seen, platform, client_url, "input",
                       {"supplied_in_client_record": True})
    for c in raw:
        _add_candidate(candidates, seen, platform, c.get("url", ""),
                       c.get("source", "serper"), c.get("meta"))
    # We do NOT synthesise a candidate from a reused handle — a manufactured URL
    # the search never surfaced becomes a confident wrong link. ``anchor_slugs`` is still used as
    # EVIDENCE to corroborate a profile an independent search actually found.

    if rejected:
        norm_rejected = {social_urls.normalize_profile_url(u, platform).lower() for u in rejected}
        candidates = [c for c in candidates
                      if social_urls.normalize_profile_url(c["url"], platform).lower()
                      not in norm_rejected]
    if platform == "Facebook":
        candidates = _drop_missing_profiles(candidates, platform)

    # Read each candidate's public profile page (FB/YouTube/Instagram) so a
    # back-link to a known handle can be detected. No LLM — that is the whole
    # difference from the Wikipedia path.
    if candidates:
        _enrich_candidates(candidates, platform, talent)
        candidates = _filter_private_instagram(candidates, platform)
        if platform == "YouTube":
            candidates = _collapse_youtube_duplicates(candidates)
    return candidates, searched, errored


def _pick_no_wiki_candidate(
    talent: str, platform: str, candidates: List[dict],
    searched: bool, errored: bool,
    known_profiles: Dict[str, str], anchor_slugs: List[str],
    mutual_handles: set,
) -> VerificationResult:
    """
    Corroborate or flag one platform, using the whole row's cross-platform agreement.

    Verified only when self-evidencing (a back-link, reuse of a distinctive known
    handle, or cross-platform agreement). A name-exact handle is strong but unproven
    -> top of Manual Review. Any other name-related hit is Manual too; a hit with no
    name relation is Not Found when one of several namesakes, but a LONE
    uncorroborated hit stays Manual. No hit at all is Not Found.
    """
    if not candidates:
        if errored or not searched:
            return VerificationResult(
                platform=platform, status=STATUS_STOPPED,
                reason=("Search unavailable (Serper not configured or out of credits) "
                        "— existence was not checked."))
        return VerificationResult(
            platform=platform, status=STATUS_NOT_FOUND,
            reason="No profile found by a Serper site-search — no such account located.")

    # 0. DIS-corroboration. Drop any candidate whose own page links to a handle
    #    conflicting with a CONFIRMED one for this subject. Runs first so a namesake
    #    can never be rescued by a later signal.
    kept: List[dict] = []
    for cand in candidates:
        why = _contradicts_known_profiles(cand, known_profiles)
        if why:
            print(f"  [DISCONFIRM] {platform} | {talent} -> dropped {cand.get('url','')}: {why}")
        else:
            kept.append(cand)
    if not kept:
        return VerificationResult(
            platform=platform, status=STATUS_NOT_FOUND,
            reason=("Every profile found self-declares a different identity — its page "
                    "links to accounts that conflict with this subject's known handles. "
                    "No account for this subject was located."))
    candidates = kept

    # 1. Deterministic self-evidence against what we already know for this subject.
    for cand in candidates:
        signal = _corroboration_signal(cand, known_profiles, anchor_slugs)
        if signal:
            print(f"  [CORROBORATE] {platform} | {talent} -> confirmed without LLM: {signal}")
            return VerificationResult(
                platform=platform, best_candidate=cand["url"],
                status=STATUS_VERIFIED, confidence=_CORROBORATED_CONFIDENCE,
                source="Serper + corroboration (no Wikipedia)",
                reason=("No Wikipedia record for this subject, but the profile is "
                        "self-evidencing. " + signal),
                evidence=[signal], decision="verified",
            )

    # 2. Cross-platform agreement: the top independent hit reuses a distinctive
    #    handle another platform's search ALSO returned — strong evidence, but only
    #    if the candidate presents as this subject (_claims_identity gates on the
    #    displayed name, so Serper's popular fallback like @ladygaga can't sneak in).
    top = next((c for c in candidates
                if c.get("source") not in ("handle_fanout", "input") and c.get("url")), None)
    if top and _claims_identity(top, talent):
        h = _handle_from_url(top["url"]).lower()
        if h and len(h) >= _MIN_ANCHOR_HANDLE_LEN and h in mutual_handles:
            signal = (f"The distinctive handle '{h}' was independently returned by the "
                      f"search on another platform too — cross-platform agreement.")
            print(f"  [CORROBORATE] {platform} | {talent} -> cross-platform agreement: '{h}'")
            return VerificationResult(
                platform=platform, best_candidate=top["url"],
                status=STATUS_VERIFIED, confidence=_CORROBORATED_CONFIDENCE,
                source=_CROSS_PLATFORM_SOURCE,
                reason=("No Wikipedia record for this subject, but " + signal),
                evidence=[signal], decision="verified",
            )

    # 3. Name-match is a STRONG triage signal, but NOT proof — a name-exact handle
    #    can be a namesake or a fan/tribute page, and this path has no LLM to tell
    #    them apart. So it's surfaced at the top of Manual Review, not auto-Verified.
    name_match = next((c for c in candidates if _name_match_signal(c, talent)), None)
    if name_match:
        sig = _name_match_signal(name_match, talent)
        print(f"  [NAME-MATCH] {platform} | {talent} -> strong name match (manual confirm)")
        return VerificationResult(
            platform=platform, best_candidate=name_match["url"], status=STATUS_MANUAL,
            confidence=70, decision="manual_review",
            source="Serper + name-exact handle (no Wikipedia)",
            reason=("No Wikipedia record to verify against, but this is a strong match — "
                    + sig + " Confirm it is the subject, not a namesake or tribute page."),
            evidence=[sig],
        )

    # 4. Nothing corroborated → manual review on what an INDEPENDENT search
    #    actually found, or Not Found. We never surface a manufactured handle.
    search_cands = [c for c in candidates
                    if c.get("source") != "handle_fanout" and c.get("url")]

    if not search_cands:
        if errored or not searched:
            return VerificationResult(
                platform=platform, status=STATUS_STOPPED,
                reason=("Search unavailable (Serper not configured or out of credits) "
                        "— existence was not checked."))
        return VerificationResult(
            platform=platform, status=STATUS_NOT_FOUND,
            reason="No profile found by a Serper site-search — no such account located.")

    # Gate: the broad query has high recall, so it sweeps in unrelated namesakes.
    # A client-SUPPLIED handle is always surfaced; discovered hits are kept when
    # name-plausible.
    kept = [c for c in search_cands
            if c.get("source") == "input" or _name_plausible(c, talent)]
    if not kept:
        # Nothing name-plausible. A drop is permanent (deterministic search), so we
        # only drop when a PILE of namesakes makes "none is the subject" likely; a
        # LONE hit may be a real account whose handle just isn't the name, so keep
        # it as Manual rather than hiding it.
        if len(search_cands) == 1:
            kept = search_cands
        else:
            return VerificationResult(
                platform=platform, status=STATUS_NOT_FOUND,
                reason=("Only unrelated namesakes surfaced by the site-search (none bears "
                        "a name relation), with no Wikipedia record to adjudicate — no "
                        "profile confidently belongs to this subject."))

    search_urls = [c["url"] for c in kept]
    if len(search_urls) > 1:
        reason = ("Serper cited multiple candidates and there is no Wikipedia record "
                  "to verify against — review which is correct: " + "  |  ".join(search_urls))
    else:
        reason = ("Link found by Serper site-search but no Wikipedia record to verify "
                  "against — manual review needed.")
    return VerificationResult(
        platform=platform, best_candidate=search_urls[0], status=STATUS_MANUAL,
        confidence=0, decision="manual_review",
        source="Serper (site-search, no Wikipedia)", reason=reason,
    )


def _describe_confirmed(resolved: Dict[str, VerificationResult]) -> List[str]:
    """The row's Verified Instagram and YouTube accounts in their own words."""
    lines = []
    for platform in sorted(_TRUSTED_INPUT_PLATFORMS):
        result = resolved.get(platform)
        if result and result.status == STATUS_VERIFIED and result.best_candidate:
            meta = _read_input_profile(platform, result.best_candidate)[0] or {}
            lines.append(f"{platform} @{_handle_from_url(result.best_candidate)} "
                         f"'{meta.get('display_name') or ''}': "
                         f"{str(meta.get('bio') or '')[:200]}".replace("\n", " "))
    return lines


def _hold_another_subject(result: VerificationResult, candidates: List[dict], platform: str,
                          name: str, record: Optional[Dict[str, str]],
                          known_profiles: Dict[str, str],
                          confirmed: Callable[[], List[str]]) -> VerificationResult:
    """Hold an account that shares a handle but describes someone else."""
    chosen = _chosen_candidate(result, candidates)
    if (result.status != STATUS_VERIFIED or chosen is None
            or category_check.is_vouched_for(chosen)
            or owner_check.applies(_row_taxonomy(record)[0])       # _check_owner asks there
            or _corroboration_signal(chosen, known_profiles, [])):  # its page links back
        return result
    why = owner_check.another_subject(name, confirmed(), platform, chosen)
    if not why:
        return result
    return _hold_for_human(
        result, f"The handle matches, but the account may be someone else's ({why}).", 60)


def _decide_no_wiki_platform(
    talent: str, platform: str, candidates: List[dict],
    searched: bool, errored: bool,
    known_profiles: Dict[str, str], anchor_slugs: List[str],
    mutual_handles: set, category: str = "", wrong_elsewhere: Collection[str] = (),
    record: Optional[Dict[str, str]] = None,
    confirmed: Callable[[], List[str]] = list,
) -> VerificationResult:
    """Decide one platform of a row without a Wikipedia page."""
    fitting, unclear_category = category_check.split_by_category(
        talent, category, candidates, wrong_elsewhere)
    if candidates and not fitting:
        return VerificationResult(
            platform=platform, status=STATUS_NOT_FOUND,
            reason=category_check.wrong_category_reason(category, candidates))

    result = _pick_no_wiki_candidate(talent, platform, fitting, searched, errored,
                                     known_profiles, anchor_slugs, mutual_handles)
    chosen = _chosen_candidate(result, fitting)
    client = next((c for c in fitting if c.get("source") == "input"), None)

    # The client's link stays when the tool prefers another; a human compares the two.
    if (client and chosen is not client
            and result.status in (STATUS_VERIFIED, STATUS_MANUAL)
            and not profile_metadata.profile_is_missing(client["url"], platform)):
        return VerificationResult(
            platform=platform, best_candidate=client["url"], status=STATUS_MANUAL,
            held=True, confidence=0, decision="manual_review",
            source="Input file (client handle kept)",
            reason=(f"The client's link is kept; another profile was also found: "
                    f"{result.best_candidate}. {result.reason or ''}").strip(),
            evidence=result.evidence)

    # A title with no Wikipedia match needs an account that clearly shows the title.
    if (result.status == STATUS_MANUAL and chosen and chosen is not client
            and category_check.categories(category) & category_check.TITLE_CATEGORIES
            and not category_check.shows_title(talent, chosen)):
        return VerificationResult(
            platform=platform, status=STATUS_NOT_FOUND,
            reason=("No account carrying the full title was found. "
                    f"Closest: {result.best_candidate}"))

    # Agreement between platforms is only as good as the name it rests on.
    if result.status == STATUS_VERIFIED and result.source == _CROSS_PLATFORM_SOURCE:
        why = ""
        if result.best_candidate in unclear_category:
            why = category_check.unclear_category_reason(category)
        elif (category_check.is_short_single_name(talent)
              and not category_check.handle_is_the_name(talent, result.best_candidate)):
            why = ("The name is a single short word, so a shared handle alone does not "
                   "prove it is the same subject.")
        if why:
            result.status = STATUS_MANUAL
            result.confidence = min(result.confidence, 70)
            result.decision = "manual_review"
            result.reason = f"{why} {result.reason or ''}".strip()

    result = _hold_unconfirmed_client_page(result, fitting, platform)
    result = _hold_unread_instagram(result, fitting, platform)
    result = _hold_another_subject(result, fitting, platform, talent, record,
                                   known_profiles, confirmed)
    return _check_owner(
        result, fitting, platform, talent, record,
        lambda rest: _decide_no_wiki_platform(
            talent, platform, rest, searched, errored, known_profiles, anchor_slugs,
            mutual_handles, category, wrong_elsewhere, record, confirmed))


def _row_serper_corroborate_phase(
    talent: str,
    input_handles: Optional[Dict[str, str]],
    input_metadata: Optional[Dict[str, str]],
    decisions: Optional[Dict[str, Dict[str, str]]],
    options: search_options.SearchOptions,
    resolved: Optional[Dict[str, VerificationResult]] = None,
    platform_progress: Optional[Callable[[str, str], None]] = None,
    should_cancel: Optional[Callable[[], bool]] = None,
) -> Dict[str, VerificationResult]:
    """
    No-Wikipedia path for one row (Option B): for each platform Phase 0 left blank,
    Serper-search and WRITE the hit only when it is deterministically corroborated
    (back-link to a known handle, or reuse of a distinctive known handle). Anything
    else is flagged Manual Review. No LLM, and no Apify backup (that stays
    Wikipedia-only, where a verdict can actually be adjudicated).
    """
    input_handles = input_handles or {}
    resolved = dict(resolved or {})

    # Anchor set = only handles CONFIRMED this row (Phase 0 Verified: a validated
    # client Instagram/YouTube handle, or a channel harvested from a confirmed bio).
    # A client handle we validated and flagged (Manual) is NOT an anchor — it must
    # not corroborate the rest of the row. A client Facebook/X/TikTok handle is also
    # not an anchor until it verifies on its own (it enters discovery as a candidate).
    known_profiles: Dict[str, str] = _confirmed_handles(resolved)
    anchor_slugs = _fanout_slugs(known_profiles)

    # No-wiki discovery query: the bare "<name> site:<domain>". An A/B/C test (366
    # reference points) showed this surfaces the correct profile ~80% of the time,
    # vs ~41% with the category appended and ~16% with the old category+prompt query
    # — the extra terms suppress the right result. Disambiguation is the
    # corroboration step's job, so category/prompt are not appended here.
    profession = ""
    prompt = ""
    template = "{name} site:{domain}"
    rejected = {u for u in ((decisions or {}).get("rejected") or {}).values() if u}

    results: Dict[str, VerificationResult] = dict(resolved)
    blank = [p for p in PLATFORMS if p not in results]

    # Pass 1 — gather candidates for EVERY blank platform first, so cross-platform
    # agreement can be judged before any single platform is decided.
    gathered: Dict[str, Optional[tuple]] = {}
    for platform in blank:
        if platform_progress:
            platform_progress(platform, "start")
        if _is_cancelled(should_cancel):
            gathered[platform] = None
            continue
        gathered[platform] = _gather_serper_candidates(
            talent, platform, anchor_slugs, profession, template, rejected, prompt,
            client_url=input_handles.get(platform, ""))

    # Cross-platform agreement map: a distinctive handle (>= the anchor length)
    # that the top independent search hit shares across >= 2 platforms
    # corroborates all of them, even with no client-supplied anchor.
    category = _row_taxonomy(input_metadata)[0]
    handle_plats: Dict[str, set] = {}
    for platform, g in gathered.items():
        if not g:
            continue
        top = next((c for c in g[0]
                    if c.get("source") not in ("handle_fanout", "input") and c.get("url")), None)
        # Only a candidate that PRESENTS as this subject can contribute to
        # cross-platform agreement — a famous unrelated account Serper returned
        # as a fallback (e.g. Lady Gaga) must not count as corroboration. A
        # client-supplied ("input") handle is excluded too: agreement is
        # independent-search evidence, not the client's own assertion echoed back.
        if not top or not _claims_identity(top, talent):
            continue
        # An account of the wrong kind is dropped below, so it cannot vouch for its twin.
        if category_check.wrong_kind_handles(talent, category, [top]):
            continue
        h = _handle_from_url(top["url"]).lower()
        if h and len(h) >= _MIN_ANCHOR_HANDLE_LEN:
            handle_plats.setdefault(h, set()).add(platform)
    mutual_handles = {h for h, plats in handle_plats.items() if len(plats) >= 2}
    if mutual_handles:
        print(f"  [CORROBORATE] '{talent}': cross-platform handle agreement -> {sorted(mutual_handles)}")

    wrong_handles = {h for g in gathered.values() if g
                     for h in category_check.wrong_kind_handles(talent, category, g[0])}

    # Pass 2 — decide each platform with the whole row's agreement in hand.
    for platform in blank:
        g = gathered.get(platform)
        if g is None:
            results[platform] = VerificationResult(
                platform=platform, status=STATUS_STOPPED, reason=CANCELLED_REASON)
        else:
            cands, searched, errored = g
            decided = _decide_no_wiki_platform(
                talent, platform, cands, searched, errored,
                known_profiles, anchor_slugs, mutual_handles,
                category=category, wrong_elsewhere=wrong_handles, record=input_metadata,
                confirmed=lambda: _describe_confirmed(resolved))
            # Guard over the dis-corroboration SURVIVORS only — a namesake already
            # rejected inside _decide_no_wiki_platform must not be reconsidered here
            # (or named as the campus account).
            kept = [c for c in cands
                    if not _contradicts_known_profiles(c, known_profiles)]
            decided = _guard_subentity(decided, kept, talent, platform)
            results[platform] = _route_private_to_manual(decided, kept)
        if platform_progress:
            platform_progress(platform, "done")
    return results


def _row_serper_phase(
    talent: str,
    wiki_meta: wikipedia_service.WikiMetadata,
    platform_progress: Optional[Callable[[str, str], None]] = None,
    should_cancel: Optional[Callable[[], bool]] = None,
    input_handles: Optional[Dict[str, str]] = None,
    decisions: Optional[Dict[str, Dict[str, str]]] = None,
    options: search_options.SearchOptions = search_options.DEFAULT,
    input_metadata: Optional[Dict[str, str]] = None,
    resolved: Optional[Dict[str, VerificationResult]] = None,
) -> Dict[str, VerificationResult]:
    """
    Phase 1 for one row: Serper-primary verify across all platforms (concurrent).

    ``resolved`` carries anything Phase 0 already settled from first-party bio
    links. Those platforms are never searched — that saved spend is the point.
    """
    input_handles = input_handles or {}
    resolved = resolved or {}
    # A client Instagram/YouTube handle we already validated and flagged (Manual)
    # must not lend its handle (fanout) or act as a back-link target for the rest of
    # the row. Drop those; keep every other input handle as before.
    flagged = {p for p, r in resolved.items()
               if r.best_candidate and not _is_an_anchor(r)}
    anchor_handles = {p: u for p, u in input_handles.items() if p not in flagged}
    fanout = _fanout_slugs(anchor_handles)
    category, subcategory = _row_taxonomy(input_metadata)

    def _task(platform: str) -> tuple:
        # Queued platform tasks drain as cheap no-ops once a stop is requested;
        # already-running searches finish so we never abandon a paid API call.
        if _is_cancelled(should_cancel):
            return platform, VerificationResult(
                platform=platform, status=STATUS_STOPPED, reason=CANCELLED_REASON
            )
        if platform_progress:
            platform_progress(platform, "start")
        try:
            result = _resolve_platform_serper(
                talent, platform, wiki_meta,
                known_url=input_handles.get(platform, ""), fanout_slugs=fanout,
                decisions=decisions, options=options,
                category=category, subcategory=subcategory,
                input_handles_for_backlink=anchor_handles,
            )
        except Exception as exc:  # noqa: BLE001 — isolate platform failures
            print(f"  [PIPELINE] {platform} Serper phase error for '{talent}': {exc}")
            result = VerificationResult(
                platform=platform, status=STATUS_MANUAL, confidence=0,
                reason="Verification error; manual review required.",
            )
        finally:
            if platform_progress:
                platform_progress(platform, "done")
        return platform, result

    results: Dict[str, VerificationResult] = dict(resolved)
    pending = [p for p in PLATFORMS if p not in results]
    if not pending:
        return results
    workers = min(_MAX_PLATFORM_WORKERS, len(pending))
    with CtxThreadPoolExecutor(max_workers=max(1, workers)) as executor:
        for platform, result in executor.map(_task, pending):
            results[platform] = result

    # A confirmed profile that links back to the client's own handle vouches for
    # the rest of the links it publishes. Runs after every platform is settled so
    # it can fill the gaps search left behind.
    return _adopt_backlink_discoveries(talent, results, input_handles,
                                       decisions, options)


def _row_apify_phase(
    talent: str,
    wiki_meta: wikipedia_service.WikiMetadata,
    phase1: Dict[str, VerificationResult],
    apify_candidates: Dict[str, List[dict]],
    options: search_options.SearchOptions = search_options.DEFAULT,
) -> Dict[str, VerificationResult]:
    """Phase 2 for one row: Apify backup for the platforms Serper didn't Verify."""
    final = dict(phase1)
    failing = [p for p, r in phase1.items() if _needs_apify_backup(r)]
    if not failing:
        return final

    def _task(platform: str) -> tuple:
        try:
            result = _apify_backup_platform(
                talent, platform, wiki_meta, phase1[platform], apify_candidates or {},
                options=options,
            )
        except Exception as exc:  # noqa: BLE001
            print(f"  [PIPELINE] {platform} Apify backup error for '{talent}': {exc}")
            result = phase1[platform]
        return platform, result

    workers = min(_MAX_PLATFORM_WORKERS, len(failing))
    with CtxThreadPoolExecutor(max_workers=max(1, workers)) as executor:
        for platform, result in executor.map(_task, failing):
            final[platform] = result
    return final


def _handle_from_url(url: str) -> str:
    """Best-effort username/handle from a normalized profile URL, lowercased."""
    if not url:
        return ""
    try:
        path = urlparse(url).path.strip("/")
    except Exception:  # noqa: BLE001
        return ""
    if not path:
        return ""
    # Strip YouTube path prefixes so channel/user/c handles compare cleanly.
    for prefix in ("channel/", "user/", "c/"):
        if path.lower().startswith(prefix):
            path = path[len(prefix):]
            break
    return path.split("/")[0].lstrip("@").lower()


def _tag_cross_platform_match(cand: dict, platform: str,
                              verified_handles: Dict[str, str],
                              options: search_options.SearchOptions) -> None:
    """
    Mark a candidate whose handle was already confirmed on another platform.

    Distinct from ``_tag_anchor_handle_matches``, which compares against handles
    the CLIENT supplied. This compares against handles this run verified on its
    own, so the corroboration is only as strong as those verdicts — which is why
    it is evidence for the adjudicator rather than a verdict of its own.

    Runs in every mode (gap #1): a Verified handle on another platform is independent
    evidence that clears the evidence floor. ``options`` kept for signature stability.
    """
    handle = _handle_from_url(cand.get("url", ""))
    if not handle or len(handle) < _MIN_ANCHOR_HANDLE_LEN:
        return
    for other, confirmed in verified_handles.items():
        if other != platform and confirmed and confirmed.lower() == handle.lower():
            cand.setdefault("meta", {})["anchor_handle_match"] = handle
            print(f"  [CORROBORATE] {platform} handle '{handle}' already confirmed "
                  f"on {other} — counting as evidence.")
            return


def _corroborate_row(
    talent: str,
    wiki_meta: wikipedia_service.WikiMetadata,
    results: Dict[str, VerificationResult],
    options: search_options.SearchOptions = search_options.DEFAULT,
) -> Dict[str, VerificationResult]:
    """
    Cross-platform corroboration. Handles CONFIRMED (Verified) on strong platforms
    this run are passed to the LLM as an extra evidence field when RE-checking the
    platforms that only reached Manual Review — a handle already confirmed
    elsewhere is strong support. The LLM still decides; we keep the better verdict.
    Only runs when there's at least one Verified handle AND a Manual-Review platform.
    """
    verified_handles: Dict[str, str] = {}
    for platform, result in results.items():
        if result.status == STATUS_VERIFIED and result.best_candidate:
            handle = _handle_from_url(result.best_candidate)
            if handle:
                verified_handles[platform] = handle

    # Rescue only cells that are Manual for an EVIDENCE shortfall (FB/X/TikTok expose
    # no fetchable content). A cell a guard DELIBERATELY held for a human (``held``) —
    # a private account, surname mismatch, unconfirmed input, distributor channel, or
    # campus/parent mismatch — must never be re-promoted by corroboration, so it is
    # excluded here rather than re-detected unreliably inside the rescue.
    rescue = [p for p, r in results.items()
              if r.status == STATUS_MANUAL and r.best_candidate and not r.held]
    if not verified_handles or not rescue:
        return results

    # Ground truth + the cross-platform confirmed handles as an extra hint field.
    gt = dict(wiki_meta.to_prompt_dict())
    gt["verified_handles_on_other_platforms"] = verified_handles

    final = dict(results)

    def _task(platform: str) -> tuple:
        cand = {"url": results[platform].best_candidate, "source": "apify", "meta": {}}
        # Same 404 guard as _verify — cross-platform corroboration must never
        # promote a handle that doesn't resolve.
        if not _drop_missing_profiles([cand], platform):
            return platform, VerificationResult(
                platform=platform, status=STATUS_NOT_FOUND,
                reason=_missing_reason(platform),
            )
        try:
            _enrich_candidates([cand], platform)  # re-fetch snippet/kg/counts for the link
            # A handle already confirmed for this subject on another platform IS
            # substantive evidence. Without tagging it, corroboration could never
            # promote anything in custom mode: the LLM would agree, and the
            # evidence gate would immediately re-block the cell for having no
            # fetchable metadata — which is exactly why it needed rescuing.
            _tag_cross_platform_match(cand, platform, verified_handles, options)
            res = verification_service.verify_platform(
                platform, gt, [cand], is_person=wiki_meta.is_person,
                thin_gate=options.thin_gate,
            )
            # Re-apply the campus guard to the PROMOTED result. The ``held`` exclusion
            # above only covers a cell the guard ALREADY downgraded; a parent/system
            # account that reached Manual via an evidence shortfall (held=False) isn't
            # excluded, and rescue can promote it to Verified — so re-check it here. The
            # guard reads the URL/display name.
            res = _guard_subentity(res, [cand], wiki_meta.name or talent, platform)
            # Repeat the private and owner checks; the owner is not asked about a client's link.
            if res.status == STATUS_VERIFIED:
                if (cand.get("meta") or {}).get("private"):
                    cand[_PRIVATE_REVIEW_FLAG] = True
                res = _route_private_to_manual(res, [cand])
                if not _is_the_clients_link(results[platform]):
                    res = _hold_unread_instagram(res, [cand], platform)
                    res = _check_owner(res, [cand], platform, wiki_meta.name or talent,
                                       wiki_meta.input_metadata, lambda rest: res)
        except Exception as exc:  # noqa: BLE001
            print(f"  [CORROBORATE] {platform} | {talent} error: {exc.__class__.__name__}")
            return platform, results[platform]
        if _score(res) >= _score(results[platform]):
            print(f"  [CORROBORATE] {platform} | {talent}: {results[platform].status} -> {res.status}")
            return platform, res
        return platform, results[platform]

    with CtxThreadPoolExecutor(max_workers=min(_MAX_PLATFORM_WORKERS, len(rescue))) as executor:
        for platform, result in executor.map(_task, rescue):
            final[platform] = result
    return final


def _is_the_rows_own_studio(channel_url: str, record: Optional[Dict[str, str]]) -> str:
    """The network or studio in the client's row that this channel is named after, or ""."""
    channel = profile_metadata.fetch_profile_metadata(channel_url, "YouTube") or {}
    shown = str(channel.get("display_name") or "")
    if (not shown or verification_service.declares_non_official(channel_url, shown)
            or verification_service.describes_a_third_party(
                {"url": channel_url, "meta": channel})):
        return ""
    fields = {str(k).lower(): str(v or "") for k, v in (record or {}).items()}
    listed = re.split(r"[\n,;]", f"{fields.get('network', '')}\n{fields.get('companies', '')}")
    channel_words = set(name_words(shown))
    for studio in (s.strip() for s in listed):
        words = set(name_words(studio))
        if not words or len("".join(words)) < 3:
            continue
        # "Paramount" -> "Paramount Pictures"; "HBO Max" -> "Max".
        if words <= channel_words or (channel_words <= words
                                      and len("".join(channel_words)) >= 3):
            return studio
    return ""


def _is_the_titles_own_channel(name: str, url: str) -> bool:
    """Does this channel carry the title, and not as a fan page?"""
    meta = profile_metadata.fetch_profile_metadata(url, "YouTube") or {}
    return (category_check.shows_title(name, {"url": url, "meta": {
                "display_name": str(meta.get("display_name") or "")}})
            and not verification_service.declares_non_official(
                url, str(meta.get("display_name") or "")))


def _apply_yt_distributor_override(
    results: Dict[str, VerificationResult], distributor_url: str,
    record: Optional[Dict[str, str]] = None, name: str = "", rejected: str = "",
) -> Dict[str, VerificationResult]:
    """Show the studio's YouTube channel the client gave when no title channel was found.

    Verified when named after the row's network or studio, else Manual Review. A title's own
    channel is kept, and a channel an analyst rejected is not offered again.
    """
    if not distributor_url or (rejected and _same_profile(distributor_url, rejected, "YouTube")):
        return results
    yt = results.get("YouTube")
    if yt and yt.status == STATUS_VERIFIED:
        return results  # discovery confirmed a title-specific channel — keep it
    studio = _is_the_rows_own_studio(distributor_url, record)
    if (studio and name and yt and yt.best_candidate and yt.status == STATUS_MANUAL
            and _is_the_titles_own_channel(name, yt.best_candidate)):
        note = f"The client also gave the studio's channel: {distributor_url}."
        if note in (yt.reason or ""):
            return results
        return {**results, "YouTube": replace(yt, reason=f"{note} {yt.reason or ''}".strip())}
    if studio:
        return {**results, "YouTube": VerificationResult(
            platform="YouTube", best_candidate=distributor_url, status=STATUS_VERIFIED,
            confidence=90, decision="verified", source="Input file (studio channel)",
            reason=(f"Supplied by the client as the studio's channel for this title, and "
                    f"named after '{studio}' in the same row."),
        )}
    if yt and yt.best_candidate and yt.status not in (STATUS_NOT_FOUND, STATUS_STOPPED):
        return results  # discovery found a title-specific channel — keep it
    results = dict(results)
    results["YouTube"] = VerificationResult(
        platform="YouTube", best_candidate=distributor_url,
        status=STATUS_MANUAL, held=True, confidence=0, decision="manual_review",
        source="Input file (distributor channel)",
        reason=("The supplied YouTube link is a distributor/label channel shared "
                "across titles, not this title's own channel, and no title-specific "
                "channel was found — manual review needed."),
    )
    return results


def _finish_row(results: Dict[str, VerificationResult], row: Dict[str, Any],
                ) -> Dict[str, VerificationResult]:
    """The last checks that need every platform's result."""
    record = row.get("record") or {}
    results = _confirm_instagram_from_youtube(
        results, row.get("talent", ""), _row_taxonomy(record)[0])
    return _apply_yt_distributor_override(
        results, row.get("yt_distributor", ""), record, row.get("talent", ""),
        ((row.get("decisions") or {}).get("rejected") or {}).get("YouTube") or "")


def _assemble_row_out(results: Dict[str, VerificationResult],
                      wiki_url: str = "") -> Dict[str, Any]:
    """Turn per-platform results into the row's {column -> value} dict.

    ``wiki_url`` is the Wikipedia page the tool resolved as ground truth for this
    row (empty when the row had no Wikipedia page). It is surfaced in the export
    so an analyst can use it as a validation reference.
    """
    out: Dict[str, Any] = {excel_service.WIKI_COL: wiki_url or ""}
    usable_confidences: List[int] = []
    for platform in PLATFORMS:
        result = results.get(platform) or VerificationResult(
            platform=platform, status=STATUS_NOT_FOUND
        )
        has_link = bool(result.best_candidate)
        out[excel_service.link_col(platform)] = result.best_candidate
        out[excel_service.status_col(platform)] = result.status
        out[excel_service.source_col(platform)] = result.source if has_link else ""
        out[excel_service.conf_col(platform)] = result.confidence if has_link else ""
        out[excel_service.reason_col(platform)] = result.reason
        if has_link and result.status in _USABLE_STATUSES:
            usable_confidences.append(result.confidence)
    out[excel_service.OVERALL_CONF_COL] = (
        round(sum(usable_confidences) / len(usable_confidences)) if usable_confidences else ""
    )
    return out


# Words that mark a title as a show/group/brand (not a person), so the person-only
# surname guard skips it when the client gave no category. Strong markers only.
_ORG_NAME_MARKERS = frozenset({
    "podcast", "show", "radio", "fm", "tv", "network", "channel", "media",
    "music", "band", "records", "label", "productions", "studios", "orchestra",
    "ensemble", "collective", "news", "magazine", "inc", "ltd", "llc",
    "corporation", "company", "fc", "united",
})


def _thin_is_person(talent: str, input_metadata: Optional[dict]) -> "tuple[bool, str]":
    """
    Best-effort (is_person, entity_type) for a row with no Wikipedia record. The
    client's category wins; absent it, a name reading as a show/group/brand ('&' or
    a format word) is treated as non-person. An unmarked name stays a person.
    """
    meta = dict(input_metadata or {})
    is_person, entity_type = wikipedia_service._infer_entity_type(meta)
    category = wikipedia_service._meta_get(meta, "title_category", "category", "brand_type")
    if category:                       # explicit taxonomy is authoritative
        return is_person, entity_type
    name = (talent or "").lower()
    tokens = set(re.findall(r"[a-z0-9]+", name))
    if "&" in name or (tokens & _ORG_NAME_MARKERS):
        return False, "organization (inferred from name)"
    return is_person, entity_type


def _thin_ground_truth(
    talent: str, input_metadata: Optional[dict] = None,
    input_handles: Optional[Dict[str, str]] = None,
) -> wikipedia_service.WikiMetadata:
    """Name + category ground truth for a row with no Wikipedia lookup (no network).

    Used to validate bio-sourced profiles against the subject's name and the
    category the client supplied, when there is no richer Wikipedia record.
    """
    is_person, entity_type = _thin_is_person(talent, input_metadata)
    return wikipedia_service.WikiMetadata(
        talent=talent, name=talent, is_person=is_person, entity_type=entity_type,
        input_metadata=dict(input_metadata or {}),
        client_recorded_profiles=dict(input_handles or {}),
    )


def _ground_truth(talent: str, wiki_url: str, input_metadata: dict,
                  input_handles: Optional[Dict[str, str]] = None
                  ) -> wikipedia_service.WikiMetadata:
    """Step 1 — rich Wikipedia/Wikidata ground-truth profile."""
    try:
        meta = wikipedia_service.fetch_wiki_metadata(
            talent, wiki_url, input_metadata=input_metadata
        )
    except Exception as exc:  # noqa: BLE001
        print(f"  [PIPELINE] Wikipedia metadata failed for '{talent}': {exc}")
        meta = wikipedia_service.WikiMetadata(
            talent=talent, wikipedia_url=wiki_url, name=talent,
            input_metadata=input_metadata,
        )
    # Attach the client's own recorded profiles. Set on the metadata object so
    # EVERY consumer sees it — Serper phase, Apify backup and corroboration —
    # without threading an extra argument through each call site. The cache in
    # wikipedia_service is keyed on name/URL, so copy before mutating.
    if input_handles:
        meta = replace(meta, client_recorded_profiles=dict(input_handles))
    return meta


# ────────────────────────────────────────────────────────────────────────────
#  Row / dataframe processing
# ────────────────────────────────────────────────────────────────────────────

def _resolve_row_result(
    talent: str,
    wiki_url: str,
    input_metadata: dict,
    apify_candidates: Optional[Dict[str, List[dict]]] = None,
    platform_progress: Optional[Callable[[str, str], None]] = None,
    input_handles: Optional[Dict[str, str]] = None,
    options: search_options.SearchOptions = search_options.DEFAULT,
    yt_distributor_url: str = "",
) -> Dict[str, Any]:
    """
    Run the full verification workflow for ONE talent (both phases) and return a
    dict of {column -> value}. Pure compute (no DataFrame writes).

    ``apify_candidates`` is the pre-fetched Apify slice for this talent; if None,
    a per-talent Apify lookup is done ONLY when Serper leaves a platform
    non-Verified (used by the single-row / CLI path).
    """
    decisions = load_decisions([talent]).get(talent.lower(), {})
    has_wiki = bool(wiki_url and wiki_url.strip())

    # Ground truth up front: the full Wikipedia record when this row has one, else a
    # thin name+category record. Phase 0 needs it to VALIDATE bio-sourced profiles.
    wiki_meta = (_ground_truth(talent, wiki_url, input_metadata, input_handles)
                 if has_wiki else _thin_ground_truth(talent, input_metadata, input_handles))

    # Phase 0 — first-party bio links (client IG/YT handles trusted; every OTHER
    # sourced profile validated against name + category before it is trusted).
    resolved = _row_bio_link_phase(talent, input_handles, decisions, options,
                                   wiki_meta=wiki_meta, input_metadata=input_metadata)

    # No Wikipedia URL on this row: no ground truth to adjudicate against, so we
    # do NOT run the LLM or the Apify backup. Serper fills the remaining blanks;
    # a hit is written only if it corroborates itself (back-link / handle reuse),
    # otherwise it is flagged for manual review.
    if not has_wiki:
        final = _row_serper_corroborate_phase(
            talent, input_handles, input_metadata, decisions, options,
            resolved, platform_progress)
        final = _finish_row(
            final, {"talent": talent, "yt_distributor": yt_distributor_url,
                    "record": input_metadata, "decisions": decisions})
        return _assemble_row_out(final)  # no Wikipedia ground truth for this row

    # Phase 1 — Serper-primary discovery + verification.
    phase1 = _row_serper_phase(talent, wiki_meta, platform_progress,
                               input_handles=input_handles,
                               decisions=decisions,
                               options=options, input_metadata=input_metadata,
                               resolved=resolved)

    # Phase 2 — Apify backup, only if some platform isn't Verified.
    failing = [p for p, r in phase1.items() if _needs_apify_backup(r)]
    if failing:
        if apify_candidates is None:
            try:
                apify_candidates = apify_service.find_social_links(talent, wiki_meta.official_website)
            except Exception as exc:  # noqa: BLE001
                print(f"  [PIPELINE] Apify lookup failed for '{talent}': {exc}")
                apify_candidates = {}
        final = _row_apify_phase(talent, wiki_meta, phase1, apify_candidates,
                                 options=options)
    else:
        final = phase1

    # Cross-platform corroboration: rescue Manual Reviews using handles confirmed
    # (Verified) on other platforms this run.
    final = _corroborate_row(talent, wiki_meta, final, options=options)
    final = _finish_row(
            final, {"talent": talent, "yt_distributor": yt_distributor_url,
                    "record": input_metadata, "decisions": decisions})
    return _assemble_row_out(final, wiki_meta.wikipedia_url or wiki_url)


def load_decisions(talents: List[str]) -> Dict[str, Dict[str, Dict[str, str]]]:
    """
    Analyst decisions for these talents, keyed by lowercased title.

    Read once per run. Returns {} when the database is unconfigured or
    unreachable — a missing decision store must never stop a run, it only means
    the run costs full price.
    """
    try:
        from app.persistence import db as db_service
        if not db_service.is_configured():
            return {}
        found = db_service.fetch_decisions(talents)
        if found:
            v = sum(len(s.get("verified", {})) for s in found.values())
            r = sum(len(s.get("rejected", {})) for s in found.values())
            print(f"[DECISIONS] {v} confirmed and {r} rejected cell(s) loaded for "
                  f"{len(found)} talent(s) — confirmed cells cost nothing to re-run.")
        return found
    except Exception as exc:  # noqa: BLE001 — never block a run on the decision store
        print(f"[DECISIONS] unavailable ({exc.__class__.__name__}) — running at full cost.")
        return {}


def _clean_wiki_url(raw: str, talent: str = "") -> str:
    """
    Normalise a ``wikipedia_page`` input cell to a single well-formed URL.

    The cell is sometimes two URLs mashed together (no separator) or whitespace-
    separated — e.g. ``http://…/wiki/Bitsie_Tullochhttp://…/wiki/Bitsie_Tulloch``.
    Left as-is, the REST-summary title becomes a concatenation and the call 404s.
    Keep the first URL whose page is named after the talent, else the first one.
    """
    s = (raw or "").strip()
    if not s:
        return ""
    urls = [u.rstrip("/") for u in re.findall(r"https?://\S+?(?=https?://|\s|$)", s)]
    if not urls:
        return s.split()[0].rstrip("/")
    wanted = set(name_words(core_name(talent)))
    named = (u for u in urls
             if wanted and wanted <= set(name_words(unquote(u.rsplit("/wiki/", 1)[-1]))))
    return next(named, urls[0])


def _row_inputs(df: pd.DataFrame, row_label: object) -> tuple:
    """Read (talent, wiki_url, input_metadata, input_handles, yt_distributor) for a row."""
    talent = str(df.at[row_label, excel_service.TALENT_COL] or "").strip()
    wiki_url = _clean_wiki_url(str(df.at[row_label, excel_service.WIKI_COL] or ""), talent)
    input_metadata: dict = {}
    if excel_service.INPUT_META_COL in df.columns:
        raw_meta = df.at[row_label, excel_service.INPUT_META_COL]
        if isinstance(raw_meta, dict):
            input_metadata = raw_meta
    input_handles: dict = {}
    if excel_service.INPUT_HANDLES_COL in df.columns:
        raw_handles = df.at[row_label, excel_service.INPUT_HANDLES_COL]
        if isinstance(raw_handles, dict):
            input_handles = raw_handles
    yt_distributor = ""
    if excel_service.YT_DISTRIBUTOR_COL in df.columns:
        yt_distributor = str(df.at[row_label, excel_service.YT_DISTRIBUTOR_COL] or "").strip()
    return talent, wiki_url, input_metadata, input_handles, yt_distributor


def run_pipeline_on_dataframe(
    df: pd.DataFrame,
    row_status: Optional[Callable[[int, str], None]] = None,
    platform_progress: Optional[Callable[[int, str, str], None]] = None,
    should_cancel: Optional[Callable[[], bool]] = None,
    options: search_options.SearchOptions = search_options.DEFAULT,
    checkpoint: Optional[Callable[..., None]] = None,
) -> pd.DataFrame:
    """
    Process every row and return the populated frame — Serper primary, Apify backup.

    Two global phases keep the run scalable to hundreds of rows:
      Phase A — every row's Serper-primary discovery + verification, concurrently
                (up to PIPELINE_ROW_WORKERS rows at once; platforms concurrent).
      Phase B — ONE batched Apify pass for only the talents that had a
                non-Verified platform, then re-verify just those platforms.

    Workers only compute; the DataFrame is written on the main thread as Phase A
    results arrive and as Phase B futures complete, so there are no concurrent
    pandas writes.
    ``row_status(row_index, status)`` reports per-row lifecycle ("processing"/"done").
    ``checkpoint(df, force=False)`` — when given — is called with the live frame as
    rows fill in, so the caller can persist partial progress; it is the hook that
    lets a stopped/crashed run keep the work done so far instead of losing it all.
    It is forced once at the end of Phase A (before the batched Apify pass, the
    riskiest stretch) so that checkpoint is never throttled away. Always invoked on
    the main thread.
    """
    df = df.copy()
    for col in excel_service.ordered_columns():
        if col not in df.columns:
            df[col] = ""
    df = df.astype({col: object for col in excel_service.ordered_columns() if col in df.columns})

    wikipedia_service.clear_cache()
    profile_metadata.clear_cache()
    serper_service.clear_cache()
    bio_link_service.clear_cache()
    aggregators.clear_cache()
    apify_service.clear_cache()

    # Collect processable rows (skip blank names), preserving 0-based index.
    rows = []
    for idx, row_label in enumerate(df.index):
        talent, wiki_url, input_metadata, input_handles, yt_distributor = _row_inputs(df, row_label)
        if talent:
            rows.append((idx, row_label, talent, wiki_url, input_metadata,
                         input_handles, yt_distributor))
            # Seed every real talent row's status cells with "Not Checked" (plus a brief
            # reason) up front, so a mid-run checkpoint or a crash-rebuilt export shows
            # "Not Checked" for a row the pipeline never reached, not a blank cell that reads
            # as a real result. Phase A/B overwrite these as each row is verified. (Blank-name
            # rows stay blank.)
            for _p in PLATFORMS:
                df.at[row_label, excel_service.status_col(_p)] = STATUS_STOPPED
                df.at[row_label, excel_service.reason_col(_p)] = NOT_REACHED_REASON

    total = len(rows)
    print(f"[PIPELINE] Verification run started for {total} talent row(s) "
          f"(Serper primary, Apify backup; row workers={PIPELINE_ROW_WORKERS}).")

    # One lookup for the whole run: cells an analyst already ruled on cost nothing
    # to re-run, and previously rejected URLs are never surfaced again.
    decisions_by_talent = load_decisions([r[2] for r in rows]) if rows else {}

    # ── Phase A: Serper-primary discovery + verification for every row ──
    def _phase_a(entry: tuple) -> dict:
        idx, row_label, talent, wiki_url, input_metadata, input_handles, yt_distributor = entry
        # Rows still queued when the operator stops are returned untouched, so no
        # Wikipedia/Serper/LLM budget is spent on work nobody is waiting for.
        if _is_cancelled(should_cancel):
            return {
                "idx": idx, "row_label": row_label, "talent": talent,
                "wiki_meta": wikipedia_service.WikiMetadata(talent=talent, name=talent),
                "phase1": {
                    p: VerificationResult(platform=p, status=STATUS_STOPPED,
                                          reason=CANCELLED_REASON)
                    for p in PLATFORMS
                },
                "cancelled": True,
            }
        if row_status:
            row_status(idx, "processing")

        def _pp(platform: str, phase: str) -> None:
            if platform_progress:
                platform_progress(idx, platform, phase)

        # The branch is per-row, on whether THIS row carries a Wikipedia URL —
        # not a run-wide mode. A row with no Wikipedia page has no ground truth,
        # so it skips the Wikipedia lookup, the LLM, and the Apify backup.
        has_wiki = bool(wiki_url and wiki_url.strip())
        if has_wiki:
            wiki_meta = _ground_truth(talent, wiki_url, input_metadata, input_handles)
        else:
            wiki_meta = _thin_ground_truth(talent, input_metadata, input_handles)
        try:
            row_decisions = decisions_by_talent.get(talent.lower(), {})
            # Phase 0 bio links run for every row: client IG/YT handles trusted;
            # every OTHER sourced profile validated against name + category.
            resolved = _row_bio_link_phase(talent, input_handles, row_decisions,
                                           options, should_cancel, wiki_meta=wiki_meta,
                                           input_metadata=input_metadata)
            if has_wiki:
                phase1 = _row_serper_phase(talent, wiki_meta, _pp, should_cancel,
                                           input_handles=input_handles,
                                           decisions=row_decisions,
                                           options=options, input_metadata=input_metadata,
                                           resolved=resolved)
            else:
                # No ground truth: Serper fills the blanks, a hit is written only
                # when it corroborates itself, otherwise flagged. No LLM.
                phase1 = _row_serper_corroborate_phase(
                    talent, input_handles, input_metadata, row_decisions, options,
                    resolved, _pp, should_cancel)
        except Exception as exc:  # noqa: BLE001 — one bad row must not stop the run
            print(f"  [PIPELINE] {'Serper' if has_wiki else 'no-wiki'} "
                  f"phase failed for '{talent}': {exc}")
            phase1 = {
                p: VerificationResult(platform=p, status=STATUS_MANUAL, confidence=0,
                                      reason="Verification error; manual review required.")
                for p in PLATFORMS
            }
        return {"idx": idx, "row_label": row_label, "talent": talent,
                "wiki_meta": wiki_meta, "wiki_url": wiki_url, "phase1": phase1,
                "cancelled": False, "has_wiki": has_wiki,
                "yt_distributor": yt_distributor, "record": input_metadata,
                "decisions": decisions_by_talent.get(talent.lower(), {})}

    workers = max(1, min(PIPELINE_ROW_WORKERS, total or 1))
    phase_a: List[dict] = []
    with CtxThreadPoolExecutor(max_workers=workers) as pool:
        for res in pool.map(_phase_a, rows):
            phase_a.append(res)
            # Write this row's PROVISIONAL (Serper-only) result into the frame as
            # soon as it is known — the same assembly the Serper companion uses
            # below — so a checkpoint during Phase A, or a stop before the Apify
            # batch, preserves it. Phase B overwrites it with the fuller result.
            # Reused below: finishing a row can read paid pages.
            prov = res["finished"] = _finish_row(res["phase1"], res)
            wiki_out = res["wiki_meta"].wikipedia_url or res.get("wiki_url", "")
            for col, val in _assemble_row_out(prov, wiki_out).items():
                df.at[res["row_label"], col] = val
            if checkpoint:
                checkpoint(df)
    # Force a checkpoint now: Phase A is done but nothing fuller exists yet, and the
    # batched Apify pass up next is the longest, most failure-prone stretch (a slow
    # actor can stall it for minutes). This is the write that survives a stop there.
    if checkpoint:
        checkpoint(df, force=True)

    # ── One batched Apify pass for ONLY the talents with a non-Verified platform ──
    stopped = _is_cancelled(should_cancel)
    failing_talents = sorted({
        r["talent"] for r in phase_a
        if not r.get("cancelled") and r.get("has_wiki")  # no-wiki rows: no Apify backup
        and any(_needs_apify_backup(v) for v in r["phase1"].values())
    })
    if stopped:
        print("[PIPELINE] Stop requested — skipping the Apify backup pass; "
              "keeping whatever Phase A already verified.")
        apify_map = {}
    else:
        print(f"[PIPELINE] Phase B (Apify backup): {len(failing_talents)} of {total} "
              f"talent(s) have a non-Verified platform.")
        try:
            apify_map = apify_service.find_social_links_batch(failing_talents) if failing_talents else {}
        except Exception as exc:  # noqa: BLE001
            print(f"  [PIPELINE] Batched Apify backup failed: {exc}")
            apify_map = {}

    # ── Phase B: Apify backup + assemble + write ──
    def _phase_b(r: dict) -> tuple:
        # Once stopped, assemble what Phase A produced instead of spending more
        # Apify/LLM calls — partial results are still saved and viewable.
        wiki_out = r["wiki_meta"].wikipedia_url or r.get("wiki_url", "")
        if r.get("cancelled") or _is_cancelled(should_cancel):
            return r["row_label"], r["idx"], _assemble_row_out(r["finished"], wiki_out)
        # No-wiki rows are already final from Phase 0 + Serper corroboration — no
        # Apify backup, no LLM cross-platform corroboration (both need a verdict
        # to adjudicate, which only the Wikipedia flow has).
        if not r.get("has_wiki"):
            return r["row_label"], r["idx"], _assemble_row_out(r["finished"], wiki_out)
        try:
            final = _row_apify_phase(
                r["talent"], r["wiki_meta"], r["phase1"], apify_map.get(r["talent"], {}),
                options=options,
            )
            final = _corroborate_row(r["talent"], r["wiki_meta"], final, options=options)
            final = _finish_row(final, r)
            out = _assemble_row_out(final, wiki_out)
        except Exception as exc:  # noqa: BLE001
            print(f"  [PIPELINE] Apify phase failed for '{r['talent']}': {exc}")
            out = _assemble_row_out(r["finished"], wiki_out)
        return r["row_label"], r["idx"], out

    done = 0
    with CtxThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(_phase_b, r) for r in phase_a]
        for future in as_completed(futures):
            row_label, idx, out = future.result()
            for col, val in out.items():  # main-thread write — no races
                df.at[row_label, col] = val
            if row_status:
                row_status(idx, "done")
            if checkpoint:
                checkpoint(df)
            done += 1
            print(f"  [{done}/{total}] complete")

    # Companion "Serper-only" view: the Phase A (Serper + LLM) results BEFORE any
    # Apify backup or cross-platform corroboration, so the UI can show what Serper
    # alone produced. Stashed on the frame so the caller can save it separately.
    serper_df = df.copy()
    for r in phase_a:
        wiki_out = r["wiki_meta"].wikipedia_url or r.get("wiki_url", "")
        for col, val in _assemble_row_out(r["finished"], wiki_out).items():
            serper_df.at[r["row_label"], col] = val
    df.attrs["serper_df"] = serper_df

    return df


def run_pipeline_for_names(
    names: List[str],
    row_status: Optional[Callable[[int, str], None]] = None,
    platform_progress: Optional[Callable[[int, str, str], None]] = None,
    should_cancel: Optional[Callable[[], bool]] = None,
    options: search_options.SearchOptions = search_options.DEFAULT,
    checkpoint: Optional[Callable[..., None]] = None,
) -> pd.DataFrame:
    """Names-only entry point (no Wikipedia URLs — metadata falls back to search)."""
    clean = [str(name).strip() for name in names if name and str(name).strip()]
    if not clean:
        raise ValueError("At least one non-empty name is required.")
    df = excel_service.build_talent_df(clean)
    return run_pipeline_on_dataframe(
        df, row_status=row_status, platform_progress=platform_progress,
        should_cancel=should_cancel, options=options, checkpoint=checkpoint,
    )
