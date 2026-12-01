"""
Executed-brand counting for the Costs dashboard's "Total Search Volume" card.

A brand counts as executed only once a "<Platform> Status" cell holds a real
outcome (past the "Not Checked" seed), so a stalled/cancelled run contributes
only its processed rows, not its uploaded total.
"""
from app.main import _count_executed
from app.output.excel import status_col, ordered_columns
from app.verification.verifier import (
    STATUS_VERIFIED, STATUS_MANUAL, STATUS_NOT_FOUND, STATUS_STOPPED,
)

# The five platform status columns, exactly as the result rows key them.
_STATUS_COLS = [c for c in ordered_columns() if c.endswith(" Status")]


def _seed_row() -> dict:
    """A row before the pipeline reached it: every platform "Not Checked"."""
    return {c: STATUS_STOPPED for c in _STATUS_COLS}


def _processed_row(status: str = STATUS_VERIFIED) -> dict:
    row = _seed_row()
    row[_STATUS_COLS[0]] = status  # one real outcome is enough
    return row


def test_none_rows_returns_none_so_a_checkpoint_is_not_clobbered():
    # The failure path persists no rows; it must not overwrite a stored count.
    assert _count_executed(None) is None


def test_empty_run_counts_zero():
    assert _count_executed([]) == 0


def test_fully_processed_run_counts_every_row():
    rows = [_processed_row() for _ in range(5)]
    assert _count_executed(rows) == 5


def test_partial_run_counts_only_processed_rows():
    # 2 ran, 3 were never reached (the stalled-run scenario: uploaded 5, ran 2).
    rows = [_processed_row(), _processed_row(), _seed_row(), _seed_row(), _seed_row()]
    assert _count_executed(rows) == 2


def test_not_found_is_a_real_outcome_and_counts():
    # Searched, spent resources, found no handle — still executed.
    assert _count_executed([_processed_row(STATUS_NOT_FOUND)]) == 1


def test_manual_review_counts():
    assert _count_executed([_processed_row(STATUS_MANUAL)]) == 1


def test_not_checked_seed_does_not_count():
    assert _count_executed([_seed_row()]) == 0


def test_blank_status_cells_do_not_count():
    # A row whose status cells are blank (not even seeded) is not "executed".
    assert _count_executed([{c: "" for c in _STATUS_COLS}]) == 0


def test_only_the_status_columns_decide_not_links_or_names():
    # A real link/name present but every status still "Not Checked" => not executed.
    row = _seed_row()
    row["Talent Name"] = "Selena Gomez"
    row["Instagram"] = "https://instagram.com/selenagomez"
    assert _count_executed([row]) == 0
    # Flip just the status and it counts.
    row[status_col("Instagram")] = STATUS_VERIFIED
    assert _count_executed([row]) == 1


def test_predicate_is_single_sourced_from_status_stopped():
    # The "not run" seed must be the pipeline's own constant, not a stray literal —
    # so if STATUS_STOPPED's value changes, _count_executed follows automatically.
    row = {_STATUS_COLS[0]: STATUS_STOPPED}
    assert _count_executed([row]) == 0
    assert STATUS_STOPPED == "Not Checked"  # the value the seed/backfill rely on


# ── /api/costs/summary wiring ────────────────────────────────────────────────

def test_costs_summary_attaches_search_volume_by_day(monkeypatch):
    """The endpoint must add the executed-brand series to the summary without
    disturbing the cost aggregate it wraps."""
    from app import main

    series = [{"day": "2026-11-01", "brands": 50}, {"day": "2026-11-02", "brands": 30}]
    base = {"totals": {"total_usd": 0.0}, "by_day": []}
    monkeypatch.setattr(main.db_service, "aggregate_costs", lambda start, end: base)
    monkeypatch.setattr(main.cost_backfill, "merge_into_summary", lambda s: s)
    calls = {"n": 0}
    monkeypatch.setattr(main.db_service, "executed_brands_by_day",
                        lambda: (calls.__setitem__("n", calls["n"] + 1), series)[1])

    out = main.costs_summary(start=None, end=None, user=None)

    assert out["search_volume_by_day"] == series
    assert calls["n"] == 1                      # queried exactly once per summary
    assert out["by_day"] == []                  # cost aggregate left untouched


# ── save_job persists executed_brands, COALESCE-keeps a checkpoint's value ────

def _sql_sink(monkeypatch):
    from app.persistence import db as db_service
    sink = []

    class _Cur:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, sql, params=None): sink.append((sql, params))

    class _Conn:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def cursor(self, **k): return _Cur()

    monkeypatch.setattr(db_service, "is_configured", lambda: True)
    monkeypatch.setattr(db_service, "_connection", lambda: _Conn())
    return db_service, sink


def test_save_job_writes_executed_brands_and_coalesces(monkeypatch):
    db_service, sink = _sql_sink(monkeypatch)
    db_service.save_job("job-1", {"status": "completed", "executed_brands": 42},
                        rows=[{"Instagram Status": "Verified"}])
    sql, params = sink[0]
    assert "executed_brands" in sql
    # A lifecycle write never nulls out a value a checkpoint already stored.
    assert "COALESCE(EXCLUDED.executed_brands, job.executed_brands)" in sql
    assert 42 in params


def test_save_job_failure_path_binds_none_so_coalesce_keeps_the_checkpoint(monkeypatch):
    # The failure path persists the job dict as-is (no executed_brands key); the
    # bound value is None, so COALESCE keeps whatever the last checkpoint stored.
    db_service, sink = _sql_sink(monkeypatch)
    db_service.save_job("job-1", {"status": "failed"}, rows=None)
    _sql, params = sink[0]
    assert params[-1] is None                   # executed_brands is the last bound param
