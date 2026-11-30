"""Monthly cost report — windows, combined totals, rendering, and send flow.
All offline: db and emailer are monkeypatched; cost_backfill uses the real JSON."""

import datetime as dt

from app.jobs import monthly_report as mr


def test_previous_month_utc():
    assert mr.previous_month(dt.datetime(2026, 1, 15, tzinfo=dt.timezone.utc)) == "2025-12"
    assert mr.previous_month(dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc)) == "2026-11"


def test_month_window():
    assert mr._month_window("2026-11") == ("2026-11-01", "2026-12-01")
    assert mr._month_window("2026-12") == ("2026-12-01", "2027-01-01")


def _stub_db(monkeypatch, runs=None, run_count=0):
    monkeypatch.setattr(mr.db, "aggregate_costs", lambda s, e, strict=False: {
        "totals": {"serper_usd": 1.0, "apify_usd": 0.0, "llm_usd": 0.5,
                   "run_count": run_count},
        "by_day": [], "by_resource": {}})
    monkeypatch.setattr(mr.db, "cost_runs",
                        lambda limit=1000, start=None, end=None, strict=False: list(runs or []))


def test_build_report_combines_tracked_and_backfill(monkeypatch):
    _stub_db(monkeypatch, runs=[{"id": "j1", "created_at": "2026-11-27T10:00:00+00:00",
                                 "source_filename": "a.xlsx", "name_count": 3,
                                 "serper_usd": 1.0, "apify_usd": 0.0, "llm_usd": 0.5,
                                 "total_cost_usd": 1.5}], run_count=2)
    rep = mr.build_report("2026-11")
    # Nov backfill is folded in, so totals exceed the tracked-only figures.
    assert rep["totals"]["serper"] > 1.0
    assert rep["totals"]["apify"] > 0.0
    assert rep["tracked_run_count"] == 2
    assert any(r.get("backfill") for r in rep["runs"])     # backfill rows present
    assert any(r["id"] == "j1" for r in rep["runs"])       # tracked run present


def test_build_xlsx_is_a_workbook():
    rep = {"month": "2026-11", "totals": {"serper": 1, "apify": 2, "llm": 3, "total": 6},
           "runs": [], "tracked_run_count": 0}
    assert mr.build_xlsx(rep)[:2] == b"PK"   # .xlsx is a zip


def test_render_html_shows_total():
    rep = {"month": "2026-11", "totals": {"serper": 1.0, "apify": 2.0, "llm": 3.0, "total": 6.0},
           "runs": [], "tracked_run_count": 0}
    html = mr.render_html(rep)
    assert "$6.00" in html and "total spend" in html.lower() and "cost summary" in html.lower()


def test_run_no_recipients(monkeypatch):
    monkeypatch.setenv("COST_REPORT_RECIPIENTS", "")
    assert mr.run_monthly_report("2026-11")["status"] == "no_recipients"


def test_run_skips_when_month_already_claimed(monkeypatch):
    monkeypatch.setenv("COST_REPORT_RECIPIENTS", "a@x.com")
    monkeypatch.setattr(mr.db, "claim_report_month", lambda m, r: False)  # lost the race
    assert mr.run_monthly_report("2026-11")["status"] == "skipped"


def test_run_claims_then_sends(monkeypatch):
    monkeypatch.setenv("COST_REPORT_RECIPIENTS", "a@x.com, b@y.com")
    claim = {}
    monkeypatch.setattr(mr.db, "claim_report_month",
                        lambda m, r: claim.update(month=m, recips=r) or True)
    _stub_db(monkeypatch)
    captured = {}
    monkeypatch.setattr(mr.emailer, "send_report",
                        lambda to, subj, html, text, attachment=None:
                        captured.update(to=to, attach=attachment) or True)
    marked = {}
    monkeypatch.setattr(mr.db, "mark_report_sent", lambda m: marked.update(month=m))
    res = mr.run_monthly_report("2026-11")
    assert res["status"] == "sent"
    assert claim["month"] == "2026-11" and claim["recips"] == "a@x.com, b@y.com"
    assert captured["to"] == ["a@x.com", "b@y.com"]
    assert captured["attach"][0] == "cost_report_2026-11.xlsx"
    assert marked["month"] == "2026-11"   # lease confirmed only after a successful send


def test_run_releases_claim_on_send_failure(monkeypatch):
    monkeypatch.setenv("COST_REPORT_RECIPIENTS", "a@x.com")
    monkeypatch.setattr(mr.db, "claim_report_month", lambda m, r: True)
    _stub_db(monkeypatch)
    monkeypatch.setattr(mr.emailer, "send_report", lambda *a, **k: False)   # send fails
    released = {}
    monkeypatch.setattr(mr.db, "release_report_month", lambda m: released.update(month=m))
    res = mr.run_monthly_report("2026-11")
    assert res["status"] == "send_failed"
    assert released["month"] == "2026-11"   # claim released so a retry can resend


def test_force_bypasses_claim(monkeypatch):
    monkeypatch.setenv("COST_REPORT_RECIPIENTS", "a@x.com")

    def _boom(*a, **k):
        raise AssertionError("claim_report_month must not run under force")

    monkeypatch.setattr(mr.db, "claim_report_month", _boom)
    _stub_db(monkeypatch)
    monkeypatch.setattr(mr.emailer, "send_report", lambda *a, **k: True)
    recorded = {}
    monkeypatch.setattr(mr.db, "record_report_sent", lambda m, r: recorded.update(month=m))
    res = mr.run_monthly_report("2026-11", force=True)
    assert res["status"] == "sent" and recorded["month"] == "2026-11"


def test_html_escapes_source_filename():
    rep = {"month": "2026-11", "totals": {"serper": 0, "apify": 0, "llm": 0, "total": 0},
           "runs": [{"created_at": "2026-11-10T00:00:00+00:00",
                     "source_filename": "<script>evil</script>.xlsx", "name_count": 1,
                     "serper_usd": 0, "apify_usd": 0, "llm_usd": 0, "total_cost_usd": 0}],
           "tracked_run_count": 1}
    html = mr.render_html(rep)
    assert "<script>evil" not in html
    assert "&lt;script&gt;evil" in html


def test_xlsx_safe_neutralises_formulas():
    assert mr._xlsx_safe('=HYPERLINK("http://evil","x")').startswith("'=")
    assert mr._xlsx_safe("+1").startswith("'+")
    assert mr._xlsx_safe("normal.xlsx") == "normal.xlsx"


def test_build_xlsx_neutralises_formula_filename():
    from io import BytesIO
    from openpyxl import load_workbook
    rep = {"month": "2026-11", "totals": {"serper": 0, "apify": 0, "llm": 0, "total": 0},
           "runs": [{"created_at": "2026-11-10T00:00:00+00:00", "source_filename": "=cmd()",
                     "name_count": 1, "serper_usd": 0, "apify_usd": 0, "llm_usd": 0,
                     "total_cost_usd": 0}],
           "tracked_run_count": 1}
    ws = load_workbook(BytesIO(mr.build_xlsx(rep))).active
    assert ws.cell(row=2, column=2).value == "'=cmd()"   # source_filename column, prefixed


def test_run_errors_when_claim_fails(monkeypatch):
    # claim returning None = DB error / report_log missing — must be an error, not a skip.
    monkeypatch.setenv("COST_REPORT_RECIPIENTS", "a@x.com")
    monkeypatch.setattr(mr.db, "claim_report_month", lambda m, r: None)
    res = mr.run_monthly_report("2026-11")
    assert res["status"] == "error"


def test_report_fails_loudly_on_db_error(monkeypatch):
    # #1: a DB read error in the report path must NOT send a wrong/backfill-only
    # report and mark the month sent — it releases the claim and reports send_failed.
    monkeypatch.setenv("COST_REPORT_RECIPIENTS", "a@x.com")
    monkeypatch.setattr(mr.db, "claim_report_month", lambda m, r: True)

    def _boom(*a, **k):
        raise RuntimeError("DB down")

    monkeypatch.setattr(mr.db, "aggregate_costs", _boom)
    emailed = {}
    monkeypatch.setattr(mr.emailer, "send_report",
                        lambda *a, **k: emailed.update(x=True) or True)
    released = {}
    monkeypatch.setattr(mr.db, "release_report_month", lambda m: released.update(month=m))
    res = mr.run_monthly_report("2026-11")
    assert res["status"] == "send_failed"
    assert released["month"] == "2026-11"   # claim freed so a later run can retry
    assert "x" not in emailed               # nothing was emailed


def test_invalid_month_is_rejected(monkeypatch):
    # #6: a malformed month must error out before claiming — never build invalid
    # date bounds and quietly email a $0 report.
    monkeypatch.setenv("COST_REPORT_RECIPIENTS", "a@x.com")

    def _boom(*a, **k):
        raise AssertionError("must not claim/send on an invalid month")

    monkeypatch.setattr(mr.db, "claim_report_month", _boom)
    assert mr.run_monthly_report("2026-13")["status"] == "error"


def test_recipients_split_on_comma_and_semicolon(monkeypatch):
    monkeypatch.setenv("COST_REPORT_RECIPIENTS", "a@x.com; b@y.com , c@z.com")
    assert mr._recipients() == ["a@x.com", "b@y.com", "c@z.com"]


def test_html_caps_inline_rows():
    runs = [{"created_at": f"2026-11-{(i % 27) + 1:02d}T00:00:00+00:00",
             "source_filename": f"f{i}.xlsx", "name_count": 1,
             "serper_usd": 0, "apify_usd": 0, "llm_usd": 0, "total_cost_usd": 0}
            for i in range(150)]
    rep = {"month": "2026-11", "totals": {"serper": 0, "apify": 0, "llm": 0, "total": 0},
           "runs": runs, "tracked_run_count": 150}
    html = mr.render_html(rep)
    assert f"+ {150 - mr._MAX_INLINE_ROWS} more" in html   # overflow noted
    assert html.count("f0.xlsx") == 1 and "f149.xlsx" not in html   # capped, not all inlined
