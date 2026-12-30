"""One test per finding of the pull request review of 30 December 2026."""
import sys
import threading
from pathlib import Path

import pytest

from app.discovery import apify, serper
from app.output import excel
from app.pipeline import options as so
from app.pipeline import orchestrator as vp
from app.verification import category_check as cc
from app.verification import verifier as vs

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "benchmarks" / "accuracy"))
import answers as saved  # noqa: E402

IG, YT, FB = "https://www.instagram.com/", "https://www.youtube.com/@", "https://www.facebook.com/"
V, M = vs.STATUS_VERIFIED, vs.STATUS_MANUAL


def _res(platform, url, status, **more):
    return vs.VerificationResult(platform=platform, best_candidate=url, status=status, **more)


# ── The client's links ───────────────────────────────────────────────────────

def _backup(monkeypatch, phase1, found, status=V):
    monkeypatch.setattr(vp, "_verify", lambda p, w, c, o: _res(p, c[0]["url"], status, confidence=90))
    gt = vp._thin_ground_truth("Jane Doe", {"title_category": "Talent"})
    return vp._row_apify_phase("Jane Doe", gt, {phase1.platform: phase1},
                               {phase1.platform: [{"url": found, "source": "apify"}]})[phase1.platform]


def test_apify_never_swaps_the_clients_link(monkeypatch):
    unopened = vp._unopened_input_result("Instagram", IG + "jane")
    assert _backup(monkeypatch, unopened, IG + "other") is unopened
    doubted = _res("Facebook", FB + "jane", M, source="Input file + LLM")
    assert _backup(monkeypatch, doubted, FB + "other") is doubted
    assert _backup(monkeypatch, doubted, FB + "jane").status == V          # may confirm it


def test_apify_still_improves_what_the_tool_found(monkeypatch):
    found = _res("Facebook", FB + "jane.fans", M, source="Serper + LLM")
    assert _backup(monkeypatch, found, FB + "jane").best_candidate == FB + "jane"


@pytest.mark.parametrize("held, client, kept", [
    (True, {}, True), (False, {"Facebook": FB + "client"}, True), (False, {}, False)])
def test_a_link_on_another_profile_does_not_replace_a_held_or_client_link(held, client, kept):
    youtube = _res("YouTube", YT + "jane", V)
    youtube.source_meta = {"backlink_to_client_profile": IG + "jane",
                           "profile_links": {"Facebook": FB + "listed"}}
    out = vp._adopt_backlink_discoveries(
        "Jane", {"YouTube": youtube, "Facebook": _res("Facebook", FB + "client", M, held=held)},
        client, {}, so.SearchOptions(mode=so.MODE_CUSTOM))
    assert (out["Facebook"].best_candidate == FB + "client") is kept


@pytest.mark.parametrize("aliases, status", [(["PewDiePie"], V), ([], M), (["Felix the Swede"], M)])
def test_a_channel_named_after_a_known_alias_is_the_clients(monkeypatch, aliases, status):
    monkeypatch.setattr(vp, "_read_input_profile", lambda p, u: ({"display_name": "PewDiePie"}, True))
    monkeypatch.setattr(vp.verification_service, "verify_platform",
                        lambda *a, **k: _res("YouTube", "", V))
    gt = vp._thin_ground_truth("Felix Kjellberg", {"title_category": "Talent"})
    gt.aliases = aliases
    out = vp._validate_input_handle("YouTube", YT + "PewDiePie", gt, so.DEFAULT, "Felix Kjellberg")
    assert out.status == status


# ── Wrong accounts Verified ──────────────────────────────────────────────────

@pytest.mark.parametrize("facts, owner, source, status", [
    ({}, "title", "Serper + LLM", V),
    ({"private": True}, "title", "Serper + LLM", M),
    ({"private_unknown": True}, "title", "Serper + LLM", M),
    ({}, "studio", "Serper + LLM", M),
    ({}, "person", "Serper + LLM", M),
    ({}, "studio", "Input file + LLM", V),              # the client's link is not asked about
])
def test_the_recheck_repeats_the_private_and_owner_checks(monkeypatch, facts, owner, source, status):
    monkeypatch.setattr(vp, "_drop_missing_profiles", lambda c, p: c)
    monkeypatch.setattr(vp, "_enrich_candidates", lambda c, p, t="": c[0]["meta"].update(facts))
    monkeypatch.setattr(vp.verification_service, "verify_platform",
                        lambda p, g, c, **k: _res(p, c[0]["url"], V, confidence=90))
    monkeypatch.setattr(vp.owner_check, "who_runs", lambda *a: (owner, "why"))
    gt = vp._thin_ground_truth("Severance", {"title_category": "TV Shows"})
    out = vp._corroborate_row("Severance", gt, {
        "X": _res("X", "https://x.com/severance", V),
        "Instagram": _res("Instagram", IG + "severanceshow", M, confidence=50, source=source)})
    assert out["Instagram"].status == status


@pytest.mark.parametrize("shown, handle, name, exact", [
    ("MrBeast Gaming", "MrBeastGaming", "MrBeast", False),
    ("", "chrisleefoundation", "Chris Lee", False),
    ("Chris Lee Foundation", "chrisleefoundation", "Chris Lee", False),
    ("Chris Lee", "chrisleefoundation", "Chris Lee", True),
    ("Lindsey Burrell News", "lindseyburrellnews", "Lindsey Burrell", True),
    ("", "realchrislee1", "Chris Lee", True),
    ("Severance Official", "severancetv", "Severance", True),
])
def test_only_an_exact_name_skips_the_ordinary_check(shown, handle, name, exact):
    assert vp._is_named_exactly(shown, handle, name) is exact


STUDIO, NETFLIX = YT + "Netflix", {"network": "Netflix"}


def _studio(monkeypatch, found, shown, status=M, **more):
    monkeypatch.setattr(vp, "_is_the_rows_own_studio", lambda url, record: "Netflix")
    monkeypatch.setattr(vp.profile_metadata, "fetch_profile_metadata",
                        lambda url, platform: {"display_name": shown})
    return vp._apply_yt_distributor_override({"YouTube": _res("YouTube", found, status)}, STUDIO,
                                             NETFLIX, "Stranger Things", **more)["YouTube"]


def test_the_titles_own_channel_stays_and_the_studios_is_named(monkeypatch):
    out = _studio(monkeypatch, YT + "StrangerThings", "Stranger Things")
    assert out.best_candidate == YT + "StrangerThings" and out.status == M
    assert STUDIO in out.reason


@pytest.mark.parametrize("found, shown", [
    (YT + "recaps", "Movie Recaps"), (YT + "strangerthingsfanpage", "Stranger Things Fanpage")])
def test_an_unrelated_or_fan_channel_gives_way_to_the_studio(monkeypatch, found, shown):
    assert _studio(monkeypatch, found, shown).best_candidate == STUDIO


def test_a_rejected_studio_channel_does_not_come_back(monkeypatch):
    monkeypatch.setattr(vp, "_is_the_rows_own_studio", lambda url, record: "Netflix")
    row = {"talent": "Stranger Things", "yt_distributor": STUDIO, "record": NETFLIX}
    assert vp._finish_row({}, row)["YouTube"].status == V
    row["decisions"] = {"rejected": {"YouTube": "https://youtube.com/@netflix/"}}
    assert "YouTube" not in vp._finish_row({}, row)


# ── Right accounts lost ──────────────────────────────────────────────────────

@pytest.mark.parametrize("name, handle, bio, kind", [
    ("The Bear", "thebearfx", "From creator Christopher Storer.", cc.KIND_OK),
    ("Severance", "severance", "From director Ben Stiller. Now streaming.", cc.KIND_OK),
    ("Severance", "severance", "From executive producer Ben Stiller. Now streaming.", cc.KIND_OK),
    ("Storm", "stormofficial", "Singer. New music out now", cc.KIND_MISMATCH),
    ("Martin", "martin", "Actor, comedian. New show streaming", cc.KIND_MISMATCH),
])
def test_a_credit_in_the_bio_is_not_the_owner(name, handle, bio, kind):
    cand = {"url": IG + handle, "source": "serper", "meta": {"display_name": name, "bio": bio}}
    assert cc.account_kind(name, "TV Shows", cand) == kind


@pytest.mark.parametrize("name, title, handle", [
    ("Robert Downey Jr.", "Robert Downey Jr. (@robertdowneyjr)", "robertdowneyjr"),
    ("Wham!", "Wham! (@wham) • Instagram photos", "wham"),
    ("Tom Hanks", "What a night with Tom Hanks! (@tomhanks)", ""),
])
def test_a_names_own_punctuation_does_not_hide_its_link(name, title, handle):
    url = serper._profile_url_from_title(title, name, "Instagram")
    assert url.rstrip("/").endswith(handle) if handle else url == ""


def test_a_profile_in_third_place_keeps_its_evidence(monkeypatch):
    monkeypatch.setattr(serper, "is_configured", lambda: True)
    monkeypatch.setattr(serper, "_CONTEXT_CACHE", {})
    monkeypatch.setattr(serper, "serper_search_raw", lambda q, num_results: {"organic": [
        {"title": "News", "link": "https://news.com/1"}, {"title": "News", "link": "https://news.com/2"},
        {"title": "Jane (@jane)", "link": "https://x.com/jane", "snippet": "Actor"}]})
    assert serper.context_for_url("https://x.com/jane")["serper_snippet"] == "Actor"


# ── Stop, spend, benchmark ───────────────────────────────────────────────────

@pytest.mark.parametrize("stop_early", [True, False])
def test_a_finished_row_survives_stop_and_is_finished_once(monkeypatch, stop_early):
    stop, finished = threading.Event(), []
    real = vp._finish_row
    monkeypatch.setattr(vp, "_finish_row", lambda r, row: finished.append(1) or real(r, row))
    monkeypatch.setattr(vp, "_row_inputs", lambda df, row: (
        "Some Show", "", {"title_category": "TV Shows", "network": "Netflix"}, {}, STUDIO))
    monkeypatch.setattr(vp, "_is_the_rows_own_studio", lambda url, record: "Netflix")
    monkeypatch.setattr(vp, "load_decisions", lambda talents: {})
    monkeypatch.setattr(vp, "_row_bio_link_phase", lambda *a, **k: {})
    monkeypatch.setattr(vp, "_row_serper_corroborate_phase", lambda *a, **k: {
        p: vs.VerificationResult(platform=p, status=vs.STATUS_NOT_FOUND) for p in vp.PLATFORMS})
    out = vp.run_pipeline_on_dataframe(
        excel.build_talent_df(["Some Show"]), should_cancel=stop.is_set,
        checkpoint=lambda df, **k: stop.set() if stop_early else None)
    assert out.iloc[0]["YouTube"] == STUDIO and len(finished) == 1


def test_a_failed_instagram_read_is_paid_for_once(monkeypatch):
    runs = []

    def fails(*args):
        runs.append(1)
        raise RuntimeError("403")

    apify.clear_cache()
    monkeypatch.setattr(apify, "instagram_configured", lambda: True)
    monkeypatch.setattr(apify, "_run_named_actor", fails)
    assert [apify.instagram_profile(IG + "Jane") for _ in range(3)] == [{}, {}, {}]
    assert len(runs) == 1
    apify.clear_cache()
    apify.instagram_profile(IG + "Jane")
    assert len(runs) == 2                                   # a new run tries again


@pytest.mark.parametrize("host, status, answer", [
    ("api.openai.com", 401, False), (saved.GOOGLE, 403, False), ("api.apify.com", 400, False),
    ("api.openai.com", 200, True), ("x.com", 404, True), ("www.facebook.com", 400, True),
    ("x.com", 503, False)])
def test_a_refused_request_is_not_an_answer(host, status, answer):
    assert saved._is_answer({"status": status}, host) is answer
