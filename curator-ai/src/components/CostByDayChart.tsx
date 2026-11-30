"use client";

import { type MouseEvent, useRef, useState } from "react";

/** Per-day cost, stacked by resource. Hand-rolled CSS/flex bars (no chart lib) in
 *  the app's own tokens; brand gold is reserved for the Total, amber/rose for
 *  warnings, so the three series use a distinct trio. */

export type CostResourceKey = "serper" | "apify" | "llm";

/** Shared palette so the chart, its legend, the cards and the run table all agree. */
export const COST_RESOURCES: { key: CostResourceKey; label: string; color: string }[] = [
  { key: "serper", label: "Serper", color: "#818cf8" }, // indigo
  { key: "apify", label: "Apify", color: "#f472b6" }, // pink
  { key: "llm", label: "LLM", color: "#22d3ee" }, // cyan
];

export type CostDay = {
  day: string;
  serper_usd: number;
  apify_usd: number;
  llm_usd: number;
  total_usd: number;
};

const PLOT_HEIGHT = 200; // px, bar area only (labels sit below)

const usd = (n: number) =>
  n >= 1 ? `$${n.toFixed(2)}` : n > 0 ? `$${n.toFixed(4)}` : "$0";

function dayLabel(iso: string): string {
  // Parse the calendar date as local components (new Date("YYYY-MM-DD") is UTC
  // midnight → shows the previous day in timezones behind UTC).
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(iso);
  const d = m ? new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3])) : new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return `${d.getMonth() + 1}/${d.getDate()}`;
}

export function CostByDayChart({ data }: { data: CostDay[] }) {
  // Hovered bar + cursor position RELATIVE to the chart root. The tooltip is absolute
  // within that (non-clipped, position:relative) root — not inside the overflow-x
  // scroll area (which hid it), and not position:fixed (which a transform ancestor,
  // e.g. framer-motion, would offset from the viewport).
  const wrapRef = useRef<HTMLDivElement>(null);
  const [hover, setHover] = useState<{ i: number; left: number; top: number } | null>(null);

  const onBar = (i: number) => (e: MouseEvent) => {
    const w = wrapRef.current?.getBoundingClientRect();
    if (w) setHover({ i, left: e.clientX - w.left, top: e.clientY - w.top });
  };
  // Series toggled off via the legend. Clicking a legend item shows/hides that
  // resource; the bars, totals and gridlines all recompute from what's visible.
  const [hidden, setHidden] = useState<Set<CostResourceKey>>(new Set());

  const toggle = (k: CostResourceKey) =>
    setHidden((prev) => {
      const next = new Set(prev);
      if (next.has(k)) next.delete(k);
      else next.add(k);
      return next;
    });

  const shown = COST_RESOURCES.filter((r) => !hidden.has(r.key));
  const allHidden = shown.length === 0;
  const dayTotal = (d: CostDay) => shown.reduce((n, r) => n + (d[`${r.key}_usd`] || 0), 0);

  if (!data.length) {
    return (
      <div className="sc-empty">
        <span className="material-symbols-outlined">bar_chart</span>
        No cost recorded yet — run the pipeline to populate this chart.
      </div>
    );
  }

  const max = Math.max(...data.map(dayTotal), 0.0000001);
  // Four gridlines (incl. the top), labelled with dollar values.
  const ticks = [1, 0.75, 0.5, 0.25].map((f) => ({ f, value: max * f }));
  const hoveredDay = hover ? data[hover.i] : null;

  return (
    <div ref={wrapRef} style={{ padding: "8px 4px 0", position: "relative" }}>
      {hover && hoveredDay && (
        <div
          role="tooltip"
          style={{
            position: "absolute",
            left: hover.left + 14,
            top: hover.top - 12,
            transform: "translateY(-100%)",   // sit above the cursor
            zIndex: 50,
            background: "var(--surface-high)",
            border: "1px solid rgba(255, 255, 255, 0.12)",
            borderRadius: 8,
            padding: "8px 10px",
            fontSize: 11,
            lineHeight: 1.5,
            whiteSpace: "nowrap",
            boxShadow: "0 8px 24px rgba(0, 0, 0, 0.5)",
            pointerEvents: "none",
          }}
        >
          <div style={{ fontWeight: 800, color: "var(--foreground)", marginBottom: 4 }}>
            {dayLabel(hoveredDay.day)} · {usd(dayTotal(hoveredDay))}
          </div>
          {shown.map((r) => (
            <div key={r.key} style={{ display: "flex", alignItems: "center", gap: 6 }}>
              <span
                style={{ width: 8, height: 8, borderRadius: 2, background: r.color,
                         display: "inline-block" }}
              />
              <span style={{ color: "var(--muted)" }}>{r.label}</span>
              <span style={{ marginLeft: "auto", color: "var(--foreground)", fontWeight: 700 }}>
                {usd(hoveredDay[`${r.key}_usd`])}
              </span>
            </div>
          ))}
        </div>
      )}
      {allHidden ? (
        <div
          className="sc-empty"
          style={{ height: PLOT_HEIGHT, display: "flex", alignItems: "center", justifyContent: "center" }}
        >
          <span className="material-symbols-outlined">visibility_off</span>
          No series selected — use the legend below to show a resource.
        </div>
      ) : (
      <div style={{ display: "flex", gap: 10 }}>
        {/* Y axis labels */}
        <div
          style={{ position: "relative", width: 46, height: PLOT_HEIGHT, flex: "0 0 auto" }}
          aria-hidden
        >
          {ticks.map((t) => (
            <span
              key={t.f}
              style={{
                position: "absolute",
                right: 4,
                top: `${(1 - t.f) * PLOT_HEIGHT - 6}px`,
                fontSize: 10,
                color: "var(--muted)",
                whiteSpace: "nowrap",
              }}
            >
              {usd(t.value)}
            </span>
          ))}
        </div>

        {/* Plot area (scrolls horizontally when there are many days) */}
        <div style={{ position: "relative", flex: 1, overflowX: "auto" }}>
          {/* gridlines */}
          <div
            style={{ position: "absolute", inset: `0 0 auto 0`, height: PLOT_HEIGHT }}
            aria-hidden
          >
            {ticks.map((t) => (
              <span
                key={t.f}
                style={{
                  position: "absolute",
                  left: 0,
                  right: 0,
                  top: `${(1 - t.f) * PLOT_HEIGHT}px`,
                  borderTop: "1px dashed rgba(255, 255, 255, 0.08)",
                }}
              />
            ))}
          </div>

          <div
            style={{
              display: "flex",
              alignItems: "flex-end",
              gap: 10,
              height: PLOT_HEIGHT,
              minWidth: data.length * 34,
              position: "relative",
            }}
          >
            {data.map((d, i) => {
              const h = (v: number) => `${(v / max) * PLOT_HEIGHT}px`;
              const active = hover?.i === i;
              return (
                <div
                  key={d.day}
                  onMouseEnter={onBar(i)}
                  onMouseMove={onBar(i)}
                  onMouseLeave={() => setHover((h0) => (h0?.i === i ? null : h0))}
                  style={{
                    flex: "1 0 24px",
                    minWidth: 24,
                    maxWidth: 48,
                    height: "100%",
                    display: "flex",
                    flexDirection: "column",
                    justifyContent: "flex-end",
                    cursor: "default",
                    position: "relative",
                  }}
                >
                  {/* Stacked segments: LLM on top, Serper at the base. */}
                  {[...shown].reverse().map((r, idx, arr) => {
                    const value = d[`${r.key}_usd`] || 0;
                    if (value <= 0) return null;
                    const isTop = idx === arr.findIndex((x) => (d[`${x.key}_usd`] || 0) > 0);
                    return (
                      <div
                        key={r.key}
                        style={{
                          height: h(value),
                          background: r.color,
                          opacity: active ? 1 : 0.82,
                          borderTopLeftRadius: isTop ? 3 : 0,
                          borderTopRightRadius: isTop ? 3 : 0,
                          transition: "opacity 120ms",
                        }}
                      />
                    );
                  })}
                </div>
              );
            })}
          </div>

          {/* X axis labels */}
          <div style={{ display: "flex", gap: 10, marginTop: 6, minWidth: data.length * 34 }}>
            {data.map((d) => (
              <span
                key={d.day}
                style={{
                  flex: "1 0 24px",
                  minWidth: 24,
                  maxWidth: 48,
                  textAlign: "center",
                  fontSize: 9.5,
                  color: "var(--muted)",
                  overflow: "hidden",
                  textOverflow: "ellipsis",
                  whiteSpace: "nowrap",
                }}
              >
                {dayLabel(d.day)}
              </span>
            ))}
          </div>
        </div>
      </div>
      )}

      {/* Legend — click an item to show/hide that series. */}
      <div
        style={{
          display: "flex",
          flexWrap: "wrap",
          alignItems: "center",
          gap: 14,
          marginTop: 14,
          paddingTop: 12,
          borderTop: "1px solid rgba(255, 255, 255, 0.08)",
        }}
      >
        {COST_RESOURCES.map((r) => {
          const off = hidden.has(r.key);
          return (
            <button
              key={r.key}
              type="button"
              onClick={() => toggle(r.key)}
              title={off ? `Show ${r.label}` : `Hide ${r.label}`}
              aria-pressed={!off}
              style={{
                display: "inline-flex",
                alignItems: "center",
                gap: 7,
                fontSize: 12,
                background: "none",
                border: "none",
                padding: 0,
                cursor: "pointer",
                opacity: off ? 0.45 : 1,
                transition: "opacity 120ms",
              }}
            >
              <span
                style={{
                  width: 11,
                  height: 11,
                  borderRadius: 3,
                  border: `1px solid ${r.color}`,
                  background: off ? "transparent" : r.color,
                }}
              />
              <span
                style={{
                  color: "var(--foreground)",
                  fontWeight: 600,
                  textDecoration: off ? "line-through" : "none",
                }}
              >
                {r.label}
              </span>
            </button>
          );
        })}
        <span style={{ fontSize: 10.5, color: "var(--muted)", marginLeft: 2 }}>
          click to toggle
        </span>
      </div>
    </div>
  );
}
