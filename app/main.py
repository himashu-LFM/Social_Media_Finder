"""
Curator AI — Python API for the Next.js frontend.

Run (from C:\\Testing):
  pip install -r requirements.txt
  uvicorn app.main:app --host 127.0.0.1 --port 8787 --reload

Set NEXT_PUBLIC_PYTHON_API_URL=http://127.0.0.1:8787 in curator-ai/.env.local
"""

from __future__ import annotations

import asyncio
import os
import threading
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd
from dotenv import load_dotenv
from fastapi import (Depends, FastAPI, File, Form, Header, HTTPException, Request,
                     UploadFile)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")

from app.persistence import auth as auth_service
from app.persistence import emailer  # noqa: E402  — after dotenv so DATABASE_URL loads
from app.persistence import db as db_service  # noqa: E402  — after dotenv so DATABASE_URL loads
from app.pipeline import options as search_options  # noqa: E402
from app.pipeline import orchestrator as testing  # noqa: E402  — after dotenv so keys load
from app.common import cost as cost_service  # noqa: E402  — per-run cost accounting
from app.common import cost_backfill  # noqa: E402  — real vendor figures for the dashboard
from app.jobs import monthly_report  # noqa: E402  — monthly cost report builder

_jobs_lock = threading.Lock()
_jobs: Dict[str, Dict[str, Any]] = {}

# One stop-flag per job. The pipeline polls it between units of work, so a stop
# drains queued rows/platforms without killing requests that are already in
# flight — partial results are still assembled and saved.
_cancel_events: Dict[str, threading.Event] = {}

# Incremental checkpointing: the pipeline calls back as rows fill in, but writing
# every tick to the remote DB would make it the bottleneck. So a checkpoint is
# persisted at most once per _CHECKPOINT_EVERY_CALLS callback calls OR once per
# _CHECKPOINT_EVERY_SECONDS, whichever comes first (plus any ``force=True`` call,
# e.g. the end-of-Phase-A boundary). The pipeline calls back ~twice per row (Phase A
# then Phase B), so this is ~40 writes for a 500-row run.
_CHECKPOINT_EVERY_CALLS = 25
_CHECKPOINT_EVERY_SECONDS = 30.0
# job_id -> {"t": last_write_epoch, "c": calls_since_last_write}
_checkpoint_state: Dict[str, Dict[str, float]] = {}


def _cancel_event(job_id: str) -> threading.Event:
    with _jobs_lock:
        event = _cancel_events.get(job_id)
        if event is None:
            event = threading.Event()
            _cancel_events[job_id] = event
        return event


def _persist(job_id: str, rows: Optional[List[dict]] = None,
             snapshot: Optional[Dict[str, Any]] = None) -> None:
    """
    Mirror a job's lifecycle state to Postgres. Progress ticks are NOT persisted.

    Pass ``snapshot`` when the caller already holds the state. Re-reading
    ``_jobs`` here would silently write nothing if the entry were evicted between
    the status change and this call — the terminal write is exactly the one that
    must not be lost.
    """
    job = snapshot if snapshot is not None else None
    if job is None:
        with _jobs_lock:
            job = dict(_jobs.get(job_id) or {})
    if job:
        db_service.save_job(job_id, job, rows)


def _stamp_finished(job: Dict[str, Any]) -> None:
    """Record the run's end time and total execution time (seconds)."""
    job["finished_at"] = time.time()
    started = job.get("started_at")
    job["duration_seconds"] = round(job["finished_at"] - started, 1) if started else None


def _cost_snapshot(job_id: str) -> Optional[Dict[str, Any]]:
    """Price this run's usage (None on error). Call OUTSIDE _jobs_lock — it takes
    cost._lock and deepcopies."""
    try:
        return cost_service.snapshot(job_id)
    except Exception as exc:  # noqa: BLE001 — never let accounting break a run
        print(f"  [COST] snapshot failed for {job_id[:8]}…: {exc.__class__.__name__}")
        return None


def _attach_cost(job: Dict[str, Any], job_id: str) -> None:
    """Freeze this run's measured cost onto the job dict before it is persisted
    (used on the failure path, where the job dict is already in hand)."""
    summary = _cost_snapshot(job_id)
    if summary is not None:
        job["cost_summary"] = summary
        job["total_cost_usd"] = summary.get("total_usd")


def _finalize_job(job_id: str, out_path: str, serper_path: Optional[str],
                  compact_path: Optional[str] = None,
                  rows: Optional[List[dict]] = None) -> None:
    """Mark a finished run completed — or cancelled when a stop was requested."""
    cost_summary = _cost_snapshot(job_id)   # outside the hot _jobs_lock
    with _jobs_lock:
        job = _jobs.get(job_id)
        if not job:
            return
        was_cancelled = job_id in _cancel_events and _cancel_events[job_id].is_set()
        job["status"] = "cancelled" if was_cancelled else "completed"
        _stamp_finished(job)
        if cost_summary is not None:
            job["cost_summary"] = cost_summary
            job["total_cost_usd"] = cost_summary.get("total_usd")
        job["output_path"] = out_path
        job["serper_output_path"] = serper_path
        job["compact_output_path"] = compact_path
        if rows is not None:
            # The tool-schema rows the Results/Analysis UI reads. Kept in memory
            # because the exported .xlsx is now the client's brand-report format,
            # which cannot be mapped back to the results schema.
            job["result_rows"] = rows
            # Final authoritative executed-brand count (persisted by save_job below).
            job["executed_brands"] = _count_executed(rows)
        for entry in job["names"]:
            entry["status"] = "done"
            entry["current_platform"] = None
            entry["completed_platforms"] = list(testing.PLATFORMS.keys())
        snapshot = dict(job)          # taken under the lock, immune to eviction
    _persist(job_id, rows, snapshot=snapshot)
    _clear_checkpoint_state(job_id)

UPLOAD_DIR = ROOT / "uploads"
UPLOAD_DIR.mkdir(exist_ok=True)

# Generated workbooks live in exports/ rather than the repo root, so a run never
# litters the source tree. Override with EXPORT_DIR when deploying.
EXPORT_DIR = Path(os.getenv("EXPORT_DIR", "")).resolve() if os.getenv("EXPORT_DIR") else ROOT / "exports"
EXPORT_DIR.mkdir(parents=True, exist_ok=True)

_MAX_UPLOAD_BYTES = 25 * 1024 * 1024


@asynccontextmanager
async def _lifespan(app: FastAPI):
    paths = sorted(
        {getattr(r, "path", "") for r in app.routes if getattr(r, "path", "").startswith("/api")}
    )
    # Refuse to serve a production deployment that cannot authenticate anyone.
    # Discovering this from a log line after the fact is how an internal tool
    # ends up briefly public; a container that will not start is noticed at once.
    problems = auth_service.startup_report()
    if problems:
        for problem in problems:
            print(f"[api_server] FATAL CONFIG: {problem}")
        raise RuntimeError(
            "Refusing to start: the production configuration above would leave this "
            "API unauthenticated or unreachable. Fix the environment and redeploy."
        )

    purged = auth_service.purge_expired_sessions()
    auth_service.purge_expired_reset_codes()
    if purged:
        print(f"[api_server] Purged {purged} expired session(s).")
    if auth_service.enforced():
        print(f"[api_server] Authentication ENFORCED ({auth_service.user_count()} account(s)).")
    elif auth_service.IS_PRODUCTION:
        print("[api_server] Authentication unavailable — requests will be REFUSED (503), "
              "never served anonymously.")
    else:
        print("[api_server] Authentication is OFF — set DATABASE_URL and create a user to enable it.")
    reaped = db_service.reap_orphaned_jobs()
    if reaped:
        print(f"[api_server] Marked {reaped} job(s) failed — orphaned by a previous restart.")

    # Warn loudly if migrations 006/007 haven't run — else persistence silently no-ops.
    missing_cols = db_service.missing_job_columns()
    if missing_cols:
        print(f"[api_server] WARNING: job table missing column(s): {', '.join(missing_cols)}. "
              f"Run sql/006_add_job_cost.sql and sql/007_add_job_heartbeat.sql — until then "
              f"cost tracking and job lifecycle writes silently do nothing.")
    if not db_service.report_log_exists():
        print("[api_server] WARNING: report_log table missing — run sql/008_create_report_log.sql, "
              "else the monthly cost report is skipped (its double-send guard can't claim the month).")
    print(f"[api_server] Registered API paths: {paths}")
    print("[api_server] Tip: use --reload so route changes apply without manual restarts.")

    # Periodic reaper: fails a run whose worker died mid-flight (stale heartbeat)
    # without waiting for the next restart. Best-effort, off the event loop.
    _reaper_interval = max(30, int(os.getenv("REAP_INTERVAL_SECONDS", "60")))

    async def _periodic_reaper() -> None:
        while True:
            try:
                await asyncio.sleep(_reaper_interval)
                n = await asyncio.to_thread(db_service.reap_orphaned_jobs)
                if n:
                    print(f"[api_server] Periodic reap: marked {n} orphaned job(s) failed.")
            except asyncio.CancelledError:
                break
            except Exception as exc:  # noqa: BLE001 — a reaper blip must not crash the app
                print(f"[api_server] Periodic reap error: {exc.__class__.__name__}")

    reaper_task = asyncio.create_task(_periodic_reaper())
    try:
        yield
    finally:
        reaper_task.cancel()


app = FastAPI(title="Curator AI", version="1.0.0", lifespan=_lifespan)


# CORS:
# - Local dev defaults to localhost/127.0.0.1 on any port.
# - Production should set CORS_ORIGINS to a comma-separated list, e.g.
#   https://your-app.vercel.app,https://your-custom-domain.com
_cors_origins_env = os.getenv("CORS_ORIGINS", "").strip()
_cors_origins = [o.strip() for o in _cors_origins_env.split(",") if o.strip()]

# Localhost is trusted ONLY outside production. Leaving the regex on in a
# deployed environment means any page a user happens to be running locally can
# call the production API with their session — an origin we never intended to
# allow and cannot audit.
_LOCALHOST_RE = r"https?://(127\.0\.0\.1|localhost)(:\d+)?"

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_origin_regex=None if auth_service.IS_PRODUCTION else _LOCALHOST_RE,
    # Bearer tokens travel in the Authorization header, not cookies, so the API
    # never needs credentialed cross-origin requests. Off by default keeps a
    # misconfigured origin from becoming a session-riding hole.
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)


class StartJobBody(BaseModel):
    names: List[str] = Field(..., min_length=1)
    # "wikipedia" (default) or "custom". See search_options for what changes.
    search_mode: str = ""
    # Custom mode: the free-text search prompt + whether to include the
    # file's profession in the query "<name> [<profession>] <prompt>".
    prompt: str = ""
    include_profession: bool = True


def _search_options(mode: str, prompt: str,
                    include_profession: bool = True) -> search_options.SearchOptions:
    """
    Build run options from request input. A bad mode/prompt is rejected here,
    before a single row is searched.
    """
    bad_mode = search_options.validate_mode(mode)
    if bad_mode:
        raise HTTPException(status_code=400, detail=bad_mode)
    opts = search_options.from_request(mode, prompt, include_profession)
    if opts.is_custom:
        problem = search_options.validate_prompt(opts.prompt)
        if problem:
            raise HTTPException(status_code=400, detail=problem)
    return opts


def _reset_row_platform_state(entry: Dict[str, Any]) -> None:
    entry["current_platform"] = None
    entry["completed_platforms"] = []


def _apply_row_status(job: Dict[str, Any], row_index: int, status: str) -> None:
    """Set a single row's status independently (rows run concurrently now)."""
    if row_index < 0 or row_index >= len(job["names"]):
        return
    entry = job["names"][row_index]
    entry["status"] = status
    if status == "processing":
        _reset_row_platform_state(entry)
    elif status == "done":
        entry["current_platform"] = None
        entry["completed_platforms"] = list(testing.PLATFORMS.keys())


def _apply_platform_progress(
    job: Dict[str, Any],
    row_index: int,
    platform: str,
    phase: str,
) -> None:
    if row_index < 0 or row_index >= len(job["names"]):
        return
    entry = job["names"][row_index]
    if phase == "start":
        entry["current_platform"] = platform
        return
    if phase == "done":
        completed = entry.setdefault("completed_platforms", [])
        if platform not in completed:
            completed.append(platform)


def _persist_outputs(final_df: Any) -> tuple[str, Optional[str], Optional[str]]:
    """Save the full workbook, the companion Serper-only (Phase A) workbook, and
    the compact analyst sheet (the default download).

    Returns (full_output_path, serper_output_path, compact_output_path). The
    Serper-only frame is stashed on ``final_df.attrs['serper_df']`` by the pipeline.
    """
    out_path = testing.save_output(final_df, output_dir=EXPORT_DIR)
    serper_path: Optional[str] = None
    serper_df = getattr(final_df, "attrs", {}).get("serper_df")
    if serper_df is not None:
        try:
            serper_path = testing.save_output(
                serper_df, output_dir=EXPORT_DIR, filename_prefix="Talent_Social_Serper"
            )
        except Exception as exc:  # noqa: BLE001 — companion is best-effort
            print(f"[api_server] Serper companion save failed: {exc}")
    compact_path: Optional[str] = None
    try:
        compact_path = str(
            testing.excel_service.save_compact_report(final_df, output_dir=EXPORT_DIR)
        )
    except Exception as exc:  # noqa: BLE001 — compact sheet is best-effort
        print(f"[api_server] compact report save failed: {exc}")
    return out_path, serper_path, compact_path


def _frame_to_rows(df: Any) -> Optional[List[dict]]:
    """Result frame -> JSON-safe rows. ``None`` (not ``[]``) on failure, so a
    caller keeps the last good state instead of clobbering it with an empty write."""
    try:
        export = df.reindex(columns=testing.excel_service.ordered_columns())
        return [{str(c): _cell_json(row[c]) for c in export.columns}
                for _, row in export.iterrows()]
    except Exception as exc:  # noqa: BLE001 — persistence is best-effort
        print(f"[api_server] could not serialise rows: {exc.__class__.__name__}")
        return None


def _count_executed(rows: Optional[List[dict]]) -> Optional[int]:
    """Brands that genuinely ran (the "Total Search Volume" count): rows with any
    "<Platform> Status" past the "Not Checked" seed. So a stalled/cancelled run
    counts only its processed rows. ``None`` in -> ``None`` out (don't overwrite)."""
    if rows is None:
        return None
    # Seed value single-sourced from the pipeline so the predicate can't drift.
    not_run = {"", testing.STATUS_STOPPED}
    n = 0
    for row in rows:
        for key, value in row.items():
            if str(key).endswith(" Status") and str(value).strip() not in not_run:
                n += 1
                break
    return n


def _persist_partial(job_id: str, df: Any, force: bool = False) -> None:
    """Throttled mid-run checkpoint of the result rows.

    Called by the pipeline as rows fill in. Writes the current rows to Postgres at
    most once per _CHECKPOINT_EVERY_CALLS calls or _CHECKPOINT_EVERY_SECONDS (plus
    any forced call), so a stopped/crashed run keeps the work done so far instead
    of losing it all. Best-effort end to end: serialisation returns [] on error and
    ``save_job_rows`` never raises, so a checkpoint can never break the run.
    """
    now = time.time()
    with _jobs_lock:
        st = _checkpoint_state.setdefault(job_id, {"t": 0.0, "c": 0.0})
        st["c"] += 1
        due = (force or st["c"] >= _CHECKPOINT_EVERY_CALLS
               or (now - st["t"]) >= _CHECKPOINT_EVERY_SECONDS)
        if not due:
            return
        st["t"], st["c"] = now, 0.0
    rows = _frame_to_rows(df)
    if rows is None:
        return  # serialisation failed — don't overwrite a good checkpoint with empty/0
    db_service.save_job_rows(job_id, rows, _count_executed(rows))


def _clear_checkpoint_state(job_id: str) -> None:
    with _jobs_lock:
        _checkpoint_state.pop(job_id, None)


# Heartbeat cadence; must stay well under db._HEARTBEAT_STALE_SECONDS.
_HEARTBEAT_INTERVAL_SECONDS = 30.0


def _start_heartbeat(job_id: str) -> None:
    """Beat this run's DB heartbeat on a timer until it reaches a terminal state,
    so ownership-aware reaping can tell a live run from an abandoned one (even
    during a quiet phase). Daemon thread; dies with the process."""
    def _beat() -> None:
        while True:
            db_service.touch_heartbeat(job_id)
            with _jobs_lock:
                job = _jobs.get(job_id)
                status = job.get("status") if job else None
            if status not in ("queued", "running", "cancelling"):
                return
            time.sleep(_HEARTBEAT_INTERVAL_SECONDS)

    threading.Thread(target=_beat, daemon=True).start()


def _run_job(job_id: str, names: List[str],
             options: search_options.SearchOptions = search_options.DEFAULT) -> None:
    def row_status(row_index: int, status: str) -> None:
        with _jobs_lock:
            job = _jobs.get(job_id)
            if not job:
                return
            _apply_row_status(job, row_index, status)

    def platform_progress(row_index: int, platform: str, phase: str) -> None:
        with _jobs_lock:
            job = _jobs.get(job_id)
            if not job:
                return
            _apply_platform_progress(job, row_index, platform, phase)

    try:
        with _jobs_lock:
            _jobs[job_id]["status"] = "running"
            _jobs[job_id]["started_at"] = time.time()
        _persist(job_id)
        cost_service.start_run(job_id)   # begin per-run cost accounting on this thread
        _start_heartbeat(job_id)         # mark this worker as the run's live owner

        final_df = testing.run_pipeline_for_names(
            names,
            row_status=row_status,
            platform_progress=platform_progress,
            should_cancel=_cancel_event(job_id).is_set,
            options=options,
            checkpoint=lambda df, force=False: _persist_partial(job_id, df, force),
        )

        out_path, serper_path, compact_path = _persist_outputs(final_df)
        _finalize_job(job_id, out_path, serper_path, compact_path, _frame_to_rows(final_df))
    except Exception as exc:
        with _jobs_lock:
            job = _jobs.get(job_id)
            if job:
                job["status"] = "failed"
                job["error"] = str(exc)
                _stamp_finished(job)
                _attach_cost(job, job_id)   # a crashed run still spent money
        _persist(job_id)
        _clear_checkpoint_state(job_id)
    finally:
        cost_service.clear(job_id)


def _run_job_from_file(job_id: str, path: Path,
                       options: search_options.SearchOptions = search_options.DEFAULT) -> None:
    def row_status(row_index: int, status: str) -> None:
        with _jobs_lock:
            job = _jobs.get(job_id)
            if not job:
                return
            _apply_row_status(job, row_index, status)

    def platform_progress(row_index: int, platform: str, phase: str) -> None:
        with _jobs_lock:
            job = _jobs.get(job_id)
            if not job:
                return
            _apply_platform_progress(job, row_index, platform, phase)

    try:
        with _jobs_lock:
            _jobs[job_id]["status"] = "running"
            _jobs[job_id]["started_at"] = time.time()
        _persist(job_id)
        cost_service.start_run(job_id)   # begin per-run cost accounting on this thread
        _start_heartbeat(job_id)         # mark this worker as the run's live owner

        df = testing.load_talent_table_from_path(path)
        final_df = testing.run_pipeline_on_dataframe(
            df,
            row_status=row_status,
            platform_progress=platform_progress,
            should_cancel=_cancel_event(job_id).is_set,
            options=options,
            checkpoint=lambda df, force=False: _persist_partial(job_id, df, force),
        )

        out_path, serper_path, compact_path = _persist_outputs(final_df)
        _finalize_job(job_id, out_path, serper_path, compact_path, _frame_to_rows(final_df))
    except Exception as exc:
        with _jobs_lock:
            job = _jobs.get(job_id)
            if job:
                job["status"] = "failed"
                job["error"] = str(exc)
                _stamp_finished(job)
                _attach_cost(job, job_id)   # a crashed run still spent money
        _persist(job_id)
        _clear_checkpoint_state(job_id)
    finally:
        cost_service.clear(job_id)
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


# ── authentication ──────────────────────────────────────────────────────────
# A rejected upload costs nothing; an unbounded one can burn the whole API
# budget in a single request. Both ceilings are env-tunable.
MAX_ROWS_PER_JOB = max(1, int(os.getenv("MAX_ROWS_PER_JOB", "5000")))


def _bearer(authorization: Optional[str]) -> str:
    if not authorization:
        return ""
    parts = authorization.split(None, 1)
    return parts[1].strip() if len(parts) == 2 and parts[0].lower() == "bearer" else ""


def current_user(authorization: Optional[str] = Header(default=None)) -> Optional[Dict[str, Any]]:
    """
    Resolve the caller. Returns None only when auth is genuinely not enforced.

    In production, "we cannot check credentials right now" must never mean "come
    in". If the account store is unreachable the request is refused, not served.
    """
    if auth_service.fail_closed():
        raise HTTPException(
            status_code=503,
            detail="Authentication is temporarily unavailable. Please retry shortly.",
        )
    if not auth_service.enforced():
        return None
    user = auth_service.user_for_token(_bearer(authorization))
    if not user:
        raise HTTPException(status_code=401, detail="Sign in to continue.")
    return user


def _uid(user: Optional[Dict[str, Any]]) -> Optional[int]:
    return user.get("id") if user else None


class LoginBody(BaseModel):
    email: str = Field(..., min_length=3)
    password: str = Field(..., min_length=1)


class GoogleLoginBody(BaseModel):
    credential: str = Field(..., min_length=10)   # Google ID token (JWT)


@app.get("/api/auth/status")
def auth_status() -> dict[str, Any]:
    """Lets the UI decide what sign-in options to show — no auth required."""
    return {
        "auth_available": auth_service.is_available(),
        "auth_required": auth_service.enforced(),
        "has_accounts": auth_service.user_count() > 0,
        "google_enabled": auth_service.google_enabled(),
        "google_client_id": auth_service.GOOGLE_CLIENT_ID,   # public by design
    }


@app.post("/api/auth/google")
def auth_google(body: GoogleLoginBody, request: Request) -> dict[str, Any]:
    """
    Sign in with a Google ID token.

    The token is verified against Google's public keys server-side; the email a
    client claims is never trusted on its own.
    """
    if not auth_service.google_enabled():
        raise HTTPException(status_code=503, detail="Google sign-in is not configured.")
    user, reason = auth_service.google_sign_in(body.credential)
    if not user:
        raise HTTPException(status_code=401, detail=reason)
    session = auth_service.start_session(user["id"], request.headers.get("user-agent", ""))
    return {"user": user, **session}


@app.post("/api/auth/login")
def auth_login(body: LoginBody, request: Request) -> dict[str, Any]:
    if not auth_service.is_available():
        raise HTTPException(status_code=503,
                            detail="Accounts are unavailable — DATABASE_URL is not configured.")
    user = auth_service.authenticate(body.email, body.password)
    if not user:
        # Deliberately identical for unknown email and wrong password.
        raise HTTPException(status_code=401, detail="Incorrect email or password.")
    session = auth_service.start_session(user["id"], request.headers.get("user-agent", ""))
    return {"user": user, **session}


class ForgotPasswordBody(BaseModel):
    email: str = Field(..., min_length=3)


class ResetPasswordBody(BaseModel):
    email: str = Field(..., min_length=3)
    code: str = Field(..., min_length=4, max_length=10)
    new_password: str = Field(..., min_length=1)


class ChangePasswordBody(BaseModel):
    current_password: str = Field(..., min_length=1)
    new_password: str = Field(..., min_length=1)


@app.post("/api/auth/forgot-password")
def auth_forgot_password(body: ForgotPasswordBody) -> dict[str, Any]:
    """
    Email a 6-digit reset code.

    This tells the caller when an address is not registered. That is an email
    enumeration leak, and it is a deliberate trade for an internal tool where
    accounts are created by an admin: an analyst mistyping their own address
    should be told so, not left waiting for an email that will never arrive.
    Returning 200 unconditionally would be the right call for a public product.
    """
    if not auth_service.is_available():
        raise HTTPException(status_code=503, detail="Accounts are unavailable.")
    email = body.email.strip().lower()
    if "@" not in email:
        raise HTTPException(status_code=400, detail="Enter a valid email address.")

    code = auth_service.create_reset_code(email)
    if not code:
        raise HTTPException(status_code=404, detail="That email is not registered.")

    # Best-effort: the code is already stored, so a mail failure must not read
    # as "no reset in progress". Without SMTP configured in development the
    # emailer logs the code instead so the flow stays testable.
    emailed = emailer.send_reset_code(email, code, auth_service.RESET_CODE_TTL_MINUTES)
    return {"ok": True, "emailed": emailed,
            "expires_in_minutes": auth_service.RESET_CODE_TTL_MINUTES}


@app.post("/api/auth/reset-password")
def auth_reset_password(body: ResetPasswordBody) -> dict[str, Any]:
    """Verify the emailed code and set a new password."""
    ok, message, status = auth_service.redeem_reset_code(
        body.email, body.code, body.new_password)
    if not ok:
        raise HTTPException(status_code=status, detail=message)
    return {"ok": True, "detail": message}


@app.post("/api/auth/change-password")
def auth_change_password(body: ChangePasswordBody,
                         user: Optional[Dict[str, Any]] = Depends(current_user)
                         ) -> dict[str, Any]:
    """
    Change your own password. This is also how a temporary password is retired.

    The current password is re-checked here even though the caller already holds
    a valid session: a session left open on a shared machine should not be
    enough to lock the real owner out of their account.
    """
    if not user:
        raise HTTPException(status_code=401, detail="Sign in to continue.")
    if not auth_service.authenticate(user["email"], body.current_password):
        raise HTTPException(status_code=400, detail="Your current password is not correct.")
    try:
        changed = auth_service.set_password(int(user["id"]), body.new_password,
                                            must_change=False)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not changed:
        raise HTTPException(status_code=500, detail="Could not update the password.")
    # set_password revoked every session, including this one, so the client must
    # sign in again with the new password.
    return {"ok": True, "detail": "Password changed. Please sign in again.",
            "signed_out": True}


@app.post("/api/auth/logout")
def auth_logout(authorization: Optional[str] = Header(default=None)) -> dict[str, str]:
    auth_service.end_session(_bearer(authorization))
    return {"status": "signed out"}


@app.get("/api/auth/me")
def auth_me(user: Optional[Dict[str, Any]] = Depends(current_user)) -> dict[str, Any]:
    return {"user": user}


# ── admin: accounts ─────────────────────────────────────────────────────────
#
# There is no public sign-up endpoint anywhere in this API. Accounts exist only
# because an admin created them here. That is the answer to "who may sign up?",
# decided up front rather than left to be locked down later.


def require_admin(user: Optional[Dict[str, Any]] = Depends(current_user)
                  ) -> Optional[Dict[str, Any]]:
    """
    Admin gate. Depends on current_user, so it inherits the 401 and the
    production fail-closed behaviour rather than re-implementing them.

    Returns None when auth is not enforced at all (local development with no
    database) — the same convention current_user uses, so the admin screens are
    usable on a laptop without a Postgres instance.
    """
    if not auth_service.enforced():
        return None
    if not auth_service.is_admin(user):
        # 403, not 401: the caller IS signed in, they simply are not an admin.
        # Returning 401 would bounce them to the login page in a loop.
        raise HTTPException(status_code=403, detail="Admin access is required.")
    return user


def require_costs_access(user: Optional[Dict[str, Any]] = Depends(current_user)
                         ) -> Optional[Dict[str, Any]]:
    """Cost-visibility gate: every signed-in user today. Set COST_VIEW_ROLES
    (comma-separated) to restrict later without a code change; empty = all. Inherits
    current_user's 401/fail-closed; returns None when auth isn't enforced."""
    if not auth_service.enforced():
        return None
    allowed = [r.strip().lower()
               for r in os.getenv("COST_VIEW_ROLES", "").split(",") if r.strip()]
    if allowed and (user or {}).get("role", "").lower() not in allowed:
        raise HTTPException(status_code=403,
                            detail="You do not have access to cost data.")
    return user


def require_report_trigger(user: Optional[Dict[str, Any]] = Depends(current_user)
                           ) -> Optional[Dict[str, Any]]:
    """Who may fire the manual report send — restricted: COST_REPORT_TRIGGER_ROLES
    (comma-separated) if set, else admins only. Returns None when auth isn't enforced."""
    if not auth_service.enforced():
        return None
    roles = [r.strip().lower()
             for r in os.getenv("COST_REPORT_TRIGGER_ROLES", "").split(",") if r.strip()]
    role = (user or {}).get("role", "").lower()
    allowed = (role in roles) if roles else auth_service.is_admin(user)
    if not allowed:
        raise HTTPException(status_code=403, detail="Not allowed to send the cost report.")
    return user


class CreateUserBody(BaseModel):
    email: str = Field(..., min_length=3)
    name: str = ""
    role: str = "analyst"
    # Optional. Left empty, the server generates one — which is the better path,
    # because an admin choosing passwords tends to choose the same one twice.
    temp_password: str = ""


class SetActiveBody(BaseModel):
    is_active: bool


@app.get("/api/admin/users")
def admin_list_users(user: Optional[Dict[str, Any]] = Depends(require_admin)
                     ) -> dict[str, Any]:
    return {"users": auth_service.list_users()}


@app.post("/api/admin/users")
def admin_create_user(body: CreateUserBody,
                      user: Optional[Dict[str, Any]] = Depends(require_admin)
                      ) -> dict[str, Any]:
    """
    Create an account with a temporary password.

    The temporary password is returned in this response ONCE, because with no
    SMTP configured it is the only way the admin can pass it on. It is never
    stored in readable form and never appears again — a second look means
    issuing a new one.
    """
    if not auth_service.is_available():
        raise HTTPException(status_code=503, detail="Accounts are unavailable.")
    email = body.email.strip().lower()
    if "@" not in email:
        raise HTTPException(status_code=400, detail="Enter a valid email address.")

    temp_password = body.temp_password.strip() or auth_service.generate_temp_password()
    try:
        created = auth_service.create_user(
            email=email, password=temp_password, name=body.name.strip(),
            role=body.role.strip().lower() or "analyst",
            must_change_password=True,      # a temp password must not become permanent
            created_by=_uid(user),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502,
                            detail=f"{exc.__class__.__name__}: {exc}") from exc

    emailed = emailer.send_account_created(
        email, temp_password if emailer.is_configured() else None)
    return {"ok": True, "user": created, "temp_password": temp_password,
            "emailed": emailed}


@app.post("/api/admin/users/{user_id}/reset-password")
def admin_reset_password(user_id: int,
                         user: Optional[Dict[str, Any]] = Depends(require_admin)
                         ) -> dict[str, Any]:
    """
    Issue a fresh temporary password for someone who cannot get in.

    This is the path that works with no SMTP at all, which is why it exists
    alongside the emailed-code flow: the admin reads the new password off the
    screen and hands it over.
    """
    temp_password = auth_service.generate_temp_password()
    try:
        ok = auth_service.set_password(user_id, temp_password, must_change=True)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not ok:
        raise HTTPException(status_code=404, detail="No such account.")
    return {"ok": True, "temp_password": temp_password}


@app.post("/api/admin/users/{user_id}/active")
def admin_set_active(user_id: int, body: SetActiveBody,
                     user: Optional[Dict[str, Any]] = Depends(require_admin)
                     ) -> dict[str, Any]:
    """Enable or disable an account. Disabling revokes its sessions immediately."""
    if user and int(user.get("id", 0)) == user_id and not body.is_active:
        raise HTTPException(status_code=400,
                            detail="You cannot deactivate your own account.")
    # Refuse the change that would leave the tool with no way back in.
    if not body.is_active and auth_service.admin_count() <= 1:
        target = next((u for u in auth_service.list_users()
                       if int(u["id"]) == user_id), None)
        if target and str(target.get("role", "")).lower() == "admin":
            raise HTTPException(status_code=400,
                                detail="This is the last active admin — promote "
                                       "someone else first.")
    if not auth_service.set_active(user_id, body.is_active):
        raise HTTPException(status_code=404, detail="No such account.")
    return {"ok": True, "is_active": body.is_active}


# ── history ─────────────────────────────────────────────────────────────────

@app.get("/api/history/uploads")
def history_uploads(limit: int = 100,
                    user: Optional[Dict[str, Any]] = Depends(current_user)) -> dict[str, Any]:
    return {"uploads": db_service.list_uploads(min(limit, 500))}


@app.get("/api/history/runs")
def history_runs(limit: int = 100,
                 user: Optional[Dict[str, Any]] = Depends(current_user)) -> dict[str, Any]:
    return {"runs": db_service.list_runs(min(limit, 500))}


# ── costs ────────────────────────────────────────────────────────────────────
# Measured by the pipeline, priced at finalize. Gated by require_costs_access
# (open to all signed-in users today; restrict later via COST_VIEW_ROLES).

def _valid_month(month: Optional[str]) -> Optional[str]:
    """Validate an optional 'YYYY-MM' label (month 01-12). 400 on a bad value; None
    passes through (the report defaults to the previous month)."""
    if not month:
        return None
    from datetime import datetime
    try:
        datetime.strptime(month, "%Y-%m")
    except ValueError:
        raise HTTPException(status_code=400, detail="month must be YYYY-MM, e.g. 2026-11.")
    return month


def _valid_date(value: Optional[str], field: str) -> Optional[str]:
    """Validate an optional 'YYYY-MM-DD' range bound. 400 on a bad value."""
    if not value:
        return None
    from datetime import datetime
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(status_code=400, detail=f"{field} must be YYYY-MM-DD.")
    return value


@app.get("/api/costs/runs")
def costs_runs(limit: int = 200,
               user: Optional[Dict[str, Any]] = Depends(require_costs_access)) -> dict[str, Any]:
    # Tracked runs plus backfilled vendor-dashboard days and the Apify monthly
    # rows, newest first. The UI filters by date range client-side (and shows the
    # monthly rows only for full-month ranges), so this returns everything.
    runs = (cost_backfill.rows() + cost_backfill.monthly_rows()
            + db_service.cost_runs(min(limit, 500)))
    runs.sort(key=lambda r: r.get("created_at") or "", reverse=True)
    return {"runs": runs}


@app.get("/api/costs/summary")
def costs_summary(start: Optional[str] = None, end: Optional[str] = None,
                  user: Optional[Dict[str, Any]] = Depends(require_costs_access)) -> dict[str, Any]:
    start = _valid_date(start, "start")
    end = _valid_date(end, "end")
    summary = cost_backfill.merge_into_summary(db_service.aggregate_costs(start, end))
    # Per-day executed-brand volume for the "Total Search Volume" card; the client
    # filters it by the same date range and sums.
    summary["search_volume_by_day"] = db_service.executed_brands_by_day()
    return summary


@app.post("/api/costs/report/run")
def costs_report_run(month: Optional[str] = None, force: bool = False,
                     user: Optional[Dict[str, Any]] = Depends(require_report_trigger)) -> dict[str, Any]:
    """Build and email the monthly cost report on demand (for testing). ``month``
    is YYYY-MM (default: previous month); ``force`` resends even if already sent."""
    return monthly_report.run_monthly_report(month=_valid_month(month), force=force)


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "curator-python-api"}


@app.post("/api/jobs")
def start_job(body: StartJobBody,
               user: Optional[Dict[str, Any]] = Depends(current_user)) -> dict[str, str]:
    names = [n.strip() for n in body.names if n and str(n).strip()]
    if not names:
        raise HTTPException(status_code=400, detail="Provide at least one non-empty name.")
    options = _search_options(body.search_mode, body.prompt, body.include_profession)
    if len(names) > MAX_ROWS_PER_JOB:
        raise HTTPException(
            status_code=413,
            detail=f"{len(names)} names exceeds the {MAX_ROWS_PER_JOB}-row limit for a single run. "
                   f"Split the list, or raise MAX_ROWS_PER_JOB.")

    job_id = str(uuid.uuid4())
    with _jobs_lock:
        _jobs[job_id] = {
            "status": "queued",
            "names": [
                {
                    "name": n,
                    "status": "queued",
                    "current_platform": None,
                    "completed_platforms": [],
                }
                for n in names
            ],
            "output_path": None,
            "error": None,
            "started_at": None,
            "finished_at": None,
            "duration_seconds": None,
            "started_by": _uid(user),
            "search_mode": options.mode,
            "prompt": options.prompt,
            "include_profession": options.include_profession,
        }
    _persist(job_id)

    thread = threading.Thread(target=_run_job, args=(job_id, names, options), daemon=True)
    thread.start()
    return {"job_id": job_id}


@app.post("/api/upload")
@app.post("/api/jobs/upload")
async def start_job_from_upload(file: UploadFile = File(...),
                                search_mode: str = Form(""),
                                prompt: str = Form(""),
                                include_profession: str = Form("true"),
                                user: Optional[Dict[str, Any]] = Depends(current_user)) -> dict[str, Any]:
    """
    Upload an .xlsx / .xls / .csv from the UI. Rows are parsed like Demo_Social.xlsx
    (Talent Name + optional category columns). No need to copy the file into the repo folder.

    Custom (non-Wikipedia) mode form fields:
      * ``search_mode`` — "wikipedia" (default) or "custom".
      * ``prompt`` — free-text search suffix ("<name> [<profession>] <prompt>").
      * ``include_profession`` — "true"/"false"; include the file's profession in the query.

    Use POST /api/upload or POST /api/jobs/upload (both work). The /api/jobs/upload path is
    registered as POST-only before GET /api/jobs/{job_id}, so it does not collide with the
    dynamic route.
    """
    include_prof = str(include_profession).strip().lower() not in ("false", "0", "no", "")
    options = _search_options(search_mode, prompt, include_prof)
    raw_name = (file.filename or "upload").strip()
    lower = raw_name.lower()
    if not (lower.endswith(".xlsx") or lower.endswith(".xls") or lower.endswith(".csv")):
        raise HTTPException(
            status_code=400,
            detail="Upload a .xlsx, .xls, or .csv file.",
        )

    job_id = str(uuid.uuid4())
    suffix = Path(raw_name).suffix or ".xlsx"
    dest = UPLOAD_DIR / f"{job_id}{suffix}"

    body = await file.read()
    if len(body) > _MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="File too large (max 25 MB).")

    dest.write_bytes(body)

    try:
        df = testing.load_talent_table_from_path(dest)
    except ValueError as exc:
        dest.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    names = [str(x).strip() for x in df["Talent Name"].tolist()]
    if not names:
        dest.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="No talent names found in file.")
    if len(names) > MAX_ROWS_PER_JOB:
        dest.unlink(missing_ok=True)
        raise HTTPException(
            status_code=413,
            detail=f"{len(names)} rows exceeds the {MAX_ROWS_PER_JOB}-row limit for a single run. "
                   f"Split the file, or raise MAX_ROWS_PER_JOB.")

    with _jobs_lock:
        _jobs[job_id] = {
            "status": "queued",
            "names": [
                {
                    "name": n,
                    "status": "queued",
                    "current_platform": None,
                    "completed_platforms": [],
                }
                for n in names
            ],
            "output_path": None,
            "error": None,
            "started_at": None,
            "finished_at": None,
            "duration_seconds": None,
            "source_filename": raw_name,
            "started_by": _uid(user),
            "search_mode": options.mode,
            "prompt": options.prompt,
            "include_profession": options.include_profession,
        }
    _persist(job_id)
    db_service.record_upload(job_id, raw_name, len(body), len(names), _uid(user))

    thread = threading.Thread(target=_run_job_from_file, args=(job_id, dest, options), daemon=True)
    thread.start()

    return {
        "job_id": job_id,
        "names": names,
        "row_count": len(names),
        "source_filename": raw_name,
        "search_mode": options.mode,
    }


def _latest_lookup_paths() -> List[Path]:
    paths = sorted(
        EXPORT_DIR.glob("Talent_Social_Lookup_*.xlsx"),
        key=lambda p: p.name,
        reverse=True,
    )
    return [p for p in paths if not p.name.startswith(".~")]


def _cell_json(v: Any) -> Any:
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return ""
    if isinstance(v, (np.integer,)):
        return int(v)
    if isinstance(v, (np.floating, float)):
        return float(v)
    if isinstance(v, bool):
        return v
    return str(v).strip()


def _latest_serper_paths() -> List[Path]:
    paths = sorted(
        EXPORT_DIR.glob("Talent_Social_Serper_*.xlsx"),
        key=lambda p: p.name,
        reverse=True,
    )
    return [p for p in paths if not p.name.startswith(".~")]


def _latest_compact_paths() -> List[Path]:
    paths = sorted(
        EXPORT_DIR.glob("Talent_Social_Compact_*.xlsx"),
        key=lambda p: p.name,
        reverse=True,
    )
    return [p for p in paths if not p.name.startswith(".~")]


def _resolve_result_paths(job_id: Optional[str], output_key: str, fallback):
    """
    Decide which workbook(s) to read.

    If ``job_id`` is given, serve THAT job's specific output (so viewing results
    right after a new upload can never show a previous run's file). Returns
    ``(paths, pending)`` — ``pending`` is True when the job exists but its output
    isn't written yet (so the UI shows "processing", not stale data). With no
    ``job_id`` (or an unknown one), fall back to the newest file on disk.
    """
    if job_id:
        with _jobs_lock:
            job = _jobs.get(job_id)
            path_str = job.get(output_key) if job else None
        if path_str:
            p = Path(path_str)
            return ([p] if p.is_file() else []), False
        if job is not None:
            return [], True  # job exists but this output isn't ready yet
    return fallback(), False


def _in_memory_result_rows(job_id: Optional[str]) -> Optional[List[dict]]:
    """Tool-schema result rows kept on the job in memory (single instance / no DB).

    With a ``job_id``, that job's rows; without one (the Analysis page), the most
    recently finished job that has any. Returns None when there are none.
    """
    with _jobs_lock:
        if job_id:
            job = _jobs.get(job_id)
            rows = job.get("result_rows") if job else None
            return list(rows) if rows else None
        for job in reversed(list(_jobs.values())):
            rows = job.get("result_rows")
            if rows:
                return list(rows)
    return None


def _read_rows_response(paths: List[Path]) -> dict[str, Any]:
    """Read the first readable workbook in ``paths`` to JSON rows (with retries)."""
    if not paths:
        return {"rows": [], "filename": None, "warning": None, "error": None}

    skipped: List[str] = []
    last_err: Optional[str] = None
    for p in paths:
        for _attempt in range(8):
            try:
                df = pd.read_excel(p)
                records: List[Dict[str, Any]] = []
                for _, row in df.iterrows():
                    rec = {str(c): _cell_json(row[c]) for c in df.columns}
                    records.append(rec)
                warning = (
                    f"Newer file(s) were busy; showing data from {p.name}."
                    if skipped
                    else None
                )
                return {"rows": records, "filename": p.name, "warning": warning, "error": None}
            except Exception as exc:
                last_err = str(exc)
                time.sleep(0.35)
        skipped.append(p.name)

    return {
        "rows": [],
        "filename": paths[0].name if paths else None,
        "warning": None,
        "error": last_err or "Could not read any workbook.",
    }


def _job_status(job_id: Optional[str]) -> Optional[str]:
    """A job's lifecycle status from memory, falling back to the durable DB record."""
    if not job_id:
        return None
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job:
            return job.get("status")
    stored = db_service.load_job(job_id)
    return stored.get("status") if stored else None


@app.get("/api/results/latest")
def api_results_latest(job_id: Optional[str] = None,
                       user: Optional[Dict[str, Any]] = Depends(current_user)) -> dict[str, Any]:
    """
    Final results as JSON. When ``job_id`` is supplied, serves that job's own
    output (never an older run); otherwise the newest Talent_Social_Lookup_*.xlsx.
    """
    if job_id:
        status = _job_status(job_id)
        # A queued/running job's rows are a mid-run checkpoint, not final results, so
        # don't serve them as if the run were done — report pending so the UI keeps
        # showing progress. Failed/cancelled rows ARE served, but flagged ``partial``.
        if status in ("queued", "running", "cancelling"):
            return {"rows": [], "filename": None, "warning": None,
                    "error": None, "pending": True}
        partial = status in ("failed", "cancelled")
        # Prefer this instance's in-memory result_rows. _finalize_job sets them WITH the
        # status under _jobs_lock, so they are always this job's FINAL rows. The DB is
        # written a moment later (outside that lock), so reading job.rows here instead
        # would race the finalize and serve the last mid-run checkpoint as if final.
        mem = _in_memory_result_rows(job_id)
        if mem is not None:
            return {"rows": mem, "filename": None, "warning": None, "error": None,
                    "source": "memory", "partial": partial}
        # Not on this instance (restart / another container): the DB record is durable
        # and its status+rows were written together, so it is internally consistent.
        stored = db_service.load_job_rows(job_id)
        if stored:
            return {"rows": stored, "filename": None, "warning": None, "error": None,
                    "source": "database", "partial": partial}
    # No job_id (the Analysis page) — fall back to the most recent in-memory rows, then
    # the newest file on disk.
    mem_rows = _in_memory_result_rows(job_id)
    if mem_rows:
        return {"rows": mem_rows, "filename": None, "warning": None,
                "error": None, "source": "memory"}
    paths, pending = _resolve_result_paths(job_id, "output_path", _latest_lookup_paths)
    if pending:
        return {"rows": [], "filename": None, "warning": None, "error": None, "pending": True}
    return _read_rows_response(paths)


@app.get("/api/results/serper/latest")
def api_results_serper_latest(job_id: Optional[str] = None,
                              user: Optional[Dict[str, Any]] = Depends(current_user)) -> dict[str, Any]:
    """
    Serper-only (Phase A) results — what Serper + LLM produced BEFORE the Apify
    backup / cross-platform corroboration. Same schema as /api/results/latest.
    """
    paths, pending = _resolve_result_paths(job_id, "serper_output_path", _latest_serper_paths)
    if pending:
        return {"rows": [], "filename": None, "warning": None, "error": None, "pending": True}
    return _read_rows_response(paths)


def _rebuild_export_from_db(job_id: Optional[str], compact: bool = False) -> Optional[Path]:
    """
    Regenerate a run's workbook from the rows persisted in Postgres.

    Local disk cannot be the system of record once this runs on more than one
    container: uploads and exports written by instance A simply do not exist on
    instance B, and both vanish on the next deploy. The job row already carries
    every result cell as JSONB, so a download is always reproducible.

    ``compact`` rebuilds the compact sheet instead of the tool-schema workbook.
    The persisted rows are the tool schema (no original input columns), so a
    rebuilt compact file has a blank brand_id — the same graceful fallback as a
    names-only run.
    """
    if not job_id:
        return None
    try:
        rows = db_service.load_job_rows(job_id)
        if not rows:
            return None
        frame = pd.DataFrame(rows)
        if compact:
            return testing.excel_service.save_compact_report(frame, output_dir=EXPORT_DIR)
        return testing.excel_service.save_results(frame, output_dir=EXPORT_DIR)
    except Exception as exc:  # noqa: BLE001 — a failed rebuild is a 404, not a 500
        print(f"[api_server] export rebuild failed for {job_id}: "
              f"{exc.__class__.__name__}: {exc}")
        return None


@app.get("/api/export/latest")
def api_export_latest(job_id: Optional[str] = None,
                      format: str = "compact",
                      user: Optional[Dict[str, Any]] = Depends(current_user)) -> FileResponse:
    """Download the newest export file (for Open in browser / save as).

    ``format=compact`` (the default) serves the compact analyst sheet;
    ``format=full`` serves the client's brand-report / tool-schema workbook.
    """
    want_compact = (format or "compact").strip().lower() != "full"
    output_key = "compact_output_path" if want_compact else "output_path"
    fallback = _latest_compact_paths if want_compact else _latest_lookup_paths
    paths, pending = _resolve_result_paths(job_id, output_key, fallback)
    if pending:
        raise HTTPException(status_code=409, detail="That run is still processing.")
    if not paths:
        # Nothing on this container's disk. On AWS that is routine, not an error:
        # the filesystem is ephemeral and the instance that ran the job is often
        # not the one serving the download. Postgres holds the rows, so rebuild
        # the workbook rather than telling the analyst their results are gone.
        rebuilt = _rebuild_export_from_db(job_id, compact=want_compact)
        if rebuilt:
            return FileResponse(
                path=str(rebuilt), filename=rebuilt.name,
                media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        raise HTTPException(status_code=404, detail="No export available for that request.")
    last_err: Optional[str] = None
    for p in paths:
        for _attempt in range(5):
            try:
                if not p.is_file():
                    break
                return FileResponse(
                    path=str(p),
                    filename=p.name,
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            except Exception as exc:
                last_err = str(exc)
                time.sleep(0.3)
    raise HTTPException(
        status_code=503,
        detail=last_err or "Export file is locked or unreadable. Close it in Excel and try again.",
    )


class DecisionBody(BaseModel):
    """One analyst decision about one profile link."""
    title: str = Field(..., min_length=1)
    platform: str = Field(..., min_length=1)
    url: str = Field(..., min_length=1)
    title_category: str = ""
    title_subcategory: str = ""


class DecisionLookupBody(BaseModel):
    titles: List[str] = Field(default_factory=list)


@app.get("/api/db/health")
def db_health(user: Optional[Dict[str, Any]] = Depends(current_user)) -> dict[str, Any]:
    """
    Is the decision database reachable and are both tables present?

    Authenticated: the response names our tables and reports connection errors,
    which is useful to an analyst and equally useful to someone probing the
    deployment. /api/health stays open for the load balancer.
    """
    return {"configured": db_service.is_configured(), **db_service.ping()}


def _record(save, body: DecisionBody, kind: str) -> dict[str, Any]:
    if not db_service.is_configured():
        raise HTTPException(
            status_code=503,
            detail="DATABASE_URL is not set. Add it to .env and restart the API.",
        )
    if body.platform not in db_service.PLATFORM_COLUMNS:
        raise HTTPException(status_code=400, detail=f"Unknown platform '{body.platform}'.")
    try:
        row = save(body.title, body.title_category, body.title_subcategory,
                   body.platform, body.url)
    except Exception as exc:  # noqa: BLE001 — surface the cause, don't 500 blindly
        raise HTTPException(status_code=502, detail=f"{exc.__class__.__name__}: {exc}") from exc
    return {"ok": True, "kind": kind, "row": row}


@app.post("/api/decisions/verify")
def decision_verify(body: DecisionBody,
                    user: Optional[Dict[str, Any]] = Depends(current_user)) -> dict[str, Any]:
    """Save a confirmed profile URL onto the title's single verified_url row."""
    return _record(db_service.save_verified, body, "verified")


@app.post("/api/decisions/reject")
def decision_reject(body: DecisionBody,
                    user: Optional[Dict[str, Any]] = Depends(current_user)) -> dict[str, Any]:
    """Save a rejected profile URL onto the title's single rejected_url row."""
    return _record(db_service.save_rejected, body, "rejected")


@app.post("/api/decisions/lookup")
def decision_lookup(body: DecisionLookupBody,
                    user: Optional[Dict[str, Any]] = Depends(current_user)) -> dict[str, Any]:
    """Existing decisions for these titles, so the UI can show saved state."""
    return {"decisions": db_service.fetch_decisions(body.titles)}


@app.post("/api/jobs/{job_id}/cancel")
def cancel_job(job_id: str,
               user: Optional[Dict[str, Any]] = Depends(current_user)) -> dict[str, Any]:
    """
    Ask a running job to stop.

    Cooperative, not a kill: queued rows/platforms are skipped, in-flight API
    calls are allowed to finish, and whatever was already verified is assembled
    and saved. The job then reports status "cancelled" with a usable workbook,
    so a stopped run is never a wasted run.
    """
    with _jobs_lock:
        job = _jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Unknown job_id.")
        terminal = job["status"] in ("completed", "failed", "cancelled")
        if not terminal:
            _cancel_events.setdefault(job_id, threading.Event()).set()
            job["status"] = "cancelling"
        status = job["status"]
    return {"job_id": job_id, "status": status, "cancel_requested": not terminal}


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str,
            user: Optional[Dict[str, Any]] = Depends(current_user)) -> dict[str, Any]:
    with _jobs_lock:
        job = _jobs.get(job_id)
    restored = False
    if not job:
        # Not in memory: either this process restarted, or another instance owns
        # it. Postgres is the durable record, so try there before 404-ing.
        job = db_service.load_job(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Unknown job_id.")
        restored = True
    resp: dict[str, Any] = {"job_id": job_id, **job}
    # Keep cost behind require_costs_access — don't leak it via this open endpoint.
    resp.pop("cost_summary", None)
    resp.pop("total_cost_usd", None)
    if restored:
        resp["restored_from_db"] = True
    # Server-computed elapsed for a still-running job, so the client can tick the
    # timer from an authoritative value instead of mixing its own clock with the
    # backend's epoch (which skews when the two clocks disagree). Once the run ends
    # duration_seconds is authoritative, so no elapsed is sent.
    started = job.get("started_at")
    if started and job.get("duration_seconds") is None:
        resp["elapsed_seconds"] = round(time.time() - float(started), 1)
    return resp
