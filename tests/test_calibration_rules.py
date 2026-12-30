"""
Rules from the December 2026 review of the live extreme-cases run. Each test is a case
that went wrong, or a right account that a stricter rule must not lose.
"""
import pytest

from app.common.names import core_name
from app.discovery import apify, bio_links
from app.output import profile_metadata as pm
from app.pipeline import orchestrator as vp
from app.platforms import social_urls
from app.verification import category_check as cc
from app.verification import owner_check
from app.verification import verifier as vs

IG = "https://www.instagram.com/"
YT = "https://www.youtube.com/"


def _cand(url, source="serper", **meta):
    return {"url": url, "source": source, "meta": meta}


# ── Reading pages ────────────────────────────────────────────────────────────

def test_a_large_channel_page_is_read_and_a_huge_one_is_not(monkeypatch):
    class Page:
        ok = True
        def __init__(self, size):
            self.text = '<meta property="og:title" content="Firefly">' + " " * size
            self.content = self.text.encode()
    for size, read in ((5_000_000, True), (9_000_000, False)):
        monkeypatch.setattr(pm, "request_with_retry", lambda *a, _s=size, **k: Page(_s))
        assert pm._fetch_html_once(YT + "@x")[1] is read


def test_the_page_cache_is_bounded_by_size(monkeypatch):
    pm.clear_cache()
    monkeypatch.setattr(pm, "_HTML_CACHE_MAXCHARS", 100)
    for i in range(5):
        pm._html_cache_put(str(i), "x" * 40)
    assert sum(map(len, pm._HTML_CACHE.values())) <= 100 and "4" in pm._HTML_CACHE
    pm.clear_cache()


@pytest.fixture
def real_metadata(monkeypatch):
    """The real page reader; conftest replaces it."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("pm_real", pm.__file__)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "profile_is_missing", lambda url, platform: False)
    return module


def test_a_channel_page_that_does_not_open_is_read_by_the_backup(monkeypatch, real_metadata):
    monkeypatch.setattr(real_metadata, "_fetch_html", lambda url: "")
    monkeypatch.setattr(apify, "youtube_profile", lambda url: {
        "display_name": "weezer", "links": ["https://instagram.com/weezer", "https://weezer.com"]})
    meta = real_metadata.fetch_profile_metadata(YT + "user/weezer", "YouTube")
    assert meta["display_name"] == "weezer"
    assert meta["profile_links"]["Instagram"] == IG + "weezer"
    assert meta["linked_hosts"] == ["instagram.com", "weezer.com"]


def test_the_backup_is_not_paid_for_when_the_page_opens(monkeypatch, real_metadata):
    monkeypatch.setattr(real_metadata, "_fetch_html",
                        lambda url: '<meta property="og:title" content="weezer">')
    monkeypatch.setattr(apify, "youtube_profile", lambda url: pytest.fail("paid for"))
    assert real_metadata.fetch_profile_metadata(YT + "@weezer", "YouTube")["display_name"] == "weezer"


def test_found_instagram_accounts_are_read_in_one_run(monkeypatch):
    runs = []

    def actor(actor_id, actor_input):
        runs.append(actor_input["usernames"])
        return [{"username": "Join.The.Storm", "full_name": "STORM", "category": "Musician/band",
                 "is_private": False, "is_verified": False, "biography": "Norway"},
                {"username": "gone", "error": "failed"}]
    monkeypatch.setattr(apify, "_run_named_actor", actor)
    monkeypatch.setattr(apify, "instagram_configured", lambda: True)
    monkeypatch.setattr(apify, "APIFY_INSTAGRAM_INPUT", '{"usernames": ["{username}"]}')
    urls = [IG + "join.the.storm", IG + "gone"]
    read = apify.instagram_profiles(urls)
    assert set(read) == {urls[0]} and read[urls[0]]["instagram_category"] == "Musician/band"
    assert "verified" not in read[urls[0]] and read[urls[0]]["private"] is False
    apify.instagram_profiles(urls)
    assert runs == [["join.the.storm", "gone"]]     # neither is paid for twice


# ── Links and names ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("url, platform, valid", [
    ("https://www.facebook.com/reelrejects", "Facebook", True),
    (IG + "reelsteel", "Instagram", True), (IG + "reel", "Instagram", False),
    (IG + "reel/Cabc", "Instagram", False), (IG + "reels", "Instagram", False),
    ("https://www.facebook.com/reel/123", "Facebook", False),
    ("https://www.facebook.com/somepage/reels/", "Facebook", False),
    (YT + "user/watchmojo", "YouTube", True), (YT + "watch?v=1", "YouTube", False),
    (YT + "shorts/abc", "YouTube", False),
])
def test_only_whole_path_words_rule_a_link_out(url, platform, valid):
    assert social_urls.is_valid_profile_url(url, platform) is valid


@pytest.mark.parametrize("name, core", [
    ("Time (BritBox)", "Time"), ("Speaker Mike Johnson", "Mike Johnson"),
    ("Senator Michael Gianaris", "Michael Gianaris"), ("Noah Ryan (Comedian)", "Noah Ryan"),
    ("The Innocent (2026)", "The Innocent"),
    ("Spotify (Japan)", "Spotify (Japan)"), ("Mayor of Kingstown", "Mayor of Kingstown"),
    ("Judge Judy", "Judge Judy"), ("Dr. Phil", "Dr. Phil"),
])
def test_core_name(name, core):
    assert core_name(name) == core


def test_the_wikipedia_link_named_after_the_talent_is_used():
    cell = ("http://en.wikipedia.org/wiki/Michael_Johnson\n"
            "http://en.wikipedia.org/wiki/Mike_Johnson_(Louisiana_politician)")
    assert vp._clean_wiki_url(cell, "Speaker Mike Johnson").endswith("(Louisiana_politician)")
    assert vp._clean_wiki_url(cell, "Somebody Else").endswith("Michael_Johnson")


# ── Category and one-word titles ─────────────────────────────────────────────

@pytest.mark.parametrize("name, category, cand, kind", [
    # Hershey: a post about the film is not proof.
    ("Hershey", "Movies", _cand(IG + "hersheycompany", title="The Hershey Company (@hersheycompany)",
     snippet="Hershey, is in theaters now! As you see in the movie"), cc.KIND_MISMATCH),
    ("Hershey", "Movies", _cand(IG + "hersheymovie", title="Hershey (@hersheymovie)"), cc.KIND_OK),
    ("Hershey", "Movies", _cand(IG + "hershey", title="Hershey (@hershey)",
     snippet="the movie is in theaters now"), cc.KIND_UNKNOWN),
    ("Clayface", "Movies", _cand(IG + "clayface", display_name="Clayface",
     bio="Only in theaters September 11"), cc.KIND_OK),
    ("SULFUR", "Video Game", _cand(IG + "sulfurgame", display_name="SULFUR by Perfect Random"), cc.KIND_OK),
    # Storm: Instagram itself lists the account as a band.
    ("Storm", "TV Shows", _cand(IG + "join.the.storm", display_name="STORM", bio="Norway",
     instagram_category="Musician/band"), cc.KIND_MISMATCH),
    ("Storm", "TV Shows", _cand("https://www.facebook.com/jointhestorm", title="STORM (@jointhestorm)",
     snippet="17 year old artist from Norway. Booking: All Things Live"), cc.KIND_MISMATCH),
    # Right accounts whose bio names people.
    ("Jimmy", "Movies", _cand(IG + "jimmystewartmovie", display_name="Jimmy Movie",
     bio="America's most-beloved actor"), cc.KIND_OK),
    ("Wife and Dog", "Movies", _cand(IG + "wifeanddogfilm", display_name="WIFE & DOG",
     bio="WIFE & DOG. Starring Rosamund Pike"), cc.KIND_OK),
    ("Lupin", "TV Shows", _cand(IG + "lupin_netflix", display_name="Lupin", bio="Partie 4"), cc.KIND_OK),
    ("Christmas at the Kringles", "Movies", _cand(IG + "kringles", display_name="Christmas at the Kringles",
     instagram_category="Movie"), cc.KIND_OK),
    ("The Rookie: North", "TV Shows", _cand(IG + "x", display_name="The Rookie North",
     instagram_category="Restaurant"), cc.KIND_MISMATCH),
    # An odd or missing category proves nothing.
    ("Lil Mike", "Talent", _cand(IG + "lilmikesf", display_name="Lil Mike",
     instagram_category="Circus"), cc.KIND_OK),
    ("The Reel Rejects", "Podcasts", _cand(IG + "reelrejects", display_name="The Reel Rejects",
     instagram_category="Digital creator"), cc.KIND_OK),
])
def test_account_kind(name, category, cand, kind):
    assert cc.account_kind(name, category, cand) == kind


# ── Who runs the account ─────────────────────────────────────────────────────

def _owner(monkeypatch, answers):
    asked = []

    def llm(system, user):
        assert system == owner_check._SYSTEM_MSG
        handle = user.split("@", 1)[1].split(" ", 1)[0]
        asked.append(handle)
        return {"owner": answers[handle], "why": "because"}
    monkeypatch.setattr(vs, "is_configured", lambda: True)
    monkeypatch.setattr(vs, "_call_llm", llm)
    return asked


def _decide(name, category, cands, platform="Instagram"):
    return vp._decide_no_wiki_platform(name, platform, cands, True, False, {}, [], set(),
                                       category=category, record={"title_category": category})


def test_a_persons_account_is_dropped_and_the_next_one_is_decided(monkeypatch):
    _owner(monkeypatch, {"lastdaynorway": "person", "lastdaynorwayfilm": "title"})
    band = _cand(IG + "lastdaynorway", display_name="Last Day Norway")
    film = _cand(IG + "lastdaynorwayfilm", display_name="Last Day Norway")
    assert _decide("Last Day Norway", "Movies", [band, film]).best_candidate == film["url"]
    alone = _decide("Last Day Norway", "Movies", [band])
    assert alone.status == vs.STATUS_NOT_FOUND and band["url"] in alone.reason


@pytest.mark.parametrize("owner, status", [
    ("title", vs.STATUS_VERIFIED), ("studio", vs.STATUS_MANUAL), ("fan", vs.STATUS_MANUAL),
    ("unclear", vs.STATUS_MANUAL), ("other", vs.STATUS_NOT_FOUND), ("nonsense", vs.STATUS_VERIFIED)])
def test_the_owner_question_only_lowers_a_result(monkeypatch, owner, status):
    _owner(monkeypatch, {"x": owner})
    cand = _cand(IG + "x")
    result = vs.VerificationResult("Instagram", cand["url"], vs.STATUS_VERIFIED, 95)
    out = vp._check_owner(result, [cand], "Instagram", "X", {"title_category": "Movies"},
                          lambda rest: None)
    assert out.status == status


@pytest.mark.parametrize("category, source", [("Talent", "serper"), ("Movies", "input"),
                                              ("Movies", "wikidata"), ("Podcasts", "serper")])
def test_the_owner_question_is_not_asked(monkeypatch, category, source):
    asked = _owner(monkeypatch, {"x": "person"})
    cand = _cand(IG + "x", source)
    result = vs.VerificationResult("Instagram", cand["url"], vs.STATUS_VERIFIED, 95)
    assert vp._check_owner(result, [cand], "Instagram", "X", {"title_category": category},
                           lambda rest: None) is result
    assert not asked


# ── Studio channels ──────────────────────────────────────────────────────────

def _channel(monkeypatch, **meta):
    monkeypatch.setattr(pm, "fetch_profile_metadata", lambda url, platform: dict(meta))


@pytest.mark.parametrize("name, bio, network, status", [
    ("Paramount Pictures", "", "Paramount", vs.STATUS_VERIFIED),
    ("Max", "", "HBO Max", vs.STATUS_VERIFIED),
    ("Trailer World", "Narnia trailers", "Netflix", vs.STATUS_MANUAL),
    ("Netflix Fan Page", "", "Netflix", vs.STATUS_MANUAL),
    ("Netflix Clips", "Unofficial fan page for Netflix shows", "Netflix", vs.STATUS_MANUAL),
    ("", "", "Netflix", vs.STATUS_MANUAL),
])
def test_the_clients_studio_channel(monkeypatch, name, bio, network, status):
    _channel(monkeypatch, display_name=name, bio=bio)
    out = vp._apply_yt_distributor_override({}, YT + "user/x", {"network": network})
    assert out["YouTube"].status == status and out["YouTube"].best_candidate == YT + "user/x"


@pytest.mark.parametrize("listed, meta, official", [
    (True, dict(linked_hosts=["stronghold4.com"]), True),
    (True, dict(bio="Games including Stronghold 4"), True),
    (True, dict(bio="Our games"), False),
    (True, dict(bio="Unofficial fan page. Stronghold 4"), False),
    (False, dict(bio="All about Stronghold 4", linked_hosts=["stronghold4.com"]), False),
])
def test_a_studio_channel_needs_the_titles_own_website(listed, meta, official):
    record = {"name": "Stronghold 4", "official_website": "https://www.stronghold4.com/"}
    cand = _cand(YT + "user/fireflyworlds", display_name="fireflyworlds", **meta)
    cand["on_official_website"] = listed
    assert vs._is_the_sites_studio_channel("YouTube", record, cand) is official
    assert not vs._is_the_sites_studio_channel("Instagram", record, cand)


# ── Links from the client's own pages ────────────────────────────────────────

def _bio(monkeypatch, links, live_names, handles, name="Lindsey Burrell"):
    monkeypatch.setattr(bio_links, "harvest", lambda url, platform: dict(links))
    monkeypatch.setattr(vp, "_live_bio_link_name", lambda p, u: live_names.get(p))
    monkeypatch.setattr(vp, "_verify", lambda p, *a, **k: vs.VerificationResult(
        p, status=vs.STATUS_NOT_FOUND))
    return vp._row_bio_link_phase(name, handles)


LINKS = {"Facebook": "https://www.facebook.com/lindseyburrellnews", "X": "https://x.com/gone1"}
CLIENT = {"YouTube": YT + "@lindseyburrell"}


def test_a_live_page_with_the_same_name_is_filled(monkeypatch):
    out = _bio(monkeypatch, LINKS, {"Facebook": "Lindsey Burrell News"}, CLIENT)
    assert out["Facebook"].status == vs.STATUS_VERIFIED and "X" not in out       # X is dead


@pytest.mark.parametrize("shown, link", [
    ("Greg Alba", "thegregalba"), ("Lindsey Burrell", "lindseyburrellfanpage")])
def test_another_name_or_a_fan_page_is_not_filled(monkeypatch, shown, link):
    out = _bio(monkeypatch, {"Facebook": "https://www.facebook.com/" + link},
               {"Facebook": shown}, CLIENT)
    assert "Facebook" not in out


def test_a_bio_never_replaces_the_clients_link(monkeypatch):
    given = {**CLIENT, "Facebook": "https://www.facebook.com/clientpage"}
    assert "Facebook" not in _bio(monkeypatch, LINKS, {"Facebook": "Lindsey Burrell"}, given)
    same = {**CLIENT, "Facebook": LINKS["Facebook"] + "/"}
    out = _bio(monkeypatch, LINKS, {"Facebook": "Lindsey Burrell"}, same)
    assert out["Facebook"].best_candidate == LINKS["Facebook"]


@pytest.mark.parametrize("name, category, account, channel, status", [
    ("Weezer", "Talent", {"display_name": "=w="}, "weezer", vs.STATUS_VERIFIED),
    ("Weezer", "Talent", {"display_name": "=w=", "private": True}, "weezer", vs.STATUS_MANUAL),
    ("Weezer", "Talent", None, "weezer", vs.STATUS_MANUAL),
    # The studio's channel links to the studio's Instagram, not the game's.
    ("Stronghold 4", "Video Game", {"display_name": "Firefly"}, "fireflyworlds", vs.STATUS_MANUAL),
])
def test_a_verified_channel_confirms_a_doubtful_instagram(monkeypatch, name, category,
                                                          account, channel, status):
    monkeypatch.setattr(vp, "_read_input_profile", lambda p, u: (account, bool(account)))
    _channel(monkeypatch, display_name=channel, profile_links={"Instagram": IG + "acct"})
    rows = {"Instagram": vs.VerificationResult("Instagram", IG + "acct", vs.STATUS_MANUAL, held=True),
            "YouTube": vs.VerificationResult("YouTube", YT + "@" + channel, vs.STATUS_VERIFIED)}
    assert vp._confirm_instagram_from_youtube(rows, name, category)["Instagram"].status == status
    other = {**rows, "Instagram": vs.VerificationResult("Instagram", IG + "else", vs.STATUS_MANUAL)}
    assert vp._confirm_instagram_from_youtube(other, name, category) is other
