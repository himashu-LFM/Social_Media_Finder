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
  // Per-day count of brands that actually ran (the "Total Search Volume" card).
  search_volume_by_day?: { day: string; brands: number }[];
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
  // Parse a date-only string as local components (avoids a UTC-midnight day shift);
  // a full ISO timestamp keeps normal parsing.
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

// Per-run table fetch cap (the backend also caps at 500); totals come from the
// unbounded /summary aggregate, so a hint is shown if the table hits this limit.
const RUNS_LIMIT = 500;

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
          authedFetch(`/api/costs/runs?limit=${RUNS_LIMIT}`),
        ]);
        if (!alive) return;
        if (s.ok) setSummary((await s.json()) as Summary);
        if (r.ok) setRuns(((await r.json()) as { runs: CostRun[] }).runs ?? []);
        // Surface an error if EITHER call failed (a half-loaded page is misleading),
        // and name an access problem instead of blaming the database.
        if (s.status === 403 || r.status === 403) {
          setError("You don’t have access to cost data.");
        } else if (!s.ok || !r.ok) {
          setError("Could not load cost data. Is the database configured and migrated?");
        }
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

  // Pickable range: from the earliest day with cost data up to today, so neither a
  // preset nor a manual pick can wander before data exists or into the future.
  const dataBounds = useMemo(() => {
    // Floor at the earliest date the data covers — the first daily row OR the start
    // of the Apify monthly period (so a month is pickable from its 1st even if daily
    // tracking began mid-month).
    const dates = (summary?.by_day ?? []).map((d) => d.day);
    const mf = summary?.monthly_apify?.from;
    if (mf) dates.push(mf);
    dates.sort();
    return { min: dates[0], max: ymd(new Date()) };
  }, [summary]);

  // Clamp the selected range to the data bounds, so e.g. "This month" (which starts
  // on the 1st) is shown from the first day data actually exists (here, 11 Nov).
  const clampDay = (d: string | null): string | null => {
    if (!d) return d;
    if (dataBounds.min && d < dataBounds.min) return dataBounds.min;
    if (dataBounds.max && d > dataBounds.max) return dataBounds.max;
    return d;
  };
  const effFrom = clampDay(range.from);
  const effTo = clampDay(range.to);

  const inRange = (dayOrIso: string) => {
    const day = dayOrIso.slice(0, 10);
    if (effFrom && day < effFrom) return false;
    if (effTo && day > effTo) return false;
    return true;
  };

  const days = useMemo(
    () => (summary ? summary.by_day.filter((d) => inRange(d.day)) : []),
    [summary, effFrom, effTo],
  );

  // Apify has no daily data — only a monthly actor total. Count it when the range
  // reaches from the start of available data through the Apify period.
  const monthly = summary?.monthly_apify ?? null;
  const coversMonth = useMemo(() => {
    if (!monthly) return false;
    if (effFrom && dataBounds.min && effFrom > dataBounds.min) return false;
    if (effTo && monthly.to && effTo < monthly.to) return false;
    return true;
  }, [monthly, effFrom, effTo, dataBounds.min]);

  const visibleRuns = useMemo(
    () => runs.filter((r) => (r.monthly ? coversMonth : inRange(r.created_at))),
    [runs, effFrom, effTo, coversMonth],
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

  // Total Search Volume: brands that genuinely ran, summed over the selected range
  // (same inRange filter the cost cards use, so it tracks the date picker).
  const searchVolume = useMemo(
    () =>
      (summary?.search_volume_by_day ?? [])
        .filter((d) => inRange(d.day))
        .reduce((n, d) => n + (Number(d.brands) || 0), 0),
    [summary, effFrom, effTo],
  );

  const hasBackfill = runs.some((r) => r.backfill);
  const rangeLabel =
    effFrom || effTo
      ? `${effFrom ? shortDate(effFrom) : "start"} – ${effTo ? shortDate(effTo) : "now"}`
      : "all time";

  // A from-date later than the to-date yields an empty range; say so rather than
  // leave the user staring at blank cards.
  const invertedRange = !!(effFrom && effTo && effFrom > effTo);
  // The table shows the newest RUNS_LIMIT runs; totals/cards come from the
  // unbounded /summary aggregate, so note when the table itself is truncated.
  const runsCapped = runs.length >= RUNS_LIMIT;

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

        {invertedRange && (
          <div className="sc-banner sc-tone-warn" role="alert">
            <span className="material-symbols-outlined">warning</span>
            The “from” date ({shortDate(effFrom!)}) is after the “to” date ({shortDate(effTo!)}),
            so this range is empty. Swap the dates or pick a preset above.
          </div>
        )}

        {hasBackfill && (
          <div
            className="sc-banner"
            role="note"
            style={{ display: "flex", gap: 8, alignItems: "flex-start", lineHeight: 1.5 }}
          >
            <span className="material-symbols-outlined">history_toggle_off</span>
            <span>
              November includes <strong style={{ color: "var(--foreground)" }}>backfilled</strong>{" "}
              vendor-dashboard figures from before in-tool tracking began.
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
          <span className="sc-stat">
            <span className="sc-stat-label">
              <span className="material-symbols-outlined">inventory_2</span>
              Total Search Volume
            </span>
            <span className="sc-stat-value">
              <span className="sc-stat-n">{searchVolume.toLocaleString()}</span>
              <span className="sc-stat-pct">brands</span>
            </span>
          </span>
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

        {!coversMonth && monthly && !invertedRange && (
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
            This range doesn’t cover the full Apify billing period, so the{" "}
            <strong style={{ color: "var(--foreground)", margin: "0 3px" }}>
              Apify {usd(monthly.usd)}
            </strong>{" "}
            vendor total (through {shortDate(monthly.to ?? "")}, no daily split) is excluded from the
            Apify and Total cards above. Widen the range to {shortDate(dataBounds.min ?? "")}–
            {shortDate(monthly.to ?? "")} to include it.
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
                  value={effFrom ?? ""}
                  min={dataBounds.min}
                  max={dataBounds.max}
                  onChange={(e) => setBound("from", e.target.value)}
                  onClick={(e) => e.currentTarget.showPicker?.()}
                  aria-label="From date"
                  className="sc-input"
                  style={{ padding: "4px 8px", fontSize: 12, width: 150,
                           colorScheme: "dark", cursor: "pointer" }}
                />
                <span style={{ color: "var(--muted)" }}>–</span>
                <input
                  type="date"
                  value={effTo ?? ""}
                  min={dataBounds.min}
                  max={dataBounds.max}
                  onChange={(e) => setBound("to", e.target.value)}
                  onClick={(e) => e.currentTarget.showPicker?.()}
                  aria-label="To date"
                  className="sc-input"
                  style={{ padding: "4px 8px", fontSize: 12, width: 150,
                           colorScheme: "dark", cursor: "pointer" }}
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
              {runsCapped
                ? `Showing the newest ${RUNS_LIMIT} runs; the cards and totals above include all runs. `
                : ""}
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
