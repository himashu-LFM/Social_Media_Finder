"""Cost tracking — attribution, thread-pool context propagation, snapshot pricing.
The key case is test_records_propagate_across_thread_pool (CtxThreadPoolExecutor
must carry the run-id ContextVar into pool workers, or every record is dropped)."""

import contextvars

import pytest

from app.common import cost
from app.common.concurrency import CtxThreadPoolExecutor


@pytest.fixture(autouse=True)
def _clean_run():
    """Each test starts with no active run and known prices."""
    token = cost._run_id.set(None)
    yield
    cost._run_id.reset(token)


@pytest.fixture
def _prices(monkeypatch):
    monkeypatch.setenv("SERPER_USD_PER_SEARCH", "0.001")          # $50 plan
    monkeypatch.setenv("LLM_PRICE_GPT_4O_MINI_INPUT_PER_1K", "0.00015")
    monkeypatch.setenv("LLM_PRICE_GPT_4O_MINI_OUTPUT_PER_1K", "0.00060")
    monkeypatch.setenv("APIFY_USD_PER_RESULT_MAIN", "0.002")
    monkeypatch.setenv("APIFY_USD_PER_RESULT_IG", "0.0015")
    # The IG rate keys off the actor that actually runs (apify.APIFY_INSTAGRAM_ACTOR_ID).
    import app.discovery.apify as apify_mod
    monkeypatch.setattr(apify_mod, "APIFY_INSTAGRAM_ACTOR_ID", "data-slayer/ig", raising=False)


def test_records_noop_without_active_run():
    """Outside any run, recording must be a safe no-op (no crash, nothing kept)."""
    cost.record_serper(5)
    cost.record_llm("gpt-4o-mini", 100, 50)
    cost.record_apify("tri_angle/social-media-finder", results=3)
    snap = cost.snapshot("never-started")
    assert snap["total_usd"] == 0.0


def test_records_propagate_across_thread_pool(_prices):
    """The critical fix: records made inside pool workers attribute to the run."""
    job_id = "job-threads"
    cost.start_run(job_id)
    try:
        def worker(_):
            # Runs in a pool thread — must still see the active run id.
            cost.record_serper(1)
            cost.record_llm("gpt-4o-mini", 1000, 100, provider="openai")
            return cost._run_id.get()

        with CtxThreadPoolExecutor(max_workers=4) as pool:
            seen = list(pool.map(worker, range(8)))

        assert seen == [job_id] * 8                      # context propagated
        snap = cost.snapshot(job_id)
        assert snap["serper"]["credits"] == 8            # 8 workers each recorded
        model = snap["llm"]["by_model"]["gpt-4o-mini"]
        assert model["input_tokens"] == 8000
        assert model["output_tokens"] == 800
    finally:
        cost.clear(job_id)


def test_plain_pool_would_drop_records():
    """Guard the premise: a *plain* pool loses the context (so the fix is needed)."""
    from concurrent.futures import ThreadPoolExecutor
    cost._run_id.set("job-x")
    with ThreadPoolExecutor(max_workers=2) as pool:
        seen = list(pool.map(lambda _: cost._run_id.get(), range(2)))
    assert seen == [None, None]


def test_snapshot_prices_each_resource(_prices):
    job_id = "job-prices"
    cost.start_run(job_id)
    try:
        cost.record_serper(10)                                   # 10 * 0.001 = 0.01
        cost.record_llm("gpt-4o-mini", 10_000, 2_000)            # 0.0015 + 0.0012 = 0.0027
        cost.record_apify("tri_angle/social-media-finder", results=5)   # 5 * 0.002 = 0.01
        cost.record_apify("data-slayer/ig", results=4)                  # 4 * 0.0015 = 0.006
        snap = cost.snapshot(job_id)

        assert snap["serper"]["usd"] == pytest.approx(0.01)
        assert snap["serper"]["usd_per_search"] == 0.001
        assert snap["llm"]["usd"] == pytest.approx(0.0027)
        assert snap["apify"]["usd"] == pytest.approx(0.016)
        assert snap["apify"]["estimate"] is True
        assert snap["apify"]["by_actor"]["data-slayer/ig"]["usd_per_result"] == 0.0015
        assert snap["total_usd"] == pytest.approx(0.01 + 0.0027 + 0.016)
    finally:
        cost.clear(job_id)


def test_ig_priced_by_running_actor_id(monkeypatch):
    """#5: IG results price at the IG rate using the id of the actor that actually
    runs (apify.APIFY_INSTAGRAM_ACTOR_ID) — not a separate env var that must be kept
    in sync. Without the fix this fell through to the main rate."""
    monkeypatch.setenv("APIFY_USD_PER_RESULT_MAIN", "0.002")
    monkeypatch.setenv("APIFY_USD_PER_RESULT_IG", "0.0015")
    import app.discovery.apify as apify_mod
    monkeypatch.setattr(apify_mod, "APIFY_INSTAGRAM_ACTOR_ID",
                        "data-slayer~instagram-user-info-scraper-cookieless", raising=False)

    job_id = "job-ig-price"
    cost.start_run(job_id)
    try:
        cost.record_apify("data-slayer~instagram-user-info-scraper-cookieless", results=4)
        cost.record_apify("tri_angle/social-media-finder", results=5)
        by = cost.snapshot(job_id)["apify"]["by_actor"]
        assert by["data-slayer~instagram-user-info-scraper-cookieless"]["usd_per_result"] == 0.0015
        assert by["tri_angle/social-media-finder"]["usd_per_result"] == 0.002
    finally:
        cost.clear(job_id)


def test_concurrent_runs_stay_isolated(_prices):
    """Two runs on two threads must not bleed into each other."""
    import threading

    results = {}

    def run(job_id, credits):
        cost.start_run(job_id)                       # sets the ContextVar on THIS thread
        cost.record_serper(credits)
        results[job_id] = cost.snapshot(job_id)
        cost.clear(job_id)

    t1 = threading.Thread(target=run, args=("run-A", 3))
    t2 = threading.Thread(target=run, args=("run-B", 7))
    t1.start(); t2.start(); t1.join(); t2.join()

    assert results["run-A"]["serper"]["credits"] == 3
    assert results["run-B"]["serper"]["credits"] == 7


def test_serper_reprice_without_rerun(monkeypatch):
    """Changing the price env re-values the same raw units — no re-run needed."""
    job_id = "job-reprice"
    cost.start_run(job_id)
    try:
        cost.record_serper(100)
        monkeypatch.setenv("SERPER_USD_PER_SEARCH", "0.001")      # $50 plan
        assert cost.snapshot(job_id)["serper"]["usd"] == pytest.approx(0.1)
        monkeypatch.setenv("SERPER_USD_PER_SEARCH", "0.00075")    # $375 plan
        assert cost.snapshot(job_id)["serper"]["usd"] == pytest.approx(0.075)
    finally:
        cost.clear(job_id)
