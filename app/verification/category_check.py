"""
category_check.py  —  Does a found account fit the client's category and title?
================================================================================

The search is by name only, so "Martin" the TV show and Martin the actor return the
same accounts. The record's own category ("TV Shows", "Talent", …) tells them apart.
These checks read what an account says about itself — display name and bio, or that
account's own Google result when the page is unreadable — and never search anything.

They say what KIND of account it is, not WHOSE it is: "ok" is permission to go on to
the ordinary checks, never a reason to verify.
"""

from __future__ import annotations

import re
from typing import Any, Collection, Dict, List

from app.common.names import name_words, squash, strip_release_year
from app.platforms import social_urls

KIND_OK = "ok"
KIND_MISMATCH = "mismatch"
KIND_UNKNOWN = "unknown"

#: Categories that name a work rather than a person or an organisation.
WORK_CATEGORIES = frozenset({"movies", "tv shows", "video game", "podcasts"})

#: Categories where, without a Wikipedia match, an account must clearly show the title.
#: "sports" covers events such as "3 Point Contest".
TITLE_CATEGORIES = frozenset({"movies", "tv shows", "video game", "sports"})

#: A single-word name shorter than this is too common for a shared handle to prove.
SHORT_NAME_LENGTH = 10

_FORMAT_WORDS = frozenset({
    "movie", "movies", "film", "films", "tv", "television", "show", "series", "season",
    "episode", "episodes", "sitcom", "podcast", "pod", "game", "games", "trailer",
    "documentary", "doc", "anime", "miniseries", "franchise", "docuseries",
})
# Format words that people and bands also use in their own names ("The Game", "TV on
# the Radio"), so they do not mark a Talent record's account as a title.
_FORMAT_WORDS_PEOPLE_USE = frozenset({
    "tv", "show", "podcast", "pod", "game", "games", "film", "films",
})
# Words that say nothing about which title an account belongs to.
_NEUTRAL_WORDS = _FORMAT_WORDS | frozenset({
    "official", "the", "a", "an", "of", "and", "on", "us", "uk", "usa", "global", "page",
    "account", "channel", "hq", "netflix", "hulu", "hbo", "max", "bravo", "fox", "nbc",
    "abc", "cbs", "prime", "video", "disney", "apple", "peacock", "paramount", "amc", "bbc",
})
_SMALL_WORDS = frozenset({"the", "a", "an", "of", "and"})

_FORMAT_RE = re.compile(
    r"\b(?:movie|film|tv|show|series|seasons?|episodes?|sitcom|podcast|game|trailer|"
    r"documentary|anime|docuseries|premieres?|streaming|stream|now playing|"
    r"in (?:theaters|theatres|cinemas)|only in|watch (?:now|on)|new episodes?|steam|"
    r"playstation|xbox|nintendo)\b", re.I)
_PERSON_RE = re.compile(
    r"\b(?:actor|actress|comedian|singer|songwriter|rapper|musician|dj|journalist|reporter|"
    r"anchor|host|author|writer|politician|senator|congress(?:man|woman)|governor|athlete|"
    r"player|coach|model|influencer|creator|entrepreneur|filmmaker|director|producer|mom|dad|"
    r"wife|husband|father|mother|he/him|she/her|i am|i'm|my (?:life|music|book|new)|"
    r"artist|record label|bookings?|\d{2}[ -]years?[ -]old)\b", re.I)
_WORK_ENTITY_RE = re.compile(
    r"\b(?:film|television|tv|series|miniseries|video game|podcast|anime|sitcom)\b", re.I)
# Instagram's own category for an account. Accounts often have none and some are odd, so
# it only rules an account out: a film's account is never a "Musician/band".
_IG_WORK_RE = re.compile(r"\b(?:movie|film|tv show|tv season|tv series|episode|video game|"
                         r"podcast|fictional character)\b", re.I)
_IG_NOT_A_TITLE_RE = re.compile(
    r"\b(?:musician|band|artist|singer|rapper|dj|athlete|actor|actress|comedian|model|"
    r"blogger|creator|influencer|politician|author|writer|journalist|public figure|coach|"
    r"chef|dancer|photographer|entrepreneur|restaurant|cafe|bar|hotel|food|clothing|shop|"
    r"store|beauty|fitness|gym|real estate|church|school|college|university|sports team|"
    r"product/service|local business|company|doctor|medical)\b", re.I)
_NETWORK_IN_HANDLE_RE = re.compile(
    r"(?:on|official)?(?:netflix|hulu|hbo|hbomax|bravo|peacock|paramount|paramountplus|amc|"
    r"bbc|abc|nbc|cbs|starz|disneyplus|appletv|primevideo)(?:official)?")
_MENTION_RE = re.compile(r"\(?@[\w.]+\)?")
# Where the account name ends in a Google result title: "Name (@handle) • Instagram".
_TITLE_NAME_END_RE = re.compile(r"\(@|[•|]| - ")

# The client, the client's own profile, or a declared source vouches for these.
_VOUCHED_SOURCES = frozenset({"input", "wikidata", "official_website", "bio"})


def categories(category: str) -> set:
    """One cell can hold several: "TV Shows, Movies"."""
    return {part.strip() for part in (category or "").lower().split(",") if part.strip()}


def wiki_conflicts_with_category(category: str, is_person: bool, entity_type: str) -> bool:
    """True when the Wikipedia entity is a person for a title, or a title for a talent.
    A band or duo is a talent, so only works conflict with "Talent"."""
    parts = categories(category)
    if parts and parts <= WORK_CATEGORIES:
        return is_person
    if parts == {"talent"}:
        return not is_person and bool(_WORK_ENTITY_RE.search(entity_type or ""))
    return False


def account_text(cand: Dict[str, Any]) -> Dict[str, str]:
    """What the account calls itself: its page, else its own Google result."""
    meta = cand.get("meta") or {}
    title = str(meta.get("title") or meta.get("serper_title") or "")
    return {
        "display_name": str(meta.get("display_name")
                            or _TITLE_NAME_END_RE.split(title)[0].strip()),
        "bio": str(meta.get("bio") or meta.get("snippet") or meta.get("serper_snippet") or ""),
    }


def _instagram_category(cand: Dict[str, Any]) -> str:
    return str((cand.get("meta") or {}).get("instagram_category") or "")


def _named_as_a_work(name: str, shown: str, cand: Dict[str, Any]) -> bool:
    """Does the account's name, handle or Instagram category say it is a film, show or
    game? The title's own words do not count."""
    if _FORMAT_RE.search(re.sub(re.escape(name), " ", shown, flags=re.I)):
        return True
    rest = _handle(cand).replace(squash(name), "", 1)
    return bool(re.search(r"(?:movie|film|game|tv|show|series|podcast)", rest)
                or _NETWORK_IN_HANDLE_RE.fullmatch(rest)      # "lupin_netflix"
                or _IG_WORK_RE.search(_instagram_category(cand)))


def _handle_is_the_title(name: str, cand: Dict[str, Any]) -> bool:
    """The handle is the title, give or take words such as "official" or "movie"."""
    core = re.sub(r"^the", "", squash(strip_release_year(name)))
    return bool(core) and bool(re.fullmatch(
        r"(?:official|the)*" + re.escape(core)
        + r"(?:official|movie|film|tv|show|series|podcast|game|\d+)*", _handle(cand)))


def _one_word_title_kind(name: str, shown: str, cand: Dict[str, Any],
                         about_a_work: bool, is_person: bool) -> str:
    """
    "Hershey", "Martin", "Storm": a name search returns companies, people and bands, and
    a post about the film is not proof. The account's own name, handle or category has to
    say it is a film or show, or its own page has to, under exactly this title.
    """
    if _named_as_a_work(name, shown, cand):
        return KIND_OK                       # its bio may still name an actor or producer
    if is_person:
        return KIND_MISMATCH
    if _extra_words(name, shown) and not (about_a_work and _handle_is_the_title(name, cand)):
        return KIND_MISMATCH
    read_on_its_page = bool((cand.get("meta") or {}).get("bio"))
    return KIND_OK if about_a_work and read_on_its_page else KIND_UNKNOWN


def _extra_words(name: str, shown: str) -> List[str]:
    """Words in the account's name that are not the title's: "Lawrence" for "Martin"."""
    want = set(name_words(name))
    return [w for w in name_words(shown)
            if w not in want and w not in _NEUTRAL_WORDS and not w.isdigit()]


def account_kind(name: str, category: str, cand: Dict[str, Any]) -> str:
    """KIND_OK / KIND_MISMATCH / KIND_UNKNOWN for one account against the category."""
    parts = categories(category)
    text = account_text(cand)
    name = strip_release_year(name)
    shown, bio = _MENTION_RE.sub("", text["display_name"]), text["bio"]
    if not (parts & WORK_CATEGORIES or "talent" in parts):
        return KIND_OK
    listed_as = _instagram_category(cand)
    if (parts & (WORK_CATEGORIES - {"podcasts"}) and _IG_NOT_A_TITLE_RE.search(listed_as)
            and not _IG_WORK_RE.search(listed_as)):
        return KIND_MISMATCH
    if not shown and not bio:
        return KIND_UNKNOWN

    want = set(name_words(name))
    # The title's own words say nothing about the owner: "Wife and Dog".
    is_person = bool(_PERSON_RE.search(
        re.sub(r"[^\W_]+", lambda w: " " if set(name_words(w.group())) <= want else w.group(), bio)))
    if parts & WORK_CATEGORIES:
        # The title itself may hold a format word, so it is blanked out first.
        about_a_work = bool(_FORMAT_RE.search(
            re.sub(re.escape(name), " ", f"{shown} . {bio}", flags=re.I)))
        if len(want - _NEUTRAL_WORDS) <= 1:
            return _one_word_title_kind(name, shown, cand, about_a_work, is_person)
        if about_a_work and not is_person:
            return KIND_OK
        return KIND_UNKNOWN if is_person and not about_a_work else KIND_OK

    named_as_a_work = ((set(name_words(shown))
                        & (_FORMAT_WORDS - _FORMAT_WORDS_PEOPLE_USE)) - want
                       or _IG_WORK_RE.search(listed_as))
    return KIND_MISMATCH if named_as_a_work and not is_person else KIND_OK


def _is_the_wrong_account_seen_elsewhere(name: str, category: str, kind: str,
                                         cand: Dict[str, Any]) -> bool:
    """For a handle that is the wrong kind on another platform: is this the same account?
    Yes when nothing here says otherwise, or when a one-word title's account carries
    another name ("Martin Lawrence") and only its text mentions some show."""
    if kind == KIND_UNKNOWN:
        return True
    title = strip_release_year(name)
    shown = _MENTION_RE.sub("", account_text(cand)["display_name"])
    return bool(categories(category) & WORK_CATEGORIES
                and len(set(name_words(title)) - _NEUTRAL_WORDS) <= 1
                and _extra_words(title, shown))


def is_vouched_for(cand: Dict[str, Any]) -> bool:
    meta = cand.get("meta") or {}
    return bool(cand.get("source") in _VOUCHED_SOURCES or meta.get("anchor_handle_match")
                or meta.get("backlink_to_client_profile"))


def wrong_kind_handles(name: str, category: str, candidates: List[dict]) -> set:
    """Handles of the accounts here that show they are the wrong kind."""
    return {_handle(c) for c in candidates
            if not is_vouched_for(c) and account_kind(name, category, c) == KIND_MISMATCH}


def split_by_category(name: str, category: str, candidates: List[dict],
                      wrong_elsewhere: Collection[str] = ()) -> "tuple[List[dict], set]":
    """
    ``(candidates that fit, urls of the kept ones whose category is unclear)``.

    Accounts of the wrong kind are left out. An unclear one stays, but the caller must
    not let it be Verified. ``wrong_elsewhere`` holds handles that are the wrong kind on
    another platform: @martinlawrence is the actor on TikTok, so on Instagram too.
    """
    kept: List[dict] = []
    unclear: set = set()
    for cand in candidates:
        kind = KIND_OK
        if not is_vouched_for(cand):
            kind = account_kind(name, category, cand)
            if (_handle(cand) in wrong_elsewhere
                    and _is_the_wrong_account_seen_elsewhere(name, category, kind, cand)):
                kind = KIND_MISMATCH
        if kind == KIND_MISMATCH:
            print(f"  [CATEGORY] '{name}' ({category}) -> dropped {cand.get('url', '')}: "
                  f"'{account_text(cand)['display_name'][:40]}' does not fit the category")
            continue
        if kind == KIND_UNKNOWN:
            unclear.add(cand.get("url", ""))
        kept.append(cand)
    return kept, unclear


def wrong_category_reason(category: str, candidates: List[dict]) -> str:
    return (f"The accounts found do not fit the category '{category}'. "
            f"Closest: {candidates[0].get('url', '')}")


def unclear_category_reason(category: str) -> str:
    return f"The account does not show that it belongs to the category '{category}'."


def _handle(cand: Dict[str, Any]) -> str:
    url = str(cand.get("url") or "")
    return squash(social_urls.handle_from_url(url, social_urls.platform_from_url(url) or ""))


def _title_words(name: str) -> set:
    return set(name_words(strip_release_year(name))) - _SMALL_WORDS


def _distinctive(words: set) -> set:
    return {w for w in words if w not in _NEUTRAL_WORDS and len(w) > 2}


def names_no_title_word(name: str, cand: Dict[str, Any]) -> bool:
    """True when neither the account's name nor its handle holds one distinctive word of
    the title — a studio or distributor account rather than the title's own."""
    distinctive = _distinctive(_title_words(name))
    shown = squash(account_text(cand)["display_name"]) + " " + _handle(cand)
    return bool(distinctive) and not any(w in shown for w in distinctive)


def shows_title(name: str, cand: Dict[str, Any]) -> bool:
    """
    Does the account clearly belong to this title? Used when there is no Wikipedia
    record, where sharing one word of the title used to be enough.

    The order matters: the full title anywhere in its text settles it; a display name
    that shares no word with the title rules it out before the handle is considered.
    """
    meta = cand.get("meta") or {}
    want = _title_words(name)
    text = " ".join(str(meta.get(k) or "") for k in
                    ("display_name", "bio", "title", "serper_title"))
    if want <= set(name_words(_MENTION_RE.sub(" ", text))):
        return True

    handle = _handle(cand)
    shown_name = account_text(cand)["display_name"]
    shown = set(name_words(shown_name)) - _SMALL_WORDS
    if shown and not shown & want and squash(shown_name) != handle:
        return False

    # "TheLandOnHulu": every word of a longer title is in the handle.
    if len(want) >= 2 and all(w in handle for w in want):
        return True
    # "Kringles Movie": only title words and neutral words, and it says it is a title.
    says_it_is_a_work = bool(shown & _FORMAT_WORDS) or bool(
        re.search(r"(?:movie|film|game|tv|show|series|podcast)$", handle))
    if (says_it_is_a_work and shown & _distinctive(want)
            and all(w in want or w in _NEUTRAL_WORDS or w.isdigit() for w in shown)):
        return True
    return _handle_is_the_title(name, cand)


def is_short_single_name(name: str) -> bool:
    words = set(name_words(name))
    return len(words) == 1 and len(next(iter(words))) < SHORT_NAME_LENGTH


def handle_is_the_name(name: str, url: str) -> bool:
    return _handle({"url": url}) == squash(name)
