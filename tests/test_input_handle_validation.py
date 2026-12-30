"""
Input-handle name check (loophole #4).

A client-supplied Instagram/YouTube handle is now confirmed to actually belong to
the talent: the tool reads the profile's own name and lets the LLM compare it to
the name + category. A different-named profile (the classic
"Stephanie Miller -> stephclairesmith" wrong input) is flagged Manual Review
instead of being trusted; an unreadable profile is flagged too; and when the
reader itself is unavailable (Apify off) the input is trusted as before.
"""
from app.discovery import apify as ap
from app.pipeline import options as so
from app.pipeline import orchestrator as vp
from app.verification import verifier as vs

GT = vp._thin_ground_truth("Billy Garvey")


def _res(status, url="https://www.instagram.com/x"):
    return vs.VerificationResult(platform="Instagram", best_candidate=url, status=status)


def test_name_match_stays_verified(monkeypatch):
    monkeypatch.setattr(vp, "_read_input_profile",
                        lambda p, u: ({"display_name": "Billy Garvey"}, True))
    monkeypatch.setattr(vp.verification_service, "verify_platform",
                        lambda *a, **k: _res(vs.STATUS_VERIFIED))
    out = vp._validate_input_handle(
        "Instagram", "https://www.instagram.com/drbillygarvey", GT, so.DEFAULT)
    assert out.status == vs.STATUS_VERIFIED
    assert out.source == "Input file (name-checked)"
    assert out.best_candidate.endswith("drbillygarvey")


def test_name_mismatch_is_flagged_not_trusted(monkeypatch):
    # The real Stephanie Miller case: the file's IG is actually Steph Claire Smith.
    monkeypatch.setattr(vp, "_read_input_profile",
                        lambda p, u: ({"display_name": "Steph Claire Smith"}, True))
    monkeypatch.setattr(vp.verification_service, "verify_platform",
                        lambda *a, **k: _res(vs.STATUS_WRONG))
    gt = vp._thin_ground_truth("Stephanie Miller")
    out = vp._validate_input_handle(
        "Instagram", "https://www.instagram.com/stephclairesmith", gt, so.DEFAULT)
    assert out.status == vs.STATUS_MANUAL
    assert out.source == "Input file (unverified)"
    assert out.best_candidate.endswith("stephclairesmith")   # link is kept
    assert "Steph Claire Smith" in out.reason


def test_unreadable_profile_is_flagged_for_review(monkeypatch):
    monkeypatch.setattr(vp, "_read_input_profile", lambda p, u: (None, True))
    out = vp._validate_input_handle(
        "Instagram", "https://www.instagram.com/private_one", GT, so.DEFAULT)
    assert out.status == vs.STATUS_MANUAL
    assert out.best_candidate.endswith("private_one")


def test_an_input_page_nobody_could_open_is_kept_but_not_verified(monkeypatch):
    monkeypatch.setattr(vp, "_read_input_profile", lambda p, u: (None, False))
    out = vp._validate_input_handle(
        "Instagram", "https://www.instagram.com/someone", GT, so.DEFAULT)
    assert out.status == vs.STATUS_MANUAL and out.held
    assert out.best_candidate == "https://www.instagram.com/someone"
    # Nothing speaks against it, so it may still help find the rest of the row.
    assert vp._confirmed_handles({"Instagram": out}) == {"Instagram": out.best_candidate}


def test_instagram_falls_back_to_the_public_page_when_apify_fails(monkeypatch):
    monkeypatch.setattr(vp.apify_service, "instagram_profile", lambda url: {})
    monkeypatch.setattr(vp.profile_metadata, "fetch_profile_metadata",
                        lambda url, platform: {"display_name": "Some One"})
    assert vp._read_input_profile("Instagram", "https://www.instagram.com/someone") == (
        {"display_name": "Some One"}, True)


# ── Scenario 2: the YouTube reader (_read_input_profile) ──────

def test_youtube_input_read_returns_the_channel_name(monkeypatch):
    monkeypatch.setattr(vp.profile_metadata, "fetch_profile_metadata",
                        lambda url, platform: {"display_name": "Mamamia"})
    meta, flag = vp._read_input_profile("YouTube", "https://www.youtube.com/@mamamia")
    assert flag is True and meta.get("display_name") == "Mamamia"


def test_youtube_missing_channel_is_flag_worthy(monkeypatch):
    monkeypatch.setattr(vp.profile_metadata, "fetch_profile_metadata", lambda url, platform: {})
    monkeypatch.setattr(vp.profile_metadata, "profile_is_missing", lambda url, platform: True)
    meta, flag = vp._read_input_profile("YouTube", "https://www.youtube.com/@ghost")
    assert meta is None and flag is True          # 404 -> flag for review


def test_youtube_present_but_unreadable_is_not_called_missing(monkeypatch):
    monkeypatch.setattr(vp.profile_metadata, "fetch_profile_metadata", lambda url, platform: {})
    monkeypatch.setattr(vp.profile_metadata, "profile_is_missing", lambda url, platform: False)
    meta, flag = vp._read_input_profile("YouTube", "https://www.youtube.com/@blocked")
    assert meta is None and flag is False         # exists but unreadable


def test_confirmed_handles_excludes_flagged():
    resolved = {
        "Instagram": vs.VerificationResult(
            platform="Instagram", best_candidate="https://ig/ok", status=vs.STATUS_VERIFIED),
        "YouTube": vs.VerificationResult(
            platform="YouTube", best_candidate="https://yt/bad", status=vs.STATUS_MANUAL),
    }
    assert vp._confirmed_handles(resolved) == {"Instagram": "https://ig/ok"}


def _record_anchors(monkeypatch):
    seen = {}

    def rec(handles):
        seen["handles"] = dict(handles)
        return []

    monkeypatch.setattr(vp.bio_link_service, "anchors", rec)
    monkeypatch.setattr(vp.apify_service, "instagram_configured", lambda: False)
    return seen


def test_flagged_instagram_anchor_does_not_seed_the_row(monkeypatch):
    # The supplied Instagram validates as a mismatch (wrong person).
    monkeypatch.setattr(vp, "_validate_input_handle",
                        lambda platform, url, gt, options, talent="": vs.VerificationResult(
                            platform=platform, best_candidate=url,
                            status=vs.STATUS_MANUAL, source="Input file (unverified)"))
    seen = _record_anchors(monkeypatch)
    out = vp._row_bio_link_phase(
        "Shakira", {"Instagram": "https://www.instagram.com/wrongperson"}, {}, so.DEFAULT)
    assert out["Instagram"].status == vs.STATUS_MANUAL   # flagged
    assert seen["handles"] == {}                          # NOT used to source the row


def test_confirmed_instagram_anchor_is_used_to_seed_the_row(monkeypatch):
    monkeypatch.setattr(vp, "_validate_input_handle",
                        lambda platform, url, gt, options, talent="": vs.VerificationResult(
                            platform=platform, best_candidate=url,
                            status=vs.STATUS_VERIFIED, source="Input file (name-checked)"))
    seen = _record_anchors(monkeypatch)
    ig = "https://www.instagram.com/shakira"
    vp._row_bio_link_phase("Shakira", {"Instagram": ig}, {}, so.DEFAULT)
    assert seen["handles"] == {"Instagram": ig}          # confirmed -> seeds the row


def test_profile_read_and_bio_links_share_one_actor_run(monkeypatch):
    """Reading a profile for validation and for bio-link sourcing costs ONE run."""
    ap.clear_cache()
    calls = {"n": 0}

    def fake_actor(actor_id, actor_input):
        calls["n"] += 1
        return [{"username": "kako", "fullName": "Kako",
                 "biography": "yt: https://youtube.com/@kako"}]

    monkeypatch.setattr(ap, "instagram_configured", lambda: True)
    monkeypatch.setattr(ap, "_run_named_actor", fake_actor)

    url = "https://www.instagram.com/kako"
    prof = ap.instagram_profile(url)
    ap.instagram_bio_links(url)

    assert calls["n"] == 1                      # one actor run, shared via cache
    assert prof.get("display_name") == "Kako"
    ap.clear_cache()


# ── Loophole #4 hardening: surname-consistency guard ─────────────────────────

def test_input_surname_mismatch_flags_wrong_person(monkeypatch):
    # "Stephanie Miller" supplied as 'stephclairesmith' (profile: Steph Claire Smith).
    monkeypatch.setattr(vp, "_read_input_profile",
                        lambda p, u: ({"display_name": "Steph Claire Smith",
                                       "username": "stephclairesmith"}, True))
    gt = vp._thin_ground_truth("Stephanie Miller")
    out = vp._validate_input_handle(
        "Instagram", "https://www.instagram.com/stephclairesmith", gt, so.DEFAULT,
        "Stephanie Miller")
    assert out.status == vs.STATUS_MANUAL
    assert "surname" in out.reason.lower()


def test_input_surname_match_is_not_flagged(monkeypatch):
    # Brandon's real profile IS named "Brandon Mychal Smith" (handle just ends 'ceo')
    # — surname present, so the guard must NOT flag it; the LLM decides as before.
    monkeypatch.setattr(vp, "_read_input_profile",
                        lambda p, u: ({"display_name": "Brandon Mychal Smith",
                                       "username": "brandonsmithceo"}, True))
    monkeypatch.setattr(vp.verification_service, "verify_platform",
                        lambda *a, **k: _res(vs.STATUS_VERIFIED,
                                             "https://www.instagram.com/brandonsmithceo"))
    gt = vp._thin_ground_truth("Brandon Mychal Smith")
    out = vp._validate_input_handle(
        "Instagram", "https://www.instagram.com/brandonsmithceo", gt, so.DEFAULT,
        "Brandon Mychal Smith")
    assert out.status == vs.STATUS_VERIFIED


def test_surname_guard_skips_brands():
    # Organisations have no surname — the guard must never fire on them.
    gt = vp._thin_ground_truth("ABC Radio National")
    gt.is_person = False
    assert vp._input_surname_mismatch(
        {"display_name": "ABC News", "username": "abc"},
        "https://instagram.com/abc", gt, "ABC Radio National") is False


# ── YouTube over-flag fix: surname guard is Instagram-only ────────────────────

def test_youtube_brand_channel_is_not_surname_flagged(monkeypatch):
    # A correct, client-supplied YouTube channel branded with a show name
    # ("The Jane Show") legitimately omits the person's surname. The deterministic
    # surname guard must NOT fire for YouTube — the channel goes through the normal
    # name-check and stays Verified.
    monkeypatch.setattr(vp, "_read_input_profile",
                        lambda p, u: ({"display_name": "The Jane Show",
                                       "username": "thejaneshow"}, True))
    monkeypatch.setattr(vp.verification_service, "verify_platform",
                        lambda *a, **k: vs.VerificationResult(
                            platform="YouTube",
                            best_candidate="https://www.youtube.com/@thejaneshow",
                            status=vs.STATUS_VERIFIED))
    gt = vp._thin_ground_truth("Jane Doe")
    out = vp._validate_input_handle(
        "YouTube", "https://www.youtube.com/@thejaneshow", gt, so.DEFAULT, "Jane Doe")
    assert out.status == vs.STATUS_VERIFIED      # not flagged by the surname guard


def test_instagram_surname_in_bio_is_not_flagged(monkeypatch):
    # An IG account whose display name/handle is brand-ish but whose BIO carries the
    # person's surname is the real account -> the bio rescues it from the guard.
    monkeypatch.setattr(vp, "_read_input_profile",
                        lambda p, u: ({"display_name": "The Jane Show",
                                       "username": "thejaneshow",
                                       "bio": "Official page of Jane Doe"}, True))
    monkeypatch.setattr(vp.verification_service, "verify_platform",
                        lambda *a, **k: _res(vs.STATUS_VERIFIED,
                                             "https://www.instagram.com/thejaneshow"))
    gt = vp._thin_ground_truth("Jane Doe")
    out = vp._validate_input_handle(
        "Instagram", "https://www.instagram.com/thejaneshow", gt, so.DEFAULT, "Jane Doe")
    assert out.status == vs.STATUS_VERIFIED      # bio contains "Doe" -> not flagged


# ── #3: entity-aware thin ground truth for no-Wikipedia rows ──────────────────

def test_thin_is_person_detects_show_or_group_names():
    assert vp._thin_is_person("Dyl & Friends Podcast", None)[0] is False
    assert vp._thin_is_person("ABC Radio National", None)[0] is False
    assert vp._thin_is_person("The Daily Show", None)[0] is False


def test_thin_is_person_keeps_plain_person_names():
    assert vp._thin_is_person("Emily Vernem", None)[0] is True
    assert vp._thin_is_person("Billy Garvey", None)[0] is True


def test_explicit_person_category_overrides_name_markers():
    # The client's taxonomy wins: a person stays a person despite a format word.
    assert vp._thin_is_person("Jane Radio", {"title_category": "Talent"})[0] is True


def test_surname_guard_skips_inferred_org_name():
    # "Dyl & Friends Podcast" reads as a show -> the guard must not invent a
    # 'Podcast' surname and flag the host's handle on that basis.
    gt = vp._thin_ground_truth("Dyl & Friends Podcast")
    assert gt.is_person is False
    assert vp._input_surname_mismatch(
        {"display_name": "Dylan Buckley", "username": "dylbuckley"},
        "https://instagram.com/dylbuckley", gt, "Dyl & Friends Podcast") is False


def test_surname_guard_still_fires_on_person_with_wrong_handle():
    # "Emily Vernem" given a different account (dylandfriends) -> still flagged.
    gt = vp._thin_ground_truth("Emily Vernem")
    assert gt.is_person is True
    assert vp._input_surname_mismatch(
        {"display_name": "Dyl & Friends", "username": "dylandfriends"},
        "https://instagram.com/dylandfriends", gt, "Emily Vernem") is True
