"""
Two ways a wrong account used to be Verified: the client's YouTube link belongs to someone
else and the model accepts it, and an account shares a handle with another one.
"""
import pytest

from app.common.names import shares_a_name
from app.pipeline import options as so
from app.pipeline import orchestrator as vp
from app.verification import owner_check
from app.verification import verifier as vs

YT = "https://www.youtube.com/@"


# ── The client's YouTube link ────────────────────────────────────────────────

@pytest.mark.parametrize("name, shown, bio, handle", [
    ("Monica Burns, Ed.D", "Class Tech Tips", "Created by Dr. Monica Burns", "Classtechtips"),
    ("Mysonne Linen", "mysonnenygeneral", "", "mysonnenygeneral"),
    ("Liberty Simmons", "Liberty Zabala", "", "LibertyZabala"),
    ("New York State Senate Republicans", "NY Senate Republicans", "", "nysenaterepublicans"),
    ("Nevada State Democratic Party", "NV Dems", "", "NVDemocraticParty"),
    ("North Las Vegas Police Department", "Our City", "", "NLVPD"),
    ("わたしの幸せな結婚", "Anything", "", "x"),
])
def test_a_channel_that_carries_the_name_somewhere_passes(name, shown, bio, handle):
    assert shares_a_name(name, shown, bio, handle)


@pytest.mark.parametrize("name, shown, handle", [
    ("Ohio Attorney General Andy Wilson", "weezer", "weezer"),
    ("Governor Josh Shapiro", "Mr. Beat", "iammrbeat"),
    ("Grant Johnston", "Governor Shapiro", "GovernorShapiro"),
    ("Liberty Simmons", "Ohio Attorney General", "OhioAttorneyGeneral"),
    ("Lileana Pearson", "San Diego SoCal News", "MelissaMecijaNews"),
])
def test_a_channel_that_never_mentions_the_name_fails(name, shown, handle):
    assert not shares_a_name(name, shown, "", handle)


def _validate(monkeypatch, name, category, shown, handle):
    """The model says yes, as it did for weezer."""
    monkeypatch.setattr(vp, "_read_input_profile", lambda p, u: ({"display_name": shown}, True))
    monkeypatch.setattr(vp.verification_service, "verify_platform",
                        lambda *a, **k: vs.VerificationResult(platform="YouTube",
                                                              status=vs.STATUS_VERIFIED))
    gt = vp._thin_ground_truth(name, {"title_category": category})
    return vp._validate_input_handle("YouTube", YT + handle, gt, so.DEFAULT, name)


def test_a_strangers_channel_is_kept_for_a_human_and_does_not_vouch_for_the_row(monkeypatch):
    out = _validate(monkeypatch, "Ohio Attorney General Andy Wilson", "Talent", "weezer", "weezer")
    assert out.status == vs.STATUS_MANUAL and out.held
    assert out.best_candidate == YT + "weezer"
    assert vp._confirmed_handles({"YouTube": out}) == {}


@pytest.mark.parametrize("category", ["Movies", "TV Shows", "Video Game"])
def test_a_studio_channel_the_client_gave_for_a_title_is_still_accepted(monkeypatch, category):
    out = _validate(monkeypatch, "Hershey", category, "Netflix", "NewOnNetflix")
    assert out.status == vs.STATUS_VERIFIED


# ── A shared handle ──────────────────────────────────────────────────────────

def _cand(url, title, snippet="", source="serper", **meta):
    return {"url": url, "source": source, "meta": {"title": title, "snippet": snippet, **meta}}


def _decide(monkeypatch, cand, answer, known=None, category="Talent",
            basis="organisation"):
    asked = []

    def llm(system, question):
        asked.append(question)
        assert system == owner_check._SUBJECT_MSG
        if isinstance(answer, Exception):
            raise answer
        return {"answer": answer, "basis": basis, "why": "another school"}

    monkeypatch.setattr(vs, "is_configured", lambda: True)
    monkeypatch.setattr(vs, "_call_llm", llm)
    known = known or {"Instagram": "https://www.instagram.com/mvuathletics"}
    out = vp._decide_no_wiki_platform(
        "MVU Athletics", "X", [cand], True, False, known, vp._fanout_slugs(known), set(),
        category=category, record={"title_category": category},
        confirmed=lambda: ["Instagram @mvuathletics 'Missisquoi Valley'"])
    return out, asked


X = "https://x.com/mvuathletics"


def test_a_shared_handle_that_describes_another_subject_goes_to_a_human(monkeypatch):
    out, asked = _decide(monkeypatch, _cand(X, "MVU Athletics", "Missouri Valley College"),
                         "different", category="Education")
    assert out.status == vs.STATUS_MANUAL and out.held and out.best_candidate == X
    assert "another school" in out.reason
    assert "Missisquoi" in asked[0] and "Missouri" in asked[0]


@pytest.mark.parametrize("answer", ["same", "unclear", "", RuntimeError("no answer")])
def test_any_other_answer_keeps_the_shared_handle_verified(monkeypatch, answer):
    out, asked = _decide(monkeypatch, _cand(X, "MVU Athletics", "Go team"), answer)
    assert out.status == vs.STATUS_VERIFIED and len(asked) == 1


def test_another_topic_alone_is_no_ground_to_doubt_the_account(monkeypatch):
    out, _ = _decide(monkeypatch, _cand(X, "MVU Athletics", "True crime"), "different",
                     basis="topic")
    assert out.status == vs.STATUS_VERIFIED


def test_without_a_confirmed_account_nothing_is_asked(monkeypatch):
    """Ohnoitsdapopo: "Internet Personality" in the record does not contradict a police
    officer's bio, so the record alone is no ground to doubt the account."""
    monkeypatch.setattr(vs, "is_configured", lambda: True)
    monkeypatch.setattr(vs, "_call_llm", lambda *a: pytest.fail("must not be asked"))
    assert owner_check.another_subject("Ohnoitsdapopo", [], "X", _cand(X, "Officer AJ")) == ""


def test_the_clients_own_link_and_a_page_that_links_back_are_not_questioned(monkeypatch):
    ig = "https://www.instagram.com/mvuathletics"
    for cand in (_cand(X, "MVU Athletics", source="input"),
                 _cand(X, "MVU Athletics", profile_links={"Instagram": ig})):
        out, asked = _decide(monkeypatch, cand, "different")
        assert out.status == vs.STATUS_VERIFIED and asked == []


def test_an_account_dropped_on_one_platform_does_not_vouch_for_its_twin(monkeypatch):
    """Scott Friedman: the handle was the wrong kind on Instagram, yet proved the TikTok."""
    found = {"Instagram": "https://www.instagram.com/some_handle",
             "TikTok": "https://www.tiktok.com/@some_handle"}
    monkeypatch.setattr(vp, "_gather_serper_candidates", lambda talent, platform, *a, **k: (
        [_cand(found[platform], "Scott Friedman")] if platform in found else [], True, False))
    monkeypatch.setattr(vs, "is_configured", lambda: False)

    def run():
        return vp._row_serper_corroborate_phase(
            "Scott Friedman", {}, {"title_category": "Talent"}, {}, so.DEFAULT)

    assert run()["TikTok"].status == vs.STATUS_VERIFIED
    real = vp.category_check.account_kind
    monkeypatch.setattr(vp.category_check, "account_kind", lambda name, category, cand: (
        "mismatch" if "instagram" in cand["url"] else real(name, category, cand)))
    assert run()["TikTok"].status == vs.STATUS_MANUAL
