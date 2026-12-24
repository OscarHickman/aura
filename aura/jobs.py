"""Run history and health checks for AURA's scheduled jobs."""

import logging
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator, Optional

from .timeutil import utcnow

logger = logging.getLogger(__name__)

DAY = timedelta(days=1)
# CLI command -> (label, how often docker/crontab runs it)
SCHEDULED_JOBS: dict[str, tuple[str, timedelta]] = {
    "fetch": ("Paper fetch", DAY),
    "summarize": ("Paper summaries", DAY),
    "retrain": ("Model retrain", DAY),
    "email-digest": ("Email digest", DAY),
    "weekly-brief": ("Weekly brief", 7 * DAY),
    "refresh-github-metadata": ("GitHub metadata", DAY),
}
OVERDUE_GRACE = timedelta(hours=6)
STALLED_AFTER = timedelta(hours=6)
RETENTION = timedelta(days=90)
MAX_ERROR_LENGTH = 500
INTERRUPTED_ERROR = "Interrupted before finishing (process killed or container restarted)"
PROBLEM_STATES = frozenset({"failed", "stalled", "overdue"})
CRON_ENV = "AURA_CRON_ENABLED"

_process_started_at = utcnow()

_LATEST_RUNS_SQL = """
    SELECT r.*,
           ok.finished_at AS last_success_at,
           (SELECT COUNT(*) FROM job_runs f
             WHERE f.job = r.job AND f.status = 'failed' AND f.id > COALESCE(ok.id, 0)
           ) AS consecutive_failures
      FROM job_runs r
      LEFT JOIN job_runs ok ON ok.id = (
           SELECT MAX(id) FROM job_runs WHERE job = r.job AND status = 'success')
     WHERE r.id IN (SELECT MAX(id) FROM job_runs GROUP BY job)
"""


def _describe_error(error: BaseException) -> str:
    if isinstance(error, SystemExit):
        text = error.code if isinstance(error.code, str) else f"Exited with code {error.code}"
    else:
        text = f"{type(error).__name__}: {error}"
    return text[:MAX_ERROR_LENGTH]


def _start_run(db: Any, job: str) -> int:
    now = utcnow()
    db.conn.execute("DELETE FROM job_runs WHERE started_at < ?", ((now - RETENTION).isoformat(),))
    # A killed process cannot record its own end, so its next run does that.
    interrupted = db.conn.execute(
        "UPDATE job_runs SET status = 'failed', error = ?, finished_at = ? WHERE job = ? AND status = 'running'",
        (INTERRUPTED_ERROR, now.isoformat(), job),
    ).rowcount
    cursor = db.conn.execute(
        "INSERT INTO job_runs (job, status, started_at) VALUES (?, 'running', ?)",
        (job, now.isoformat()),
    )
    db.conn.commit()
    if interrupted:
        previous_id = db.conn.execute(
            "SELECT MAX(id) FROM job_runs WHERE job = ? AND id < ?", (job, cursor.lastrowid)
        ).fetchone()[0]
        _alert_if_new_failure(db, job, previous_id)
    return cursor.lastrowid


def _finish_run(db: Any, run_id: int, error: Optional[str]) -> None:
    db.conn.execute(
        "UPDATE job_runs SET status = ?, error = ?, finished_at = ? WHERE id = ?",
        ("failed" if error else "success", error, utcnow().isoformat(), run_id),
    )
    db.conn.commit()


def _is_new_failure(db: Any, job: str, run_id: int) -> bool:
    """True unless the previous run failed too, so a lasting fault alerts only once."""
    row = db.conn.execute(
        "SELECT status FROM job_runs WHERE job = ? AND id < ? ORDER BY id DESC LIMIT 1", (job, run_id)
    ).fetchone()
    return row is None or row["status"] != "failed"


def _alert_if_new_failure(db: Any, job: str, run_id: int) -> None:
    if not _is_new_failure(db, job, run_id):
        return
    try:
        _alert_admins(db, job)
    except Exception:
        logger.exception("Could not alert admins about scheduled job %s", job)


def _alert_admins(db: Any, job: str) -> None:
    from .notifications import send_push_notification_to_user

    label = SCHEDULED_JOBS.get(job, (job, DAY))[0]
    for user in db.get_all_users():
        if user["is_admin"] and user["is_active"]:
            send_push_notification_to_user(
                db, user["id"], "AURA scheduled job failed",
                f"{label} failed. Open the admin panel for details.",
                data={"type": "job_failure", "job": job},
            )


@contextmanager
def record_job(data_dir: str | Path, job: str) -> Iterator[None]:
    """Record the wrapped job's outcome. Errors in the bookkeeping never stop the job itself."""
    from .database import PaperDatabase

    db: Any = None
    run_id: Optional[int] = None
    try:
        db = PaperDatabase(Path(data_dir) / "papers.db")
        run_id = _start_run(db, job)
    except sqlite3.Error:
        logger.exception("Could not record the start of scheduled job %s", job)

    error: Optional[str] = None
    try:
        yield
    except BaseException as exc:
        if not (isinstance(exc, SystemExit) and exc.code in (None, 0)):
            error = _describe_error(exc)
        raise
    finally:
        if db is not None:
            try:
                if run_id is not None:
                    _finish_run(db, run_id, error)
                    if error:
                        _alert_if_new_failure(db, job, run_id)
            except Exception:
                logger.exception("Could not record the result of scheduled job %s", job)
            finally:
                db.close()


def _job_state(
    run: Optional[dict], interval: timedelta, now: datetime, cron_enabled: bool, monitored_since: datetime
) -> str:
    if run is None:
        overdue = cron_enabled and now - monitored_since > interval + OVERDUE_GRACE
        return "overdue" if overdue else "waiting"
    age = now - datetime.fromisoformat(run["started_at"])
    if run["status"] == "running":
        return "stalled" if age > STALLED_AFTER else "running"
    if run["status"] == "failed":
        return "failed"
    return "overdue" if cron_enabled and age > interval + OVERDUE_GRACE else "ok"


def get_job_health(db: Any, now: Optional[datetime] = None) -> list[dict]:
    """Return the current state of every scheduled job, in schedule order.

    Missed runs are only reported where cron runs (the Docker image sets AURA_CRON_ENABLED).
    """
    now = now or utcnow()
    cron_enabled = os.environ.get(CRON_ENV) == "1"
    runs = {row["job"]: dict(row) for row in db.conn.execute(_LATEST_RUNS_SQL).fetchall()}
    # The oldest recorded run survives restarts; process start is the fallback before any job has run.
    first_run = db.conn.execute("SELECT MIN(started_at) AS at FROM job_runs").fetchone() if runs else None
    monitored_since = datetime.fromisoformat(first_run["at"]) if first_run else _process_started_at
    health = []
    for job, (label, interval) in SCHEDULED_JOBS.items():
        run = runs.get(job)
        state = _job_state(run, interval, now, cron_enabled, monitored_since)
        details = run or {}
        health.append({
            "job": job,
            "label": label,
            "state": state,
            "needs_attention": state in PROBLEM_STATES,
            "last_run_at": details.get("started_at"),
            "last_success_at": details.get("last_success_at"),
            "consecutive_failures": details.get("consecutive_failures", 0),
            "error": details.get("error"),
        })
    return health
