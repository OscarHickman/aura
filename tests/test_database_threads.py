"""The web server shares one PaperDatabase between its request threads."""

import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from aura.database import PaperDatabase

THREADS = 8
ROUNDS = 1500


class TestDatabaseThreads(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = PaperDatabase(Path(tmp.name) / "papers.db")
        self.addCleanup(self.db.close)

    def test_parallel_requests_never_see_each_others_rows(self):
        emails = [f"user{i}@example.com" for i in range(THREADS)]
        for email in emails:
            self.db.create_user(email, f"hash-of-{email}")
        start = threading.Barrier(THREADS)

        def look_up(email):
            start.wait()
            for _ in range(ROUNDS):
                user = self.db.get_user_by_email(email)
                if user is None or (user["email"], user["password_hash"]) != (email, f"hash-of-{email}"):
                    return user or "missing"
            return None

        with ThreadPoolExecutor(THREADS) as pool:
            self.assertEqual(list(pool.map(look_up, emails)), [None] * THREADS)

    def test_parallel_writes_are_all_saved(self):
        def write(worker):
            return all(
                self.db.create_task_entry(f"{worker}-{i}", "test")
                and self.db.complete_task(f"{worker}-{i}")
                for i in range(25)
            )

        with ThreadPoolExecutor(THREADS) as pool:
            self.assertTrue(all(pool.map(write, range(THREADS))))
        done = self.db.conn.execute("SELECT COUNT(*) FROM task_history WHERE status = 'SUCCESS'").fetchone()[0]
        self.assertEqual(done, THREADS * 25)

    def test_unfinished_write_is_rolled_back(self):
        self.db.create_task_entry("t", "test")
        self.db.conn.execute("DELETE FROM task_history")
        with self.assertLogs("aura.database", "WARNING"):
            self.db.discard_unfinished_transaction()
        self.assertIsNotNone(self.db.get_task_status("t"))
        with self.assertNoLogs("aura.database", "WARNING"):
            self.db.discard_unfinished_transaction()

    def test_close_closes_every_threads_connection(self):
        with ThreadPoolExecutor(1) as pool:
            other = pool.submit(lambda: self.db.conn).result()
            self.assertIsNot(other, self.db.conn)
            self.assertEqual(other.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            self.db.close()
            with self.assertRaises(sqlite3.ProgrammingError):
                other.execute("SELECT 1")
        with ThreadPoolExecutor(1) as pool, self.assertRaises(sqlite3.ProgrammingError):
            pool.submit(lambda: self.db.conn).result()


if __name__ == "__main__":
    unittest.main()
