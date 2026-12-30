"""
The 11 agreed account-matching changes: finding more real accounts (1-3), keeping wrong
ones out (4-10) and protecting the client's own links (11). Names and handles are the
real cases that led to each rule.
"""
import pytest

from app.common.names import fold_accents, strip_release_year
from app.discovery import serper as ss
from app.identity import wikidata as wd
from app.identity import wikipedia as wk
from app.output import profile_metadata as pm
from app.pipeline import orchestrator as vp
from app.verification import category_check as cc
from app.verification import verifier as vs

# The real functions, captured before conftest's autouse fixture stubs them.
_REAL_FETCH = pm.fetch_profile_metadata
_REAL_PLUGIN = pm.facebook_plugin_name

GOTO = "https://www.google.com/goto?url=abc"
SHELL = "<html><head><title>Facebook</title></head><body></body></html>"
VERIFIED, MANUAL, NOT_FOUND, WRONG = (
    vs.STATUS_VERIFIED, vs.STATUS_MANUAL, vs.STATUS_NOT_FOUND, vs.STATUS_WRONG)


def _cand(url, source="serper", **meta):
    return {"url": url, "source": source, "meta": meta}


def _llm(monkeypatch, url, decision="verified", confidence=95):
    monkeypatch.setattr(vs, "is_configured", lambda: True)
    monkeypatch.setattr(vs, "_call_llm", lambda *a, **k: {
        "best_candidate": url, "decision": decision, "confidence": confidence, "reason": "ok"})


def _google(monkeypatch, organic):
    ss.clear_cache()
    monkeypatch.setattr(ss, "is_configured", lambda: True)
    monkeypatch.setattr(ss, "serper_search_raw", lambda q, num_results=10: {"organic": organic})


# ── 1. Read the handle from the Google result title ──────────────────────────

@pytest.mark.parametrize("title, talent, platform, expected", [
    ("Day Drinker Movie (@daydrinkermovie)", "Day Drinker", "Instagram",
     "https://www.instagram.com/daydrinkermovie"),
    ("Dan @ Dunkin' (@donutmandan) - Instagram", "Dan the Donut Man", "Instagram",
     "https://www.instagram.com/donutmandan"),
    ("22 - #Repost @neverfuckingquit (@get_repost)", "NEVERFUCKINGQUIT", "Instagram", ""),
    ("Day Drinker on Instagram: \"out now\" (@fanpage)", "Day Drinker", "Instagram", ""),
    ("Someone Else (@someone)", "Day Drinker", "X", ""),
    ("Day Drinker (@daydrinkermovie)", "Day Drinker", "YouTube", ""),
])
def test_handle_from_title(title, talent, platform, expected):
    assert ss._profile_url_from_title(title, talent, platform) == expected


def test_hidden_link_becomes_a_candidate_only_within_the_top_results(monkeypatch):
    other = {"title": "x", "link": "https://example.com/"}
    hidden = {"title": "Day Drinker Movie (@daydrinkermovie)", "link": GOTO}
    _google(monkeypatch, [hidden, other])
    found = ss.discover_by_site("Day Drinker", "Instagram", top_n=4, max_results=3)
    assert [c["url"] for c in found] == ["https://www.instagram.com/daydrinkermovie"]
    _google(monkeypatch, [other, other, other, hidden])
    assert ss.discover_by_site("Day Drinker", "Instagram", top_n=4, max_results=3) == []


# ── 2. Facebook live-page check ──────────────────────────────────────────────

class _Resp:
    def __init__(self, text, status=200):
        self.text, self.status_code = text, status


@pytest.mark.parametrize("answers, expected, dead", [
    ([_Resp('PagePlugin "pageName":"AC\\/DC"')], "AC/DC", False),
    ([_Resp("PagePlugin"), _Resp('PagePlugin "pageName":"AC\\/DC"')], "AC/DC", False),
    ([_Resp("PagePlugin"), _Resp("PagePlugin")], "", True),
    ([_Resp("Log in to Facebook"), _Resp("Log in to Facebook")], None, False),
    ([_Resp("PagePlugin", 500), _Resp("PagePlugin", 500)], None, False),
])
def test_facebook_plugin_decides_when_the_shell_is_served(monkeypatch, answers, expected, dead):
    pm.clear_cache()
    queue = list(answers) * 2
    monkeypatch.setattr(pm.requests, "get", lambda *a, **k: queue.pop(0))
    monkeypatch.setattr(pm, "facebook_plugin_name", _REAL_PLUGIN)
    monkeypatch.setattr(pm, "_fetch_html", lambda u: SHELL)
    assert pm.facebook_plugin_name("https://www.facebook.com/acdc") == expected
    assert pm._facebook_page_is_dead("https://www.facebook.com/acdc") is dead


def test_facebook_plugin_error_is_not_a_dead_page(monkeypatch):
    pm.clear_cache()

    def boom(*a, **k):
        raise pm.requests.ConnectionError()
    monkeypatch.setattr(pm.requests, "get", boom)
    assert _REAL_PLUGIN("https://www.facebook.com/acdc") is None


def test_facebook_page_name_comes_from_the_plugin(monkeypatch):
    pm.clear_cache()
    monkeypatch.setattr(pm, "_fetch_html", lambda u: SHELL)
    monkeypatch.setattr(pm, "facebook_plugin_name", lambda u: "AC/DC")
    assert _REAL_FETCH("https://www.facebook.com/acdc", "Facebook")["display_name"] == "AC/DC"


def test_client_facebook_page_is_held_not_lost(monkeypatch):
    url = "https://www.facebook.com/natgeowild"
    monkeypatch.setattr(vp.profile_metadata, "profile_is_missing", lambda u, p: True)
    monkeypatch.setattr(vp.serper_service, "context_for_url", lambda u: {})
    _llm(monkeypatch, url)
    wiki = wk.WikiMetadata(talent="Nat Geo Wild", name="Nat Geo Wild", found=True)
    res = vp._verify("Facebook", wiki, [_cand(url, "input")])
    assert (res.status, res.best_candidate, res.held) == (MANUAL, url, True)
    # The cross-check step must leave a held cell exactly as it is.
    rows = {"Facebook": res, "Instagram": vs.VerificationResult(
        platform="Instagram", status=VERIFIED, best_candidate="https://www.instagram.com/natgeowild")}
    assert vp._corroborate_row("Nat Geo Wild", wiki, rows)["Facebook"] is res
    # The same dead page found by the tool is dropped.
    assert vp._verify("Facebook", wiki, [_cand(url)]).status == NOT_FOUND


# ── 3. Release years and accents ─────────────────────────────────────────────

@pytest.mark.parametrize("title, name, same", [
    ("The Innocent", "The Innocent (2026)", True),
    ("Hermanos Gutiérrez", "Hermanos Gutierrez", True),
    ("NEVERFUCKINGQUIT", "NEVERFUCKINGQUIT™", True),
    ("1917 (2019 film)", "1917", True),
    ("Blade Runner", "Blade Runner 2049", False),
    ("Versata", "NetBrain", False),
])
def test_wikipedia_name_match(title, name, same):
    assert wd._title_matches_name(title, name) is same


def test_name_helpers():
    assert strip_release_year("The Innocent (2026)") == "The Innocent"
    assert strip_release_year("(2026)") == "(2026)"
    assert fold_accents("Gutiérrez™") == "Gutierrez™"
    assert vp._name_tokens("Gutiérrez") == {"gutierrez"}


# ── 4. Category ──────────────────────────────────────────────────────────────

LAWRENCE = _cand("https://www.instagram.com/martinlawrence",
                 display_name="Martin Lawrence", bio="Actor, comedian")


@pytest.mark.parametrize("name, category, cand, kind", [
    ("Martin", "TV Shows", LAWRENCE, cc.KIND_MISMATCH),
    ("Martin", "TV Shows, Movies", LAWRENCE, cc.KIND_MISMATCH),
    ("Martin", "Talent", LAWRENCE, cc.KIND_OK),
    ("Martin", "", LAWRENCE, cc.KIND_OK),
    ("Martin", "Publishers", _cand("https://x.com/martin"), cc.KIND_OK),
    ("Martin", "TV Shows", _cand("https://x.com/martin", display_name="Martin"), cc.KIND_UNKNOWN),
    ("Breakup Season", "Movies",
     _cand("https://www.instagram.com/breakupseasonmovie", display_name="Breakup Season",
           bio="Now streaming"), cc.KIND_OK),
    ("Jane Roe", "Talent", _cand("https://x.com/janeroe", display_name="Jane Roe Movie"),
     cc.KIND_MISMATCH),
])
def test_account_kind(name, category, cand, kind):
    assert cc.account_kind(name, category, cand) == kind


def test_vouched_links_skip_the_category_check():
    client = _cand("https://www.instagram.com/martinlawrence", "input",
                   display_name="Martin Lawrence", bio="Actor")
    assert cc.split_by_category("Martin", "TV Shows", [client, LAWRENCE]) == ([client], set())


def test_verifier_drops_the_wrong_category(monkeypatch):
    _llm(monkeypatch, LAWRENCE["url"])
    truth = {"name": "Martin", "entity_type": "TV Shows",
             "provided_metadata": {"title_category": "TV Shows"}}
    res = vs.verify_platform("Instagram", truth, [LAWRENCE], thin_gate=vs.GATE_EVIDENCE)
    assert (res.status, res.best_candidate) == (NOT_FOUND, "")
    assert LAWRENCE["url"] in res.reason


@pytest.mark.parametrize("category, is_person, entity, conflict", [
    ("TV Shows", True, "human", True),
    ("TV Shows, Movies", True, "human", True),
    ("TV Shows", False, "television series", False),
    ("Talent", False, "film", True),
    ("Talent", False, "musical group", False),
    ("Talent", True, "human", False),
    ("Publishers", True, "human", False),
    ("", True, "human", False),
])
def test_wikipedia_type_against_category(category, is_person, entity, conflict):
    assert cc.wiki_conflicts_with_category(category, is_person, entity) is conflict


def test_same_wikipedia_link_is_judged_per_category(monkeypatch):
    """A person's page is unusable on the TV show's row, but the next row (the actor,
    same link) must still get it."""
    wk._METADATA_CACHE.clear()
    entity = {"labels": {"en": {"value": "Martin Lawrence"}}, "claims": {}}
    monkeypatch.setattr(wd, "_wikipedia_url_to_qid", lambda u: "Q1")
    monkeypatch.setattr(wd, "_fetch_wikidata_entity", lambda q: entity)
    monkeypatch.setattr(wd, "_extract_wikidata_socials",
                        lambda e: {"Instagram": ("https://www.instagram.com/martinlawrence", "", "")})
    monkeypatch.setattr(wk, "_claim_qids", lambda claims, prop, **k:
                        [wk._QID_HUMAN] if prop == wk._PROP_INSTANCE_OF else [])
    monkeypatch.setattr(wk, "_resolve_labels", lambda q: {wk._QID_HUMAN: "human"})
    monkeypatch.setattr(wk, "_fetch_rest_summary", lambda u: {})
    link = "https://en.wikipedia.org/wiki/Martin_Lawrence"
    show = wk.fetch_wiki_metadata("Martin", link, {"title_category": "TV Shows"})
    actor = wk.fetch_wiki_metadata("Martin", link, {"title_category": "Talent"})
    wk._METADATA_CACHE.clear()
    assert (show.found, show.social_links) == (False, {})
    assert actor.found and actor.social_links["Instagram"].endswith("martinlawrence")


def test_studio_account_goes_to_manual_and_is_held(monkeypatch):
    url = "https://www.instagram.com/universalpictures"
    _llm(monkeypatch, url)
    truth = {"name": "River", "entity_type": "film", "summary": "A 2026 film",
             "provided_metadata": {"title_category": "Movies"}}
    studio = _cand(url, "wikidata", display_name="Universal Pictures", bio="In theaters")
    res = vs.verify_platform("Instagram", truth, [studio])
    assert (res.status, res.best_candidate, res.held) == (MANUAL, url, True)


def _decide(name, category, cands, mutual=(), platform="Instagram"):
    return vp._decide_no_wiki_platform(name, platform, cands, True, False, {}, [],
                                       set(mutual), category=category)


@pytest.mark.parametrize("name, handle, status", [
    ("Martin", "martinlawrence", MANUAL),
    ("Holly Wainwright", "hollywainwright", VERIFIED),
    ("NEVERFUCKINGQUIT", "nfqofficial", VERIFIED),
    ("Shakira", "shakira", VERIFIED),
])
def test_shared_handle_on_a_short_single_name(name, handle, status):
    cand = _cand(f"https://www.instagram.com/{handle}", display_name=name)
    assert _decide(name, "Talent", [cand], {handle}).status == status


# ── 5. A clear link to the title without Wikipedia ───────────────────────────

@pytest.mark.parametrize("name, category, handle, shown, status", [
    ("3 Point Contest", "Sports", "college_slam", "College Slam 3 Point", NOT_FOUND),
    ("Dan the Donut Man", "TV Shows", "dan.the.donut.man.27", "Marcus Daniel", NOT_FOUND),
    ("The Watcher (2026)", "Movies", "thewatchersfilm", "The Watchers", NOT_FOUND),
    ("The Land (Hulu)", "TV Shows", "TheLandOnHulu", "", MANUAL),
    ("Christmas at the Kringles", "Movies", "kringlesmovie", "Kringles Movie", MANUAL),
    ("Spyder", "Video Game", "SpyderTheGame", "Spyder The Game", MANUAL),
    ("Breakup Season", "Movies", "breakupseasonmovie", "Breakup Season", MANUAL),
    ("Dan Donut", "Talent", "dan.the.donut.man.27", "Marcus Daniel", MANUAL),
])
def test_title_link(name, category, handle, shown, status):
    cand = _cand(f"https://www.instagram.com/{handle}", display_name=shown)
    res = _decide(name, category, [cand])
    assert res.status == status
    if status == NOT_FOUND:
        assert res.best_candidate == "" and handle in res.reason


# ── 6 and 7. A name alone is not enough ──────────────────────────────────────

PERSON = {"name": "Jane Roe", "entity_type": "human", "professions": ["singer"]}


@pytest.mark.parametrize("platform, source, meta, status", [
    ("Instagram", "serper", {"title": "Jane Roe"}, MANUAL),
    ("Instagram", "serper", {"title": "Jane Roe", "followers": "12K"}, MANUAL),
    ("Instagram", "serper", {"title": "Jane Roe", "bio": "Singer"}, VERIFIED),
    ("Instagram", "serper", {"title": "Jane Roe",
                             "snippet": "New album touring Europe this summer"}, VERIFIED),
    ("Instagram", "serper", {"title": "Jane Roe",
                             "snippet": "日本の歌手の公式アカウント"}, VERIFIED),
    ("Instagram", "wikidata", {"title": "Jane Roe"}, VERIFIED),
    ("Facebook", "wikidata", {"title": "Jane Roe"}, MANUAL),
])
def test_unread_page_is_not_verified(monkeypatch, platform, source, meta, status):
    url = f"https://www.{platform.lower()}.com/janeroe"
    _llm(monkeypatch, url)
    res = vs.verify_platform(platform, PERSON, [_cand(url, source, **meta)])
    assert (res.status, res.best_candidate) == (status, url)


@pytest.mark.parametrize("extra, status", [({}, MANUAL), ({"summary": "A 2026 film"}, VERIFIED)])
def test_title_only_work_is_not_verified(monkeypatch, extra, status):
    url = "https://www.instagram.com/theinnocentmovie"
    _llm(monkeypatch, url)
    truth = {"name": "The Innocent", "entity_type": "film",
             "provided_metadata": {"title_category": "Movies"}, **extra}
    cand = _cand(url, display_name="The Innocent Movie", bio="In theaters now", followers="12K")
    res = vs.verify_platform("Instagram", truth, [cand], thin_gate=vs.GATE_EVIDENCE)
    assert res.status == status


# ── 8. Instagram pages that do not open ──────────────────────────────────────

class _Page:
    ok, content = True, b"x"

    def __init__(self, text):
        self.text = text


def test_instagram_is_tried_again_once_and_a_private_account_is_caught(monkeypatch):
    pm.clear_cache()
    private = '<meta property="og:title" content="A"> "is_private":true'
    pages = [_Page("shell"), _Page("shell"), _Page(private)]
    monkeypatch.setattr(pm, "request_with_retry", lambda *a, **k: pages.pop(0))
    meta = _REAL_FETCH("https://www.instagram.com/someone", "Instagram")
    assert meta["private"] is True and "private_unknown" not in meta


def test_instagram_second_try_happens_once_per_run(monkeypatch):
    pm.clear_cache()
    calls = []
    monkeypatch.setattr(pm, "request_with_retry", lambda *a, **k: calls.append(1) or _Page("shell"))
    assert _REAL_FETCH("https://www.instagram.com/someone", "Instagram")["private_unknown"] is True
    assert len(calls) == 4                       # two user agents, two rounds
    pm._fetch_html("https://www.instagram.com/someone")
    assert len(calls) == 6                       # no second round again


def test_known_private_answer_from_another_source_wins(monkeypatch):
    monkeypatch.setattr(pm, "fetch_profile_metadata", lambda u, p: {"private_unknown": True})
    cand = _cand("https://www.instagram.com/a", "apify", private=False)
    pm.enrich_candidates([cand], "Instagram")
    assert "private_unknown" not in cand["meta"]


@pytest.mark.parametrize("source, status, held", [("serper", MANUAL, True), ("input", VERIFIED, False)])
def test_unread_instagram_is_held(source, status, held):
    cand = _cand("https://www.instagram.com/a", source, private_unknown=True)
    res = vs.VerificationResult(platform="Instagram", best_candidate=cand["url"],
                                status=VERIFIED, confidence=95)
    res = vp._hold_unread_instagram(res, [cand], "Instagram")
    assert (res.status, res.held) == (status, held)


# ── 9. Evidence only from the same account ───────────────────────────────────

def test_context_ignores_other_pages(monkeypatch):
    _google(monkeypatch, [
        {"title": "Fan page", "snippet": "9M followers", "link": "https://www.instagram.com/fans/"},
        {"title": "Jane (@jane)", "snippet": "12K followers", "link": GOTO}])
    ctx = ss.context_for_url("https://www.instagram.com/jane")
    assert (ctx["followers"], ctx["serper_title"]) == ("12K", "Jane (@jane)")
    assert ctx["serper_results"][0]["link"] == "https://www.instagram.com/jane"
    assert ss.context_for_url("https://www.instagram.com/nobody") == {}


def test_discovery_does_not_borrow_followers(monkeypatch):
    _google(monkeypatch, [
        {"title": "Jane", "snippet": "singer", "link": "https://www.instagram.com/jane/"},
        {"title": "Fans", "snippet": "9M followers", "link": "https://www.instagram.com/fans/"}])
    first, second = ss.discover_by_site("Jane", "Instagram", top_n=2)
    assert "followers" not in first["meta"] and second["meta"]["followers"] == "9M"


# ── 10 and 11. The tool's own Wrong link, and the client's link ──────────────

@pytest.mark.parametrize("source, status, link", [("serper", NOT_FOUND, False), ("input", WRONG, True)])
def test_wrong_link_is_shown_only_when_the_client_supplied_it(monkeypatch, source, status, link):
    url = "https://x.com/someoneelse"
    monkeypatch.setattr(vp.serper_service, "context_for_url", lambda u: {})
    _llm(monkeypatch, url, decision="wrong")
    res = vp._verify("X", wk.WikiMetadata(talent="Jane Roe", name="Jane Roe", found=True,
                                          professions=["singer"]), [_cand(url, source, title="Someone")])
    assert (res.status, bool(res.best_candidate)) == (status, link)
    assert link or url in res.reason


def test_client_link_is_kept_over_the_tools_pick():
    client = _cand("https://x.com/MichaelGradyYES", "input", display_name="Michael Grady")
    other = _cand("https://x.com/themichaelgrady", display_name="Michael Grady")
    res = _decide("Michael Grady", "Talent", [client, other], {"themichaelgrady"}, "X")
    assert (res.status, res.best_candidate) == (MANUAL, client["url"])
    assert other["url"] in res.reason


def test_dead_client_link_does_not_block_the_tools_pick(monkeypatch):
    client = _cand("https://x.com/old_handle", "input")
    other = _cand("https://x.com/themichaelgrady", display_name="Michael Grady")
    monkeypatch.setattr(vp.profile_metadata, "profile_is_missing", lambda u, p: u == client["url"])
    res = _decide("Michael Grady", "Talent", [client, other], {"themichaelgrady"}, "X")
    assert res.best_candidate == other["url"]


# ── Found by the live extreme-cases run (24 Dec 2026) ────────────────────────

def _no_wiki_row(monkeypatch, name, category, found, handles=None, missing=()):
    """Run the whole no-Wikipedia row on ``found``: {platform: [candidate, ...]}."""
    monkeypatch.setattr(vp.serper_service, "is_configured", lambda: True)
    monkeypatch.setattr(vp.serper_service, "context_for_url", lambda u: {})
    monkeypatch.setattr(vp.serper_service, "discover_by_site",
                        lambda talent, platform, **k: found.get(platform, []))
    monkeypatch.setattr(vp.profile_metadata, "profile_is_missing", lambda u, p: u in missing)
    return vp._row_serper_corroborate_phase(
        name, handles or {}, {"title_category": category}, {}, vp.search_options.DEFAULT)


def test_client_facebook_page_unknown_to_facebook_is_manual_without_wikipedia(monkeypatch):
    page = "https://www.facebook.com/TheReelRejects"
    res = _no_wiki_row(
        monkeypatch, "The Reel Rejects", "Publishers", missing=(page,),
        found={p: [_cand(u, display_name="The Reel Rejects")] for p, u in (
            ("X", "https://x.com/thereelrejects"),
            ("TikTok", "https://www.tiktok.com/@thereelrejects"))},
        handles={"Facebook": page})["Facebook"]
    assert (res.status, res.best_candidate, res.held) == (MANUAL, page, True)


def test_dead_facebook_page_found_by_the_tool_is_dropped_without_wikipedia(monkeypatch):
    page = "https://www.facebook.com/janeroe"
    res = _no_wiki_row(monkeypatch, "Jane Roe", "Talent", missing=(page,),
                       found={"Facebook": [_cand(page, display_name="Jane Roe")]})["Facebook"]
    assert (res.status, res.best_candidate) == (NOT_FOUND, "")


@pytest.mark.parametrize("name, category, shown, text, kept", [
    ("Martin", "TV Shows", "Martin", "", False),
    ("Martin", "TV Shows", "Martin Lawrence", "The Varnell Hill Show is OUT NOW!", False),
    ("Martin", "TV Shows", "Martin", "New episodes on Fox", True),
    ("Martin", "Talent", "Martin Lawrence", "The Varnell Hill Show is OUT NOW!", True),
])
def test_handle_shown_to_be_a_person_elsewhere_is_not_offered_for_a_show(
        monkeypatch, name, category, shown, text, kept):
    """TikTok's @martinlawrence is the actor, so the Instagram one is too, even when its
    Google text mentions a show; an account that says it is the show stays."""
    res = _no_wiki_row(monkeypatch, name, category, found={
        "TikTok": [_cand("https://www.tiktok.com/@martinlawrence", display_name="Martin Lawrence")],
        "Instagram": [_cand("https://www.instagram.com/martinlawrence",
                            display_name=shown, bio=text)]})
    assert bool(res["Instagram"].best_candidate) is kept
