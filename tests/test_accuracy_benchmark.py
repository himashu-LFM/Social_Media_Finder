"""The benchmark's own rules: what it calls worse, and what it saves."""
import sys
from pathlib import Path

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "benchmarks" / "accuracy"))
import answers as saved  # noqa: E402
import run as bench  # noqa: E402

CASE = {"id": 1, "name": "Storm", "row": {"facebook_page": "https://www.facebook.com/Storm.TV"},
        "answers": {"Instagram": ["stormtv"], "Facebook": ["storm.tv"]},
        "must_not": {"Instagram": ["jointhestorm"]}}


def _compare(platform, before, now):
    def table(cell):
        row = {p: {"link": "", "status": "", "reason": ""} for p in bench.PLATFORMS}
        row[platform] = {"link": cell[0], "status": cell[1], "reason": ""}
        return bench.cells([CASE], [row])
    return bench.compare([CASE], table(before), table(now))


IG = "https://www.instagram.com/"
FB = "https://www.facebook.com/"
V, M = "Verified", "Manual"


@pytest.mark.parametrize("platform, before, now", [
    ("Instagram", (IG + "stormtv", V), ("", "")),
    ("Instagram", (IG + "stormtv", V), (IG + "stormtv", M)),
    ("Instagram", ("", ""), (IG + "jointhestorm", M)),
    ("Instagram", ("", ""), (IG + "stormfan", V)),
    ("TikTok", ("", ""), ("https://www.tiktok.com/@storm", V)),
    ("Facebook", (FB + "storm.tv", M), (FB + "other", M)),
])
def test_what_counts_as_worse(platform, before, now):
    worse, _ = _compare(platform, before, now)
    assert len(worse) == 1


@pytest.mark.parametrize("before, now, listed", [
    ((IG + "stormtv", M), ("https://instagram.com/StormTV/", V), 1),
    ((IG + "jointhestorm", V), ("", ""), 1),
    ((IG + "stormfan", V), (IG + "stormfan", M), 1),
    ((IG + "stormtv", V), ("https://instagram.com/StormTV/", V), 0),
])
def test_what_does_not(before, now, listed):
    worse, changed = _compare("Instagram", before, now)
    assert not worse and len(changed) == listed


def test_an_unsaved_question_is_reported_and_never_sent(tmp_path, monkeypatch):
    monkeypatch.setattr(requests.sessions.Session, "request",
                        lambda *a, **k: pytest.fail("went online"))
    answers = saved.Answers(tmp_path / "a.xz")
    answers.install()
    with pytest.raises(requests.ConnectionError):
        requests.get("https://example.com/new")
    assert len(answers.missing) == 1


def test_a_saved_page_keeps_what_is_read_and_drops_the_rest():
    page = ('<meta property="og:title" content="Storm"><script>var player = {"a": 1}</script>'
            '"is_private":true <a href="https://linktr.ee/storm">x</a>')
    kept = saved._reduce(page)
    assert all(s in kept for s in ("og:title", '"is_private":true', "linktr.ee/storm"))
    assert "player" not in kept
