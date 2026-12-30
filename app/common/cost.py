"""Per-run cost accumulator. Seams report raw units (Serper credits, LLM tokens,
Apify results); dollars are computed only at snapshot() from an env-overridable
price table, so a price change needs no re-run and past runs keep their rate. The
active run is a ContextVar (propagated into pools by CtxThreadPoolExecutor); calls
outside a run are a safe no-op. Best-effort — accounting never breaks a run."""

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


# Pricing (env-overridable; applied at snapshot). Serper default is the $50 plan
# ($0.001/credit); set SERPER_USD_PER_SEARCH=0.00075 on the $375 plan.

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
    """(input $/1k, output $/1k). Unknown models fall back to a non-zero default so
    real tokens are never silently $0; override the LLM_PRICE_* env to tune."""
    m = (model or "").lower()
    if "gpt-4o-mini" in m:
        return (_env_float("LLM_PRICE_GPT_4O_MINI_INPUT_PER_1K", 0.00015),
                _env_float("LLM_PRICE_GPT_4O_MINI_OUTPUT_PER_1K", 0.00060))
    if any(k in m for k in ("claude", "opus", "sonnet", "haiku")):
        return (_env_float("LLM_PRICE_CLAUDE_INPUT_PER_1K", 0.015),
                _env_float("LLM_PRICE_CLAUDE_OUTPUT_PER_1K", 0.075))
    return (_env_float("LLM_PRICE_DEFAULT_INPUT_PER_1K", 0.015),
            _env_float("LLM_PRICE_DEFAULT_OUTPUT_PER_1K", 0.075))


def _ig_actor_id() -> str:
    """The IG bio actor's id, for picking the IG rate: the id of the actor that
    ACTUALLY runs (``apify.APIFY_INSTAGRAM_ACTOR_ID``). Using that one value — rather
    than a second ``APIFY_IG_ACTOR_ID`` that has to be kept in sync — means the IG
    rate applies however the id is spelled, with nothing to drift out of step. Lazy
    import: apify.py imports this module, so a top-level import would cycle."""
    try:
        from app.discovery.apify import APIFY_INSTAGRAM_ACTOR_ID
        return (APIFY_INSTAGRAM_ACTOR_ID or "").strip()
    except Exception:  # noqa: BLE001 — pricing must never break a run
        return ""


def _apify_price(actor_id: str) -> float:
    """$/result for an actor, chosen by id. Main actor is the default for anything
    unrecognised so a new/renamed actor still prices at the main rate, not zero."""
    ig = _ig_actor_id()
    if actor_id and ig and actor_id == ig:
        return _env_float("APIFY_USD_PER_RESULT_IG", 0.0015)
    if "youtube" in (actor_id or "").lower():
        return _env_float("APIFY_USD_PER_RESULT_YT", 0.0005)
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
