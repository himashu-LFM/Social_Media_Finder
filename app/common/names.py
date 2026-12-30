"""
names.py  —  Small helpers for comparing names written in different ways
========================================================================

Shared by the identity, verification and pipeline layers so a name folds the same
way everywhere: "Hermanos Gutiérrez" and "Hermanos Gutierrez" must match in the
Wikipedia check AND in the guards that run after it, or one step undoes the other.
"""

from __future__ import annotations

import re
import unicodedata
from typing import List

# A release year the client appends to a title: "The Innocent (2026)". Only the
# bracketed form — "1917" and "Blade Runner 2049" carry a year as part of the name.
_BRACKETED_YEAR_RE = re.compile(r"\s*\((?:19|20)\d{2}\)")


def fold_accents(text: str) -> str:
    """Drop accents. NFD, not NFKD: NFKD also rewrites "™" to the letters "TM"."""
    return "".join(c for c in unicodedata.normalize("NFD", text or "")
                   if not unicodedata.combining(c))


def strip_release_year(name: str) -> str:
    """Remove a bracketed year. A name that is nothing but a year is left alone."""
    return _BRACKETED_YEAR_RE.sub("", name or "").strip() or (name or "")


# What the client adds in brackets to tell two titles or people apart. A country is not
# here: "Spotify (Japan)" is a different account from "Spotify".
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
    """The name as an encyclopedia titles it: "Time (BritBox)" -> "Time", "Speaker Mike
    Johnson" -> "Mike Johnson". Only for checking a link the client gave us; a search
    needs the fuller name."""
    core = _BRACKETED_QUALIFIER_RE.sub("", strip_release_year(name)).strip()
    return _HONORIFIC_RE.sub("", core).strip() or name


def name_words(text: str) -> List[str]:
    """Accent-free, lower-case words of a text, in order."""
    return re.findall(r"[a-z0-9]+", fold_accents(text).lower())


def squash(text: str) -> str:
    """Accent-free, lower-case letters and digits only — how a handle spells a name."""
    return "".join(name_words(text))


# Words many unrelated accounts share, so one of them alone does not tie an account to a
# name: "Ohio Attorney General", "Governor Shapiro", "ABC 7 News".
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
    """
    Does an account carry anything of this name? One distinctive word is enough ("Class
    Tech Tips" by Dr. Monica Burns), as are the initials of a longer name or two common
    words together ("NY Senate Republicans"). Deliberately loose: False means the account
    never mentions the name at all.
    """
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
