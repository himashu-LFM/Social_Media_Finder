"use client";

import Link from "next/link";
import { useEffect, useMemo, useState, type CSSProperties } from "react";
import { AppShell } from "@/components/AppShell";
import { authedFetch } from "@/lib/auth";
import { CostByDayChart, COST_RESOURCES, type CostDay } from "@/components/CostByDayChart";

type MonthlyApify = {
  usd: number;
  from: string | null;
  to: string | null;
  note: string;
  actors: { label: string; usd: number }[];
};

type Summary = {
  totals: {
    total_usd: number;
    serper_usd: number;
    apify_usd: number;
    llm_usd: number;
    run_count: number;
  };
  by_day: CostDay[];
  by_resource: { serper: number; apify: number; llm: number };
  monthly_apify?: MonthlyApify | null;
};

type CostRun = {
  id: string;
  status: string;
  source_filename: string | null;
  created_at: string;
  name_count: number | null;
  total_cost_usd: number | null;
  serper_usd: number | null;
  apify_usd: number | null;
  llm_usd: number | null;
  started_by_name: string | null;
  started_by_email: string | null;
  backfill?: boolean;
  monthly?: boolean;
};

/** Money: cents for real sums, more precision for the tiny per-name figures. */
function usd(n: number | null | undefined, small = false): string {
  const v = Number(n ?? 0);
  if (v === 0) return "$0";
  if (small && v < 1) return `$${v.toFixed(4)}`;
  if (v < 1) return `$${v.toFixed(3)}`;
  return `$${v.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}

function shortDate(iso: string): string {
  // A plain calendar date (YYYY-MM-DD) is parsed as local components so it isn't
  // pulled back a day in timezones behind UTC; a full ISO timestamp (created_at)
  // keeps normal parsing.
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(iso);
  const d = m ? new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3])) : new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleDateString(undefined, { month: "short", day: "numeric" });
}

/** Clock time for a run, so several runs on the same day are easy to tell apart. */
function timeOf(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  return d.toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });
}

/** Drive a native `.sc-stat` card in an arbitrary colour via the design-system
 *  tone variables, so a resource card matches its chart colour exactly. */
function toneVars(c: string): CSSProperties {
  return {
    "--tone": c,
    "--tone-soft": c,
    "--tone-bg": `${c}1a`,
    "--tone-ring": `${c}47`,
  } as CSSProperties;
}

/** yyyy-mm-dd in UTC, to match the backend's UTC day buckets (and the backfill's
 *  plain calendar dates) so range bounds line up with the data on any timezone. */
function ymd(d: Date): string {
  return `${d.getUTCFullYear()}-${String(d.getUTCMonth() + 1).padStart(2, "0")}-${String(
    d.getUTCDate(),
  ).padStart(2, "0")}`;
}

const RUN_TONE: Record<string, string> = {
  completed: "sc-tone-good",
  failed: "sc-tone-bad",
  cancelled: "sc-tone-info",
  backfill: "sc-tone-mute",
};

type RangeKey = "month" | "7d" | "30d" | "all" | "custom";

function presetRange(key: Exclude<RangeKey, "custom">): { from: string | null; to: string | null } {
  // Bounds built in the UTC frame, matching ymd() and the backend's UTC buckets.
  const today = new Date();
  const to = ymd(today);
  if (key === "all") return { from: null, to: null };
  if (key === "month") {
    return { from: ymd(new Date(Date.UTC(today.getUTCFullYear(), today.getUTCMonth(), 1))), to };
  }
  const back = key === "7d" ? 6 : 29;
  const from = new Date(today);
  from.setUTCDate(from.getUTCDate() - back);
  return { from: ymd(from), to };
}

const PRESETS: { key: Exclude<RangeKey, "custom">; label: string }[] = [
  { key: "month", label: "This month" },
  { key: "7d", label: "Last 7 days" },
  { key: "30d", label: "Last 30 days" },
  { key: "all", label: "All time" },
];

export default function CostsPage() {
  const [summary, setSummary] = useState<Summary | null>(null);
  const [runs, setRuns] = useState<CostRun[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  // Date range — defaults to the current month so the page opens full.
  const [rangeKey, setRangeKey] = useState<RangeKey>("month");
  const [range, setRange] = useState(() => presetRange("month"));

  const applyPreset = (key: Exclude<RangeKey, "custom">) => {
    setRangeKey(key);
    setRange(presetRange(key));
  };
  const setBound = (which: "from" | "to", value: string) => {
    setRangeKey("custom");
    setRange((r) => ({ ...r, [which]: value || null }));
  };

  useEffect(() => {
    let alive = true;
    void (async () => {
      setLoading(true);
      setError(null);
      try {
        const [s, r] = await Promise.all([
          authedFetch("/api/costs/summary"),
          authedFetch("/api/costs/runs?limit=200"),
        ]);
        if (!alive) return;
        if (s.ok) setSummary((await s.json()) as Summary);
        if (r.ok) setRuns(((await r.json()) as { runs: CostRun[] }).runs ?? []);
        if (!s.ok && !r.ok) setError("Could not load cost data. Is the database configured and migrated?");
      } catch {
        if (alive) setError("Could not reach the API.");
      } finally {
        if (alive) setLoading(false);
      }
    })();
    return () => {
      alive = false;
    };
  }, []);

  const inRange = (dayOrIso: string) => {
    const day = dayOrIso.slice(0, 10);
    if (range.from && day < range.from) return false;
    if (range.to && day > range.to) return false;
    return true;
  };

  const days = useMemo(
    () => (summary ? summary.by_day.filter((d) => inRange(d.day)) : []),
    [summary, range],
  );

  // Apify has no daily data — only a monthly actor total. It counts only when the
  // selected range is wide enough to contain the whole month it covers.
  const monthly = summary?.monthly_apify ?? null;
  const coversMonth = useMemo(() => {
    if (!monthly) return false;
    if (range.from && monthly.from && range.from > monthly.from) return false;
    if (range.to && monthly.to && range.to < monthly.to) return false;
    return true;
  }, [monthly, range]);

  const visibleRuns = useMemo(
    () => runs.filter((r) => (r.monthly ? coversMonth : inRange(r.created_at))),
    [runs, range, coversMonth],
  );

  // Cards reflect the selected range: the daily series, plus the Apify monthly
  // total when the range covers the month.
  const totals = useMemo(() => {
    const sum = (k: keyof CostDay) => days.reduce((n, d) => n + (Number(d[k]) || 0), 0);
    const apifyMonthly = coversMonth && monthly ? monthly.usd : 0;
    return {
      total: sum("total_usd") + apifyMonthly,
      serper: sum("serper_usd"),
      apify: sum("apify_usd") + apifyMonthly,
      llm: sum("llm_usd"),
      apifyMonthly,
      trackedRuns: visibleRuns.filter((r) => !r.backfill).length,
    };
  }, [days, visibleRuns, coversMonth, monthly]);

  const hasBackfill = runs.some((r) => r.backfill);
  const rangeLabel =
    range.from || range.to
      ? `${range.from ? shortDate(range.from) : "start"} – ${range.to ? shortDate(range.to) : "now"}`
      : "all time";

  const color = (k: string) => COST_RESOURCES.find((r) => r.key === k)?.color ?? "var(--muted)";
  const resourceCards = [
    { key: "serper", label: "Serper", icon: "search", value: totals.serper, note: "credits" },
    { key: "apify", label: "Apify", icon: "travel_explore", value: totals.apify, note: "monthly" },
    { key: "llm", label: "LLM", icon: "smart_toy", value: totals.llm, note: "tokens" },
  ] as const;

  return (
    <AppShell
      icon="payments"
      eyebrow="Resource spend"
      title="Costs"
      actions={
        <span className="sc-pill">
          <span className="material-symbols-outlined" style={{ fontSize: 14 }}>
            info
          </span>
          Measured usage × pricing — an estimate, not a bill
        </span>
      }
      stages={
        <div className="sc-subbar">
          <span className="sc-subbar-note">
            {loading ? "Loading cost data…" : `Showing ${rangeLabel} · ${totals.trackedRuns} tracked run(s)`}
          </span>
        </div>
      }
    >
      <div className="sc-stack">
        {error && (
          <div className="sc-banner sc-tone-warn" role="alert">
            <span className="material-symbols-outlined">warning</span>
            {error}
          </div>
        )}

        {hasBackfill && (
          <div className="sc-banner" role="note">
            <span className="sc-foot-item">
              <span className="material-symbols-outlined">history_toggle_off</span>
              <span>
                November includes <strong style={{ color: "var(--foreground)" }}>backfilled</strong>{" "}
                vendor-dashboard figures: Serper exact, LLM from OpenAI billing, and Apify as a{" "}
                <strong style={{ color: "var(--foreground)" }}>period total</strong>
                {monthly ? ` (${usd(monthly.usd)} through ${shortDate(monthly.to ?? "")}, no daily split)` : ""}, with later days per day. These predate in-tool
                tracking, so they have no per-run detail.
              </span>
            </span>
          </div>
        )}

        {/* Summary cards (reflect the selected range) */}
        <section className="sc-row">
          <span className="sc-stat sc-tone-live">
            <span className="sc-stat-label">
              <span className="material-symbols-outlined">payments</span>
              Total spend
            </span>
            <span className="sc-stat-value">
              <span className="sc-stat-n">{usd(totals.total)}</span>
              <span className="sc-stat-pct">{rangeLabel}</span>
            </span>
          </span>
          {resourceCards.map((c) => (
            <span key={c.key} className="sc-stat" style={toneVars(color(c.key))}>
              <span className="sc-stat-label">
                <span className="material-symbols-outlined">{c.icon}</span>
                {c.label}
              </span>
              <span className="sc-stat-value">
                <span className="sc-stat-n">{usd(c.value)}</span>
                <span className="sc-stat-pct">{c.note}</span>
              </span>
            </span>
          ))}
        </section>

        {coversMonth && monthly && (
          <p
            style={{
              margin: "-6px 2px 0",
              fontSize: 11.5,
              color: "var(--muted)",
              display: "flex",
              gap: 6,
              alignItems: "center",
              lineHeight: 1.5,
            }}
          >
            <span
              className="material-symbols-outlined"
              style={{ fontSize: 14, color: color("apify") }}
            >
              info
            </span>
            The <strong style={{ color: "var(--foreground)", margin: "0 3px" }}>Apify {usd(monthly.usd)}</strong>{" "}
            is the vendor total through {shortDate(monthly.to ?? "")} with no daily split — counted in
            the Total, not the daily chart. Days after that are tracked per day.
          </p>
        )}

        {/* Per-day chart with the date-range filter */}
        <section className="sc-card" style={{ overflow: "hidden" }}>
          <div className="sc-card-head" style={{ flexWrap: "wrap", gap: 8 }}>
            <span className="material-symbols-outlined">bar_chart</span>
            <h3 className="sc-card-title">Daily spend by resource</h3>
            <span
              style={{
                marginLeft: "auto",
                display: "inline-flex",
                flexWrap: "wrap",
                alignItems: "center",
                gap: 6,
              }}
            >
              {PRESETS.map((p) => (
                <button
                  key={p.key}
                  type="button"
                  onClick={() => applyPreset(p.key)}
                  className="sc-btn"
                  style={
                    rangeKey === p.key
                      ? { borderColor: "var(--primary)", color: "var(--foreground)" }
                      : undefined
                  }
                >
                  {p.label}
                </button>
              ))}
              <span style={{ display: "inline-flex", alignItems: "center", gap: 4 }}>
                <input
                  type="date"
                  value={range.from ?? ""}
                  onChange={(e) => setBound("from", e.target.value)}
                  aria-label="From date"
                  className="sc-input"
                  style={{ padding: "4px 8px", fontSize: 12, width: 140 }}
                />
                <span style={{ color: "var(--muted)" }}>–</span>
                <input
                  type="date"
                  value={range.to ?? ""}
                  onChange={(e) => setBound("to", e.target.value)}
                  aria-label="To date"
                  className="sc-input"
                  style={{ padding: "4px 8px", fontSize: 12, width: 140 }}
                />
              </span>
            </span>
          </div>
          <div className="sc-card-body">
            {summary ? (
              <CostByDayChart data={days} />
            ) : (
              !loading && <div className="sc-empty">No data.</div>
            )}
            {coversMonth && monthly && (
              <p style={{ margin: "10px 0 0", fontSize: 11, color: "var(--muted)", lineHeight: 1.6 }}>
                <span
                  className="material-symbols-outlined"
                  style={{ fontSize: 13, verticalAlign: "-2px", marginRight: 4 }}
                >
                  info
                </span>
                Apify through {shortDate(monthly.to ?? "")} ({usd(monthly.usd)}) has no per-day split,
                so it isn’t in this daily chart — it’s counted in the Total card. Later days do show
                here per day.
              </p>
            )}
          </div>
        </section>

        {/* Per-run table */}
        <section className="sc-card" style={{ overflow: "hidden" }}>
          <div className="sc-card-head">
            <span className="material-symbols-outlined">receipt_long</span>
            <h3 className="sc-card-title">Cost per run</h3>
            <span className="sc-card-note">{visibleRuns.length} row(s) · {rangeLabel}</span>
          </div>
          <div className="sc-data-wrap">
            <table className="sc-data" style={{ minWidth: 760 }}>
              <thead>
                <tr>
                  <th style={{ width: 92 }}>When</th>
                  <th>Source</th>
                  <th className="num" style={{ width: 56 }}>Names</th>
                  <th className="num" style={{ width: 86, color: color("serper") }}>Serper</th>
                  <th className="num" style={{ width: 86, color: color("apify") }}>Apify</th>
                  <th className="num" style={{ width: 86, color: color("llm") }}>LLM</th>
                  <th className="num" style={{ width: 92 }}>Total</th>
                </tr>
              </thead>
              <tbody>
                {visibleRuns.map((r) => (
                  <tr key={r.id}>
                    <td className="when" title={r.created_at}>
                      <span style={{ display: "block" }}>
                        {shortDate(r.created_at)}
                        {r.status !== "completed" && (
                          <span
                            className={`sc-status ${RUN_TONE[r.status] ?? "sc-tone-mute"}`}
                            style={{ marginLeft: 6 }}
                          >
                            {r.status}
                          </span>
                        )}
                      </span>
                      {!r.backfill && (
                        <span style={{ display: "block", fontSize: 10, color: "var(--muted)" }}>
                          {timeOf(r.created_at)}
                        </span>
                      )}
                    </td>
                    <td className="trunc">{r.source_filename || "Names entered manually"}</td>
                    <td className="num">{r.name_count ?? "—"}</td>
                    <td className="num">{usd(r.serper_usd, true)}</td>
                    <td className="num">{usd(r.apify_usd, true)}</td>
                    <td className="num">{usd(r.llm_usd, true)}</td>
                    <td className="num" style={{ fontWeight: 800, color: "var(--foreground)" }}>
                      {usd(r.total_cost_usd)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
            {loading && <div className="sc-empty">Loading cost data…</div>}
            {!loading && visibleRuns.length === 0 && (
              <div className="sc-empty">
                <span className="material-symbols-outlined">inbox</span>
                No cost in this range.{" "}
                <Link href="/discovery" className="sc-link" style={{ marginLeft: 6 }}>
                  Start a run
                </Link>
              </div>
            )}
          </div>
          <div className="sc-foot">
            <span>
              Serper credits and LLM tokens are exact; Apify is an estimate (results × price).
            </span>
            <span style={{ color: "var(--muted)", whiteSpace: "nowrap" }}>
              Re-priced from env — not vendor billing.
            </span>
          </div>
        </section>
      </div>
    </AppShell>
  );
}
