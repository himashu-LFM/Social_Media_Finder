"""
apify_service.py  —  Apify "Social Media Finder" integration
============================================================

Calls a configurable Apify actor to discover social-profile links for a
talent, then normalises the actor's output into per-platform candidate links.

The actor is intentionally NOT hard-coded: different Apify social-finder
actors return different JSON shapes, so this module is *schema-agnostic*. It
runs the actor synchronously, then scans every returned dataset item for
recognised social-profile URLs (via :mod:`social_urls`) and, when possible,
attaches the item's own profile metadata (username, display name, bio,
verified flag, follower count) to the candidate.

Environment variables (set the real values in .env):
    APIFY_TOKEN            Apify API token (required to call the actor)
    APIFY_ACTOR_ID         Actor id or "user~actor-name" slug (required)
    APIFY_ACTOR_INPUT      Optional JSON input template. May contain the
                           placeholders {name} and {website}. Defaults to
                           '{"name": "{name}"}'.
    APIFY_TIMEOUT_SECONDS  Sync-run timeout (default 120)

Returns per talent:
    {platform: [ {url, source, meta{...}}, ... ]}
Only platforms that actually resolve to a profile URL appear — missing
platforms are simply absent (never forced).
"""

from __future__ import annotations

import json
import os
from typing import Any, Dict, List, Optional

import requests

from app.discovery import aggregators
from app.discovery import bio_links as bio_link_service
from app.platforms import social_urls
from app.common.retry import request_with_retry
from app.common.concurrency import CtxThreadPoolExecutor
from app.common import cost

APIFY_TOKEN = os.environ.get("APIFY_TOKEN", "").strip()
APIFY_ACTOR_ID = os.environ.get("APIFY_ACTOR_ID", "").strip()
APIFY_ACTOR_INPUT = os.environ.get("APIFY_ACTOR_INPUT", "").strip()
# Per-run wait on run-sync-get-dataset-items. The actor is KILLED at this ceiling
# and the endpoint returns 400, so it must comfortably exceed a chunk's real
# runtime. A 5-name chunk was overrunning 120s (returned as a 400 "timed out" and
# counted as 0 results); 300s leaves headroom for a slow chunk.
APIFY_TIMEOUT_SECONDS = int(os.environ.get("APIFY_TIMEOUT_SECONDS", "300"))
# Batch settings: how many names per actor run, and how many runs in parallel.
# The actor times out on large runs, so we keep chunks small and get throughput
# from running several chunks concurrently. A chunk that still fails is auto-split
# (see _run_chunk), so a bad name never wipes out a whole batch. Kept at 3 (not 5)
# because a 5-name chunk could exceed the timeout; fewer names per run finish well
# inside it.
APIFY_CHUNK_SIZE = max(1, int(os.environ.get("APIFY_CHUNK_SIZE", "3")))
APIFY_CHUNK_WORKERS = max(1, int(os.environ.get("APIFY_CHUNK_WORKERS", "4")))

_APIFY_BASE = "https://api.apify.com/v2"

# ── Instagram cookieless reader (custom / non-Wikipedia mode) ────────────────
# A SEPARATE actor from APIFY_ACTOR_ID: reads one Instagram profile's bio behind
# cookies (which anonymous scraping can't). Its input shape is actor-specific,
# so it is templated via APIFY_INSTAGRAM_INPUT ({username} placeholder).
APIFY_INSTAGRAM_ACTOR_ID = os.environ.get("APIFY_INSTAGRAM_ACTOR_ID", "").strip()
APIFY_INSTAGRAM_INPUT = os.environ.get("APIFY_INSTAGRAM_INPUT", "").strip()

# ── YouTube channel reader (backup) ──────────────────────────────────────────
# Used only when the channel page itself cannot be read. Priced per channel; the
# better-known channel actors charge per video.
APIFY_YOUTUBE_ACTOR_ID = os.environ.get(
    "APIFY_YOUTUBE_ACTOR_ID", "apidojo~youtube-channel-information-scraper").strip()

# Socials this actor supports (matches the tri_angle/social-media-finder enum).
_DEFAULT_SOCIALS = ["instagram", "facebook", "tiktok", "youtube"]

# Case-insensitive key hints used to pull profile metadata off a dataset item.
_META_KEYS: Dict[str, List[str]] = {
    "username": ["username", "handle", "userName", "screenName", "screen_name"],
    "display_name": ["fullName", "name", "displayName", "title", "full_name"],
    "bio": ["biography", "bio", "description", "about"],
    "verified": ["verified", "isVerified", "is_verified"],
    "followers": ["followersCount", "followers", "followers_count", "subscriberCount"],
    "private": ["private", "isPrivate", "is_private"],
}


def is_configured() -> bool:
    """True when both the token and actor id are present in the environment."""
    return bool(APIFY_TOKEN and APIFY_ACTOR_ID)


def _configured_socials() -> List[str]:
    """Socials list from the env template if the user set one, else the default."""
    if APIFY_ACTOR_INPUT:
        try:
            tpl = json.loads(APIFY_ACTOR_INPUT.replace("{name}", "x").replace("{website}", ""))
            socials = tpl.get("socials")
            if isinstance(socials, list) and socials:
                return socials
        except json.JSONDecodeError:
            pass
    return list(_DEFAULT_SOCIALS)


def _actor_input(names: List[str]) -> dict:
    """
    Build the actor input for one or many names. Built as a real dict (then
    JSON-encoded by requests), so names containing quotes/backslashes can never
    corrupt the payload — that previously caused Apify to return nothing.
    """
    return {"profileNames": list(names), "socials": _configured_socials()}


def _run_actor(actor_input: dict) -> List[dict]:
    """Run the main actor (APIFY_ACTOR_ID) synchronously. Thin wrapper over
    _run_named_actor so the run + unwrap + cost-recording logic lives in one place."""
    return _run_named_actor(APIFY_ACTOR_ID, actor_input)


# ── Instagram cookieless reader ──────────────────────────────────────────────
# IG serves logged-out scrapers a stripped page, so a cookie-backed Apify actor
# reads the bio; we then classify its links and follow any Linktree among them.

def instagram_configured() -> bool:
    """True when the token and a dedicated Instagram actor id are both set."""
    return bool(APIFY_TOKEN and APIFY_INSTAGRAM_ACTOR_ID)


# Per-run cache of the raw Instagram actor item, keyed by username. Reading a
# profile for VALIDATION (its own name/bio) and for BIO-LINK sourcing (the links
# it lists) then costs ONE actor run, not two. Cleared per run via clear_cache().
_IG_ITEM_CACHE: Dict[str, Optional[dict]] = {}
# Accounts the batch reader already failed on this run, so they are not paid for again.
_IG_UNREADABLE: set = set()
_YT_CACHE: Dict[str, Dict[str, Any]] = {}


def clear_cache() -> None:
    """Drop the per-run profile caches (call at the start of each run)."""
    _IG_ITEM_CACHE.clear()
    _IG_UNREADABLE.clear()
    _YT_CACHE.clear()


def _fetch_instagram_item(username: str) -> Optional[dict]:
    """Run the Instagram actor once per username (cached) and return its item, or
    None when the run failed or the actor reported an error. Never raises."""
    if username in _IG_ITEM_CACHE:
        return _IG_ITEM_CACHE[username]
    item: Optional[dict] = None
    try:
        items = _run_named_actor(APIFY_INSTAGRAM_ACTOR_ID, _instagram_input(username))
        cand = items[0] if items else None
        if isinstance(cand, dict) and cand.get("error"):
            print(f"  [APIFY-IG] {username}: actor error {cand.get('error')}")
        elif isinstance(cand, dict):
            item = cand
    except Exception as exc:  # noqa: BLE001 — reading must never raise
        print(f"  [APIFY-IG] run failed for {username}: {exc.__class__.__name__}")
    # Cache only a successful read. A transient failure is NOT cached, so a later
    # caller (e.g. bio-link sourcing after validation) can retry rather than
    # inheriting the failure.
    if item is not None:
        _IG_ITEM_CACHE[username] = item
    return item


def instagram_profile(profile_url: str) -> Dict[str, Any]:
    """Read an Instagram profile's OWN metadata — display name, bio, username —
    so a supplied handle can be confirmed to belong to the talent. Returns {} when
    Apify is unconfigured or the profile can't be read. Never raises."""
    if not instagram_configured() or not profile_url:
        return {}
    username = social_urls.handle_from_url(profile_url, "Instagram").lstrip("@")
    if not username:
        return {}
    item = _fetch_instagram_item(username)
    return _instagram_meta(item) if isinstance(item, dict) else {}


def _instagram_meta(item: dict) -> Dict[str, Any]:
    """The account's own name, bio, privacy, category and the profiles its bio links to."""
    meta = _get_meta(item)
    if not meta.get("verified"):
        meta.pop("verified", None)          # "no badge" is not evidence of anything
    category = str(item.get("category") or item.get("category_name") or "").strip()
    if category:
        meta["instagram_category"] = category
    links = bio_link_service.links_by_platform(_instagram_link_sources(item)[1],
                                               exclude_platform="Instagram")
    if links:
        meta["profile_links"] = links
    return meta


def instagram_profiles(profile_urls: List[str]) -> Dict[str, Dict[str, Any]]:
    """Read several Instagram accounts in ONE actor run: ``{url: metadata}`` for those
    that opened. Used for accounts the search found. Never raises."""
    if not instagram_configured():
        return {}
    names = {url: social_urls.handle_from_url(url, "Instagram").lstrip("@").lower()
             for url in profile_urls}
    wanted = [n for n in dict.fromkeys(names.values())
              if n and n not in _IG_ITEM_CACHE and n not in _IG_UNREADABLE]
    if wanted:
        try:
            runs = _instagram_batch_inputs(wanted)
            items = [item for run in runs
                     for item in _run_named_actor(APIFY_INSTAGRAM_ACTOR_ID, run)]
        except Exception as exc:  # noqa: BLE001 — reading must never raise
            print(f"  [APIFY-IG] run failed for {', '.join(wanted)}: {exc.__class__.__name__}")
            items = []
        for item in items:
            name = str(item.get("username") or "").lower() if isinstance(item, dict) else ""
            if name in wanted and not item.get("error"):
                _IG_ITEM_CACHE[name] = item
        _IG_UNREADABLE.update(n for n in wanted if n not in _IG_ITEM_CACHE)
    return {url: _instagram_meta(_IG_ITEM_CACHE[name]) for url, name in names.items()
            if isinstance(_IG_ITEM_CACHE.get(name), dict)}


def youtube_profile(channel_url: str) -> Dict[str, Any]:
    """A channel's own name, description and links from the backup actor: ``{display_name,
    bio, channel_id, links}``, or {} when it cannot be read. Never raises."""
    if not (APIFY_TOKEN and APIFY_YOUTUBE_ACTOR_ID) or not channel_url:
        return {}
    if channel_url in _YT_CACHE:
        return _YT_CACHE[channel_url]
    meta: Dict[str, Any] = {}
    try:
        items = _run_named_actor(APIFY_YOUTUBE_ACTOR_ID,
                                 {"startUrls": [channel_url], "maxItems": 1})
        item = items[0] if items and isinstance(items[0], dict) else {}
        if item.get("name") and item.get("handle"):   # a channel that does not exist has no handle
            meta = {"display_name": item["name"], "bio": str(item.get("description") or "")[:400],
                    "channel_id": item.get("id"),
                    "links": [str(u) for u in item.get("links") or []]}
    except Exception as exc:  # noqa: BLE001 — reading must never raise
        print(f"  [APIFY-YT] run failed for {channel_url}: {exc.__class__.__name__}")
    if meta:
        _YT_CACHE[channel_url] = meta
    return meta


def _run_named_actor(actor_id: str, actor_input: dict) -> List[dict]:
    """Run a specific actor synchronously; same response handling as _run_actor."""
    url = f"{_APIFY_BASE}/acts/{actor_id}/run-sync-get-dataset-items"
    params = {"token": APIFY_TOKEN, "timeout": APIFY_TIMEOUT_SECONDS}
    resp = request_with_retry(
        "POST", url, params=params, json=actor_input,
        timeout=APIFY_TIMEOUT_SECONDS + 15,
    )
    resp.raise_for_status()
    data = resp.json()
    if isinstance(data, dict):
        for key in ("items", "results", "data"):
            if isinstance(data.get(key), list):
                items = data[key]
                break
        else:
            items = [data]
    else:
        items = data if isinstance(data, list) else []
    # Cost (estimate): priced per result, per actor id.
    cost.record_apify(actor_id, runs=1, results=len(items))
    return items


def _instagram_input(username: str) -> dict:
    """Actor input for one username. Override the shape via APIFY_INSTAGRAM_INPUT
    (a JSON template using ``{username}``) when the chosen actor expects a
    different key, e.g. '{"directUrls": ["https://www.instagram.com/{username}/"]}'."""
    if APIFY_INSTAGRAM_INPUT:
        try:
            return json.loads(APIFY_INSTAGRAM_INPUT.replace("{username}", username))
        except json.JSONDecodeError:
            pass
    return {"usernames": [username]}


def _instagram_batch_inputs(usernames: List[str]) -> List[dict]:
    """Actor input for several usernames: one run when the input takes a list of them,
    else one run each."""
    single = _instagram_input("{username}")
    if single.get("usernames") == ["{username}"]:
        return [{**single, "usernames": list(usernames)}]
    return [_instagram_input(u) for u in usernames]


def _instagram_link_sources(item: dict) -> "tuple[List[str], str]":
    """Return ``(outbound urls, text blob)`` harvested from one dataset item.

    Pulls the bio's outbound links (``bio_links[].url`` / ``lynx_url`` and
    ``external_url``) plus the biography text, tolerant of missing keys. The
    blob is fed to the same classifier the HTML path uses; the url list is what
    we scan for aggregators to follow.
    """
    urls: List[str] = []
    bio_links_field = item.get("bio_links")
    if isinstance(bio_links_field, list):
        for entry in bio_links_field:
            if isinstance(entry, dict):
                u = entry.get("url") or entry.get("lynx_url")
                if u:
                    urls.append(str(u))
    ext = item.get("external_url")
    if ext:
        urls.append(str(ext))
    bio = item.get("biography") or ""
    bwe = item.get("biography_with_entities")
    if not bio and isinstance(bwe, dict) and bwe.get("raw_text"):
        bio = str(bwe["raw_text"])
    return urls, "\n".join(urls + [str(bio)])


def instagram_bio_links(profile_url: str) -> Dict[str, str]:
    """
    Read an Instagram profile via the cookieless Apify actor and return
    ``{platform: profile_url}`` for the OTHER platforms it links to — following
    any Linktree/aggregator in the bio to recover handles IG lists only there.
    First-found wins, so a handle stated directly is never overwritten by an
    aggregator's copy.

    Fail-soft: returns ``{}`` when the actor is unconfigured, the profile can't
    be read, or nothing usable is found. Never raises.
    """
    if not instagram_configured() or not profile_url:
        return {}
    username = social_urls.handle_from_url(profile_url, "Instagram").lstrip("@")
    if not username:
        return {}
    item = _fetch_instagram_item(username)
    if not isinstance(item, dict):
        return {}

    agg_urls, blob = _instagram_link_sources(item)
    found = bio_link_service.links_by_platform(
        blob, exclude_platform="Instagram", exclude_url=profile_url
    )
    for u in agg_urls:
        if aggregators.is_aggregator(u):
            for platform, url in aggregators.follow(
                u, exclude_platform="Instagram", exclude_url=profile_url
            ).items():
                found.setdefault(platform, url)
    if found:
        print(f"  [APIFY-IG] {username} -> {', '.join(sorted(found))}")
    return found


def _get_meta(item: dict) -> Dict[str, Any]:
    """Pull recognised profile-metadata fields off a dataset item."""
    lowered = {str(k).lower(): v for k, v in item.items()}
    meta: Dict[str, Any] = {}
    for out_key, candidates in _META_KEYS.items():
        for cand in candidates:
            if cand.lower() in lowered and lowered[cand.lower()] not in (None, ""):
                meta[out_key] = lowered[cand.lower()]
                break
    return meta


def _iter_strings(node: Any):
    """Yield every string value found anywhere in a nested JSON structure."""
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for value in node.values():
            yield from _iter_strings(value)
    elif isinstance(node, list):
        for value in node:
            yield from _iter_strings(value)


def _collect_candidates(items: List[dict]) -> Dict[str, List[dict]]:
    """Scan actor output for profile URLs and group them by platform."""
    by_platform: Dict[str, List[dict]] = {}
    seen: Dict[str, set] = {}

    def add(url: str, meta: Dict[str, Any]) -> None:
        platform = social_urls.platform_from_url(url)
        if not platform or not social_urls.is_valid_profile_url(url, platform):
            return
        if bio_link_service.is_platform_chrome(url, platform):
            return   # site furniture the actor scraped off the page, not a profile
        norm = social_urls.normalize_profile_url(url, platform)
        bucket = seen.setdefault(platform, set())
        if norm in bucket:
            return
        bucket.add(norm)
        by_platform.setdefault(platform, []).append(
            {"url": norm, "source": "apify", "meta": meta}
        )

    for item in items:
        item_meta = _get_meta(item) if isinstance(item, dict) else {}
        for value in _iter_strings(item):
            if value.startswith("http"):
                add(value, item_meta)

        # A bio rarely writes a full URL. "yt: youtube.com/@kako" and
        # "https:\/\/x.com\/kako" inside a JSON blob both name a real profile
        # and neither starts with "http", so the loop above skips them — and on
        # Instagram the bio is the ONLY place the other platforms appear.
        bio = str(item_meta.get("bio") or "")
        if bio:
            for platform, url in bio_link_service.links_by_platform(bio).items():
                add(url, {**item_meta, "found_in_profile_bio": True})

    return by_platform


def _item_name(item: dict) -> str:
    """The profile name the actor echoes back for a result row."""
    if not isinstance(item, dict):
        return ""
    for key in ("inputProfileName", "profileName", "query", "input"):
        val = item.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _run_chunk(chunk: List[str]) -> List[dict]:
    """
    Run one actor call for a chunk of names. If it fails (the actor 400s or
    times out on a too-large / problematic chunk), split the chunk in half and
    retry each half — so the failure self-heals down to per-name calls instead
    of losing the whole chunk. Never raises (returns [] only for a single name
    that genuinely fails).
    """
    try:
        return _run_actor(_actor_input(chunk))
    except (requests.Timeout, requests.HTTPError, requests.ConnectionError) as exc:
        detail = getattr(getattr(exc, "response", None), "status_code", exc.__class__.__name__)
        if len(chunk) > 1:
            mid = len(chunk) // 2
            print(f"  [APIFY] chunk of {len(chunk)} failed ({detail}) — splitting and retrying.")
            return _run_chunk(chunk[:mid]) + _run_chunk(chunk[mid:])
        print(f"  [APIFY] name '{chunk[0]}' failed ({detail}).")
        return []
    except Exception as exc:  # noqa: BLE001 — never let Apify abort the run
        print(f"  [APIFY] Chunk call failed: {exc.__class__.__name__}: {exc}")
        return []


def find_social_links_batch(names: List[str]) -> Dict[str, Dict[str, List[dict]]]:
    """
    Discover social-profile candidates for MANY talents in one batched pass.

    Names are sent to the actor in chunks (APIFY_CHUNK_SIZE) with a few chunks
    running in parallel (APIFY_CHUNK_WORKERS), instead of one actor run per
    talent — this removes most of the per-run overhead. Results are grouped back
    to each talent by the actor's echoed profile name.

    Returns ``{talent_name: {platform: [candidate, ...]}}``.
    """
    clean = [n for n in dict.fromkeys(n.strip() for n in names) if n]
    empty = {n: {} for n in clean}
    if not clean or not is_configured():
        if not is_configured():
            print("  [APIFY] Skipped — APIFY_TOKEN / APIFY_ACTOR_ID not set.")
        return empty

    chunks = [clean[i:i + APIFY_CHUNK_SIZE] for i in range(0, len(clean), APIFY_CHUNK_SIZE)]
    workers = min(APIFY_CHUNK_WORKERS, len(chunks))

    all_items: List[dict] = []
    if workers <= 1:
        for chunk in chunks:
            all_items.extend(_run_chunk(chunk))
    else:
        with CtxThreadPoolExecutor(max_workers=workers) as pool:
            for items in pool.map(_run_chunk, chunks):
                all_items.extend(items)

    # Group items back to each requested talent by the echoed name.
    lookup = {n.lower(): n for n in clean}
    grouped: Dict[str, List[dict]] = {n: [] for n in clean}
    for item in all_items:
        echoed = _item_name(item).lower()
        target = lookup.get(echoed)
        if target:
            grouped[target].append(item)

    results = {n: _collect_candidates(items) for n, items in grouped.items()}
    total = sum(len(c) for r in results.values() for c in r.values())
    print(f"  [APIFY] Batch: {len(clean)} name(s) in {len(chunks)} chunk(s) -> "
          f"{total} candidate link(s)")
    return results


def find_social_links(talent: str, website: str = "") -> Dict[str, List[dict]]:
    """Single-talent convenience wrapper around :func:`find_social_links_batch`."""
    return find_social_links_batch([talent]).get(talent.strip(), {})
