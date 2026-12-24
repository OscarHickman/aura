"""Tests for scheduled job history and health."""

import os
import sqlite3
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import run
from aura import jobs, llm
from aura.database import PaperDatabase
from aura.recommender import RecommendationEngine
from aura.timeutil import utcnow
from aura.web.app import create_app

REPO = Path(__file__).resolve().parent.parent


class JobsTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data_dir = Path(tmp.name)
        self.db = PaperDatabase(self.data_dir / "papers.db")
        self.addCleanup(self.db.close)
        env = patch.dict(os.environ, {jobs.CRON_ENV: "1"})
        env.start()
        self.addCleanup(env.stop)

    def run_job(self, job="fetch", error=None):
        with jobs.record_job(self.data_dir, job):
            if error:
                raise error

    def fail_job(self, job="fetch", error=None):
        error = error or RuntimeError("boom")
        with self.assertRaises(type(error)):
            self.run_job(job, error)

    def health(self, job="fetch", **kwargs):
        return next(j for j in jobs.get_job_health(self.db, **kwargs) if j["job"] == job)


class TestJobHealth(JobsTestCase):
    def test_success_then_failures_then_recovery(self):
        self.run_job()
        self.assertEqual(self.health()["state"], "ok")
        self.fail_job()
        self.fail_job()
        failed = self.health()
        self.assertEqual((failed["state"], failed["consecutive_failures"]), ("failed", 2))
        self.assertEqual(failed["error"], "RuntimeError: boom")
        self.assertTrue(failed["needs_attention"] and failed["last_success_at"])
        self.run_job()
        recovered = self.health()
        self.assertEqual((recovered["state"], recovered["consecutive_failures"]), ("ok", 0))
        self.assertIsNone(recovered["error"])

    def test_exit_codes(self):
        self.fail_job(error=SystemExit(0))
        self.assertEqual(self.health()["state"], "ok")
        self.fail_job(error=SystemExit("no papers"))
        self.assertEqual(self.health()["error"], "no papers")

    def test_missed_runs_are_reported_only_where_cron_runs(self):
        self.run_job()
        self.run_job("weekly-brief")
        later = utcnow() + timedelta(days=2)
        self.assertEqual(self.health(now=later)["state"], "overdue")
        self.assertEqual(self.health("weekly-brief", now=later)["state"], "ok")
        self.assertEqual(self.health("retrain", now=later)["state"], "overdue")
        with patch.dict(os.environ, {jobs.CRON_ENV: ""}):
            self.assertEqual(self.health(now=later)["state"], "ok")
            self.assertEqual(self.health("retrain", now=later)["state"], "waiting")

    def test_killed_run_becomes_stalled(self):
        jobs._start_run(self.db, "fetch")
        self.assertEqual(self.health()["state"], "running")
        self.assertEqual(self.health(now=utcnow() + timedelta(hours=7))["state"], "stalled")

    @patch("aura.notifications.send_push_notification_to_user")
    def test_next_run_reports_a_killed_one_once(self, push):
        self.db.create_user("admin@example.com", "h", is_admin=True)
        jobs._start_run(self.db, "fetch")
        self.fail_job()
        self.assertEqual(push.call_count, 1)
        errors = [r["error"] for r in self.db.conn.execute("SELECT error FROM job_runs ORDER BY id")]
        self.assertEqual(errors, [jobs.INTERRUPTED_ERROR, "RuntimeError: boom"])

    def test_never_run_job_becomes_overdue_despite_restarts(self):
        self.run_job()
        later = utcnow() + timedelta(days=2)
        with patch.object(jobs, "_process_started_at", later):
            self.assertEqual(self.health("retrain", now=later)["state"], "overdue")

    def test_old_history_is_pruned(self):
        self.db.conn.execute(
            "INSERT INTO job_runs (job, status, started_at) VALUES ('fetch', 'success', '2020-01-01T00:00:00')")
        self.db.conn.commit()
        self.run_job()
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM job_runs").fetchone()[0], 1)

    def test_job_still_runs_when_history_is_unavailable(self):
        ran = Mock()
        with patch("aura.database.PaperDatabase", side_effect=sqlite3.OperationalError("locked")):
            with self.assertLogs("aura.jobs", "ERROR"), jobs.record_job(self.data_dir, "fetch"):
                ran()
        ran.assert_called_once()

    @patch("aura.notifications.send_push_notification_to_user")
    def test_admins_are_alerted_once_per_outage(self, push):
        admin = self.db.create_user("admin@example.com", "h", is_admin=True)
        self.db.create_user("member@example.com", "h")
        self.fail_job()
        self.fail_job()
        self.assertEqual([call.args[1] for call in push.call_args_list], [admin])
        self.run_job()
        self.fail_job()
        self.assertEqual(push.call_count, 2)


class TestCommandLine(JobsTestCase):
    def invoke(self, *argv, **command):
        with patch.object(run, "load_config", return_value={"data_dir": str(self.data_dir)}), \
             patch.object(run, "cmd_retrain", **command), patch("sys.argv", ["run.py", *argv]):
            run.main()

    def test_only_scheduled_runs_are_recorded(self):
        self.invoke("retrain")
        self.assertEqual(self.health("retrain")["state"], "waiting")
        self.invoke("--scheduled", "retrain")
        self.assertEqual(self.health("retrain")["state"], "ok")
        with self.assertRaises(ValueError):
            self.invoke("--scheduled", "retrain", side_effect=ValueError("bad"))
        self.assertEqual(self.health("retrain")["state"], "failed")

    def test_fetch_fails_when_no_source_returns_papers(self):
        args = Mock(max_results=1, days_back=1, with_summaries=False)
        with patch("aura.recommender.RecommendationEngine") as engine_cls:
            engine = engine_cls.return_value
            engine.fetch_new_papers.return_value = 0
            engine.last_fetch_found = 5
            run.cmd_fetch(args, {})
            engine.last_fetch_found = 0
            with self.assertRaises(SystemExit):
                run.cmd_fetch(args, {})

    def test_engine_counts_what_the_sources_returned(self):
        source = Mock()
        source.fetch.return_value = source.fetch_simple.return_value = []
        engine = RecommendationEngine.__new__(RecommendationEngine)
        engine.categories, engine.sources = ["astro-ph.CO"], [source]
        self.assertEqual(engine.fetch_new_papers(), 0)
        self.assertEqual(engine.last_fetch_found, 0)

    def test_summaries_fail_only_when_every_ai_provider_is_down(self):
        paper = {"title": "T", "abstract": "We measure galaxy clustering. We find a tension."}
        quoted = llm._summarize_extractive(paper["title"], paper["abstract"])
        with patch.object(llm, "get_effective_providers_order", return_value=["groq", "extractive"]):
            self.assertTrue(llm.is_ai_outage([paper], [quoted]))
            self.assertFalse(llm.is_ai_outage([paper, paper], [quoted, "An AI summary"]))
            self.assertFalse(llm.is_ai_outage([], []))
        with patch.object(llm, "get_effective_providers_order", return_value=["extractive"]):
            self.assertFalse(llm.is_ai_outage([paper], [quoted]))
        with patch("aura.recommender.RecommendationEngine") as engine_cls:
            engine_cls.return_value.generate_missing_summaries.return_value = {"ai_outage": True}
            with self.assertRaises(SystemExit):
                run.cmd_summarize(Mock(limit=1, only_missing=False), {})

    def test_crontab_matches_monitored_jobs(self):
        lines = [x for x in (REPO / "docker/crontab").read_text().splitlines() if "run.py" in x]
        steps = [step.split()[0] for line in lines for step in line.split("run.py --scheduled ")[1:]]
        self.assertEqual(sorted(steps), sorted(jobs.SCHEDULED_JOBS))
        self.assertEqual(sum(line.count("run.py") for line in lines), len(steps))


class TestJobPages(JobsTestCase):
    def client(self, is_admin):
        engine = Mock(db=self.db)
        engine.get_stats.return_value = {"database": {"total_papers": 9, "with_embeddings": 9, "total_rated": 9}, "model": {}}
        user_id = self.db.create_user("user@example.com", "h", is_admin=is_admin)
        with patch("aura.web.app.RecommendationEngine", return_value=engine):
            app = create_app()
        app.testing = True
        client = app.test_client()
        with client.session_transaction() as session:
            session["_user_id"], session["_fresh"] = str(user_id), True
        return client

    def test_admin_sees_failures_escaped(self):
        self.fail_job("email-digest", RuntimeError("<b>535 rejected</b>"))
        client = self.client(is_admin=True)
        data = client.get("/api/admin/jobs").get_json()
        self.assertEqual(data["needs_attention"], 1)
        self.assertIn(b"&lt;b&gt;535 rejected", client.get("/admin").data)
        health = client.get("/health")
        self.assertEqual(health.status_code, 200)
        self.assertEqual(health.get_json()["details"]["scheduled_jobs"], "needs_attention")

    def test_other_users_are_refused(self):
        self.assertEqual(self.client(is_admin=False).get("/api/admin/jobs").status_code, 403)


if __name__ == "__main__":
    unittest.main()
