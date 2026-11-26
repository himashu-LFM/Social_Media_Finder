"""
cost.py  —  per-run cost accumulator (raw units now, dollars at read time).

WHAT THIS DOES
--------------
During a run the three paid seams report what they consumed in RAW UNITS:

    Serper  -> search credits        (exact; from the API's ``credits`` field)
    LLM     -> input/output tokens   (exact; from the API's ``usage`` block)
    Apify   -> actor runs + results  (results are an ESTIMATE basis)

Dollars are NOT computed here. They are computed only at ``snapshot()`` time, by
multiplying the stored raw units by a pricing table. That separation is the whole
point: when a price changes (e.g. the Serper plan moves from $50 "$1/1k" to $375
"$0.75/1k"), you change one env var — you never re-run anything. A run that has
already been snapshotted keeps the dollar figure (and the unit prices) it was
priced at, which is the honest record of what that run actually cost at the time;
the raw units are also stored, so a deliberate re-price is always possible later.

ATTRIBUTION
-----------
The "current run" is an id held in a ``contextvars.ContextVar``. ``start_run`` sets
it in the job thread; the pipeline fans work out across thread pools built from
``app.common.concurrency.CtxThreadPoolExecutor``, which copies the context into
each worker, so a ``record_*`` call deep inside a pool still finds its run. If no
run is active (any call outside a job), every ``record_*`` is a safe no-op.

Everything is best-effort: accounting must never break a run. The accumulator is a
module-level dict guarded by a lock; concurrent jobs in one process stay isolated
because each job thread carries its own ContextVar value.
"""

from __future__ import annotations

import contextvars
import copy
import os
import threading
from datetime import datetime, timezone
from typing import Any, Dict, Optional

# The active run id, propagated into worker threads by CtxThreadPoolExecutor.
_run_id: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "cost_run_id", default=None)

_lock = threading.Lock()
_runs: Dict[str, Dict[str, Any]] = {}  # job_id -> raw-unit counters


# ── Pricing (every value overridable via env; dollars applied at snapshot) ──────
#
# Defaults reflect the CURRENT Serper $50 plan ($1 / 1k searches = $0.001). When
# the account moves to the $375 Standard plan ($0.75 / 1k = $0.00075), set
# SERPER_USD_PER_SEARCH=0.00075 — no code change, and past runs keep their rate.

def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _serper_price() -> float:
    return _env_float("SERPER_USD_PER_SEARCH", 0.001)  # $50 plan: $1 / 1k searches


def _llm_price(model: str) -> tuple[float, float]:
    """(input $/1k, output $/1k) for a model.

    gpt-4o-mini (the production model) and the Anthropic Claude family (the
    verifier's primary provider) have env-overridable defaults. A model matched by
    neither falls back to LLM_PRICE_DEFAULT_* — which defaults to a non-zero
    Claude-Opus-class rate, not $0, so unknown real tokens are over- rather than
    under-counted and never silently cost nothing. Set the right per-model env to
    tune."""
    m = (model or "").lower()
    if "gpt-4o-mini" in m:
        return (_env_float("LLM_PRICE_GPT_4O_MINI_INPUT_PER_1K", 0.00015),
                _env_float("LLM_PRICE_GPT_4O_MINI_OUTPUT_PER_1K", 0.00060))
    if any(k in m for k in ("claude", "opus", "sonnet", "haiku")):
        return (_env_float("LLM_PRICE_CLAUDE_INPUT_PER_1K", 0.015),
                _env_float("LLM_PRICE_CLAUDE_OUTPUT_PER_1K", 0.075))
    # Unknown model: default to the Claude-Opus-class rate (non-zero) so spend is
    # never silently $0; override LLM_PRICE_DEFAULT_* to price a new model exactly.
    return (_env_float("LLM_PRICE_DEFAULT_INPUT_PER_1K", 0.015),
            _env_float("LLM_PRICE_DEFAULT_OUTPUT_PER_1K", 0.075))


def _apify_price(actor_id: str) -> float:
    """$/result for an actor, chosen by id. Main actor is the default for anything
    unrecognised so a new/renamed actor still prices at the main rate, not zero."""
    ig = os.environ.get(
        "APIFY_IG_ACTOR_ID", "data-slayer/instagram-user-info-scraper-cookieless").strip()
    if actor_id and actor_id == ig:
        return _env_float("APIFY_USD_PER_RESULT_IG", 0.0015)
    return _env_float("APIFY_USD_PER_RESULT_MAIN", 0.002)


# ── Lifecycle ───────────────────────────────────────────────────────────────

def _blank() -> Dict[str, Any]:
    return {"serper": {"credits": 0},
            "llm": {"by_model": {}},
            "apify": {"by_actor": {}}}


def start_run(job_id: str) -> None:
    """Begin accounting for ``job_id`` and make it the active run on this thread."""
    _run_id.set(job_id)
    with _lock:
        _runs[job_id] = _blank()


def clear(job_id: str) -> None:
    """Drop a run's in-memory counters (call after it has been snapshotted)."""
    with _lock:
        _runs.pop(job_id, None)


# ── Recording (safe no-ops when no run is active) ─────────────────────────────

def record_serper(credits: int = 1) -> None:
    job_id = _run_id.get()
    if job_id is None:
        return
    with _lock:
        run = _runs.get(job_id)
        if run is None:
            return
        try:
            run["serper"]["credits"] += int(credits or 0)
        except (TypeError, ValueError):
            run["serper"]["credits"] += 1


def record_llm(model: str, input_tokens: int, output_tokens: int,
               provider: str = "") -> None:
    job_id = _run_id.get()
    if job_id is None:
        return
    with _lock:
        run = _runs.get(job_id)
        if run is None:
            return
        slot = run["llm"]["by_model"].setdefault(
            model or "unknown",
            {"input_tokens": 0, "output_tokens": 0, "provider": provider})
        slot["input_tokens"] += int(input_tokens or 0)
        slot["output_tokens"] += int(output_tokens or 0)


def record_apify(actor_id: str, runs: int = 1, results: int = 0) -> None:
    job_id = _run_id.get()
    if job_id is None:
        return
    with _lock:
        run = _runs.get(job_id)
        if run is None:
            return
        slot = run["apify"]["by_actor"].setdefault(
            actor_id or "unknown", {"runs": 0, "results": 0})
        slot["runs"] += int(runs or 0)
        slot["results"] += int(results or 0)


# ── Snapshot (raw units -> dollars, with the unit prices recorded) ────────────

def snapshot(job_id: str) -> Dict[str, Any]:
    """Price this run's raw units and return a structured summary. Safe to call for
    an unknown/empty run (returns an all-zero summary). Records the unit prices
    applied, so each run is self-auditing across later price changes."""
    with _lock:
        run = copy.deepcopy(_runs.get(job_id) or _blank())

    serper_price = _serper_price()
    serper_credits = int(run["serper"]["credits"])
    serper_usd = serper_credits * serper_price

    llm_by: Dict[str, Any] = {}
    llm_usd = 0.0
    for model, d in run["llm"]["by_model"].items():
        in_price, out_price = _llm_price(model)
        usd = (d["input_tokens"] / 1000.0) * in_price + \
              (d["output_tokens"] / 1000.0) * out_price
        llm_usd += usd
        llm_by[model] = {
            "input_tokens": d["input_tokens"],
            "output_tokens": d["output_tokens"],
            "provider": d.get("provider", ""),
            "usd_per_1k_input": in_price,
            "usd_per_1k_output": out_price,
            "usd": round(usd, 6),
        }

    apify_by: Dict[str, Any] = {}
    apify_usd = 0.0
    for actor, d in run["apify"]["by_actor"].items():
        price = _apify_price(actor)
        usd = d["results"] * price
        apify_usd += usd
        apify_by[actor] = {
            "runs": d["runs"],
            "results": d["results"],
            "usd_per_result": price,
            "usd": round(usd, 6),
        }

    total = serper_usd + llm_usd + apify_usd
    return {
        "total_usd": round(total, 6),
        "serper": {"credits": serper_credits,
                   "usd_per_search": serper_price,
                   "usd": round(serper_usd, 6)},
        "llm": {"by_model": llm_by, "usd": round(llm_usd, 6)},
        "apify": {"by_actor": apify_by, "usd": round(apify_usd, 6),
                  "estimate": True},
        "priced_at": datetime.now(timezone.utc).isoformat(),
    }
