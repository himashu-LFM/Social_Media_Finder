"""
serper_service.py  —  Serper.dev search (context extraction + backup discovery)
================================================================================

Serper has two responsibilities in the workflow:

  Part A — CONTEXT EXTRACTION for an existing link (e.g. an Apify result):
      ``context_for_url(url)`` searches the exact profile URL and returns ALL
      metadata Serper exposes from the top results (title, snippet, displayed
      link, knowledge graph, follower/subscriber/like counts, dates, sitelinks).

  Part B — BACKUP DISCOVERY for a platform Apify could not resolve:
      ``discover_candidates(talent, platform, identifiers)`` issues a
      metadata-rich natural-language query and returns the top profile-URL
      candidates, each carrying the same rich Serper metadata.

Environment variables:
    SERPER_API_KEY   Serper.dev API key
"""

from __future__ import annotations

import copy
import os
import re
import threading
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import requests

from app.platforms import social_urls
from app.common.retry import request_with_retry
from app.common import cost
from app.common.names import name_words, squash

SERPER_API_KEY = os.environ.get("SERPER_API_KEY", "").strip()

_SERPER_URL = "https://google.serper.dev/search"

# Cap concurrent Serper calls. The pipeline can launch ~20 at once (rows ×
# platforms); that burst of simultaneous TLS handshakes caused SSL connection
# resets. This bounds live Serper connections regardless of row/platform workers.
_SERPER_MAX_CONCURRENCY = max(1, int(os.environ.get("SERPER_MAX_CONCURRENCY", "6")))
_SERPER_SEM = threading.BoundedSemaphore(_SERPER_MAX_CONCURRENCY)

# Natural-language platform term used when building discovery queries.
_PLATFORM_TERM: Dict[str, str] = {
    "Instagram": "Instagram",
    "Facebook": "Facebook",
    "YouTube": "YouTube",
    "TikTok": "TikTok",
    "X": "Twitter X",
}

_COUNT_RE = re.compile(
    r"([\d][\d.,]*\s*[KMB]?)\+?\s+(followers|subscribers|likes|following|fans)",
    re.I,
)


# Per-run cache so the same profile URL isn't looked up on Serper twice.
_CONTEXT_CACHE: Dict[str, Dict[str, Any]] = {}

# Per-run cache of site-search DISCOVERY results, keyed by (talent, platform).
# Google does not return a stable result set for repeated identical queries, so
# without this the same talent appearing twice in a file (different brand_id,
# same person) gets different candidates and therefore different labels — one
# row Verified, the other Manual Review. Caching makes a run reproducible and
# halves the Serper spend on duplicate rows.
_DISCOVERY_CACHE: Dict[tuple, List[dict]] = {}
_DISCOVERY_LOCK = threading.Lock()


def clear_cache() -> None:
    _CONTEXT_CACHE.clear()
    with _DISCOVERY_LOCK:
        _DISCOVERY_CACHE.clear()


def is_configured() -> bool:
    return bool(SERPER_API_KEY)


# ────────────────────────────────────────────────────────────────────────────
#  Low-level search
# ────────────────────────────────────────────────────────────────────────────

def serper_search_raw(query: str, num_results: int = 10) -> dict:
    """Full Serper JSON (organic + knowledgeGraph + …). Raises on fatal errors."""
    headers = {"X-API-KEY": SERPER_API_KEY, "Content-Type": "application/json"}
    payload = {"q": query, "num": max(1, min(num_results, 10))}
    with _SERPER_SEM:  # bound concurrent Serper connections (avoids TLS-burst resets)
        response = request_with_retry("POST", _SERPER_URL, headers=headers, json=payload, timeout=30)
    try:
        response.raise_for_status()
    except requests.HTTPError as exc:
        try:
            detail = response.json().get("message") or response.text
        except ValueError:
            detail = response.text
        raise RuntimeError(f"Serper search failed ({response.status_code}): {detail}") from exc
    data = response.json()
    # Cost: count the real credits spent (cached hits never reach here).
    cost.record_serper(data.get("credits", 1))
    return data


def _parse_counts(text: str) -> Dict[str, str]:
    """Extract follower/subscriber/like/following counts from free text."""
    counts: Dict[str, str] = {}
    for value, label in _COUNT_RE.findall(text or ""):
        key = label.lower()
        counts.setdefault(key, value.strip())
    return counts


def _displayed_link(item: dict) -> str:
    link = item.get("link", "") or ""
    displayed = item.get("displayedLink") or item.get("displayed_link")
    if displayed:
        return displayed
    try:
        return urlparse(link).netloc
    except Exception:
        return ""


def _organic_fields(item: dict) -> Dict[str, Any]:
    """Extract every useful field from one organic result."""
    fields: Dict[str, Any] = {
        "title": item.get("title", "") or "",
        "snippet": item.get("snippet", "") or "",
        "link": item.get("link", "") or "",
        "displayed_link": _displayed_link(item),
    }
    if item.get("date"):
        fields["date"] = item["date"]
    if item.get("position") is not None:
        fields["position"] = item["position"]
    sitelinks = item.get("sitelinks") or []
    if sitelinks:
        fields["sitelinks"] = [s.get("title", "") for s in sitelinks if s.get("title")]
    if item.get("attributes"):
        fields["attributes"] = item["attributes"]
    return fields


def _knowledge_graph(data: dict) -> Dict[str, Any]:
    kg = data.get("knowledgeGraph") or {}
    if not kg:
        return {}
    out: Dict[str, Any] = {}
    for key in ("title", "type", "description", "website", "imageUrl"):
        if kg.get(key):
            out[key] = kg[key]
    if kg.get("attributes"):
        out["attributes"] = kg["attributes"]
    return out


# ────────────────────────────────────────────────────────────────────────────
#  Google's hidden links
# ────────────────────────────────────────────────────────────────────────────

# Google sometimes returns this redirect instead of the profile's own address.
_HIDDEN_LINK_MARK = "google.com/goto"

# Platforms whose result titles carry the account as "Name (@handle)".
_TITLE_HANDLE_PLATFORMS = frozenset({"Instagram", "TikTok", "X", "Facebook"})

# The WHOLE title must be a profile's: "Name (@handle)" and then nothing, "..." or a
# platform suffix. Sentence punctuation or a quote before the handle means a post.
_PROFILE_TITLE_RE = re.compile(
    r'^(?!.*[.!?"].{0,3}\(@)[^"]{1,60}?\(@([A-Za-z0-9_.]{2,30})\)\s*(?:[•|/\-–—].*|\.\.\.)?$')
_POST_TITLE_RE = re.compile(
    # "Name on Instagram: ...", a repost, or another account named before the handle.
    r"\bon (?:Instagram|X|TikTok)\s*:|#[Rr]epost\b|(?<!\()@\w")


def _is_hidden_link(link: str) -> bool:
    return _HIDDEN_LINK_MARK in (link or "")


def _profile_url_from_title(title: str, talent: str, platform: str) -> str:
    """
    The profile a hidden link points to, read from the result's own title, or "".

    Not a guessed handle: Google itself printed it, for a result on this platform.
    The name or the handle must still share a word with the talent, so an unrelated
    account's title cannot enter the candidate list this way.
    """
    title = title or ""
    match = _PROFILE_TITLE_RE.match(title)
    if platform not in _TITLE_HANDLE_PLATFORMS or not match or _POST_TITLE_RE.search(title):
        return ""
    handle = match.group(1)
    words = name_words(talent)
    distinctive = [w for w in words if len(w) >= 4] or words
    shown = squash(title.split("(@")[0]) + " " + squash(handle)
    if not any(word in shown for word in distinctive):
        return ""
    return social_urls.profile_url_from_handle(handle, platform)


def _result_for_url(results: List[Dict[str, Any]], url: str) -> Optional[Dict[str, Any]]:
    """The search result that IS this profile page, or None when none of them is."""
    platform = social_urls.platform_from_url(url) or ""
    norm = lambda link: social_urls.normalize_profile_url(link or "", platform).lower()
    handle = social_urls.handle_from_url(url, platform).lstrip("@").lower()
    for result in results:
        link = str(result.get("link") or "")
        if norm(link) == norm(url):
            return result
        if handle and _is_hidden_link(link) and f"@{handle})" in str(result.get("title") or "").lower():
            return result
    return None


# ────────────────────────────────────────────────────────────────────────────
#  Part A — context extraction for an existing URL
# ────────────────────────────────────────────────────────────────────────────

def context_for_url(url: str, top_results: int = 2) -> Dict[str, Any]:
    """
    Search the exact profile URL and return what Google says about THAT profile.

    Only the result that is the profile itself is used. Google also returns pages
    about the same subject, and their text and follower counts used to be read as
    if they belonged to this account. Returns ``{}`` on failure so the caller can
    proceed with what it has.
    """
    if not is_configured() or not url:
        return {}
    if url in _CONTEXT_CACHE:
        return _CONTEXT_CACHE[url]
    try:
        data = serper_search_raw(url, num_results=max(top_results, 5))
    except RuntimeError:
        raise
    except Exception as exc:  # noqa: BLE001
        print(f"  [SERPER] context fetch failed {url[:60]}… : {exc.__class__.__name__}")
        return {}

    organic = data.get("organic", []) or []
    results = [_organic_fields(item) for item in organic[:top_results]]
    kg = _knowledge_graph(data)

    context: Dict[str, Any] = {}
    own = _result_for_url(results, url)
    if own:
        context["serper_title"] = own["title"]
        context["serper_snippet"] = own["snippet"]
        context["serper_results"] = [{**own, "link": url}]
        context.update(_parse_counts(f"{own['title']} {own['snippet']}"))
    if kg:
        context["knowledge_graph"] = kg
    _CONTEXT_CACHE[url] = context
    return context


# ────────────────────────────────────────────────────────────────────────────
#  Part B — backup discovery for a missing platform
# ────────────────────────────────────────────────────────────────────────────

def discover_candidates(
    talent: str,
    platform: str,
    identifiers: str = "",
    top_n: int = 3,
) -> List[dict]:
    """
    Metadata-rich natural-language search for a platform's profile.

    ``identifiers`` is a short string of distinguishing facts (occupation, team,
    sport, nationality, …) that the pipeline builds from the ground-truth
    metadata. Returns up to ``top_n`` candidates shaped like
    ``{url, source, meta{...}}`` with the full Serper metadata attached.
    """
    if not is_configured():
        print("  [SERPER] Skipped — SERPER_API_KEY not set.")
        return []

    term = _PLATFORM_TERM.get(platform, platform)
    ident = (identifiers or "").strip()
    queries = [q for q in (
        f"{talent} {ident} {term}".strip(),
        f"{talent} official {term}",
    ) if q]

    candidates: List[dict] = []
    seen: set = set()
    for query in queries:
        try:
            data = serper_search_raw(query, num_results=10)
        except RuntimeError as exc:
            print(f"  [SERPER] Fatal error on '{query}': {exc}")
            raise
        except Exception as exc:  # noqa: BLE001
            print(f"  [SERPER] Query failed '{query}': {exc}")
            continue

        for item in data.get("organic", []) or []:
            link = item.get("link", "")
            if social_urls.platform_from_url(link) != platform:
                continue
            if not social_urls.is_valid_profile_url(link, platform):
                continue
            norm = social_urls.normalize_profile_url(link, platform)
            if norm in seen:
                continue
            seen.add(norm)
            meta = _organic_fields(item)
            meta.update(_parse_counts(meta.get("title", "") + " " + meta.get("snippet", "")))
            candidates.append({"url": norm, "source": "serper", "meta": meta})
            if len(candidates) >= top_n:
                break
        if len(candidates) >= top_n:
            break
        time.sleep(0.2)

    print(f"  [SERPER] {platform} | '{talent}' -> {len(candidates)} candidate(s)")
    return candidates


# The default, used whenever no custom template is supplied (the Wikipedia flow).
# The name is quoted so Google treats it as an exact phrase — "John Smith"
# site:instagram.com — which keeps the top results on the right person.
DEFAULT_QUERY_TEMPLATE = '"{name}" site:{domain}'

# The placeholders an analyst may use. Single source of truth: build_query
# renders exactly these, and search_options.validate_template rejects anything
# else before a run starts.
TEMPLATE_FIELDS = ("name", "platform", "domain", "category", "subcategory", "prompt")


def build_query(template: str, talent: str, platform: str, domain: str,
                category: str = "", subcategory: str = "", prompt: str = "") -> str:
    """
    Render a search query from a template.

    Unknown placeholders are left as literal text rather than raising, so a
    template that slipped through validation degrades one search instead of
    crashing a run mid-file. ``search_options.validate_template`` is what stops
    a typo reaching this point at all. Collapses whitespace so that an empty
    category doesn't leave a double space in the query.
    """
    values = {
        "name": talent,
        "platform": platform,
        "domain": domain,
        "category": (category or "").strip(),
        "subcategory": (subcategory or "").strip(),
        "prompt": (prompt or "").strip(),
    }
    assert set(values) == set(TEMPLATE_FIELDS)   # keep validation in step
    out = template or DEFAULT_QUERY_TEMPLATE
    for key, value in values.items():
        out = out.replace("{" + key + "}", value)
    return re.sub(r"\s+", " ", out).strip()


def discover_by_site(talent: str, platform: str, top_n: int = 1,
                     query_template: str = "", category: str = "",
                     subcategory: str = "", prompt: str = "",
                     max_results: Optional[int] = None) -> List[dict]:
    """
    Simplified discovery for entities with NO Wikipedia link in the input.

    Runs a targeted ``"<name> site:<platform-domain>"`` search (e.g.
    ``"Valentino Beauty site:instagram.com"``) and returns the TOP profile-URL
    result(s) only, each shaped like :func:`discover_candidates` output
    (``{url, source, meta{...}}``) with the full Serper metadata attached.

    ``max_results`` caps how many of Google's ranked results are examined (the
    Wikipedia flow passes 3 — a real profile almost always ranks in the top 3, and
    looking further mostly adds namesakes). ``None`` examines them all.
    """
    if not is_configured():
        print("  [SERPER] Skipped site-search — SERPER_API_KEY not set.")
        return []

    domains = social_urls.PLATFORMS.get(platform, [])
    domain = domains[0] if domains else ""
    if not domain:
        return []

    # Deep-copy on the way out: callers mutate candidate meta during enrichment,
    # so handing out the cached objects would leak one row's evidence into another.
    query = build_query(query_template or DEFAULT_QUERY_TEMPLATE, talent,
                        platform, domain, category, subcategory, prompt)
    # The template is part of the key: a custom query and the default query are
    # different searches and must not share a cache entry.
    cache_key = (talent.strip().lower(), platform, top_n, query, max_results)
    with _DISCOVERY_LOCK:
        cached = _DISCOVERY_CACHE.get(cache_key)
    if cached is not None:
        print(f"  [SERPER] site-search {platform} | '{talent}' -> {len(cached)} candidate(s) (cached)")
        return copy.deepcopy(cached)

    try:
        data = serper_search_raw(query, num_results=10)
    except RuntimeError as exc:
        print(f"  [SERPER] Fatal error on site-search '{query}': {exc}")
        raise
    except requests.RequestException as exc:
        # Connection/SSL/timeout after retries — surface as an error, NOT an
        # empty result, so the pipeline records "errored" rather than "not found".
        print(f"  [SERPER] site-search connection error '{query}': {exc.__class__.__name__}")
        raise RuntimeError(f"Serper connection error: {exc.__class__.__name__}") from exc
    except Exception as exc:  # noqa: BLE001
        print(f"  [SERPER] site-search failed '{query}': {exc}")
        return []

    # The knowledge-graph panel is ALREADY in this same response — attach it to the
    # chosen candidate (no extra API call) so the LLM gets real identity evidence
    # instead of just a one-line snippet.
    organic = data.get("organic", []) or []
    kg = _knowledge_graph(data)

    # Only look at the top-ranked results when asked (the Wikipedia flow caps at 3).
    ranked = organic[:max_results] if max_results else organic

    candidates: List[dict] = []
    seen: set = set()
    for item in ranked:
        link = item.get("link", "")
        if _is_hidden_link(link):
            opened = _profile_url_from_title(item.get("title", ""), talent, platform)
            if opened:
                print(f"  [SERPER] hidden link read from its title: {opened}")
                link = opened
                item = {**item, "link": link}
        if social_urls.platform_from_url(link) != platform:
            continue
        if not social_urls.is_valid_profile_url(link, platform):
            continue
        norm = social_urls.normalize_profile_url(link, platform)
        if norm in seen:
            continue
        seen.add(norm)
        meta = _organic_fields(item)
        # Counts from this result's own text only: a count from another result is
        # another account's. The knowledge graph lets the LLM confirm identity.
        meta.update(_parse_counts(meta.get("title", "") + " " + meta.get("snippet", "")))
        if kg:
            meta["knowledge_graph"] = kg
        candidates.append({"url": norm, "source": "serper", "meta": meta})
        if len(candidates) >= top_n:
            break

    with _DISCOVERY_LOCK:
        _DISCOVERY_CACHE[cache_key] = copy.deepcopy(candidates)
    print(f"  [SERPER] site-search {platform} | '{talent}' -> {len(candidates)} candidate(s)")
    return candidates
