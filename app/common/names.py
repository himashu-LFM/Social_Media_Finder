"""Helpers for comparing names written in different ways."""

from __future__ import annotations

import re
import unicodedata
from typing import List

# Bracketed years only: "1917" and "Blade Runner 2049" carry a year in the name.
_BRACKETED_YEAR_RE = re.compile(r"\s*\((?:19|20)\d{2}\)")


def fold_accents(text: str) -> str:
    """Drop accents. NFD, not NFKD: NFKD also rewrites "™" to the letters "TM"."""
    return "".join(c for c in unicodedata.normalize("NFD", text or "")
                   if not unicodedata.combining(c))


def strip_release_year(name: str) -> str:
    """Remove a bracketed year. A name that is nothing but a year is left alone."""
    return _BRACKETED_YEAR_RE.sub("", name or "").strip() or (name or "")


# Not countries: "Spotify (Japan)" is a different account from "Spotify".
_BRACKETED_QUALIFIER_RE = re.compile(
    r"\s*\((?:netflix|hulu|hbo(?: max)?|max|amc\+?|britbox|shudder|peacock|starz|showtime|"
    r"(?:amazon )?prime(?: video)?|amazon|apple tv\+?|disney\+?|paramount\+?|bbc|itv|tubi|"
    r"roku|crunchyroll|nbc|abc|cbs|fox|bravo|lifetime|hallmark|"
    r"comedian|actor|actress|artist|musician|singer|rapper|band|influencer|podcast|"
    r"film|movie|tv series|tv show|series|video game|game)\)\s*$", re.I)
_HONORIFIC_RE = re.compile(
    r"^(?:speaker|senator|sen\.?|representative|rep\.?|congressman|congresswoman|governor|"
    r"gov\.?|mayor|president|vice president|secretary|attorney general|judge|justice|"
    r"dr\.?|sir|dame|rev\.?|reverend|pastor|meteorologist)\s+(?!of\b|and\b|the\b)"
    r"(?=\S+\s+\S)", re.I)


def core_name(name: str) -> str:
    """The name as Wikipedia titles it: "Time (BritBox)" -> "Time"."""
    core = _BRACKETED_QUALIFIER_RE.sub("", strip_release_year(name)).strip()
    return _HONORIFIC_RE.sub("", core).strip() or name


def name_words(text: str) -> List[str]:
    """Accent-free, lower-case words of a text, in order."""
    return re.findall(r"[a-z0-9]+", fold_accents(text).lower())


def squash(text: str) -> str:
    """Accent-free, lower-case letters and digits only — how a handle spells a name."""
    return "".join(name_words(text))


# Words many unrelated accounts share, so one alone proves nothing.
_COMMON_WORDS = frozenset({
    "the", "a", "an", "of", "and", "for", "with", "in", "on", "at", "to", "by", "new",
    "tv", "news", "media", "official", "channel", "show", "live", "studio", "group", "band",
    "music", "records", "magazine", "network", "podcast", "state", "states", "united",
    "national", "county", "city", "district", "department", "office", "party", "committee",
    "conference", "democrats", "democratic", "republican", "republicans", "senate", "house",
    "government", "governor", "senator", "congressman", "congresswoman", "representative",
    "attorney", "general", "mayor", "speaker", "meteorologist", "journalist", "reporter",
    "anchor", "artist", "influencer", "comedian", "doctor", "dr", "mr", "mrs", "ms", "jr",
    "sr", "ii", "iii",
})


def shares_a_name(name: str, shown: str, bio: str = "", handle: str = "") -> bool:
    """Loose check: False means the account never mentions this name at all."""
    words = name_words(core_name(name))
    distinctive = [w for w in words if w not in _COMMON_WORDS and len(w) > 1] or words
    if not distinctive:
        return True                             # a name in another script: nothing to compare
    said = set(name_words(f"{shown} {bio}"))
    run_together = f"{squash(shown)} {squash(handle)}"

    def carries(word: str) -> bool:
        return word in said or (len(word) >= 4 and word in run_together)

    if any(carries(w) for w in distinctive):
        return True
    initials = "".join(w[0] for w in words if w not in ("the", "of", "and", "for", "a"))
    if len(initials) >= 3 and (initials in said or initials in squash(handle)):
        return True
    return sum(carries(w) for w in set(words) if len(w) >= 4) >= 2
