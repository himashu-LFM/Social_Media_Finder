"""Monthly cost report — builds and emails the previous calendar month's spend.

Runs two ways, both calling run_monthly_report():
  • CLI (the scheduler path): ``python -m app.jobs.monthly_report [--month YYYY-MM] [--force]``
  • API: POST /api/costs/report/run (admin/role-gated, for on-demand testing)

Month boundaries are UTC, matching the dashboard. Figures combine tracked runs
(job.cost_summary) with any backfill in the window, so the email matches the Costs
page. Idempotent per month via report_log unless --force."""

from __future__ import annotations

import html
import os
import re
from datetime import datetime, timezone
from io import BytesIO
from typing import Any, Dict, List, Optional

from dotenv import load_dotenv

load_dotenv()  # so the CLI sees DATABASE_URL / SMTP_* before db/emailer import

from app.persistence import db  # noqa: E402
from app.persistence import emailer  # noqa: E402
from app.common import cost_backfill  # noqa: E402

_XLSX_MIME = ("application", "vnd.openxmlformats-officedocument.spreadsheetml.sheet")
_MAX_INLINE_ROWS = 100   # inline HTML table cap; the xlsx attachment holds every row


def _recipients() -> List[str]:
    # Split on commas or semicolons — a semicolon-separated list is a common paste.
    raw = os.getenv("COST_REPORT_RECIPIENTS", "")
    return [r.strip() for r in re.split(r"[,;]", raw) if r.strip()]


def previous_month(now: Optional[datetime] = None) -> str:
    """'YYYY-MM' for the month before ``now`` (UTC)."""
    now = now or datetime.now(timezone.utc)
    y, m = (now.year - 1, 12) if now.month == 1 else (now.year, now.month - 1)
    return f"{y:04d}-{m:02d}"


def _month_window(label: str) -> tuple[str, str]:
    """('YYYY-MM-01', first day of next month) for a 'YYYY-MM' label."""
    y, m = int(label[:4]), int(label[5:7])
    ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
    return f"{y:04d}-{m:02d}-01", f"{ny:04d}-{nm:02d}-01"


def _usd(n: Any) -> str:
    v = float(n or 0)
    return f"${v:,.2f}" if v >= 1 or v == 0 else f"${v:.4f}"


def _month_name(label: str) -> str:
    """'2026-11' -> 'November 2026' (falls back to the label on a bad value)."""
    try:
        return datetime.strptime(label, "%Y-%m").strftime("%B %Y")
    except ValueError:
        return label


def _esc(s: Any) -> str:
    """HTML-escape a value before it goes into the email body (source_filename is
    user-controlled — an uploaded file's name)."""
    return html.escape(str(s if s is not None else ""))


def _xlsx_safe(s: Any) -> str:
    """Neutralise spreadsheet formula injection: a cell beginning = + - @ (or a
    control char) is executed on open, so prefix such text with a single quote."""
    text = "" if s is None else str(s)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def build_report(label: str) -> Dict[str, Any]:
    """Combine tracked runs and windowed backfill for the month into one summary.

    Reads the DB in ``strict`` mode: a failed query raises here (rather than
    returning zeros), so run_monthly_report treats it as a send failure — it would
    otherwise email a wrong, backfill-only total and mark the month as sent."""
    start, end = _month_window(label)
    agg = db.aggregate_costs(start, end, strict=True)
    bf = cost_backfill.window_summary(start, end)
    t = agg["totals"]
    totals = {r: round((t.get(f"{r}_usd") or 0) + bf[f"{r}_usd"], 6)
              for r in ("serper", "apify", "llm")}
    totals["total"] = round(sum(totals.values()), 6)
    runs = db.cost_runs(limit=None, start=start, end=end, strict=True) + bf["rows"]
    runs.sort(key=lambda r: r.get("created_at") or "", reverse=True)
    return {"month": label, "start": start, "end": end, "totals": totals,
            "runs": runs, "tracked_run_count": int(t.get("run_count") or 0)}


def render_html(report: Dict[str, Any]) -> str:
    t = report["totals"]
    # Cap the inline table so a many-run month can't blow the email past SMTP size
    # limits — the attached workbook always has every row.
    all_runs = report["runs"]
    inline = all_runs[:_MAX_INLINE_ROWS]
    rows_html = "".join(
        f"<tr>"
        f"<td style='padding:6px 10px;border-bottom:1px solid #eee'>{_esc((r.get('created_at') or '')[:10])}</td>"
        f"<td style='padding:6px 10px;border-bottom:1px solid #eee'>{_esc(r.get('source_filename') or 'Names entered manually')}</td>"
        f"<td style='padding:6px 10px;border-bottom:1px solid #eee;text-align:right'>{_esc(r.get('name_count')) if r.get('name_count') is not None else '—'}</td>"
        f"<td style='padding:6px 10px;border-bottom:1px solid #eee;text-align:right'>{_usd(r.get('serper_usd'))}</td>"
        f"<td style='padding:6px 10px;border-bottom:1px solid #eee;text-align:right'>{_usd(r.get('apify_usd'))}</td>"
        f"<td style='padding:6px 10px;border-bottom:1px solid #eee;text-align:right'>{_usd(r.get('llm_usd'))}</td>"
        f"<td style='padding:6px 10px;border-bottom:1px solid #eee;text-align:right;font-weight:700'>{_usd(r.get('total_cost_usd'))}</td>"
        f"</tr>"
        for r in inline
    ) or "<tr><td colspan='7' style='padding:10px'>No cost recorded for this month.</td></tr>"
    if len(all_runs) > len(inline):
        rows_html += (f"<tr><td colspan='7' style='padding:8px 10px;color:#64748b'>"
                      f"+ {len(all_runs) - len(inline)} more — see the attached workbook.</td></tr>")

    month = _esc(_month_name(report["month"]))
    return f"""<div style="font-family:Arial,Helvetica,sans-serif;color:#1e293b;line-height:1.5">
  <p style="margin:0 0 12px">Hi all,</p>
  <p style="margin:0 0 16px">Here's the automated monthly cost summary for
     <strong>Social Media Finder</strong> — what the tool spent on its paid APIs in
     <strong>{month}</strong>.</p>
  <p style="margin:0 0 6px;color:#64748b">Total spend</p>
  <p style="margin:0 0 14px;font-size:24px;font-weight:800">{_usd(t['total'])}</p>
  <table style="border-collapse:collapse;margin-bottom:20px">
    <tr><td style="padding:3px 18px 3px 0;color:#64748b">Serper (search)</td>
        <td style="text-align:right;font-weight:600">{_usd(t['serper'])}</td></tr>
    <tr><td style="padding:3px 18px 3px 0;color:#64748b">Apify (profile scraping)</td>
        <td style="text-align:right;font-weight:600">{_usd(t['apify'])}</td></tr>
    <tr><td style="padding:3px 18px 3px 0;color:#64748b">LLM (OpenAI)</td>
        <td style="text-align:right;font-weight:600">{_usd(t['llm'])}</td></tr>
  </table>
  <p style="margin:0 0 10px">A full per-run breakdown is attached as
     <code>cost_report_{_esc(report['month'])}.xlsx</code>, and listed below.</p>
  <table style="border-collapse:collapse;font-size:13px;min-width:600px">
    <thead><tr style="text-align:left;background:#f8fafc">
      <th style="padding:6px 10px">When</th><th style="padding:6px 10px">Source</th>
      <th style="padding:6px 10px;text-align:right">Names</th>
      <th style="padding:6px 10px;text-align:right">Serper</th>
      <th style="padding:6px 10px;text-align:right">Apify</th>
      <th style="padding:6px 10px;text-align:right">LLM</th>
      <th style="padding:6px 10px;text-align:right">Total</th>
    </tr></thead>
    <tbody>{rows_html}</tbody>
  </table>
  <p style="margin:20px 0 0;color:#64748b">— Social Media Finder (automated report)</p>
</div>"""


def render_text(report: Dict[str, Any]) -> str:
    t = report["totals"]
    return (f"Hi all,\n\n"
            f"Here's the automated monthly cost summary for Social Media Finder — "
            f"what the tool spent on its paid APIs in {_month_name(report['month'])}.\n\n"
            f"Total spend: {_usd(t['total'])}\n"
            f"  Serper (search):          {_usd(t['serper'])}\n"
            f"  Apify (profile scraping): {_usd(t['apify'])}\n"
            f"  LLM (OpenAI):             {_usd(t['llm'])}\n\n"
            f"A full per-run breakdown is attached as cost_report_{report['month']}.xlsx.\n\n"
            f"— Social Media Finder (automated report)")


def build_xlsx(report: Dict[str, Any]) -> bytes:
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = "Cost per run"
    ws.append(["When", "Source", "Names", "Serper $", "Apify $", "LLM $", "Total $"])
    for r in report["runs"]:
        ws.append([(r.get("created_at") or "")[:10],
                   _xlsx_safe(r.get("source_filename") or "Names entered manually"),
                   r.get("name_count"),
                   round(float(r.get("serper_usd") or 0), 6),
                   round(float(r.get("apify_usd") or 0), 6),
                   round(float(r.get("llm_usd") or 0), 6),
                   round(float(r.get("total_cost_usd") or 0), 6)])
    t = report["totals"]
    ws.append([])
    ws.append(["TOTAL", "", "", t["serper"], t["apify"], t["llm"], t["total"]])
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def run_monthly_report(month: Optional[str] = None, force: bool = False) -> Dict[str, Any]:
    """Build and email the report for ``month`` ('YYYY-MM'), or the previous month.
    Idempotent per month unless ``force``. Returns a status dict; never raises."""
    label = month or previous_month()

    # Reject a malformed month early (e.g. '2026-13') so a typo can't build invalid
    # date bounds and quietly send a $0 report. The default path is always valid.
    try:
        datetime.strptime(label, "%Y-%m")
    except ValueError:
        print(f"  [REPORT] ERROR: invalid month {label!r} — expected YYYY-MM. Report NOT sent.")
        return {"status": "error", "month": label, "detail": "invalid month (expected YYYY-MM)"}

    recipients = _recipients()
    if not recipients:
        print("  [REPORT] WARNING: COST_REPORT_RECIPIENTS is empty — report NOT sent.")
        return {"status": "no_recipients", "month": label,
                "detail": "Set COST_REPORT_RECIPIENTS."}
    recips_csv = ", ".join(recipients)

    # Atomic double-send guard: exactly one caller claims the month and sends, so an
    # at-least-once EventBridge retry (or a manual run overlapping the schedule) can't
    # email everyone twice. ``force`` bypasses it for a deliberate resend.
    if not force:
        claimed = db.claim_report_month(label, recips_csv)
        if claimed is None:   # DB error / report_log missing — NOT an idempotent skip
            print("  [REPORT] ERROR: could not claim the month — DB error, or report_log "
                  "missing (run sql/008_create_report_log.sql). Report NOT sent.")
            return {"status": "error", "month": label,
                    "detail": "claim failed (DB error or sql/008 not applied)"}
        if not claimed:
            return {"status": "skipped", "month": label, "reason": "already sent"}

    try:
        report = build_report(label)
        subject = (f"Social Media Finder — {_month_name(label)} cost report "
                   f"({_usd(report['totals']['total'])})")
        try:
            attachment = (f"cost_report_{label}.xlsx", build_xlsx(report), *_XLSX_MIME)
        except Exception as exc:  # noqa: BLE001 — attachment failure shouldn't block the email
            print(f"  [REPORT] xlsx build failed: {exc.__class__.__name__}")
            attachment = None
        sent = emailer.send_report(recipients, subject, render_html(report),
                                   render_text(report), attachment=attachment)
    except Exception as exc:  # noqa: BLE001
        print(f"  [REPORT] build/send error: {exc.__class__.__name__}: {exc}")
        sent = False

    if sent:
        if force:
            db.record_report_sent(label, recips_csv)   # forced resend: record directly
        else:
            db.mark_report_sent(label)                 # confirm the lease (phase two)
        return {"status": "sent", "month": label, "recipients": recipients,
                "total_usd": report["totals"]["total"]}
    # Send failed — free the unconfirmed claim so a later run can retry.
    if not force:
        db.release_report_month(label)
    return {"status": "send_failed", "month": label}


if __name__ == "__main__":
    import argparse
    import sys

    ap = argparse.ArgumentParser(description="Send the monthly cost report.")
    ap.add_argument("--month", help="YYYY-MM (default: previous calendar month, UTC)")
    ap.add_argument("--force", action="store_true", help="resend even if already sent")
    args = ap.parse_args()
    result = run_monthly_report(args.month, args.force)
    print(result)
    # Non-zero exit on anything that didn't deliver, so a scheduled ECS task surfaces
    # the failure (misconfigured recipients, SMTP down) instead of looking successful.
    sys.exit(0 if result["status"] in ("sent", "skipped") else 1)
