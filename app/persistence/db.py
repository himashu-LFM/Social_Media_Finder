"""
db_service.py  —  Analyst decision storage (verified_url / rejected_url)

Two tables with an identical, deliberately flat schema:

    title | title_category | title_subcategory |
    instagram_url | facebook_url | tiktok_url | twitter_url | youtube_url

ONE ROW PER TITLE. Saving Instagram now and TikTok later updates the same row —
the upsert writes only the column for the platform being saved and COALESCEs
every other column back to its stored value, so nothing is scattered across
duplicate rows and nothing already saved is wiped.

Configure with a single environment variable:

    DATABASE_URL=postgresql://user:password@host:5432/dbname

Everything degrades gracefully: if DATABASE_URL is unset the module reports
``is_configured() == False`` and the API returns a clear message instead of
failing. The pipeline itself never depends on this module.
"""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from typing import Any, Dict, List, Optional

try:
    import psycopg
    from psycopg.rows import dict_row
except ImportError:  # pragma: no cover
    psycopg = None  # type: ignore
    dict_row = None  # type: ignore

try:  # Optional but recommended: the API is multi-threaded.
    from psycopg_pool import ConnectionPool
    _DRIVER = "psycopg3 + pool"
except ImportError:
    ConnectionPool = None  # type: ignore
    _DRIVER = "psycopg3 (no pool)" if psycopg else "none"

def _require_tls(url: str) -> str:
    """
    Make sure a deployed connection is encrypted.

    libpq defaults to sslmode=prefer, which silently falls back to plaintext if
    the server does not insist. Between App Runner and RDS that traffic carries
    session tokens and client talent lists, so in production we require TLS and
    fail rather than quietly downgrade. Local and socket connections are left
    alone — developers should not need certificates to run the app.
    """
    if not url or "sslmode=" in url:
        return url
    env = os.environ.get("APP_ENV", "development").strip().lower()
    if env not in ("production", "prod", "staging"):
        return url
    if any(h in url for h in ("@localhost", "@127.0.0.1", "@/")):
        return url
    return url + ("&" if "?" in url else "?") + "sslmode=require"


DATABASE_URL = _require_tls(os.environ.get("DATABASE_URL", "").strip())

# UI platform key -> database column. The single source of truth for the
# mapping; both the API and the upsert build their SQL from this.
PLATFORM_COLUMNS: Dict[str, str] = {
    "Instagram": "instagram_url",
    "Facebook": "facebook_url",
    "TikTok": "tiktok_url",
    "X": "twitter_url",
    "YouTube": "youtube_url",
}

_ALL_URL_COLUMNS = list(PLATFORM_COLUMNS.values())
_TABLES = ("verified_url", "rejected_url")

_pool: Optional["ConnectionPool"] = None


def is_configured() -> bool:
    return bool(DATABASE_URL)


@contextmanager
def _connection():
    """
    Yield a live connection.

    Uses a pool when ``psycopg_pool`` is installed (recommended — the API is
    multi-threaded), and falls back to a short-lived per-call connection when it
    isn't, so the feature works out of the box on a plain ``psycopg`` install.
    """
    global _pool
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL is not set — cannot reach the database.")
    if ConnectionPool is not None:
        if _pool is None:
            _pool = ConnectionPool(DATABASE_URL, min_size=1, max_size=5, open=True,
                                   kwargs={"autocommit": True})
        with _pool.connection() as conn:
            yield conn
        return
    if psycopg is None:
        raise RuntimeError(
            "psycopg is not installed. Run: python -m pip install \"psycopg[binary,pool]\""
        )
    conn = psycopg.connect(DATABASE_URL, autocommit=True)
    try:
        yield conn
    finally:
        conn.close()


def ping() -> Dict[str, Any]:
    """Health check used by /api/db/health — never raises."""
    if not is_configured():
        return {"connected": False, "detail": "DATABASE_URL is not set."}
    try:
        with _connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT 1")
            missing = []
            for table in _TABLES:
                cur.execute("SELECT to_regclass(%s)", (f"public.{table}",))
                if cur.fetchone()[0] is None:
                    missing.append(table)
        if missing:
            return {"connected": True, "detail":
                    f"Connected, but missing table(s): {', '.join(missing)}. "
                    f"Run sql/001_create_url_tables.sql in pgAdmin."}
        return {"connected": True, "detail": "Connected. Both tables present."}
    except Exception as exc:  # noqa: BLE001 — health check must not raise
        return {"connected": False, "detail": f"{exc.__class__.__name__}: {exc}"}


def _upsert(table: str, title: str, category: str, subcategory: str,
            platform: str, url: str) -> Dict[str, Any]:
    """
    Write one platform URL onto the title's single row, creating it if needed.

    Only the target platform's column is supplied; every other column COALESCEs
    to its existing value, which is what keeps one row per title accumulating
    instead of one row per saved link.
    """
    if table not in _TABLES:
        raise ValueError(f"Unknown table: {table}")
    column = PLATFORM_COLUMNS.get(platform)
    if not column:
        raise ValueError(f"Unknown platform: {platform}")

    # Positional values: the target column carries the URL, the rest are NULL.
    url_values = [url if c == column else None for c in _ALL_URL_COLUMNS]
    set_clause = ",\n        ".join(
        f"{c} = COALESCE(EXCLUDED.{c}, {table}.{c})"
        for c in ["title_category", "title_subcategory"] + _ALL_URL_COLUMNS
    )
    sql = f"""
        INSERT INTO {table}
            (title, title_category, title_subcategory, {", ".join(_ALL_URL_COLUMNS)})
        VALUES (%s, %s, %s, {", ".join(["%s"] * len(_ALL_URL_COLUMNS))})
        ON CONFLICT (lower(title)) DO UPDATE SET
        {set_clause}
        RETURNING id, title, title_category, title_subcategory,
                  {", ".join(_ALL_URL_COLUMNS)}, updated_at
    """
    params = [title.strip(), (category or "").strip() or None,
              (subcategory or "").strip() or None, *url_values]
    with _connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(sql, params)
        row = cur.fetchone()
    row["updated_at"] = row["updated_at"].isoformat() if row.get("updated_at") else None
    return row


def save_verified(title: str, category: str, subcategory: str,
                  platform: str, url: str) -> Dict[str, Any]:
    """Confirm a profile. Also clears it from rejected_url if it was there."""
    row = _upsert("verified_url", title, category, subcategory, platform, url)
    _clear_from(table="rejected_url", title=title, platform=platform, url=url)
    return row


def save_rejected(title: str, category: str, subcategory: str,
                  platform: str, url: str) -> Dict[str, Any]:
    """Reject a profile. Also clears it from verified_url if it was there."""
    row = _upsert("rejected_url", title, category, subcategory, platform, url)
    _clear_from(table="verified_url", title=title, platform=platform, url=url)
    return row


def _clear_from(table: str, title: str, platform: str, url: str) -> None:
    """
    Remove this exact URL from the opposite table so a title can't be both
    verified and rejected for the same link. Only clears when the stored URL
    matches — a different URL on that platform is a separate decision.
    """
    column = PLATFORM_COLUMNS.get(platform)
    if not column:
        return
    try:
        with _connection() as conn, conn.cursor() as cur:
            cur.execute(
                f"UPDATE {table} SET {column} = NULL "
                f"WHERE lower(title) = lower(%s) AND {column} = %s",
                (title.strip(), url),
            )
    except Exception as exc:  # noqa: BLE001 — best-effort cleanup
        print(f"  [DB] could not clear {platform} from {table}: {exc.__class__.__name__}")


# ────────────────────────────────────────────────────────────────────────────
#  Job persistence
#
#  Progress ticks stay in memory (they fire per row per platform and would make
#  the DB the bottleneck). Postgres is written at lifecycle boundaries only —
#  created, running, finished — plus the final result rows. That is enough for a
#  job to survive a restart without turning every progress update into a network
#  round trip.
# ────────────────────────────────────────────────────────────────────────────

def save_job(job_id: str, job: Dict[str, Any], rows: Optional[List[dict]] = None) -> None:
    """Upsert a job's lifecycle state. Never raises — persistence is best-effort."""
    if not is_configured():
        return
    try:
        with _connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO job (id, status, source_filename, names, rows,
                                 output_path, serper_output_path, error,
                                 started_at, finished_at, duration_seconds,
                                 cost_summary, total_cost_usd, executed_brands)
                VALUES (%s, %s, %s, %s::jsonb, %s::jsonb, %s, %s, %s, %s, %s, %s,
                        %s::jsonb, %s, %s)
                ON CONFLICT (id) DO UPDATE SET
                    status             = EXCLUDED.status,
                    source_filename    = COALESCE(EXCLUDED.source_filename, job.source_filename),
                    names              = EXCLUDED.names,
                    rows               = COALESCE(EXCLUDED.rows, job.rows),
                    output_path        = COALESCE(EXCLUDED.output_path, job.output_path),
                    serper_output_path = COALESCE(EXCLUDED.serper_output_path, job.serper_output_path),
                    started_at         = COALESCE(EXCLUDED.started_at, job.started_at),
                    finished_at        = COALESCE(EXCLUDED.finished_at, job.finished_at),
                    duration_seconds   = COALESCE(EXCLUDED.duration_seconds, job.duration_seconds),
                    -- Clear error on a success terminal; keep/coalesce it otherwise.
                    error              = CASE
                                            WHEN EXCLUDED.status IN ('completed', 'cancelled')
                                            THEN NULL
                                            ELSE COALESCE(EXCLUDED.error, job.error)
                                         END,
                    cost_summary       = COALESCE(EXCLUDED.cost_summary, job.cost_summary),
                    total_cost_usd     = COALESCE(EXCLUDED.total_cost_usd, job.total_cost_usd),
                    -- Keep a checkpoint's count when this write carries none (failure path).
                    executed_brands    = COALESCE(EXCLUDED.executed_brands, job.executed_brands)
                """,
                (job_id, job.get("status", "queued"), job.get("source_filename"),
                 json.dumps(job.get("names", [])),
                 json.dumps(rows) if rows is not None else None,
                 job.get("output_path"), job.get("serper_output_path"), job.get("error"),
                 job.get("started_at"), job.get("finished_at"), job.get("duration_seconds"),
                 json.dumps(job["cost_summary"]) if job.get("cost_summary") is not None else None,
                 job.get("total_cost_usd"), job.get("executed_brands")),
            )
    except Exception as exc:  # noqa: BLE001
        print(f"  [DB] save_job({job_id[:8]}…) failed: {exc.__class__.__name__}: {exc}")


def save_job_rows(job_id: str, rows: List[dict],
                  executed_brands: Optional[int] = None) -> None:
    """Persist the result rows mid-run (an incremental checkpoint): a rows-only
    UPDATE that also stores ``executed_brands`` (see ``_count_executed`` in main),
    so a crashed run keeps its last count. ``None`` leaves it untouched (COALESCE).
    Never raises — persistence is best-effort."""
    if not is_configured():
        return
    try:
        with _connection() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE job SET rows = %s::jsonb, "
                "executed_brands = COALESCE(%s, executed_brands) WHERE id = %s",
                (json.dumps(rows), executed_brands, job_id),
            )
    except Exception as exc:  # noqa: BLE001
        print(f"  [DB] save_job_rows({job_id[:8]}…) failed: {exc.__class__.__name__}")


def load_job(job_id: str) -> Optional[Dict[str, Any]]:
    """Rehydrate a job the in-memory store no longer has (e.g. after a restart)."""
    if not is_configured():
        return None
    try:
        with _connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                "SELECT status, source_filename, names, output_path, "
                "serper_output_path, error, started_at, finished_at, "
                "duration_seconds, cost_summary, total_cost_usd "
                "FROM job WHERE id = %s", (job_id,))
            row = cur.fetchone()
        return dict(row) if row else None
    except Exception as exc:  # noqa: BLE001
        print(f"  [DB] load_job failed: {exc.__class__.__name__}")
        return None


def load_job_rows(job_id: str) -> Optional[List[dict]]:
    """The stored result rows for a job — lets Results render with no .xlsx present."""
    if not is_configured():
        return None
    try:
        with _connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT rows FROM job WHERE id = %s", (job_id,))
            row = cur.fetchone()
        return row[0] if row and row[0] else None
    except Exception as exc:  # noqa: BLE001
        print(f"  [DB] load_job_rows failed: {exc.__class__.__name__}")
        return None


def missing_job_columns() -> List[str]:
    """
    Cost/heartbeat/executed-brand columns (migrations 006/007/009) absent from the
    ``job`` table — so the startup check can warn when code deployed before the
    migrations instead of silently persisting nothing. Returns [] when unconfigured.
    """
    required = ["cost_summary", "total_cost_usd", "heartbeat_at", "executed_brands"]
    if not is_configured():
        return []
    try:
        with _connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'job'")
            have = {row[0] for row in cur.fetchall()}
        return [c for c in required if c not in have]
    except Exception as exc:  # noqa: BLE001 — a check must never block startup
        print(f"  [DB] missing_job_columns check failed: {exc.__class__.__name__}")
        return []


def report_log_exists() -> bool:
    """Whether the report_log table (migration 008) exists. Used by the startup
    check so a missing table is flagged — without it the monthly report's atomic
    claim always fails and the report silently skips. True on error/unconfigured
    (don't warn spuriously)."""
    if not is_configured():
        return True
    try:
        with _connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT to_regclass('public.report_log')")
            return cur.fetchone()[0] is not None
    except Exception:  # noqa: BLE001
        return True


def touch_heartbeat(job_id: str) -> None:
    """Stamp a running job's heartbeat (called on a timer by the owning worker) so
    reaping knows its owner is alive. Best-effort; no-op before the row exists."""
    if not is_configured():
        return
    try:
        with _connection() as conn, conn.cursor() as cur:
            cur.execute("UPDATE job SET heartbeat_at = now() WHERE id = %s", (job_id,))
    except Exception as exc:  # noqa: BLE001
        print(f"  [DB] touch_heartbeat({job_id[:8]}…) failed: {exc.__class__.__name__}")


# Seconds without a heartbeat before a non-terminal job is treated as orphaned.
_HEARTBEAT_STALE_SECONDS = max(30, int(os.environ.get("JOB_HEARTBEAT_STALE_SECONDS", "120")))


def reap_orphaned_jobs() -> int:
    """
    Fail non-terminal jobs whose owner is gone (stale heartbeat), so the UI isn't
    stuck on a spinner. Ownership-aware: a run still beating elsewhere is left
    alone. Falls back to created_at when heartbeat is NULL (grace for a just-started
    job). Safe to call repeatedly.
    """
    if not is_configured():
        return 0
    try:
        with _connection() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE job SET status = 'failed', "
                "error = COALESCE(error, 'Interrupted by a server restart.') "
                "WHERE status IN ('queued', 'running', 'cancelling') "
                "AND COALESCE(heartbeat_at, created_at) < now() - make_interval(secs => %s)",
                (_HEARTBEAT_STALE_SECONDS,))
            return cur.rowcount or 0
    except Exception as exc:  # noqa: BLE001
        print(f"  [DB] reap_orphaned_jobs failed: {exc.__class__.__name__}")
        return 0


# ────────────────────────────────────────────────────────────────────────────
#  History — uploads and runs
# ────────────────────────────────────────────────────────────────────────────

def record_upload(job_id: str, filename: str, size_bytes: int,
                  row_count: int, user_id: Optional[int]) -> None:
    """Log an uploaded file. Best-effort: never block an upload on bookkeeping."""
    if not is_configured():
        return
    try:
        with _connection() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO upload_history (job_id, filename, size_bytes, row_count, uploaded_by) "
                "VALUES (%s, %s, %s, %s, %s)",
                (job_id, filename, size_bytes, row_count, user_id))
    except Exception as exc:  # noqa: BLE001
        print(f"  [DB] record_upload failed: {exc.__class__.__name__}")


def list_uploads(limit: int = 100) -> List[dict]:
    """Upload history, newest first, with the uploader's name resolved."""
    if not is_configured():
        return []
    try:
        with _connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT h.id, h.job_id, h.filename, h.size_bytes, h.row_count,
                       h.created_at, u.email AS uploaded_by_email, u.name AS uploaded_by_name,
                       j.status AS job_status
                FROM upload_history h
                LEFT JOIN app_user u ON u.id = h.uploaded_by
                LEFT JOIN job j      ON j.id = h.job_id
                ORDER BY h.created_at DESC LIMIT %s
                """, (limit,))
            return [_jsonable(dict(r)) for r in cur.fetchall()]
    except Exception as exc:  # noqa: BLE001
        print(f"  [DB] list_uploads failed: {exc.__class__.__name__}")
        return []


def executed_brands_by_day() -> List[dict]:
    """Per-day executed-brand totals for the "Total Search Volume" card. Reads the
    precomputed ``executed_brands`` column (never re-scans ``rows``), keyed by UTC
    day to match the cost ``by_day`` buckets. Best-effort: ``[]`` on error."""
    if not is_configured():
        return []
    try:
        with _connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT (created_at AT TIME ZONE 'UTC')::date AS day,
                       COALESCE(SUM(executed_brands), 0)     AS brands
                FROM job
                WHERE executed_brands IS NOT NULL
                GROUP BY day ORDER BY day
                """)
            return [_jsonable(dict(r)) for r in cur.fetchall()]
    except Exception as exc:  # noqa: BLE001 — never block a dashboard on the DB
        print(f"  [DB] executed_brands_by_day failed: {exc.__class__.__name__}")
        return []


def list_runs(limit: int = 100) -> List[dict]:
    """
    Run history with a per-run status tally, computed in SQL.

    The counts come from the stored `rows` JSONB, so a run's summary survives
    even if its .xlsx has been deleted.
    """
    if not is_configured():
        return []
    try:
        with _connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT j.id, j.status, j.source_filename, j.created_at, j.updated_at,
                       j.output_path, j.error,
                       jsonb_array_length(COALESCE(j.names, '[]'::jsonb)) AS row_count,
                       CASE WHEN j.rows IS NULL THEN 0
                            ELSE jsonb_array_length(j.rows) END              AS result_rows,
                       u.email AS started_by_email, u.name AS started_by_name
                FROM job j
                LEFT JOIN app_user u ON u.id = j.started_by
                ORDER BY j.created_at DESC LIMIT %s
                """, (limit,))
            return [_jsonable(dict(r)) for r in cur.fetchall()]
    except Exception as exc:  # noqa: BLE001
        print(f"  [DB] list_runs failed: {exc.__class__.__name__}")
        return []


def aggregate_costs(start: Optional[str] = None,
                    end: Optional[str] = None, strict: bool = False) -> Dict[str, Any]:
    """Cost totals and a per-day, per-resource series, from stored cost_summary /
    total_cost_usd. ``start``/``end`` optional ISO bounds (inclusive/exclusive).
    Returns an all-zero structure (never raises) when unconfigured or on error —
    except with ``strict=True``, which re-raises a DB error so the monthly report
    treats a failed read as a send failure instead of emailing a wrong total."""
    empty = {"totals": {"total_usd": 0.0, "serper_usd": 0.0, "apify_usd": 0.0,
                        "llm_usd": 0.0, "run_count": 0},
             "by_day": [],
             "by_resource": {"serper": 0.0, "apify": 0.0, "llm": 0.0}}
    if not is_configured():
        return empty

    # Any run that recorded a cost (incl. failed/cancelled) — matches cost_runs.
    clauses = ["cost_summary IS NOT NULL"]
    params: List[Any] = []
    if start:
        clauses.append("created_at >= %s")
        params.append(start)
    if end:
        clauses.append("created_at < %s")
        params.append(end)
    where = " AND ".join(clauses)

    # Missing JSON fields cast to NULL, which SUM ignores (so no-Apify runs = 0).
    resource_sums = (
        "COALESCE(SUM((cost_summary->'serper'->>'usd')::float8), 0) AS serper_usd,"
        "COALESCE(SUM((cost_summary->'apify'->>'usd')::float8),  0) AS apify_usd,"
        "COALESCE(SUM((cost_summary->'llm'->>'usd')::float8),    0) AS llm_usd")
    try:
        with _connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                f"SELECT COALESCE(SUM(total_cost_usd), 0) AS total_usd, "
                f"{resource_sums}, COUNT(*) AS run_count FROM job WHERE {where}",
                params)
            totals = dict(cur.fetchone() or {})
            cur.execute(
                f"SELECT (created_at AT TIME ZONE 'UTC')::date AS day, "
                f"{resource_sums}, COALESCE(SUM(total_cost_usd), 0) AS total_usd "
                f"FROM job WHERE {where} GROUP BY day ORDER BY day",
                params)
            by_day = [_jsonable(dict(r)) for r in cur.fetchall()]
    except Exception as exc:  # noqa: BLE001 — never block a dashboard on the DB
        print(f"  [DB] aggregate_costs failed: {exc.__class__.__name__}: {exc}")
        if strict:
            raise
        return empty

    def _f(v: Any) -> float:
        try:
            return round(float(v or 0), 6)
        except (TypeError, ValueError):
            return 0.0

    return {
        "totals": {"total_usd": _f(totals.get("total_usd")),
                   "serper_usd": _f(totals.get("serper_usd")),
                   "apify_usd": _f(totals.get("apify_usd")),
                   "llm_usd": _f(totals.get("llm_usd")),
                   "run_count": int(totals.get("run_count") or 0)},
        "by_day": by_day,
        "by_resource": {"serper": _f(totals.get("serper_usd")),
                        "apify": _f(totals.get("apify_usd")),
                        "llm": _f(totals.get("llm_usd"))},
    }


def cost_runs(limit: Optional[int] = 200, start: Optional[str] = None,
              end: Optional[str] = None, strict: bool = False) -> List[dict]:
    """Per-run cost rows (newest first) for runs that recorded a cost, with the
    per-resource split from cost_summary and ``name_count``. Optional ``start``/
    ``end`` ISO bounds scope it to a window; ``limit=None`` returns all (the report
    passes None so the table always sums to the total). ``strict=True`` re-raises a
    DB error (the report path) instead of returning [] and looking like an empty month."""
    if not is_configured():
        return []
    clauses = ["j.cost_summary IS NOT NULL"]
    params: List[Any] = []
    if start:
        clauses.append("j.created_at >= %s")
        params.append(start)
    if end:
        clauses.append("j.created_at < %s")
        params.append(end)
    sql = f"""
        SELECT j.id, j.status, j.source_filename, j.created_at,
               jsonb_array_length(COALESCE(j.names, '[]'::jsonb)) AS name_count,
               j.total_cost_usd,
               (j.cost_summary->'serper'->>'usd')::float8 AS serper_usd,
               (j.cost_summary->'apify'->>'usd')::float8  AS apify_usd,
               (j.cost_summary->'llm'->>'usd')::float8    AS llm_usd,
               u.email AS started_by_email, u.name AS started_by_name
        FROM job j
        LEFT JOIN app_user u ON u.id = j.started_by
        WHERE {" AND ".join(clauses)}
        ORDER BY j.created_at DESC"""
    if limit is not None:
        sql += " LIMIT %s"
        params.append(limit)
    try:
        with _connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(sql, params)
            return [_jsonable(dict(r)) for r in cur.fetchall()]
    except Exception as exc:  # noqa: BLE001
        print(f"  [DB] cost_runs failed: {exc.__class__.__name__}: {exc}")
        if strict:
            raise
        return []


# A claim with no confirmed send older than this is treated as abandoned (the
# sender crashed between claim and send) and may be re-claimed and retried.
_REPORT_CLAIM_STALE_SECONDS = max(300, int(os.environ.get("REPORT_CLAIM_STALE_SECONDS", "3600")))


def claim_report_month(month: str, recipients: str) -> Optional[bool]:
    """
    Two-phase lease claim for ``month`` ('YYYY-MM'). Tri-state so a real failure is
    never mistaken for an idempotent skip:
      • True  — claimed; the caller may send (then ``mark_report_sent`` / ``release``).
      • False — already sent, or a fresh claim is in flight: skip (not an error).
      • None  — could not claim (unconfigured, or a DB error such as the report_log
                table missing because sql/008 wasn't run): the caller must treat this
                as a failure, not a silent skip.

    Grantable when there's no row yet, OR a prior claim never confirmed a send
    (sent_at NULL) and has gone stale (sender crashed).
    """
    if not is_configured():
        return None
    try:
        with _connection() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO report_log (month, recipients, claimed_at, sent_at) "
                "VALUES (%s, %s, now(), NULL) "
                "ON CONFLICT (month) DO UPDATE "
                "    SET claimed_at = now(), recipients = EXCLUDED.recipients "
                "    WHERE report_log.sent_at IS NULL "
                "      AND report_log.claimed_at < now() - make_interval(secs => %s)",
                (month, recipients, _REPORT_CLAIM_STALE_SECONDS))
            return (cur.rowcount or 0) == 1
    except Exception as exc:  # noqa: BLE001
        print(f"  [DB] claim_report_month failed: {exc.__class__.__name__}: {exc}")
        return None


def mark_report_sent(month: str) -> None:
    """Confirm the email actually sent — the second phase of the lease."""
    if not is_configured():
        return
    try:
        with _connection() as conn, conn.cursor() as cur:
            cur.execute("UPDATE report_log SET sent_at = now() WHERE month = %s", (month,))
    except Exception as exc:  # noqa: BLE001
        print(f"  [DB] mark_report_sent failed: {exc.__class__.__name__}")


def release_report_month(month: str) -> None:
    """Free an unconfirmed claim after a clean send failure so a retry can re-claim
    at once (only touches rows that never sent)."""
    if not is_configured():
        return
    try:
        with _connection() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM report_log WHERE month = %s AND sent_at IS NULL",
                        (month,))
    except Exception as exc:  # noqa: BLE001
        print(f"  [DB] release_report_month failed: {exc.__class__.__name__}")


def record_report_sent(month: str, recipients: str) -> None:
    """Record a confirmed send directly (used by the --force resend path)."""
    if not is_configured():
        return
    try:
        with _connection() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO report_log (month, recipients, claimed_at, sent_at) "
                "VALUES (%s, %s, now(), now()) "
                "ON CONFLICT (month) DO UPDATE SET sent_at = now(), "
                "claimed_at = now(), recipients = EXCLUDED.recipients",
                (month, recipients))
    except Exception as exc:  # noqa: BLE001
        print(f"  [DB] record_report_sent failed: {exc.__class__.__name__}")


def _jsonable(row: dict) -> dict:
    """Timestamps -> ISO strings so FastAPI can serialise the row directly."""
    for k, v in list(row.items()):
        if hasattr(v, "isoformat"):
            row[k] = v.isoformat()
    return row


def fetch_decisions(titles: List[str]) -> Dict[str, Dict[str, Dict[str, str]]]:
    """
    Load existing decisions so the Results page can show saved state on load.

    Returns ``{lower(title): {"verified": {platform: url}, "rejected": {...}}}``.
    Returns an empty dict when unconfigured — the page still renders.
    """
    clean = [t.strip() for t in titles if t and t.strip()]
    if not clean or not is_configured():
        return {}
    out: Dict[str, Dict[str, Dict[str, str]]] = {}
    try:
        with _connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            for table, key in (("verified_url", "verified"), ("rejected_url", "rejected")):
                cur.execute(
                    f"SELECT title, {', '.join(_ALL_URL_COLUMNS)} FROM {table} "
                    f"WHERE lower(title) = ANY(%s)",
                    ([t.lower() for t in clean],),
                )
                for row in cur.fetchall():
                    slot = out.setdefault(row["title"].lower(), {"verified": {}, "rejected": {}})
                    for platform, column in PLATFORM_COLUMNS.items():
                        if row.get(column):
                            slot[key][platform] = row[column]
    except Exception as exc:  # noqa: BLE001 — never block the page on the DB
        print(f"  [DB] fetch_decisions failed: {exc.__class__.__name__}: {exc}")
        return {}
    return out
