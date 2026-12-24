"""SQLite database for storing papers, embeddings, and user ratings."""

import json
import logging
import sqlite3
import threading
import weakref
from datetime import datetime
from pathlib import Path
from typing import Optional

import numpy as np
from aura.timeutil import utcnow

logger = logging.getLogger(__name__)


class _Connection(sqlite3.Connection):
    """A connection that can be weakly referenced, so finished threads release theirs."""


class PaperDatabase:
    """SQLite database for papers, embeddings, and user feedback.

    Threads may share an instance: each gets its own connection, because sharing one
    lets parallel requests read each other's results and lose writes.
    """

    def __init__(self, db_path: str | Path, simulation_codes: list[str] | None = None):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._connections: weakref.WeakSet[_Connection] = weakref.WeakSet()
        self._connections_lock = threading.Lock()
        self._closed = False
        self.simulation_codes = simulation_codes or [
            "IllustrisTNG", "CAMELS", "EAGLE", "Millennium", "GADGET",
            "RAMSES", "GALFORM", "CAMB", "CLASS", "Cobaya", "emcee",
            "MultiNest", "PolyChord", "JAX", "sbi"
        ]
        self._create_tables()

    @property
    def conn(self) -> sqlite3.Connection:
        """The calling thread's connection, opened on first use."""
        connection = getattr(self._local, "conn", None)
        if connection is None:
            connection = self._local.conn = self._connect()
        return connection

    def _connect(self) -> _Connection:
        with self._connections_lock:
            if self._closed:
                raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
            # check_same_thread=False lets close() close connections other threads opened.
            connection = sqlite3.connect(
                str(self.db_path), check_same_thread=False, timeout=30.0, factory=_Connection
            )
            self._connections.add(connection)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA journal_mode=WAL;")
            connection.execute("PRAGMA busy_timeout=10000;")
            connection.execute("PRAGMA foreign_keys=ON;")
        except sqlite3.Error as e:
            logger.warning(f"Could not set SQLite WAL mode or busy timeout: {e}")
        return connection

    def _create_tables(self) -> None:
        """Create database tables if they don't exist."""
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                is_admin INTEGER DEFAULT 0,
                is_active INTEGER DEFAULT 1,
                digest_frequency TEXT DEFAULT 'daily',
                unsubscribe_token TEXT UNIQUE DEFAULT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS api_tokens (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                token TEXT NOT NULL UNIQUE,
                name TEXT,
                scope TEXT DEFAULT 'read',
                created_at TEXT NOT NULL,
                expires_at TEXT,
                last_used_at TEXT,
                revoked_at TEXT,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS login_attempts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT NOT NULL,
                ip_address TEXT,
                attempted_at TEXT NOT NULL,
                success INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS groups (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                description TEXT,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS group_members (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                group_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                role TEXT DEFAULT 'member',
                weight REAL DEFAULT 1.0,
                joined_at TEXT NOT NULL,
                FOREIGN KEY (group_id) REFERENCES groups(id) ON DELETE CASCADE,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                UNIQUE(group_id, user_id)
            );

            CREATE TABLE IF NOT EXISTS papers (
                arxiv_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                abstract TEXT NOT NULL,
                authors TEXT NOT NULL,
                categories TEXT NOT NULL,
                published TEXT NOT NULL,
                url TEXT,
                pdf_url TEXT,
                fetched_at TEXT NOT NULL,
                embedding BLOB,
                summary TEXT,
                source TEXT DEFAULT 'arxiv',
                citation_count INTEGER DEFAULT 0,
                has_code INTEGER DEFAULT 0,
                has_data INTEGER DEFAULT 0,
                bibcode TEXT,
                read_count INTEGER DEFAULT 0,
                refereed INTEGER DEFAULT 0,
                citations_fetched INTEGER DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS citations (
                citing_arxiv_id TEXT NOT NULL,
                cited_arxiv_id TEXT NOT NULL,
                PRIMARY KEY (citing_arxiv_id, cited_arxiv_id)
            );

            CREATE TABLE IF NOT EXISTS ratings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL DEFAULT 1,
                arxiv_id TEXT NOT NULL,
                rating INTEGER NOT NULL,
                rated_at TEXT NOT NULL,
                FOREIGN KEY (arxiv_id) REFERENCES papers(arxiv_id)
            );

            CREATE TABLE IF NOT EXISTS fetch_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                fetched_at TEXT NOT NULL,
                num_papers INTEGER NOT NULL,
                categories TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS job_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job TEXT NOT NULL,
                status TEXT NOT NULL,
                error TEXT,
                started_at TEXT NOT NULL,
                finished_at TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_job_runs_job ON job_runs(job, id);

            CREATE TABLE IF NOT EXISTS task_history (
                task_id TEXT PRIMARY KEY,
                task_type TEXT NOT NULL,
                status TEXT NOT NULL,
                progress INTEGER DEFAULT 0,
                total INTEGER DEFAULT 0,
                result TEXT,
                error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS tags (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL DEFAULT 1,
                arxiv_id TEXT NOT NULL,
                tag TEXT NOT NULL,
                source TEXT DEFAULT 'user',
                created_at TEXT NOT NULL,
                UNIQUE(user_id, arxiv_id, tag)
            );

            CREATE TABLE IF NOT EXISTS collections (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL DEFAULT 1,
                name TEXT NOT NULL,
                description TEXT,
                is_public INTEGER DEFAULT 0,
                slug TEXT,
                created_at TEXT NOT NULL,
                UNIQUE(user_id, name)
            );

            CREATE TABLE IF NOT EXISTS collection_papers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                collection_id INTEGER NOT NULL,
                arxiv_id TEXT NOT NULL,
                added_at TEXT NOT NULL,
                FOREIGN KEY (collection_id) REFERENCES collections(id) ON DELETE CASCADE,
                FOREIGN KEY (arxiv_id) REFERENCES papers(arxiv_id) ON DELETE CASCADE,
                UNIQUE(collection_id, arxiv_id)
            );

            CREATE TABLE IF NOT EXISTS notes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL DEFAULT 1,
                arxiv_id TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS reading_list (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL DEFAULT 1,
                arxiv_id TEXT NOT NULL,
                added_at TEXT NOT NULL,
                read_at TEXT,
                UNIQUE(user_id, arxiv_id)
            );

            CREATE TABLE IF NOT EXISTS full_summaries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                arxiv_id TEXT NOT NULL,
                mode TEXT NOT NULL,
                summary TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(arxiv_id, mode)
            );

            CREATE TABLE IF NOT EXISTS paper_texts (
                arxiv_id TEXT PRIMARY KEY,
                full_text TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS briefs (
                date TEXT PRIMARY KEY,
                content TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS surveys (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                keywords TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS tracked_authors (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                orcid TEXT,
                affiliation TEXT,
                relationship TEXT NOT NULL CHECK(relationship IN ('follow', 'collaborator')),
                UNIQUE(name, relationship)
            );

            CREATE TABLE IF NOT EXISTS repo_metadata (
                arxiv_id TEXT PRIMARY KEY,
                repo_url TEXT NOT NULL,
                stars INTEGER DEFAULT 0,
                last_commit TEXT,
                language TEXT,
                fetched_at TEXT NOT NULL,
                FOREIGN KEY (arxiv_id) REFERENCES papers(arxiv_id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS weekly_velocity (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tag TEXT NOT NULL,
                week_start TEXT NOT NULL,
                paper_count INTEGER NOT NULL,
                UNIQUE(tag, week_start)
            );

            CREATE TABLE IF NOT EXISTS velocity_alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                keyword TEXT NOT NULL,
                paper_count INTEGER NOT NULL,
                window_start TEXT NOT NULL,
                window_end TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(keyword, created_at)
            );

            CREATE TABLE IF NOT EXISTS my_papers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL DEFAULT 1,
                arxiv_id TEXT,
                doi TEXT,
                title TEXT,
                created_at TEXT NOT NULL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_my_papers_user_arxiv ON my_papers(user_id, arxiv_id) WHERE arxiv_id IS NOT NULL;
            CREATE UNIQUE INDEX IF NOT EXISTS idx_my_papers_user_doi ON my_papers(user_id, doi) WHERE doi IS NOT NULL;
            CREATE TABLE IF NOT EXISTS citation_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL DEFAULT 1,
                my_paper_id INTEGER NOT NULL,
                citing_arxiv_id TEXT NOT NULL,
                citing_title TEXT,
                citing_authors TEXT,
                detected_at TEXT NOT NULL,
                notified INTEGER DEFAULT 0,
                FOREIGN KEY (my_paper_id) REFERENCES my_papers(id) ON DELETE CASCADE,
                UNIQUE(user_id, my_paper_id, citing_arxiv_id)
            );
            CREATE INDEX IF NOT EXISTS idx_citation_events_user ON citation_events(user_id, detected_at);

            CREATE TABLE IF NOT EXISTS citation_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL DEFAULT 1,
                my_paper_id INTEGER NOT NULL,
                citation_count INTEGER NOT NULL,
                recorded_at TEXT NOT NULL,
                FOREIGN KEY (my_paper_id) REFERENCES my_papers(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_citation_history_paper ON citation_history(my_paper_id, recorded_at);

            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL DEFAULT 1,
                name TEXT NOT NULL,
                date TEXT NOT NULL,
                type TEXT NOT NULL DEFAULT 'conference',
                notes TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
            CREATE INDEX IF NOT EXISTS idx_events_user_id ON events(user_id);
            CREATE INDEX IF NOT EXISTS idx_events_date ON events(date);

            CREATE TABLE IF NOT EXISTS device_push_tokens (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL DEFAULT 1,
                device_token TEXT NOT NULL,
                platform TEXT DEFAULT 'android',
                device_name TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                last_used_at TEXT NOT NULL DEFAULT (datetime('now')),
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                UNIQUE(user_id, device_token)
            );
            CREATE INDEX IF NOT EXISTS idx_device_tokens_user ON device_push_tokens(user_id);

            CREATE TABLE IF NOT EXISTS paper_extractions (
                arxiv_id TEXT PRIMARY KEY,
                source_type TEXT NOT NULL DEFAULT 'abstract_only',
                equations_json TEXT NOT NULL DEFAULT '[]',
                figures_json TEXT NOT NULL DEFAULT '[]',
                constraints_json TEXT NOT NULL DEFAULT '[]',
                extracted_at TEXT NOT NULL,
                FOREIGN KEY (arxiv_id) REFERENCES papers(arxiv_id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS journal_club_packs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                group_id INTEGER,
                created_by INTEGER NOT NULL DEFAULT 1,
                title TEXT NOT NULL,
                week_label TEXT NOT NULL,
                paper_ids_json TEXT NOT NULL DEFAULT '[]',
                markdown_content TEXT NOT NULL,
                markdown_filename TEXT,
                pdf_filename TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY (group_id) REFERENCES groups(id) ON DELETE CASCADE,
                FOREIGN KEY (created_by) REFERENCES users(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_jc_packs_group ON journal_club_packs(group_id);
        """)

        self.conn.commit()

        # Phase 2: run column migrations before creating indexes that reference new columns
        self._run_migrations()

        # Phase 3: create indexes and FTS (now safe — user_id columns exist)
        self.conn.executescript("""
            CREATE INDEX IF NOT EXISTS idx_users_email ON users(email);
            CREATE UNIQUE INDEX IF NOT EXISTS idx_users_unsubscribe_token ON users(unsubscribe_token);
            CREATE INDEX IF NOT EXISTS idx_api_tokens_token ON api_tokens(token);
            CREATE INDEX IF NOT EXISTS idx_api_tokens_user_id ON api_tokens(user_id);
            CREATE INDEX IF NOT EXISTS idx_login_attempts_email ON login_attempts(email, attempted_at);
            CREATE INDEX IF NOT EXISTS idx_papers_published ON papers(published);
            CREATE INDEX IF NOT EXISTS idx_ratings_arxiv_id ON ratings(arxiv_id);
            CREATE INDEX IF NOT EXISTS idx_ratings_user_id ON ratings(user_id);
            CREATE INDEX IF NOT EXISTS idx_ratings_rated_at ON ratings(rated_at);
            CREATE INDEX IF NOT EXISTS idx_task_history_status ON task_history(status);
            CREATE INDEX IF NOT EXISTS idx_tags_arxiv_id ON tags(arxiv_id);
            CREATE INDEX IF NOT EXISTS idx_tags_tag ON tags(tag);
            CREATE INDEX IF NOT EXISTS idx_tags_user_id ON tags(user_id);
            CREATE INDEX IF NOT EXISTS idx_collections_user_id ON collections(user_id);
            CREATE INDEX IF NOT EXISTS idx_collection_papers_collection_id ON collection_papers(collection_id);
            CREATE INDEX IF NOT EXISTS idx_collection_papers_arxiv_id ON collection_papers(arxiv_id);
            CREATE INDEX IF NOT EXISTS idx_notes_arxiv_id ON notes(arxiv_id);
            CREATE INDEX IF NOT EXISTS idx_notes_user_id ON notes(user_id);
            CREATE INDEX IF NOT EXISTS idx_reading_list_user_id ON reading_list(user_id);
            CREATE INDEX IF NOT EXISTS idx_reading_list_added_at ON reading_list(added_at);
            CREATE INDEX IF NOT EXISTS idx_full_summaries_arxiv_id ON full_summaries(arxiv_id);
            CREATE INDEX IF NOT EXISTS idx_citations_citing ON citations(citing_arxiv_id);
            CREATE INDEX IF NOT EXISTS idx_citations_cited ON citations(cited_arxiv_id);
            CREATE INDEX IF NOT EXISTS idx_surveys_name ON surveys(name);
            CREATE INDEX IF NOT EXISTS idx_tracked_authors_name ON tracked_authors(name);

            CREATE VIRTUAL TABLE IF NOT EXISTS papers_fts USING fts5(
                arxiv_id UNINDEXED,
                title,
                abstract
            );

            CREATE TRIGGER IF NOT EXISTS papers_ai AFTER INSERT ON papers BEGIN
                INSERT INTO papers_fts(arxiv_id, title, abstract)
                VALUES (new.arxiv_id, new.title, new.abstract);
            END;

            CREATE TRIGGER IF NOT EXISTS papers_ad AFTER DELETE ON papers BEGIN
                DELETE FROM papers_fts WHERE arxiv_id = old.arxiv_id;
            END;

            CREATE TRIGGER IF NOT EXISTS papers_au AFTER UPDATE OF title, abstract ON papers BEGIN
                UPDATE papers_fts SET
                    title = new.title,
                    abstract = new.abstract
                WHERE arxiv_id = old.arxiv_id;
            END;
        """)
        self.conn.commit()

        # Backfill existing papers into the FTS virtual table
        self.conn.execute("""
            INSERT INTO papers_fts(arxiv_id, title, abstract)
            SELECT arxiv_id, title, abstract FROM papers
            WHERE NOT EXISTS (
                SELECT 1 FROM papers_fts WHERE papers_fts.arxiv_id = papers.arxiv_id
            )
        """)
        self.conn.commit()

    def _run_migrations(self) -> None:
        """Apply incremental schema migrations for existing databases."""
        # Create surveys table if missing
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS surveys (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                keywords TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_surveys_name ON surveys(name);
        """)
        self.conn.commit()

        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS tracked_authors (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                orcid TEXT,
                affiliation TEXT,
                relationship TEXT NOT NULL CHECK(relationship IN ('follow', 'collaborator')),
                UNIQUE(name, relationship)
            );
            CREATE INDEX IF NOT EXISTS idx_tracked_authors_name ON tracked_authors(name);
        """)
        self.conn.commit()

        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS repo_metadata (
                arxiv_id TEXT PRIMARY KEY,
                repo_url TEXT NOT NULL,
                stars INTEGER DEFAULT 0,
                last_commit TEXT,
                language TEXT,
                fetched_at TEXT NOT NULL,
                FOREIGN KEY (arxiv_id) REFERENCES papers(arxiv_id) ON DELETE CASCADE
            );
        """)
        self.conn.commit()

        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS device_push_tokens (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL DEFAULT 1,
                device_token TEXT NOT NULL,
                platform TEXT DEFAULT 'android',
                device_name TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                last_used_at TEXT NOT NULL DEFAULT (datetime('now')),
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                UNIQUE(user_id, device_token)
            );
            CREATE INDEX IF NOT EXISTS idx_device_tokens_user ON device_push_tokens(user_id);

            CREATE TABLE IF NOT EXISTS paper_extractions (
                arxiv_id TEXT PRIMARY KEY,
                source_type TEXT NOT NULL DEFAULT 'abstract_only',
                equations_json TEXT NOT NULL DEFAULT '[]',
                figures_json TEXT NOT NULL DEFAULT '[]',
                constraints_json TEXT NOT NULL DEFAULT '[]',
                extracted_at TEXT NOT NULL,
                FOREIGN KEY (arxiv_id) REFERENCES papers(arxiv_id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS journal_club_packs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                group_id INTEGER,
                created_by INTEGER NOT NULL DEFAULT 1,
                title TEXT NOT NULL,
                week_label TEXT NOT NULL,
                paper_ids_json TEXT NOT NULL DEFAULT '[]',
                markdown_content TEXT NOT NULL,
                markdown_filename TEXT,
                pdf_filename TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY (group_id) REFERENCES groups(id) ON DELETE CASCADE,
                FOREIGN KEY (created_by) REFERENCES users(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_jc_packs_group ON journal_club_packs(group_id);
        """)
        self.conn.commit()

        self._add_column_if_missing("papers", "source", "TEXT DEFAULT 'arxiv'")
        self._add_column_if_missing("papers", "citation_count", "INTEGER DEFAULT 0")
        self._add_column_if_missing("ratings", "user_id", "INTEGER DEFAULT 1")
        self._add_column_if_missing("notes", "user_id", "INTEGER DEFAULT 1")
        self._add_column_if_missing("notes", "client_mutation_id", "TEXT")
        self.conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_notes_client_mutation "
            "ON notes(user_id, client_mutation_id)"
        )
        self._add_column_if_missing("collections", "user_id", "INTEGER DEFAULT 1")
        self._add_column_if_missing("collections", "is_public", "INTEGER DEFAULT 0")
        self._add_column_if_missing("collections", "slug", "TEXT")
        self._add_column_if_missing("papers", "bibcode", "TEXT")
        self._add_column_if_missing("papers", "read_count", "INTEGER DEFAULT 0")
        self._add_column_if_missing("papers", "refereed", "INTEGER DEFAULT 0")
        self._add_column_if_missing("tags", "source", "TEXT DEFAULT 'user'")
        self._add_column_if_missing("users", "digest_frequency", "TEXT DEFAULT 'daily'")
        self._add_column_if_missing("users", "unsubscribe_token", "TEXT DEFAULT NULL")
        self._add_column_if_missing("papers", "citations_fetched", "INTEGER DEFAULT 0")
        self._add_column_if_missing("api_tokens", "expires_at", "TEXT")
        self._add_column_if_missing("group_members", "weight", "REAL DEFAULT 1.0")
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS paper_extractions (
                arxiv_id TEXT PRIMARY KEY,
                source_type TEXT NOT NULL DEFAULT 'abstract_only',
                equations_json TEXT NOT NULL DEFAULT '[]',
                figures_json TEXT NOT NULL DEFAULT '[]',
                constraints_json TEXT NOT NULL DEFAULT '[]',
                extracted_at TEXT NOT NULL,
                FOREIGN KEY (arxiv_id) REFERENCES papers(arxiv_id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS journal_club_packs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                group_id INTEGER,
                created_by INTEGER NOT NULL DEFAULT 1,
                title TEXT NOT NULL,
                week_label TEXT NOT NULL,
                paper_ids_json TEXT NOT NULL DEFAULT '[]',
                markdown_content TEXT NOT NULL,
                markdown_filename TEXT,
                pdf_filename TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY (group_id) REFERENCES groups(id) ON DELETE CASCADE,
                FOREIGN KEY (created_by) REFERENCES users(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_jc_packs_group ON journal_club_packs(group_id);
        """)
        self.conn.commit()
        try:
            self.conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_unsubscribe_token ON users(unsubscribe_token)")
            self.conn.commit()
        except sqlite3.OperationalError:
            pass

        # Populate missing tokens
        import uuid
        users = self.conn.execute("SELECT id FROM users WHERE unsubscribe_token IS NULL").fetchall()
        for user in users:
            token = uuid.uuid4().hex
            self.conn.execute("UPDATE users SET unsubscribe_token = ? WHERE id = ?", (token, user["id"]))
        self.conn.commit()

        # Tables that need structural migration (UNIQUE constraint changes)
        self._migrate_reading_list()
        self._migrate_tags()

        # Seed default surveys
        self._seed_surveys()

        # Create events table (Phase 13.3)
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL DEFAULT 1,
                name TEXT NOT NULL,
                date TEXT NOT NULL,
                type TEXT NOT NULL DEFAULT 'conference',
                notes TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
            CREATE INDEX IF NOT EXISTS idx_events_user_id ON events(user_id);
            CREATE INDEX IF NOT EXISTS idx_events_date ON events(date);
        """)
        self.conn.commit()

        # Seed default events
        self._seed_events()


    def _add_column_if_missing(self, table: str, column: str, definition: str) -> None:
        """Add a column to a table if it does not already exist."""
        cols = [row[1] for row in self.conn.execute(f"PRAGMA table_info({table})")]
        if column not in cols:
            try:
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
                self.conn.commit()
            except sqlite3.OperationalError:
                pass

    def _migrate_reading_list(self) -> None:
        """Migrate reading_list from single-user PK schema to multi-user schema."""
        cols = [row[1] for row in self.conn.execute("PRAGMA table_info(reading_list)")]
        if "user_id" in cols:
            return
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS reading_list_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL DEFAULT 1,
                arxiv_id TEXT NOT NULL,
                added_at TEXT NOT NULL,
                read_at TEXT,
                UNIQUE(user_id, arxiv_id)
            );
            INSERT INTO reading_list_new (user_id, arxiv_id, added_at, read_at)
            SELECT 1, arxiv_id, added_at, read_at FROM reading_list;
            DROP TABLE reading_list;
            ALTER TABLE reading_list_new RENAME TO reading_list;
        """)
        self.conn.commit()

    def _migrate_tags(self) -> None:
        """Migrate tags UNIQUE constraint from (arxiv_id, tag) to (user_id, arxiv_id, tag)."""
        cols = [row[1] for row in self.conn.execute("PRAGMA table_info(tags)")]
        if "user_id" in cols:
            return
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS tags_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL DEFAULT 1,
                arxiv_id TEXT NOT NULL,
                tag TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(user_id, arxiv_id, tag)
            );
            INSERT INTO tags_new (user_id, arxiv_id, tag, created_at)
            SELECT 1, arxiv_id, tag, created_at FROM tags;
            DROP TABLE tags;
            ALTER TABLE tags_new RENAME TO tags;
        """)
        self.conn.commit()

    def add_paper(
        self,
        paper: dict,
        embedding: Optional[np.ndarray] = None,
        summary: Optional[str] = None,
    ) -> bool:
        """Add a paper to the database. Returns True if newly inserted."""
        try:
            # Check if paper already exists for cross-listing deduplication
            existing = self.conn.execute(
                "SELECT categories FROM papers WHERE arxiv_id = ?", (paper["arxiv_id"],)
            ).fetchone()
            if existing:
                try:
                    existing_cats = json.loads(existing[0])
                    if not isinstance(existing_cats, list):
                        existing_cats = [existing_cats] if existing_cats else []
                except Exception:
                    existing_cats = []
                new_cats = paper.get("categories", [])
                if not isinstance(new_cats, list):
                    new_cats = [new_cats] if new_cats else []
                merged_cats = list(existing_cats)
                updated = False
                for cat in new_cats:
                    if cat not in merged_cats:
                        merged_cats.append(cat)
                        updated = True
                if updated:
                    self.conn.execute(
                        "UPDATE papers SET categories = ? WHERE arxiv_id = ?",
                        (json.dumps(merged_cats), paper["arxiv_id"]),
                    )
                    self.conn.commit()
                return False

            emb_blob = embedding.tobytes() if embedding is not None else None
            source = paper.get("source", "arxiv")
            citation_count = paper.get("citation_count", 0)
            has_code = paper.get("has_code", 0)
            has_data = paper.get("has_data", 0)
            cursor = self.conn.execute(
                """INSERT OR IGNORE INTO papers
                   (arxiv_id, title, abstract, authors, categories, published, url, pdf_url, fetched_at, embedding, summary, source, citation_count, has_code, has_data)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    paper["arxiv_id"],
                    paper["title"],
                    paper["abstract"],
                    json.dumps(paper["authors"]),
                    json.dumps(paper["categories"]),
                    paper["published"],
                    paper.get("url", ""),
                    paper.get("pdf_url", ""),
                    utcnow().isoformat(),
                    emb_blob,
                    summary,
                    source,
                    citation_count,
                    has_code,
                    has_data,
                ),
            )
            self.conn.commit()
            is_new = cursor.rowcount > 0
            if is_new:
                self.auto_tag_paper_surveys(paper["arxiv_id"], paper["title"], paper["abstract"])
                self.auto_tag_paper_simulations(paper["arxiv_id"], paper["title"], paper["abstract"])
                self.update_weekly_velocity_history()
            return is_new
        except sqlite3.Error as e:
            logger.error(f"Failed to add paper {paper.get('arxiv_id')}: {e}")
            return False

    def add_papers_batch(
        self,
        papers: list[dict],
        embeddings: Optional[list[np.ndarray]] = None,
        summaries: Optional[list[str]] = None,
    ) -> int:
        """Add multiple papers. Returns count of newly inserted papers."""
        now = utcnow().isoformat()
        count = 0
        for i, paper in enumerate(papers):
            emb_blob = (
                embeddings[i].tobytes() if embeddings and i < len(embeddings) else None
            )
            summary = summaries[i] if summaries and i < len(summaries) else None
            source = paper.get("source", "arxiv")
            citation_count = paper.get("citation_count", 0)
            has_code = paper.get("has_code", 0)
            has_data = paper.get("has_data", 0)
            try:
                # Check if paper already exists for cross-listing deduplication
                existing = self.conn.execute(
                    "SELECT categories FROM papers WHERE arxiv_id = ?", (paper["arxiv_id"],)
                ).fetchone()
                if existing:
                    try:
                        existing_cats = json.loads(existing[0])
                        if not isinstance(existing_cats, list):
                            existing_cats = [existing_cats] if existing_cats else []
                    except Exception:
                        existing_cats = []
                    new_cats = paper.get("categories", [])
                    if not isinstance(new_cats, list):
                        new_cats = [new_cats] if new_cats else []
                    merged_cats = list(existing_cats)
                    updated = False
                    for cat in new_cats:
                        if cat not in merged_cats:
                            merged_cats.append(cat)
                            updated = True
                    if updated:
                        self.conn.execute(
                            "UPDATE papers SET categories = ? WHERE arxiv_id = ?",
                            (json.dumps(merged_cats), paper["arxiv_id"]),
                        )
                        # We also auto tag new surveys if the categories changed, just in case
                        self.auto_tag_paper_surveys(paper["arxiv_id"], paper["title"], paper["abstract"])
                        self.auto_tag_paper_simulations(paper["arxiv_id"], paper["title"], paper["abstract"])
                    continue

                cursor = self.conn.execute(
                    """INSERT OR IGNORE INTO papers
                       (arxiv_id, title, abstract, authors, categories, published, url, pdf_url, fetched_at, embedding, summary, source, citation_count, has_code, has_data)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        paper["arxiv_id"],
                        paper["title"],
                        paper["abstract"],
                        json.dumps(paper["authors"]),
                        json.dumps(paper["categories"]),
                        paper["published"],
                        paper.get("url", ""),
                        paper.get("pdf_url", ""),
                        now,
                        emb_blob,
                        summary,
                        source,
                        citation_count,
                        has_code,
                        has_data,
                    ),
                )
                if cursor.rowcount > 0:
                    self.auto_tag_paper_surveys(paper["arxiv_id"], paper["title"], paper["abstract"])
                    self.auto_tag_paper_simulations(paper["arxiv_id"], paper["title"], paper["abstract"])
                    self.auto_tag_paper_authors(paper["arxiv_id"], paper["authors"])
                    count += 1
            except sqlite3.Error as e:
                logger.error(f"Failed to add paper {paper.get('arxiv_id')}: {e}")
        self.conn.commit()
        if count > 0:
            self.update_weekly_velocity_history()
        return count

    def update_embedding(self, arxiv_id: str, embedding: np.ndarray):
        """Update the embedding for an existing paper."""
        self.conn.execute(
            "UPDATE papers SET embedding = ? WHERE arxiv_id = ?",
            (embedding.tobytes(), arxiv_id),
        )
        self.conn.commit()

    def update_summary(self, arxiv_id: str, summary: str):
        """Update the summary for an existing paper.

        'AI Fail' will never overwrite an existing non-empty, non-failed summary.
        """
        if summary == "AI Fail":
            # Only write AI Fail when there is no real summary already stored
            self.conn.execute(
                """
                UPDATE papers SET summary = ?
                WHERE arxiv_id = ?
                  AND (summary IS NULL OR summary = '' OR summary = 'AI Fail')
                """,
                (summary, arxiv_id),
            )
        else:
            self.conn.execute(
                "UPDATE papers SET summary = ? WHERE arxiv_id = ?",
                (summary, arxiv_id),
            )
        self.conn.commit()

    def get_paper(self, arxiv_id: str) -> Optional[dict]:
        """Get a single paper by arXiv ID."""
        row = self.conn.execute(
            "SELECT * FROM papers WHERE arxiv_id = ?", (arxiv_id,)
        ).fetchone()
        return self._row_to_dict(row) if row else None

    def get_papers(
        self,
        limit: int = 100,
        offset: int = 0,
        unrated_only: bool = False,
        rated_only: bool = False,
        user_id: Optional[int] = None,
    ) -> list[dict]:
        """Get papers with optional filtering."""
        if unrated_only:
            if user_id is not None:
                query = """
                    SELECT p.* FROM papers p
                    LEFT JOIN ratings r ON p.arxiv_id = r.arxiv_id AND r.user_id = ?
                    WHERE r.id IS NULL
                    ORDER BY p.published DESC
                    LIMIT ? OFFSET ?
                """
                rows = self.conn.execute(query, (user_id, limit, offset)).fetchall()
            else:
                query = """
                    SELECT p.* FROM papers p
                    LEFT JOIN ratings r ON p.arxiv_id = r.arxiv_id
                    WHERE r.id IS NULL
                    ORDER BY p.published DESC
                    LIMIT ? OFFSET ?
                """
                rows = self.conn.execute(query, (limit, offset)).fetchall()
        elif rated_only:
            if user_id is not None:
                query = """
                    SELECT DISTINCT p.* FROM papers p
                    INNER JOIN ratings r ON p.arxiv_id = r.arxiv_id AND r.user_id = ?
                    ORDER BY p.published DESC
                    LIMIT ? OFFSET ?
                """
                rows = self.conn.execute(query, (user_id, limit, offset)).fetchall()
            else:
                query = """
                    SELECT DISTINCT p.* FROM papers p
                    INNER JOIN ratings r ON p.arxiv_id = r.arxiv_id
                    ORDER BY p.published DESC
                    LIMIT ? OFFSET ?
                """
                rows = self.conn.execute(query, (limit, offset)).fetchall()
        else:
            query = "SELECT * FROM papers ORDER BY published DESC LIMIT ? OFFSET ?"
            rows = self.conn.execute(query, (limit, offset)).fetchall()

        return [self._row_to_dict(row) for row in rows]

    def enrich_papers_batch(self, papers: list[dict], user_id: int = 1) -> list[dict]:
        """Enrich a batch of papers with user-specific ratings, tags, collections, and reading list status.

        Performs batch lookups in O(1) database queries instead of O(N) queries per paper.
        """
        if not papers:
            return []

        arxiv_ids = [p["arxiv_id"] for p in papers if p.get("arxiv_id")]
        if not arxiv_ids:
            return papers

        placeholders = ",".join("?" for _ in arxiv_ids)

        # 1. Latest ratings
        ratings_map: dict[str, int] = {}
        try:
            query_ratings = f"""
                SELECT r.arxiv_id, r.rating
                FROM ratings r
                INNER JOIN (
                    SELECT arxiv_id, MAX(rated_at) as max_rated
                    FROM ratings
                    WHERE user_id = ? AND arxiv_id IN ({placeholders})
                    GROUP BY arxiv_id
                ) latest ON r.arxiv_id = latest.arxiv_id AND r.rated_at = latest.max_rated AND r.user_id = ?
            """
            rows = self.conn.execute(query_ratings, [user_id, *arxiv_ids, user_id]).fetchall()
            for row in rows:
                ratings_map[row["arxiv_id"]] = row["rating"]
        except Exception as e:
            logger.warning(f"Failed to batch fetch ratings: {e}")

        # 2. Tags
        tags_map: dict[str, list[str]] = {aid: [] for aid in arxiv_ids}
        try:
            query_tags = f"""
                SELECT arxiv_id, tag
                FROM tags
                WHERE ((user_id = ?) OR (user_id = 1 AND source != 'user')) AND arxiv_id IN ({placeholders})
                ORDER BY tag ASC
            """
            rows = self.conn.execute(query_tags, [user_id, *arxiv_ids]).fetchall()
            for row in rows:
                if row["tag"] not in tags_map[row["arxiv_id"]]:
                    tags_map[row["arxiv_id"]].append(row["tag"])
        except Exception as e:
            logger.warning(f"Failed to batch fetch tags: {e}")

        # 3. Collections
        collections_map: dict[str, list[dict]] = {aid: [] for aid in arxiv_ids}
        try:
            query_cols = f"""
                SELECT cp.arxiv_id, c.id, c.name, c.description, c.user_id, c.is_public, c.slug, c.created_at
                FROM collections c
                INNER JOIN collection_papers cp ON c.id = cp.collection_id
                WHERE c.user_id = ? AND cp.arxiv_id IN ({placeholders})
                ORDER BY c.name ASC
            """
            rows = self.conn.execute(query_cols, [user_id, *arxiv_ids]).fetchall()
            for row in rows:
                collections_map[row["arxiv_id"]].append(dict(row))
        except Exception as e:
            logger.warning(f"Failed to batch fetch collections: {e}")

        # 4. Reading list
        reading_list_set: set[str] = set()
        try:
            query_rl = f"""
                SELECT arxiv_id
                FROM reading_list
                WHERE user_id = ? AND arxiv_id IN ({placeholders})
            """
            rows = self.conn.execute(query_rl, [user_id, *arxiv_ids]).fetchall()
            reading_list_set = {row["arxiv_id"] for row in rows}
        except Exception as e:
            logger.warning(f"Failed to batch fetch reading list: {e}")

        enriched = []
        for p in papers:
            aid = p.get("arxiv_id", "")
            item = dict(p)
            if "rating" not in item:
                item["rating"] = ratings_map.get(aid)
            item["tags"] = tags_map.get(aid, [])
            item["collections"] = collections_map.get(aid, [])
            item["in_reading_list"] = aid in reading_list_set
            enriched.append(item)

        return enriched

    def get_papers_needing_summary(
        self, limit: int = 100, include_failed: bool = True
    ) -> list[dict]:
        """Get papers whose summaries should be generated or retried."""
        if include_failed:
            query = """
                SELECT * FROM papers
                WHERE summary IS NULL OR summary = '' OR summary = 'AI Fail'
                ORDER BY published DESC
                LIMIT ?
            """
        else:
            query = """
                SELECT * FROM papers
                WHERE summary IS NULL OR summary = ''
                ORDER BY published DESC
                LIMIT ?
            """

        rows = self.conn.execute(query, (limit,)).fetchall()
        return [self._row_to_dict(row) for row in rows]

    def get_papers_with_embeddings(
        self, arxiv_ids: Optional[list[str]] = None
    ) -> list[tuple[dict, np.ndarray]]:
        """Get papers that have embeddings, optionally filtered by IDs."""
        if arxiv_ids:
            placeholders = ",".join("?" * len(arxiv_ids))
            rows = self.conn.execute(
                f"SELECT * FROM papers WHERE embedding IS NOT NULL AND arxiv_id IN ({placeholders})",
                arxiv_ids,
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM papers WHERE embedding IS NOT NULL"
            ).fetchall()

        results = []
        for row in rows:
            paper = self._row_to_dict(row)
            embedding = np.frombuffer(row["embedding"], dtype=np.float32)
            results.append((paper, embedding))
        return results

    def get_embedding(self, arxiv_id: str) -> Optional[np.ndarray]:
        """Return the float32 embedding vector for a single paper, or None."""
        row = self.conn.execute(
            "SELECT embedding FROM papers WHERE arxiv_id = ? AND embedding IS NOT NULL",
            (arxiv_id,),
        ).fetchone()
        if not row or row["embedding"] is None:
            return None
        return np.frombuffer(row["embedding"], dtype=np.float32)

    def rate_paper(self, arxiv_id: str, rating: int, user_id: int = 1) -> bool:
        """Rate a paper: 1-5 for stars, -1 for skip.

        Multiple ratings for the same paper are allowed (tracks history),
        but only the latest is used for training.
        """
        if rating not in (-1, 0, 1, 2, 3, 4, 5):
            raise ValueError("Rating must be -1 (skip) or 1-5 (stars)")

        try:
            self.conn.execute(
                "INSERT INTO ratings (user_id, arxiv_id, rating, rated_at) VALUES (?, ?, ?, ?)",
                (user_id, arxiv_id, rating, utcnow().isoformat()),
            )
            self.conn.commit()
            return True
        except sqlite3.Error as e:
            logger.error(f"Failed to rate paper {arxiv_id}: {e}")
            return False

    def get_latest_rating(self, arxiv_id: str, user_id: int = 1) -> Optional[int]:
        """Get the most recent rating for a paper by the given user."""
        row = self.conn.execute(
            "SELECT rating FROM ratings WHERE arxiv_id = ? AND user_id = ? ORDER BY rated_at DESC LIMIT 1",
            (arxiv_id, user_id),
        ).fetchone()
        return row["rating"] if row else None

    def get_rated_papers(self, user_id: int = 1) -> list[tuple[dict, np.ndarray, int]]:
        """Get all rated papers for a user with their embeddings and latest ratings.

        Returns list of (paper_dict, embedding, rating) tuples.
        Only includes papers that have embeddings.
        """
        rows = self.conn.execute("""
            SELECT p.*, r.rating
            FROM papers p
            INNER JOIN (
                SELECT arxiv_id, rating, MAX(rated_at) as max_rated
                FROM ratings
                WHERE user_id = ?
                GROUP BY arxiv_id
            ) r ON p.arxiv_id = r.arxiv_id
            WHERE p.embedding IS NOT NULL
        """, (user_id,)).fetchall()

        results = []
        for row in rows:
            paper = self._row_to_dict(row)
            embedding = np.frombuffer(row["embedding"], dtype=np.float32)
            rating = row["rating"]
            results.append((paper, embedding, rating))
        return results

    def get_weighted_training_data(
        self, user_id: int = 1, include_skips: bool = True, skip_weight: float = 0.25
    ) -> tuple[list[np.ndarray], list[float], list[float]]:
        """Get training data including sample weights for calibrated negative weighting.

        Skips (rating == -1) receive label 0.0 with gentle weight (default 0.25),
        while downvotes and upvotes receive full weight 1.0.
        """
        rated = self.get_rated_papers(user_id=user_id)
        if not rated:
            return [], [], []

        embeddings = []
        labels = []
        weights = []
        for _, emb, rating in rated:
            if rating == -1:
                if not include_skips:
                    continue
                label = 0.0
                w = skip_weight
            elif rating == 0:
                label = 0.0
                w = 1.0
            elif rating == 1:
                label = 1.0
                w = 1.0
            else:
                label = (rating - 1) / 4.0
                w = 1.0

            embeddings.append(emb)
            labels.append(label)
            weights.append(w)

        return embeddings, labels, weights

    def get_training_data(self, user_id: int = 1) -> tuple[list[np.ndarray], list[float]]:
        """Get all training data (embeddings and labels) for model retraining."""
        embeddings, labels, _ = self.get_weighted_training_data(user_id=user_id, include_skips=False)
        return embeddings, labels

    def get_stats(self, user_id: int = 1) -> dict:
        """Get database statistics for a user."""
        total_papers = self.conn.execute("SELECT COUNT(*) FROM papers").fetchone()[0]
        total_rated = self.conn.execute(
            "SELECT COUNT(DISTINCT arxiv_id) FROM ratings WHERE user_id = ?", (user_id,)
        ).fetchone()[0]
        thumbs_up = self.conn.execute("""
            SELECT COUNT(DISTINCT arxiv_id) FROM (
                SELECT arxiv_id, rating FROM ratings
                WHERE user_id = ?
                GROUP BY arxiv_id HAVING MAX(rated_at)
            ) WHERE rating >= 4 OR rating = 1
        """, (user_id,)).fetchone()[0]
        thumbs_down = self.conn.execute("""
            SELECT COUNT(DISTINCT arxiv_id) FROM (
                SELECT arxiv_id, rating FROM ratings
                WHERE user_id = ?
                GROUP BY arxiv_id HAVING MAX(rated_at)
            ) WHERE (rating <= 2 AND rating != -1) OR rating = 0
        """, (user_id,)).fetchone()[0]
        with_embeddings = self.conn.execute(
            "SELECT COUNT(*) FROM papers WHERE embedding IS NOT NULL"
        ).fetchone()[0]
        with_summaries = self.conn.execute(
            "SELECT COUNT(*) FROM papers WHERE summary IS NOT NULL AND summary != 'AI Fail'"
        ).fetchone()[0]

        return {
            "total_papers": total_papers,
            "total_rated": total_rated,
            "thumbs_up": thumbs_up,
            "thumbs_down": thumbs_down,
            "with_embeddings": with_embeddings,
            "with_summaries": with_summaries,
        }

    def log_fetch(self, num_papers: int, categories: list[str]):
        """Log a fetch operation."""
        self.conn.execute(
            "INSERT INTO fetch_log (fetched_at, num_papers, categories) VALUES (?, ?, ?)",
            (utcnow().isoformat(), num_papers, json.dumps(categories)),
        )
        self.conn.commit()

    def create_task_entry(self, task_id: str, task_type: str, status: str = "PENDING") -> bool:
        """Create a new task entry in the task_history table."""
        now = utcnow().isoformat()
        try:
            self.conn.execute(
                """INSERT OR REPLACE INTO task_history
                   (task_id, task_type, status, progress, total, created_at, updated_at)
                   VALUES (?, ?, ?, 0, 0, ?, ?)""",
                (task_id, task_type, status, now, now),
            )
            self.conn.commit()
            return True
        except sqlite3.Error as e:
            logger.error(f"Failed to create task entry {task_id}: {e}")
            return False

    def update_task_progress(self, task_id: str, progress: int, total: int, status: Optional[str] = None) -> bool:
        """Update progress and status of a background task."""
        now = utcnow().isoformat()
        try:
            if status:
                self.conn.execute(
                    """UPDATE task_history
                       SET progress = ?, total = ?, status = ?, updated_at = ?
                       WHERE task_id = ?""",
                    (progress, total, status, now, task_id),
                )
            else:
                self.conn.execute(
                    """UPDATE task_history
                       SET progress = ?, total = ?, updated_at = ?
                       WHERE task_id = ?""",
                    (progress, total, now, task_id),
                )
            self.conn.commit()
            return True
        except sqlite3.Error as e:
            logger.error(f"Failed to update task progress {task_id}: {e}")
            return False

    def complete_task(
        self,
        task_id: str,
        status: str = "SUCCESS",
        result: Optional[dict | str] = None,
        error: Optional[str] = None,
    ) -> bool:
        """Mark task as complete with optional result or error."""
        now = utcnow().isoformat()
        res_str = json.dumps(result) if isinstance(result, (dict, list)) else result
        try:
            self.conn.execute(
                """UPDATE task_history
                   SET status = ?, result = ?, error = ?, updated_at = ?, progress = total
                   WHERE task_id = ?""",
                (status, res_str, error, now, task_id),
            )
            self.conn.commit()
            return True
        except sqlite3.Error as e:
            logger.error(f"Failed to complete task {task_id}: {e}")
            return False

    def get_task_status(self, task_id: str) -> Optional[dict]:
        """Get the status of a background task."""
        row = self.conn.execute(
            "SELECT * FROM task_history WHERE task_id = ?", (task_id,)
        ).fetchone()
        if not row:
            return None
        res = dict(row)
        if res.get("result"):
            try:
                res["result"] = json.loads(res["result"])
            except json.JSONDecodeError:
                pass
        return res

    def _row_to_dict(self, row: sqlite3.Row) -> dict:
        """Convert a database row to a paper dict."""
        d = dict(row)
        d["authors"] = json.loads(d["authors"])
        d["categories"] = json.loads(d["categories"])
        # Don't include raw embedding blob in dict
        d.pop("embedding", None)
        return d

    def add_citations_batch(self, links: list[tuple[str, str]]) -> None:
        """Add citation links in batch (citing_arxiv_id, cited_arxiv_id)."""
        self.conn.executemany(
            "INSERT OR IGNORE INTO citations (citing_arxiv_id, cited_arxiv_id) VALUES (?, ?)",
            links,
        )
        self.conn.commit()

    def get_papers_citing(self, arxiv_id: str) -> list[dict]:
        """Get papers in the database that cite the given paper."""
        rows = self.conn.execute(
            """
            SELECT p.* FROM papers p
            JOIN citations c ON p.arxiv_id = c.citing_arxiv_id
            WHERE c.cited_arxiv_id = ?
            ORDER BY p.published DESC
            """,
            (arxiv_id,),
        ).fetchall()
        return [self._row_to_dict(row) for row in rows]

    def get_papers_cited_by(self, arxiv_id: str) -> list[dict]:
        """Get papers in the database that are cited by the given paper."""
        rows = self.conn.execute(
            """
            SELECT p.* FROM papers p
            JOIN citations c ON p.arxiv_id = c.cited_arxiv_id
            WHERE c.citing_arxiv_id = ?
            ORDER BY p.published DESC
            """,
            (arxiv_id,),
        ).fetchall()
        return [self._row_to_dict(row) for row in rows]

    def mark_citations_fetched(self, arxiv_id: str, fetched: bool = True) -> None:
        """Mark a paper's citations as fetched/processed."""
        val = 1 if fetched else 0
        self.conn.execute(
            "UPDATE papers SET citations_fetched = ? WHERE arxiv_id = ?",
            (val, arxiv_id),
        )
        self.conn.commit()

    def get_liked_citations_counts(self, liked_arxiv_ids: list[str]) -> dict[str, int]:
        """Return a mapping of arxiv_id to the number of liked papers that cite it."""
        if not liked_arxiv_ids:
            return {}
        placeholders = ",".join("?" for _ in liked_arxiv_ids)
        rows = self.conn.execute(
            f"""
            SELECT cited_arxiv_id, COUNT(*) as cnt
            FROM citations
            WHERE citing_arxiv_id IN ({placeholders})
            GROUP BY cited_arxiv_id
            """,
            liked_arxiv_ids,
        ).fetchall()
        return {row["cited_arxiv_id"]: row["cnt"] for row in rows}

    def get_liked_references_counts(self, liked_arxiv_ids: list[str]) -> dict[str, int]:
        """Return a mapping of arxiv_id to the number of liked papers that it cites."""
        if not liked_arxiv_ids:
            return {}
        placeholders = ",".join("?" for _ in liked_arxiv_ids)
        rows = self.conn.execute(
            f"""
            SELECT citing_arxiv_id, COUNT(*) as cnt
            FROM citations
            WHERE cited_arxiv_id IN ({placeholders})
            GROUP BY citing_arxiv_id
            """,
            liked_arxiv_ids,
        ).fetchall()
        return {row["citing_arxiv_id"]: row["cnt"] for row in rows}

    def search_papers(
        self,
        query: str,
        category: Optional[str] = None,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        has_code: Optional[int] = None,
        has_data: Optional[int] = None,
        limit: int = 50,
    ) -> list[dict]:
        """Search papers using SQLite FTS5."""
        import re
        words = re.findall(r'\w+', query)
        if not words:
            return []

        fts_query = ' AND '.join(f'"{w}"' for w in words)

        where_clauses = ["papers_fts MATCH ?"]
        params: list[str | int] = [fts_query]

        if category:
            where_clauses.append("p.categories LIKE ?")
            params.append(f'%"{category}"%')

        if date_from:
            where_clauses.append("p.published >= ?")
            params.append(date_from)

        if date_to:
            if len(date_to) == 10:
                where_clauses.append("p.published <= ?")
                params.append(f"{date_to}T23:59:59")
            else:
                where_clauses.append("p.published <= ?")
                params.append(date_to)

        if has_code is not None:
            where_clauses.append("p.has_code = ?")
            params.append(has_code)

        if has_data is not None:
            where_clauses.append("p.has_data = ?")
            params.append(has_data)

        where_clause = " AND ".join(where_clauses)

        sql = f"""
            SELECT
                p.arxiv_id,
                highlight(papers_fts, 1, '<mark>', '</mark>') as title,
                highlight(papers_fts, 2, '<mark>', '</mark>') as abstract,
                p.authors,
                p.categories,
                p.published,
                p.url,
                p.pdf_url,
                p.fetched_at,
                p.summary,
                p.citation_count,
                p.has_code,
                p.has_data
            FROM papers_fts
            JOIN papers p ON p.arxiv_id = papers_fts.arxiv_id
            WHERE {where_clause}
            ORDER BY rank
            LIMIT ?
        """
        params.append(limit)

        try:
            rows = self.conn.execute(sql, params).fetchall()
            return [self._row_to_dict(row) for row in rows]
        except sqlite3.Error as e:
            logger.error(f"FTS search failed for query '{query}': {e}")
            return []

    def get_ratings_history(self, arxiv_id: str, user_id: int = 1) -> list[dict]:
        """Get the rating history for a paper for a user, ordered from newest to oldest."""
        rows = self.conn.execute(
            "SELECT rating, rated_at FROM ratings WHERE arxiv_id = ? AND user_id = ? ORDER BY rated_at DESC",
            (arxiv_id, user_id),
        ).fetchall()
        return [dict(row) for row in rows]

    def get_papers_by_authors(
        self, authors: list[str], exclude_arxiv_id: str, limit: int = 5
    ) -> list[dict]:
        """Get other papers written by any of the specified authors."""
        if not authors:
            return []

        where_clauses = []
        params: list[str | int] = []
        for author in authors:
            where_clauses.append("authors LIKE ?")
            params.append(f'%"{author}"%')

        where_clause = " OR ".join(where_clauses)
        sql = f"""
            SELECT * FROM papers
            WHERE ({where_clause}) AND arxiv_id != ?
            ORDER BY published DESC
            LIMIT ?
        """
        params.append(exclude_arxiv_id)
        params.append(limit)

        try:
            rows = self.conn.execute(sql, params).fetchall()
            return [self._row_to_dict(row) for row in rows]
        except sqlite3.Error as e:
            logger.error(f"Failed to get papers by authors: {e}")
            return []

    def add_tag(self, arxiv_id: str, tag: str, user_id: int = 1, source: str = "user") -> bool:
        """Add a tag to a paper for a user. Returns True if added."""
        clean_tag = tag.strip().lower()
        if not clean_tag:
            return False
        try:
            self.conn.execute(
                "INSERT OR IGNORE INTO tags (user_id, arxiv_id, tag, source, created_at) VALUES (?, ?, ?, ?, ?)",
                (user_id, arxiv_id, clean_tag, source, utcnow().isoformat()),
            )
            self.conn.commit()
            return True
        except sqlite3.Error as e:
            logger.error(f"Failed to add tag {tag} to paper {arxiv_id}: {e}")
            return False

    def remove_tag(self, arxiv_id: str, tag: str, user_id: int = 1) -> bool:
        """Remove a user's tag from a paper. Returns True if deleted."""
        clean_tag = tag.strip().lower()
        try:
            cursor = self.conn.execute(
                "DELETE FROM tags WHERE user_id = ? AND arxiv_id = ? AND tag = ?",
                (user_id, arxiv_id, clean_tag),
            )
            self.conn.commit()
            return cursor.rowcount > 0
        except sqlite3.Error as e:
            logger.error(f"Failed to remove tag {tag} from paper {arxiv_id}: {e}")
            return False

    def get_paper_tags(self, arxiv_id: str, user_id: int = 1) -> list[str]:
        """Get all tags a user has applied to a specific paper."""
        rows = self.conn.execute(
            """
            SELECT DISTINCT tag FROM tags 
            WHERE ((user_id = ?) OR (user_id = 1 AND source != 'user')) AND arxiv_id = ? 
            ORDER BY tag ASC
            """,
            (user_id, arxiv_id),
        ).fetchall()
        return [row["tag"] for row in rows]

    def get_all_tags(self, user_id: int = 1) -> list[str]:
        """Get all unique tags created by a user."""
        rows = self.conn.execute(
            """
            SELECT DISTINCT tag FROM tags 
            WHERE user_id = ? OR (user_id = 1 AND source != 'user')
            ORDER BY tag ASC
            """,
            (user_id,),
        ).fetchall()
        return [row["tag"] for row in rows]

    def get_papers_by_tag(
        self, tag: str, user_id: int = 1, limit: int = 100, offset: int = 0
    ) -> list[dict]:
        """Get all papers with a specific tag for a user."""
        rows = self.conn.execute(
            """
            SELECT p.* FROM papers p
            INNER JOIN tags t ON p.arxiv_id = t.arxiv_id
            WHERE t.tag = ? AND (t.user_id = ? OR (t.user_id = 1 AND t.source != 'user'))
            ORDER BY p.published DESC
            LIMIT ? OFFSET ?
            """,
            (tag.strip().lower(), user_id, limit, offset),
        ).fetchall()
        return [self._row_to_dict(row) for row in rows]

    def create_collection(
        self,
        name: str,
        description: Optional[str] = None,
        user_id: int = 1,
        is_public: bool = False,
        slug: Optional[str] = None,
    ) -> Optional[int]:
        """Create a collection for a user. Returns the collection ID if successful."""
        import re
        clean_name = name.strip()
        if not clean_name:
            return None
        if slug is None and is_public:
            slug = re.sub(r"[^a-z0-9]+", "-", clean_name.lower()).strip("-")
        try:
            cursor = self.conn.execute(
                "INSERT INTO collections (user_id, name, description, is_public, slug, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (user_id, clean_name, description, int(is_public), slug, utcnow().isoformat()),
            )
            self.conn.commit()
            return cursor.lastrowid
        except sqlite3.Error as e:
            logger.error(f"Failed to create collection {name}: {e}")
            return None

    def delete_collection(self, collection_id: int, user_id: int = 1) -> bool:
        """Delete a user's collection. Returns True if deleted."""
        try:
            cursor = self.conn.execute(
                "DELETE FROM collections WHERE id = ? AND user_id = ?",
                (collection_id, user_id),
            )
            self.conn.commit()
            return cursor.rowcount > 0
        except sqlite3.Error as e:
            logger.error(f"Failed to delete collection {collection_id}: {e}")
            return False

    def add_paper_to_collection(self, collection_id: int, arxiv_id: str, user_id: int = 1) -> bool:
        """Add a paper to a collection (ownership verified). Returns True if added."""
        # Verify the collection belongs to this user
        row = self.conn.execute(
            "SELECT id FROM collections WHERE id = ? AND user_id = ?",
            (collection_id, user_id),
        ).fetchone()
        if not row:
            return False
        try:
            self.conn.execute(
                "INSERT OR IGNORE INTO collection_papers (collection_id, arxiv_id, added_at) VALUES (?, ?, ?)",
                (collection_id, arxiv_id, utcnow().isoformat()),
            )
            self.conn.commit()
            return True
        except sqlite3.Error as e:
            logger.error(f"Failed to add paper {arxiv_id} to collection {collection_id}: {e}")
            return False

    def remove_paper_from_collection(self, collection_id: int, arxiv_id: str, user_id: int = 1) -> bool:
        """Remove a paper from a collection (ownership verified). Returns True if removed."""
        row = self.conn.execute(
            "SELECT id FROM collections WHERE id = ? AND user_id = ?",
            (collection_id, user_id),
        ).fetchone()
        if not row:
            return False
        try:
            cursor = self.conn.execute(
                "DELETE FROM collection_papers WHERE collection_id = ? AND arxiv_id = ?",
                (collection_id, arxiv_id),
            )
            self.conn.commit()
            return cursor.rowcount > 0
        except sqlite3.Error as e:
            logger.error(f"Failed to remove paper {arxiv_id} from collection {collection_id}: {e}")
            return False

    def get_collections(self, user_id: int = 1) -> list[dict]:
        """Get all collections for a user, including paper counts."""
        rows = self.conn.execute(
            """
            SELECT c.*, COUNT(cp.arxiv_id) as paper_count
            FROM collections c
            LEFT JOIN collection_papers cp ON c.id = cp.collection_id
            WHERE c.user_id = ?
            GROUP BY c.id
            ORDER BY c.name ASC
            """,
            (user_id,),
        ).fetchall()
        return [dict(row) for row in rows]

    def get_public_collections(self) -> list[dict]:
        """Get all public collections with paper counts."""
        rows = self.conn.execute(
            """
            SELECT c.*, COUNT(cp.arxiv_id) as paper_count, u.email as owner_email
            FROM collections c
            LEFT JOIN collection_papers cp ON c.id = cp.collection_id
            JOIN users u ON c.user_id = u.id
            WHERE c.is_public = 1
            GROUP BY c.id
            ORDER BY c.name ASC
            """
        ).fetchall()
        return [dict(row) for row in rows]

    def get_collection_by_slug(self, slug: str) -> Optional[dict]:
        """Get a public collection by its slug."""
        row = self.conn.execute(
            "SELECT * FROM collections WHERE slug = ? AND is_public = 1",
            (slug,),
        ).fetchone()
        return dict(row) if row else None

    def fork_collection(self, collection_id: int, user_id: int, new_name: Optional[str] = None) -> Optional[int]:
        """Copy a public collection into the user's own library."""
        src = self.conn.execute(
            "SELECT * FROM collections WHERE id = ? AND is_public = 1",
            (collection_id,),
        ).fetchone()
        if not src:
            return None
        name = new_name or f"Fork of {src['name']}"
        new_id = self.create_collection(name, user_id=user_id, description=src["description"])
        if new_id is None:
            return None
        papers = self.conn.execute(
            "SELECT arxiv_id, added_at FROM collection_papers WHERE collection_id = ?",
            (collection_id,),
        ).fetchall()
        for p in papers:
            self.conn.execute(
                "INSERT OR IGNORE INTO collection_papers (collection_id, arxiv_id, added_at) VALUES (?, ?, ?)",
                (new_id, p["arxiv_id"], p["added_at"]),
            )
        self.conn.commit()
        return new_id

    def update_collection(
        self,
        collection_id: int,
        user_id: int = 1,
        is_public: Optional[bool] = None,
        slug: Optional[str] = None,
        description: Optional[str] = None,
    ) -> bool:
        """Update collection metadata. Returns True if updated."""
        row = self.conn.execute(
            "SELECT * FROM collections WHERE id = ? AND user_id = ?",
            (collection_id, user_id),
        ).fetchone()
        if not row:
            return False
        updates: list[str] = []
        params: list = []
        if is_public is not None:
            updates.append("is_public = ?")
            params.append(int(is_public))
            if is_public and not row["slug"] and slug is None:
                import re
                auto_slug = re.sub(r"[^a-z0-9]+", "-", row["name"].lower()).strip("-")
                updates.append("slug = ?")
                params.append(auto_slug)
        if slug is not None:
            updates.append("slug = ?")
            params.append(slug)
        if description is not None:
            updates.append("description = ?")
            params.append(description)
        if not updates:
            return True
        params.append(collection_id)
        try:
            self.conn.execute(
                f"UPDATE collections SET {', '.join(updates)} WHERE id = ?",
                params,
            )
            self.conn.commit()
            return True
        except sqlite3.Error as e:
            logger.error(f"Failed to update collection {collection_id}: {e}")
            return False

    def get_collection(self, collection_id: int, user_id: Optional[int] = None) -> Optional[dict]:
        """Get metadata for a single collection.

        When ``user_id`` is given the collection is only returned if that user
        owns it. Callers serving public share links pass ``None`` and check
        ``is_public`` themselves.
        """
        if user_id is None:
            row = self.conn.execute(
                "SELECT * FROM collections WHERE id = ?", (collection_id,)
            ).fetchone()
        else:
            row = self.conn.execute(
                "SELECT * FROM collections WHERE id = ? AND user_id = ?",
                (collection_id, user_id),
            ).fetchone()
        return dict(row) if row else None

    def add_note(self, arxiv_id: str, content: str, user_id: int = 1, client_mutation_id: str | None = None) -> Optional[int]:
        """Add a note to a paper for a user. Returns the note ID."""
        now = utcnow().isoformat()
        try:
            cursor = self.conn.execute(
                "INSERT INTO notes (user_id, arxiv_id, content, created_at, updated_at, client_mutation_id) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(user_id, client_mutation_id) DO NOTHING",
                (user_id, arxiv_id, content, now, now, client_mutation_id),
            )
            self.conn.commit()
            if cursor.rowcount == 0 and client_mutation_id:
                row = self.conn.execute(
                    "SELECT id, arxiv_id, content FROM notes WHERE user_id = ? AND client_mutation_id = ?",
                    (user_id, client_mutation_id),
                ).fetchone()
                if row and row["arxiv_id"] == arxiv_id and row["content"] == content:
                    return row["id"]
                raise ValueError("client_mutation_id was already used for a different note")
            return cursor.lastrowid
        except sqlite3.Error as e:
            logger.error(f"Failed to add note to paper {arxiv_id}: {e}")
            return None

    def update_note(self, note_id: int, content: str, user_id: int = 1) -> bool:
        """Update a user's note. Returns True if updated."""
        now = utcnow().isoformat()
        try:
            cursor = self.conn.execute(
                "UPDATE notes SET content = ?, updated_at = ? WHERE id = ? AND user_id = ?",
                (content, now, note_id, user_id),
            )
            self.conn.commit()
            return cursor.rowcount > 0
        except sqlite3.Error as e:
            logger.error(f"Failed to update note {note_id}: {e}")
            return False

    def delete_note(self, note_id: int, user_id: int = 1) -> bool:
        """Delete a user's note. Returns True if deleted."""
        try:
            cursor = self.conn.execute(
                "DELETE FROM notes WHERE id = ? AND user_id = ?", (note_id, user_id)
            )
            self.conn.commit()
            return cursor.rowcount > 0
        except sqlite3.Error as e:
            logger.error(f"Failed to delete note {note_id}: {e}")
            return False

    def get_paper_notes(self, arxiv_id: str, user_id: int = 1) -> list[dict]:
        """Get all notes a user has written for a specific paper."""
        rows = self.conn.execute(
            "SELECT * FROM notes WHERE user_id = ? AND arxiv_id = ? ORDER BY created_at DESC",
            (user_id, arxiv_id),
        ).fetchall()
        return [dict(row) for row in rows]

    def get_all_notes(self, user_id: int = 1) -> list[dict]:
        """Return all notes with associated paper metadata, ordered by most recently updated."""
        rows = self.conn.execute(
            """
            SELECT n.id, n.arxiv_id, n.content, n.created_at, n.updated_at,
                   p.title, p.authors, p.published, p.categories
            FROM notes n
            JOIN papers p ON n.arxiv_id = p.arxiv_id
            WHERE n.user_id = ?
            ORDER BY n.updated_at DESC
            """,
            (user_id,),
        ).fetchall()
        result = []
        for row in rows:
            d = dict(row)
            if d.get("authors"):
                try:
                    d["authors"] = json.loads(d["authors"])
                except Exception:
                    d["authors"] = [d["authors"]] if isinstance(d["authors"], str) else []
            if d.get("categories"):
                try:
                    d["categories"] = json.loads(d["categories"])
                except Exception:
                    d["categories"] = [d["categories"]] if isinstance(d["categories"], str) else []
            result.append(d)
        return result

    def get_notes_for_collection(self, collection_id: int, user_id: int = 1) -> list[dict]:
        """Return all notes for papers in a collection, with paper metadata."""
        rows = self.conn.execute(
            """
            SELECT n.id, n.arxiv_id, n.content, n.created_at, n.updated_at,
                   p.title, p.authors, p.published, p.categories
            FROM notes n
            JOIN papers p ON n.arxiv_id = p.arxiv_id
            JOIN collection_papers cp ON cp.arxiv_id = n.arxiv_id
            WHERE n.user_id = ? AND cp.collection_id = ?
            ORDER BY p.published DESC, n.updated_at DESC
            """,
            (user_id, collection_id),
        ).fetchall()
        result = []
        for row in rows:
            d = dict(row)
            if d.get("authors"):
                try:
                    d["authors"] = json.loads(d["authors"])
                except Exception:
                    d["authors"] = [d["authors"]] if isinstance(d["authors"], str) else []
            if d.get("categories"):
                try:
                    d["categories"] = json.loads(d["categories"])
                except Exception:
                    d["categories"] = [d["categories"]] if isinstance(d["categories"], str) else []
            result.append(d)
        return result

    def add_to_reading_list(self, arxiv_id: str, user_id: int = 1) -> bool:
        """Add a paper to a user's reading list."""
        try:
            self.conn.execute(
                "INSERT OR IGNORE INTO reading_list (user_id, arxiv_id, added_at) VALUES (?, ?, ?)",
                (user_id, arxiv_id, utcnow().isoformat()),
            )
            self.conn.commit()
            return True
        except sqlite3.Error as e:
            logger.error(f"Failed to add paper {arxiv_id} to reading list: {e}")
            return False

    def remove_from_reading_list(self, arxiv_id: str, user_id: int = 1) -> bool:
        """Remove a paper from a user's reading list."""
        try:
            self.conn.execute(
                "DELETE FROM reading_list WHERE user_id = ? AND arxiv_id = ?",
                (user_id, arxiv_id),
            )
            self.conn.commit()
            return True
        except sqlite3.Error as e:
            logger.error(f"Failed to remove paper {arxiv_id} from reading list: {e}")
            return False

    def mark_as_read(self, arxiv_id: str, user_id: int = 1) -> bool:
        """Mark a paper in a user's reading list as read."""
        try:
            cursor = self.conn.execute(
                "UPDATE reading_list SET read_at = ? WHERE user_id = ? AND arxiv_id = ?",
                (utcnow().isoformat(), user_id, arxiv_id),
            )
            self.conn.commit()
            return cursor.rowcount > 0
        except sqlite3.Error as e:
            logger.error(f"Failed to mark paper {arxiv_id} as read: {e}")
            return False

    def get_reading_list(
        self, user_id: int = 1, only_unread: bool = False, only_read: bool = False
    ) -> list[dict]:
        """Get papers in a user's reading list with optional filtering."""
        where = "WHERE rl.user_id = ?"
        params: list = [user_id]
        if only_unread:
            where += " AND rl.read_at IS NULL"
        elif only_read:
            where += " AND rl.read_at IS NOT NULL"

        rows = self.conn.execute(
            f"""
            SELECT p.*, rl.added_at, rl.read_at
            FROM papers p
            JOIN reading_list rl ON p.arxiv_id = rl.arxiv_id
            {where}
            ORDER BY rl.added_at DESC
            """,
            params,
        ).fetchall()
        return [self._row_to_dict(row) for row in rows]

    def is_in_reading_list(self, arxiv_id: str, user_id: int = 1) -> bool:
        """Check if a paper is in a user's reading list."""
        row = self.conn.execute(
            "SELECT 1 FROM reading_list WHERE user_id = ? AND arxiv_id = ?",
            (user_id, arxiv_id),
        ).fetchone()
        return row is not None

    # ------------------------------------------------------------------
    # User management
    # ------------------------------------------------------------------

    def create_user(self, email: str, password_hash: str, is_admin: bool = False) -> Optional[int]:
        """Create a new user. Returns the user ID or None on failure."""
        import uuid
        token = uuid.uuid4().hex
        now = utcnow().isoformat()
        try:
            cursor = self.conn.execute(
                "INSERT INTO users (email, password_hash, is_admin, is_active, digest_frequency, unsubscribe_token, created_at) VALUES (?, ?, ?, 1, 'daily', ?, ?)",
                (email.strip().lower(), password_hash, int(is_admin), token, now),
            )
            self.conn.commit()
            return cursor.lastrowid
        except sqlite3.Error as e:
            logger.error(f"Failed to create user {email}: {e}")
            return None

    def get_user_by_id(self, user_id: int) -> Optional[dict]:
        """Look up a user by primary key."""
        row = self.conn.execute(
            "SELECT id, email, password_hash, is_admin, is_active, digest_frequency, unsubscribe_token, created_at FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()
        return dict(row) if row else None

    def get_user_by_email(self, email: str) -> Optional[dict]:
        """Look up a user by email address."""
        row = self.conn.execute(
            "SELECT id, email, password_hash, is_admin, is_active, digest_frequency, unsubscribe_token, created_at FROM users WHERE email = ?",
            (email.strip().lower(),),
        ).fetchone()
        return dict(row) if row else None

    def get_user_by_unsubscribe_token(self, token: str) -> Optional[dict]:
        """Look up a user by unsubscribe token."""
        row = self.conn.execute(
            "SELECT id, email, password_hash, is_admin, is_active, digest_frequency, unsubscribe_token, created_at FROM users WHERE unsubscribe_token = ?",
            (token,),
        ).fetchone()
        return dict(row) if row else None

    def get_all_users(self) -> list[dict]:
        """Return all users (admin use only)."""
        rows = self.conn.execute(
            "SELECT id, email, is_admin, is_active, created_at FROM users ORDER BY created_at ASC"
        ).fetchall()
        return [dict(row) for row in rows]

    def update_user(
        self,
        user_id: int,
        is_active: Optional[bool] = None,
        is_admin: Optional[bool] = None,
        password_hash: Optional[str] = None,
        digest_frequency: Optional[str] = None,
        unsubscribe_token: Optional[str] = None,
    ) -> bool:
        """Update user fields. Returns True if updated."""
        updates: list[str] = []
        params: list = []
        if is_active is not None:
            updates.append("is_active = ?")
            params.append(int(is_active))
        if is_admin is not None:
            updates.append("is_admin = ?")
            params.append(int(is_admin))
        if password_hash is not None:
            updates.append("password_hash = ?")
            params.append(password_hash)
        if digest_frequency is not None:
            updates.append("digest_frequency = ?")
            params.append(digest_frequency)
        if unsubscribe_token is not None:
            updates.append("unsubscribe_token = ?")
            params.append(unsubscribe_token)
        if not updates:
            return True
        params.append(user_id)
        try:
            self.conn.execute(
                f"UPDATE users SET {', '.join(updates)} WHERE id = ?", params
            )
            self.conn.commit()
            return True
        except sqlite3.Error as e:
            logger.error(f"Failed to update user {user_id}: {e}")
            return False

    def delete_user(self, user_id: int) -> bool:
        """Delete a user and all their scoped data. Returns True if deleted."""
        try:
            cursor = self.conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
            self.conn.commit()
            return cursor.rowcount > 0
        except sqlite3.Error as e:
            logger.error(f"Failed to delete user {user_id}: {e}")
            return False

    def count_users(self) -> int:
        """Return the total number of registered users."""
        return self.conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]

    # ------------------------------------------------------------------
    # API tokens & Authentication
    # ------------------------------------------------------------------

    def create_api_token(
        self,
        user_id: int,
        name: str,
        scope: str = "read",
        expires_in_days: Optional[int] = None,
        expires_at: Optional[str] = None,
    ) -> Optional[str]:
        """Generate and store a new API token. Returns the token string."""
        import secrets
        from datetime import timedelta
        token = secrets.token_urlsafe(32)
        now = utcnow()
        now_iso = now.isoformat()
        if expires_at is None and expires_in_days is not None:
            expires_at = (now + timedelta(days=expires_in_days)).isoformat()
        try:
            self.conn.execute(
                "INSERT INTO api_tokens (user_id, token, name, scope, created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?)",
                (user_id, token, name, scope, now_iso, expires_at),
            )
            self.conn.commit()
            return token
        except sqlite3.Error as e:
            logger.error(f"Failed to create API token for user {user_id}: {e}")
            return None

    def rotate_or_create_device_token(
        self, user_id: int, name: str, scope: str = "write", expires_in_days: int = 60
    ) -> Optional[str]:
        """Rotate an existing token for this device/name or create a new one with expiry."""
        import secrets
        from datetime import timedelta
        now = utcnow()
        now_iso = now.isoformat()
        expires_at = (now + timedelta(days=expires_in_days)).isoformat()
        new_token = secrets.token_urlsafe(32)
        try:
            existing = self.conn.execute(
                """
                SELECT id FROM api_tokens
                WHERE user_id = ? AND name = ? AND revoked_at IS NULL
                ORDER BY created_at DESC LIMIT 1
                """,
                (user_id, name),
            ).fetchone()

            if existing:
                self.conn.execute(
                    """
                    UPDATE api_tokens
                    SET token = ?, scope = ?, created_at = ?, expires_at = ?, last_used_at = ?
                    WHERE id = ?
                    """,
                    (new_token, scope, now_iso, expires_at, now_iso, existing["id"]),
                )
            else:
                self.conn.execute(
                    """
                    INSERT INTO api_tokens (user_id, token, name, scope, created_at, expires_at, last_used_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (user_id, new_token, name, scope, now_iso, expires_at, now_iso),
                )
            self.conn.commit()
            return new_token
        except sqlite3.Error as e:
            logger.error(f"Failed to rotate/create device token for user {user_id}: {e}")
            return None

    def get_user_by_token(self, token: str) -> Optional[dict]:
        """Look up a user by a valid (non-revoked, unexpired) API token; updates last_used_at."""
        now_iso = utcnow().isoformat()
        row = self.conn.execute(
            """
            SELECT u.*, t.scope, t.id as token_id, t.expires_at
            FROM api_tokens t
            JOIN users u ON t.user_id = u.id
            WHERE t.token = ? AND t.revoked_at IS NULL AND u.is_active = 1
              AND (t.expires_at IS NULL OR t.expires_at > ?)
            """,
            (token, now_iso),
        ).fetchone()
        if row:
            self.conn.execute(
                "UPDATE api_tokens SET last_used_at = ? WHERE id = ?",
                (now_iso, row["token_id"]),
            )
            self.conn.commit()
        return dict(row) if row else None

    def get_user_tokens(self, user_id: int) -> list[dict]:
        """List all active tokens for a user, including device name, expiration, and masked token."""
        rows = self.conn.execute(
            """
            SELECT id, token, name, scope, created_at, expires_at, last_used_at
            FROM api_tokens
            WHERE user_id = ? AND revoked_at IS NULL
            ORDER BY created_at DESC
            """,
            (user_id,),
        ).fetchall()
        result = []
        now_iso = utcnow().isoformat()
        for r in rows:
            d = dict(r)
            raw_token = d.get("token") or ""
            d["masked_token"] = f"{raw_token[:8]}…" if len(raw_token) >= 8 else raw_token
            expires_at = d.get("expires_at")
            d["is_expired"] = bool(expires_at and expires_at <= now_iso)
            result.append(d)
        return result

    def revoke_api_token(self, token_id: int, user_id: int) -> bool:
        """Revoke a specific API token. Returns True if revoked."""
        try:
            cursor = self.conn.execute(
                "UPDATE api_tokens SET revoked_at = ? WHERE id = ? AND user_id = ?",
                (utcnow().isoformat(), token_id, user_id),
            )
            self.conn.commit()
            return cursor.rowcount > 0
        except sqlite3.Error as e:
            logger.error(f"Failed to revoke token {token_id}: {e}")
            return False

    def record_login_attempt(
        self, email: str, ip_address: Optional[str] = None, success: bool = False
    ) -> None:
        """Record a login attempt and periodically prune records older than 7 days."""
        now = utcnow()
        now_iso = now.isoformat()
        clean_email = email.strip().lower()
        try:
            self.conn.execute(
                "INSERT INTO login_attempts (email, ip_address, attempted_at, success) VALUES (?, ?, ?, ?)",
                (clean_email, ip_address, now_iso, 1 if success else 0),
            )
            from datetime import timedelta
            cutoff = (now - timedelta(days=7)).isoformat()
            self.conn.execute("DELETE FROM login_attempts WHERE attempted_at < ?", (cutoff,))
            self.conn.commit()
        except sqlite3.Error as e:
            logger.error(f"Failed to record login attempt for {clean_email}: {e}")

    def is_email_locked_out(
        self, email: str, max_failures: int = 5, window_minutes: int = 15
    ) -> bool:
        """Check if an email has exceeded the allowed consecutive failed login attempts within the window."""
        clean_email = email.strip().lower()
        from datetime import timedelta
        cutoff = (utcnow() - timedelta(minutes=window_minutes)).isoformat()
        try:
            rows = self.conn.execute(
                """
                SELECT success FROM login_attempts
                WHERE email = ? AND attempted_at >= ?
                ORDER BY attempted_at DESC
                LIMIT ?
                """,
                (clean_email, cutoff, max_failures),
            ).fetchall()
            if len(rows) >= max_failures and all(not r["success"] for r in rows):
                return True
            return False
        except sqlite3.Error as e:
            logger.error(f"Failed to check login lockout for {clean_email}: {e}")
            return False

    # ------------------------------------------------------------------
    # Groups
    # ------------------------------------------------------------------

    def create_group(self, name: str, description: Optional[str] = None) -> Optional[int]:
        """Create a group. Returns the group ID."""
        now = utcnow().isoformat()
        try:
            cursor = self.conn.execute(
                "INSERT INTO groups (name, description, created_at) VALUES (?, ?, ?)",
                (name.strip(), description, now),
            )
            self.conn.commit()
            return cursor.lastrowid
        except sqlite3.Error as e:
            logger.error(f"Failed to create group {name}: {e}")
            return None

    def get_all_groups(self) -> list[dict]:
        """Return all groups."""
        rows = self.conn.execute(
            "SELECT * FROM groups ORDER BY name ASC"
        ).fetchall()
        return [dict(row) for row in rows]

    def get_group(self, group_id: int) -> Optional[dict]:
        """Get a single group by ID."""
        row = self.conn.execute(
            "SELECT * FROM groups WHERE id = ?", (group_id,)
        ).fetchone()
        return dict(row) if row else None

    def add_group_member(
        self,
        group_id: int,
        user_id: int,
        role: str = "member",
        weight: Optional[float] = None,
    ) -> bool:
        """Add a member to a group with optional role-based weighting. Returns True if added."""
        now = utcnow().isoformat()
        role_defaults = {
            "supervisor": 2.0,
            "pi": 2.0,
            "collaborator": 1.5,
            "postdoc": 1.4,
            "phd_student": 1.2,
            "member": 1.0,
        }
        resolved_role = (role or "member").strip().lower()
        resolved_weight = float(weight) if weight is not None else role_defaults.get(resolved_role, 1.0)
        resolved_weight = max(0.1, min(10.0, resolved_weight))
        try:
            self.conn.execute(
                "INSERT OR IGNORE INTO group_members (group_id, user_id, role, weight, joined_at) VALUES (?, ?, ?, ?, ?)",
                (group_id, user_id, resolved_role, resolved_weight, now),
            )
            self.conn.commit()
            return True
        except sqlite3.Error as e:
            logger.error(f"Failed to add user {user_id} to group {group_id}: {e}")
            return False

    def update_group_member_role(
        self,
        group_id: int,
        user_id: int,
        role: Optional[str] = None,
        weight: Optional[float] = None,
    ) -> bool:
        """Update a group member's role and/or consensus weight."""
        role_defaults = {
            "supervisor": 2.0,
            "pi": 2.0,
            "collaborator": 1.5,
            "postdoc": 1.4,
            "phd_student": 1.2,
            "member": 1.0,
        }
        try:
            row = self.conn.execute(
                "SELECT role, weight FROM group_members WHERE group_id = ? AND user_id = ?",
                (group_id, user_id),
            ).fetchone()
            if not row:
                return False
            new_role = (role.strip().lower() if role else row["role"]) or "member"
            if weight is not None:
                new_weight = max(0.1, min(10.0, float(weight)))
            elif role is not None:
                new_weight = role_defaults.get(new_role, 1.0)
            else:
                new_weight = float(row["weight"] if row["weight"] is not None else 1.0)
            self.conn.execute(
                "UPDATE group_members SET role = ?, weight = ? WHERE group_id = ? AND user_id = ?",
                (new_role, new_weight, group_id, user_id),
            )
            self.conn.commit()
            return True
        except sqlite3.Error as e:
            logger.error(f"Failed to update role for user {user_id} in group {group_id}: {e}")
            return False

    def remove_group_member(self, group_id: int, user_id: int) -> bool:
        """Remove a member from a group. Returns True if removed."""
        try:
            cursor = self.conn.execute(
                "DELETE FROM group_members WHERE group_id = ? AND user_id = ?",
                (group_id, user_id),
            )
            self.conn.commit()
            return cursor.rowcount > 0
        except sqlite3.Error as e:
            logger.error(f"Failed to remove user {user_id} from group {group_id}: {e}")
            return False

    def get_group_members(self, group_id: int) -> list[dict]:
        """List all members of a group with their role, consensus weight, and email."""
        rows = self.conn.execute(
            """
            SELECT u.id, u.email, u.is_admin, gm.role, COALESCE(gm.weight, 1.0) AS weight, gm.joined_at
            FROM group_members gm
            JOIN users u ON gm.user_id = u.id
            WHERE gm.group_id = ?
            ORDER BY COALESCE(gm.weight, 1.0) DESC, gm.joined_at ASC
            """,
            (group_id,),
        ).fetchall()
        return [dict(row) for row in rows]

    def get_group_member_ratings(self, group_id: int) -> list[dict]:
        """Return latest rating per (member, paper) across all members of a group."""
        rows = self.conn.execute(
            """
            SELECT r.arxiv_id, r.user_id, r.rating, r.rated_at,
                   u.email, gm.role, COALESCE(gm.weight, 1.0) AS weight
            FROM ratings r
            INNER JOIN (
                SELECT user_id, arxiv_id, MAX(id) AS max_id
                FROM ratings
                GROUP BY user_id, arxiv_id
            ) latest ON r.id = latest.max_id
            JOIN group_members gm ON r.user_id = gm.user_id
            JOIN users u ON r.user_id = u.id
            WHERE gm.group_id = ?
            ORDER BY r.rated_at DESC
            """,
            (group_id,),
        ).fetchall()
        return [dict(row) for row in rows]

    def get_user_groups(self, user_id: int) -> list[dict]:
        """List all groups a user belongs to."""
        rows = self.conn.execute(
            """
            SELECT g.*, gm.role, gm.joined_at
            FROM groups g
            JOIN group_members gm ON g.id = gm.group_id
            WHERE gm.user_id = ?
            ORDER BY g.name ASC
            """,
            (user_id,),
        ).fetchall()
        return [dict(row) for row in rows]

    def get_group_paper_feed(self, group_id: int, limit: int = 100) -> list[dict]:
        """Get papers highly rated by any member of the group."""
        rows = self.conn.execute(
            """
            SELECT DISTINCT p.*, MAX(r.rating) as best_rating
            FROM papers p
            JOIN ratings r ON p.arxiv_id = r.arxiv_id
            JOIN group_members gm ON r.user_id = gm.user_id
            WHERE gm.group_id = ? AND r.rating >= 4
            GROUP BY p.arxiv_id
            ORDER BY best_rating DESC, p.published DESC
            LIMIT ?
            """,
            (group_id, limit),
        ).fetchall()
        return [self._row_to_dict(row) for row in rows]

    def get_fetch_log(self, limit: int = 20) -> list[dict]:
        """Get recent fetch history (admin panel)."""
        rows = self.conn.execute(
            "SELECT * FROM fetch_log ORDER BY fetched_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        result = []
        for row in rows:
            d = dict(row)
            try:
                d["categories"] = json.loads(d["categories"])
            except (json.JSONDecodeError, TypeError):
                pass
            result.append(d)
        return result

    def get_collection_papers(
        self, collection_id: int, limit: int = 100, offset: int = 0, user_id: Optional[int] = None
    ) -> list[dict]:
        """Get all papers in a collection.

        When ``user_id`` is given, papers are only returned if that user owns
        the collection. Callers serving public share links pass ``None``.
        """
        if user_id is None:
            rows = self.conn.execute(
                """
                SELECT p.* FROM papers p
                INNER JOIN collection_papers cp ON p.arxiv_id = cp.arxiv_id
                WHERE cp.collection_id = ?
                ORDER BY cp.added_at DESC
                LIMIT ? OFFSET ?
                """,
                (collection_id, limit, offset),
            ).fetchall()
        else:
            rows = self.conn.execute(
                """
                SELECT p.* FROM papers p
                INNER JOIN collection_papers cp ON p.arxiv_id = cp.arxiv_id
                INNER JOIN collections c ON c.id = cp.collection_id
                WHERE cp.collection_id = ? AND c.user_id = ?
                ORDER BY cp.added_at DESC
                LIMIT ? OFFSET ?
                """,
                (collection_id, user_id, limit, offset),
            ).fetchall()
        return [self._row_to_dict(row) for row in rows]

    def get_paper_collections(self, arxiv_id: str, user_id: int = 1) -> list[dict]:
        """Get all collections that a paper belongs to for a given user."""
        rows = self.conn.execute(
            """
            SELECT c.* FROM collections c
            INNER JOIN collection_papers cp ON c.id = cp.collection_id
            WHERE cp.arxiv_id = ? AND c.user_id = ?
            ORDER BY c.name ASC
            """,
            (arxiv_id, user_id),
        ).fetchall()
        return [dict(row) for row in rows]

    def get_all_papers_for_metadata_refresh(self) -> list[dict]:
        """Get all papers stored in the database for metadata refresh."""
        rows = self.conn.execute("SELECT arxiv_id, bibcode FROM papers").fetchall()
        return [dict(row) for row in rows]

    def update_paper_ads_metadata(
        self,
        arxiv_id: str,
        bibcode: Optional[str],
        citation_count: int,
        read_count: int,
        refereed: int,
    ) -> bool:
        """Update a paper's ADS metadata fields. Returns True if updated."""
        try:
            self.conn.execute(
                """
                UPDATE papers
                SET bibcode = ?, citation_count = ?, read_count = ?, refereed = ?
                WHERE arxiv_id = ?
                """,
                (bibcode, citation_count, read_count, refereed, arxiv_id),
            )
            self.conn.commit()
            return True
        except sqlite3.Error as e:
            logger.error(f"Failed to update ADS metadata for {arxiv_id}: {e}")
            return False

    def get_full_summary(self, arxiv_id: str, mode: str) -> Optional[str]:
        """Fetch cached full-paper summary for a paper and mode."""
        try:
            row = self.conn.execute(
                "SELECT summary FROM full_summaries WHERE arxiv_id = ? AND mode = ?",
                (arxiv_id, mode),
            ).fetchone()
            return row["summary"] if row else None
        except sqlite3.Error as e:
            logger.error(f"Failed to fetch full summary for {arxiv_id} (mode: {mode}): {e}")
            return None

    def add_full_summary(self, arxiv_id: str, mode: str, summary: str) -> bool:
        """Cache a full-paper summary. Returns True if successful."""
        try:
            self.conn.execute(
                """
                INSERT OR REPLACE INTO full_summaries (arxiv_id, mode, summary, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (arxiv_id, mode, summary, utcnow().isoformat()),
            )
            self.conn.commit()
            return True
        except sqlite3.Error as e:
            logger.error(f"Failed to cache full summary for {arxiv_id} (mode: {mode}): {e}")
            return False

    def get_paper_text(self, arxiv_id: str) -> Optional[str]:
        """Fetch cached full text for a paper."""
        try:
            row = self.conn.execute(
                "SELECT full_text FROM paper_texts WHERE arxiv_id = ?",
                (arxiv_id,),
            ).fetchone()
            return row["full_text"] if row else None
        except sqlite3.Error as e:
            logger.error(f"Failed to fetch paper text for {arxiv_id}: {e}")
            return None

    def add_paper_text(self, arxiv_id: str, full_text: str) -> bool:
        """Cache full text for a paper. Returns True if successful."""
        try:
            self.conn.execute(
                """
                INSERT OR REPLACE INTO paper_texts (arxiv_id, full_text, created_at)
                VALUES (?, ?, ?)
                """,
                (arxiv_id, full_text, utcnow().isoformat()),
            )
            self.conn.commit()
            return True
        except sqlite3.Error as e:
            logger.error(f"Failed to cache paper text for {arxiv_id}: {e}")
            return False

    def get_brief(self, date: str) -> Optional[dict]:
        """Fetch research brief for a specific date (YYYY-MM-DD)."""
        try:
            row = self.conn.execute(
                "SELECT date, content, created_at FROM briefs WHERE date = ?",
                (date,),
            ).fetchone()
            return dict(row) if row else None
        except sqlite3.Error as e:
            logger.error(f"Failed to fetch brief for {date}: {e}")
            return None

    def add_brief(self, date: str, content: str) -> bool:
        """Add or replace a research brief for a specific date. Returns True if successful."""
        try:
            self.conn.execute(
                """
                INSERT OR REPLACE INTO briefs (date, content, created_at)
                VALUES (?, ?, ?)
                """,
                (date, content, utcnow().isoformat()),
            )
            self.conn.commit()
            return True
        except sqlite3.Error as e:
            logger.error(f"Failed to save brief for {date}: {e}")
            return False

    def get_all_briefs(self) -> list[dict]:
        """Fetch all research briefs, sorted by date descending."""
        try:
            rows = self.conn.execute(
                "SELECT date, content, created_at FROM briefs ORDER BY date DESC"
            ).fetchall()
            return [dict(row) for row in rows]
        except sqlite3.Error as e:
            logger.error(f"Failed to fetch all briefs: {e}")
            return []

    def _seed_surveys(self) -> None:
        """Seed the default survey list if the table is empty."""
        cursor = self.conn.execute("SELECT count(*) FROM surveys")
        count = cursor.fetchone()[0]
        if count == 0:
            default_surveys = [
                ("DESI", ["DESI", "Dark Energy Spectroscopic Instrument"]),
                ("Euclid", ["Euclid", "Euclid satellite", "Euclid space telescope"]),
                ("Rubin LSST", ["Rubin", "LSST", "Legacy Survey of Space and Time"]),
                ("SKA", ["SKA", "Square Kilometre Array"]),
                ("Simons Observatory", ["Simons Observatory", "SO CMB"]),
                ("CMB-S4", ["CMB-S4"]),
                ("HSC", ["HSC", "Hyper Suprime-Cam"]),
                ("DES", ["DES", "Dark Energy Survey"]),
                ("Planck", ["Planck", "Planck satellite", "Planck collaboration"]),
            ]
            for name, keywords in default_surveys:
                self.conn.execute(
                    "INSERT INTO surveys (name, keywords) VALUES (?, ?)",
                    (name, json.dumps(keywords)),
                )
            self.conn.commit()
            self.auto_tag_all_existing_papers()

    def auto_tag_all_existing_papers(self) -> None:
        """Find any paper that matches a survey keyword and tag it."""
        papers = self.conn.execute("SELECT arxiv_id, title, abstract FROM papers").fetchall()
        for paper in papers:
            self.auto_tag_paper_surveys(paper["arxiv_id"], paper["title"], paper["abstract"])

    # ------------------------------------------------------------------
    # Events (Phase 13.3 — Conference & Proposal Deadline Calendar)
    # ------------------------------------------------------------------

    def _seed_events(self) -> None:
        """Seed default cosmology conferences and recurring proposal windows if none exist for user 1."""
        existing = self.conn.execute(
            "SELECT COUNT(*) FROM events WHERE user_id = 1"
        ).fetchone()[0]
        if existing > 0:
            return

        from datetime import date

        this_year = date.today().year
        next_year = this_year + 1

        default_events = [
            # ── Annual cosmology conferences ──────────────────────────────
            ("American Astronomical Society (AAS) Winter Meeting", f"{next_year}-01-12", "conference"),
            ("COSMO (International Cosmology Conference)", f"{this_year}-09-08", "conference"),
            ("Texas Symposium on Relativistic Astrophysics", f"{this_year}-12-08", "conference"),
            ("IAU General Assembly", f"{next_year}-08-02", "conference"),
            ("European Astronomical Society (EAS) Annual Meeting", f"{next_year}-06-23", "conference"),
            ("DESI Collaboration Meeting", f"{this_year}-10-14", "conference"),
            ("Euclid Consortium Meeting", f"{this_year}-11-04", "conference"),
            ("CMB-S4 Collaboration Workshop", f"{this_year}-09-22", "conference"),
            # ── Recurring ESO proposal windows ───────────────────────────
            ("ESO Period Proposal Deadline (Period A)", f"{this_year}-09-30", "proposal"),
            ("ESO Period Proposal Deadline (Period B)", f"{next_year}-03-31", "proposal"),
            # ── HST proposal window ───────────────────────────────────────
            ("HST Cycle Proposal Deadline", f"{next_year}-04-07", "proposal"),
            # ── JWST proposal windows ─────────────────────────────────────
            ("JWST Cycle GO Proposal Deadline", f"{next_year}-01-17", "proposal"),
        ]

        now = utcnow().isoformat()
        for name, date_str, etype in default_events:
            try:
                self.conn.execute(
                    "INSERT OR IGNORE INTO events (user_id, name, date, type, created_at) VALUES (1, ?, ?, ?, ?)",
                    (name, date_str, etype, now),
                )
            except Exception:
                pass
        self.conn.commit()

    def get_events(self, user_id: int = 1, upcoming_days: int | None = None) -> list[dict]:
        """Return events for a user, optionally limited to the next N days."""
        try:
            if upcoming_days is not None:
                from datetime import date, timedelta
                today = date.today().isoformat()
                cutoff = (date.today() + timedelta(days=upcoming_days)).isoformat()
                rows = self.conn.execute(
                    "SELECT id, name, date, type, notes FROM events "
                    "WHERE user_id = ? AND date >= ? AND date <= ? ORDER BY date ASC",
                    (user_id, today, cutoff),
                ).fetchall()
            else:
                rows = self.conn.execute(
                    "SELECT id, name, date, type, notes FROM events "
                    "WHERE user_id = ? ORDER BY date ASC",
                    (user_id,),
                ).fetchall()
            return [dict(r) for r in rows]
        except sqlite3.Error as e:
            logger.error(f"Failed to get events: {e}")
            return []

    def get_event(self, event_id: int, user_id: int = 1) -> dict | None:
        """Return a single event by id."""
        try:
            row = self.conn.execute(
                "SELECT id, name, date, type, notes FROM events WHERE id = ? AND user_id = ?",
                (event_id, user_id),
            ).fetchone()
            return dict(row) if row else None
        except sqlite3.Error as e:
            logger.error(f"Failed to get event {event_id}: {e}")
            return None

    def add_event(self, user_id: int, name: str, date: str, etype: str, notes: str = "") -> int | None:
        """Insert a new event and return its id."""
        try:
            now = utcnow().isoformat()
            cursor = self.conn.execute(
                "INSERT INTO events (user_id, name, date, type, notes, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (user_id, name, date, etype, notes or None, now),
            )
            self.conn.commit()
            return cursor.lastrowid
        except sqlite3.Error as e:
            logger.error(f"Failed to add event: {e}")
            return None

    def update_event(self, event_id: int, user_id: int, name: str, date: str, etype: str, notes: str = "") -> bool:
        """Update an existing event. Returns True on success."""
        try:
            self.conn.execute(
                "UPDATE events SET name = ?, date = ?, type = ?, notes = ? WHERE id = ? AND user_id = ?",
                (name, date, etype, notes or None, event_id, user_id),
            )
            self.conn.commit()
            return True
        except sqlite3.Error as e:
            logger.error(f"Failed to update event {event_id}: {e}")
            return False

    def delete_event(self, event_id: int, user_id: int) -> bool:
        """Delete an event. Returns True on success."""
        try:
            self.conn.execute(
                "DELETE FROM events WHERE id = ? AND user_id = ?",
                (event_id, user_id),
            )
            self.conn.commit()
            return True
        except sqlite3.Error as e:
            logger.error(f"Failed to delete event {event_id}: {e}")
            return False

    def get_surveys(self) -> list[dict]:
        """Get all tracked surveys."""
        try:
            rows = self.conn.execute("SELECT id, name, keywords FROM surveys ORDER BY name ASC").fetchall()
            return [dict(row) for row in rows]
        except sqlite3.Error as e:
            logger.error(f"Failed to get surveys: {e}")
            return []

    def add_survey(self, name: str, keywords: list[str]) -> bool:
        """Add a new survey tracker."""
        try:
            self.conn.execute(
                "INSERT INTO surveys (name, keywords) VALUES (?, ?)",
                (name, json.dumps(keywords)),
            )
            self.conn.commit()
            
            # Tag existing papers matching this new survey
            papers = self.conn.execute("SELECT arxiv_id, title, abstract FROM papers").fetchall()
            for paper in papers:
                title_lower = paper["title"].lower()
                abstract_lower = paper["abstract"].lower()
                matched = False
                for kw in keywords:
                    import re
                    pattern = r"\b" + re.escape(kw.lower()) + r"\b"
                    if re.search(pattern, title_lower) or re.search(pattern, abstract_lower):
                        matched = True
                        break
                if matched:
                    self.add_tag(paper["arxiv_id"], name, source="survey")
            return True
        except sqlite3.Error as e:
            logger.error(f"Failed to add survey {name}: {e}")
            return False

    def delete_survey(self, name: str) -> bool:
        """Delete a survey tracker and its auto-applied tags."""
        try:
            self.conn.execute("DELETE FROM surveys WHERE name = ?", (name,))
            clean_tag = name.strip().lower()
            self.conn.execute("DELETE FROM tags WHERE tag = ?", (clean_tag,))
            self.conn.commit()
            return True
        except sqlite3.Error as e:
            logger.error(f"Failed to delete survey {name}: {e}")
            return False

    def auto_tag_paper_surveys(self, arxiv_id: str, title: str, abstract: str) -> None:
        """Auto-tag a paper if it mentions any tracked survey keywords."""
        surveys = self.get_surveys()
        title_lower = title.lower()
        abstract_lower = abstract.lower()
        import re
        for survey in surveys:
            name = survey["name"]
            try:
                keywords = json.loads(survey["keywords"])
            except Exception:
                continue
            matched = False
            for kw in keywords:
                pattern = r"\b" + re.escape(kw.lower()) + r"\b"
                if re.search(pattern, title_lower) or re.search(pattern, abstract_lower):
                    matched = True
                    break
            if matched:
                self.add_tag(arxiv_id, name, source="survey")

    def auto_tag_paper_simulations(self, arxiv_id: str, title: str, abstract: str) -> None:
        """Auto-tag a paper if it mentions any listed simulation codes/libraries."""
        title_lower = title.lower()
        abstract_lower = abstract.lower()
        import re
        for code in self.simulation_codes:
            pattern = r"\b" + re.escape(code.lower()) + r"\b"
            if re.search(pattern, title_lower) or re.search(pattern, abstract_lower):
                self.add_tag(arxiv_id, code, source="simulation")

    def auto_tag_all_existing_papers_simulations(self) -> None:
        """Find any paper that matches a simulation code keyword and tag it."""
        try:
            papers = self.conn.execute("SELECT arxiv_id, title, abstract FROM papers").fetchall()
            for paper in papers:
                self.auto_tag_paper_simulations(paper["arxiv_id"], paper["title"], paper["abstract"])
        except sqlite3.Error as e:
            logger.error(f"Failed to auto-tag existing papers for simulations: {e}")

    def update_weekly_velocity_history(self) -> None:
        """Calculate and store weekly paper count per simulation code/tag."""
        from datetime import timedelta
        try:
            # Find all simulation tags and their papers
            cursor = self.conn.execute(
                """
                SELECT t.tag, p.published FROM tags t
                JOIN papers p ON t.arxiv_id = p.arxiv_id
                WHERE t.source = 'simulation'
                """
            )
            rows = cursor.fetchall()
            
            # Group by tag and week start
            counts: dict[tuple[str, str], int] = {}
            for row in rows:
                tag = row["tag"]
                published = row["published"]
                try:
                    # Get Monday of the publication week
                    dt = datetime.fromisoformat(published.replace("Z", "+00:00")).date()
                    week_start = (dt - timedelta(days=dt.weekday())).isoformat()
                    key = (tag, week_start)
                    counts[key] = counts.get(key, 0) + 1
                except Exception:
                    continue
                    
            # Insert or replace in weekly_velocity table
            for (tag, week_start), count in counts.items():
                self.conn.execute(
                    """
                    INSERT OR REPLACE INTO weekly_velocity (tag, week_start, paper_count)
                    VALUES (?, ?, ?)
                    """,
                    (tag, week_start, count)
                )
            self.conn.commit()
        except sqlite3.Error as e:
            logger.error(f"Failed to update weekly velocity history: {e}")

    def check_velocity_alerts(self, threshold: int = 5, keywords: list[str] | None = None) -> list[dict]:
        """Check if any tracked keyword has appeared in > threshold papers in the last 7 days.
        
        If so, creates a velocity alert in the database and returns the list of new alerts.
        """
        from datetime import timedelta
        if keywords is None:
            keywords = self.simulation_codes
            
        now = utcnow()
        seven_days_ago = (now - timedelta(days=7)).isoformat()
        
        # Get all papers in the last 7 days
        try:
            cursor = self.conn.execute(
                "SELECT arxiv_id, title, abstract, published FROM papers WHERE published >= ?",
                (seven_days_ago,)
            )
            papers = cursor.fetchall()
        except sqlite3.Error as e:
            logger.error(f"Failed to fetch papers for velocity alerts check: {e}")
            return []
        
        alerts_triggered = []
        import re
        for kw in keywords:
            match_count = 0
            matching_papers = []
            kw_lower = kw.lower()
            pattern = r"\b" + re.escape(kw_lower) + r"\b"
            
            for paper in papers:
                title = paper["title"].lower()
                abstract = paper["abstract"].lower()
                if re.search(pattern, title) or re.search(pattern, abstract):
                    match_count += 1
                    matching_papers.append(paper)
                    
            if match_count > threshold:
                window_start = seven_days_ago
                window_end = now.isoformat()
                
                try:
                    # Let's check if an alert for this keyword was already triggered in the last 24 hours to prevent spam
                    one_day_ago = (now - timedelta(days=1)).isoformat()
                    existing = self.conn.execute(
                        "SELECT id FROM velocity_alerts WHERE keyword = ? AND created_at >= ?",
                        (kw, one_day_ago)
                    ).fetchone()
                    
                    if not existing:
                        self.conn.execute(
                            """
                            INSERT OR IGNORE INTO velocity_alerts (keyword, paper_count, window_start, window_end, created_at)
                            VALUES (?, ?, ?, ?, ?)
                            """,
                            (kw, match_count, window_start, window_end, now.isoformat())
                        )
                        self.conn.commit()
                        
                        alerts_triggered.append({
                            "keyword": kw,
                            "paper_count": match_count,
                            "window_start": window_start,
                            "window_end": window_end,
                            "created_at": now.isoformat()
                        })
                except sqlite3.Error as e:
                    logger.error(f"Failed to save velocity alert: {e}")
                    
        return alerts_triggered

    def get_active_velocity_alerts(self, hours_back: int = 48) -> list[dict]:
        """Get recent velocity alerts triggered in the last N hours."""
        from datetime import timedelta
        now = utcnow()
        cutoff = (now - timedelta(hours=hours_back)).isoformat()
        try:
            rows = self.conn.execute(
                "SELECT keyword, paper_count, window_start, window_end, created_at FROM velocity_alerts WHERE created_at >= ? ORDER BY created_at DESC",
                (cutoff,)
            ).fetchall()
            return [dict(row) for row in rows]
        except sqlite3.Error as e:
            logger.error(f"Failed to fetch active alerts: {e}")
            return []

    def add_my_paper(self, title: str, arxiv_id: Optional[str] = None, doi: Optional[str] = None, user_id: int = 1) -> bool:
        """Register a user's own paper by arXiv ID or DOI."""
        if not arxiv_id and not doi:
            return False
        clean_arxiv = arxiv_id.strip() if arxiv_id else None
        clean_doi = doi.strip() if doi else None
        clean_title = title.strip()
        try:
            self.conn.execute(
                """
                INSERT INTO my_papers (user_id, arxiv_id, doi, title, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (user_id, clean_arxiv, clean_doi, clean_title, utcnow().isoformat())
            )
            self.conn.commit()
            return True
        except sqlite3.Error as e:
            logger.error(f"Failed to add my_paper: {e}")
            return False

    def get_my_papers(self, user_id: int = 1) -> list[dict]:
        """Get all papers registered by the user with their latest citation count."""
        try:
            rows = self.conn.execute(
                """
                SELECT m.id, m.user_id, m.arxiv_id, m.doi, m.title, m.created_at,
                       COALESCE(
                           (SELECT citation_count FROM citation_history WHERE my_paper_id = m.id ORDER BY recorded_at DESC LIMIT 1),
                           (SELECT COUNT(DISTINCT c.citing_arxiv_id) FROM citations c WHERE c.cited_arxiv_id = m.arxiv_id),
                           0
                       ) as citation_count
                FROM my_papers m
                WHERE m.user_id = ?
                ORDER BY m.created_at DESC
                """,
                (user_id,)
            ).fetchall()
            return [dict(row) for row in rows]
        except sqlite3.Error as e:
            logger.error(f"Failed to get my_papers: {e}")
            return []

    def record_citation_event(
        self,
        user_id: int,
        my_paper_id: int,
        citing_arxiv_id: str,
        citing_title: Optional[str] = None,
        citing_authors: Optional[str] = None,
    ) -> bool:
        """Record a new citation of user's registered paper. Returns True if newly inserted."""
        try:
            cursor = self.conn.execute(
                """
                INSERT OR IGNORE INTO citation_events
                (user_id, my_paper_id, citing_arxiv_id, citing_title, citing_authors, detected_at, notified)
                VALUES (?, ?, ?, ?, ?, ?, 0)
                """,
                (user_id, my_paper_id, citing_arxiv_id, citing_title, citing_authors, utcnow().isoformat()),
            )
            self.conn.commit()
            return cursor.rowcount > 0
        except sqlite3.Error as e:
            logger.error(f"Failed to record citation event: {e}")
            return False

    def get_unnotified_citation_events(self, user_id: int) -> list[dict]:
        """Get all pending citation events that have not yet been included in a digest or alert."""
        try:
            rows = self.conn.execute(
                """
                SELECT ce.*, m.title as my_paper_title, m.arxiv_id as my_paper_arxiv_id
                FROM citation_events ce
                JOIN my_papers m ON ce.my_paper_id = m.id
                WHERE ce.user_id = ? AND ce.notified = 0
                ORDER BY ce.detected_at DESC
                """,
                (user_id,),
            ).fetchall()
            return [dict(row) for row in rows]
        except sqlite3.Error as e:
            logger.error(f"Failed to get unnotified citation events: {e}")
            return []

    def mark_citation_events_notified(self, event_ids: list[int]) -> None:
        """Mark citation events as notified."""
        if not event_ids:
            return
        placeholders = ",".join("?" for _ in event_ids)
        try:
            self.conn.execute(
                f"UPDATE citation_events SET notified = 1 WHERE id IN ({placeholders})",
                event_ids,
            )
            self.conn.commit()
        except sqlite3.Error as e:
            logger.error(f"Failed to mark citation events as notified: {e}")

    def record_citation_history(
        self, user_id: int, my_paper_id: int, citation_count: int
    ) -> None:
        """Record citation count milestone over time."""
        try:
            self.conn.execute(
                """
                INSERT INTO citation_history (user_id, my_paper_id, citation_count, recorded_at)
                VALUES (?, ?, ?, ?)
                """,
                (user_id, my_paper_id, citation_count, utcnow().isoformat()),
            )
            self.conn.commit()
        except sqlite3.Error as e:
            logger.error(f"Failed to record citation history for paper {my_paper_id}: {e}")

    def get_paper_citation_history(self, my_paper_id: int, limit: int = 30) -> list[dict]:
        """Get chronological citation count snapshots for sparklines/graphs."""
        try:
            rows = self.conn.execute(
                """
                SELECT recorded_at, citation_count
                FROM citation_history
                WHERE my_paper_id = ?
                ORDER BY recorded_at ASC
                LIMIT ?
                """,
                (my_paper_id, limit),
            ).fetchall()
            return [dict(row) for row in rows]
        except sqlite3.Error as e:
            logger.error(f"Failed to get citation history for paper {my_paper_id}: {e}")
            return []

    def get_recent_citation_events(self, user_id: int, limit: int = 20) -> list[dict]:
        """Get recent citation events for user's work."""
        try:
            rows = self.conn.execute(
                """
                SELECT ce.*, m.title as my_paper_title, m.arxiv_id as my_paper_arxiv_id
                FROM citation_events ce
                JOIN my_papers m ON ce.my_paper_id = m.id
                WHERE ce.user_id = ?
                ORDER BY ce.detected_at DESC
                LIMIT ?
                """,
                (user_id, limit),
            ).fetchall()
            return [dict(row) for row in rows]
        except sqlite3.Error as e:
            logger.error(f"Failed to get recent citation events: {e}")
            return []

    def delete_my_paper(self, paper_id: int, user_id: int = 1) -> bool:
        """Delete a registered paper."""
        try:
            cursor = self.conn.execute(
                "DELETE FROM my_papers WHERE id = ? AND user_id = ?",
                (paper_id, user_id)
            )
            self.conn.commit()
            return cursor.rowcount > 0
        except sqlite3.Error as e:
            logger.error(f"Failed to delete my_paper {paper_id}: {e}")
            return False

    def get_all_my_papers(self) -> list[dict]:
        """Get all registered papers across all users."""
        try:
            rows = self.conn.execute(
                "SELECT id, user_id, arxiv_id, doi, title, created_at FROM my_papers ORDER BY created_at DESC"
            ).fetchall()
            return [dict(row) for row in rows]
        except sqlite3.Error as e:
            logger.error(f"Failed to get all my_papers: {e}")
            return []

    def update_my_paper(self, paper_id: int, arxiv_id: Optional[str] = None, title: Optional[str] = None) -> bool:
        """Update registered paper's arxiv_id or title."""
        try:
            if arxiv_id and title:
                self.conn.execute(
                    "UPDATE my_papers SET arxiv_id = ?, title = ? WHERE id = ?",
                    (arxiv_id, title, paper_id)
                )
            elif arxiv_id:
                self.conn.execute(
                    "UPDATE my_papers SET arxiv_id = ? WHERE id = ?",
                    (arxiv_id, paper_id)
                )
            elif title:
                self.conn.execute(
                    "UPDATE my_papers SET title = ? WHERE id = ?",
                    (title, paper_id)
                )
            self.conn.commit()
            return True
        except sqlite3.Error as e:
            logger.error(f"Failed to update my_paper {paper_id}: {e}")
            return False

    def check_if_paper_cites_user_work(self, arxiv_id: str, user_id: int) -> bool:
        """Check if a specific paper cites any of the user's registered papers."""
        try:
            row = self.conn.execute(
                """
                SELECT 1 FROM citations c
                JOIN my_papers m ON c.cited_arxiv_id = m.arxiv_id
                WHERE c.citing_arxiv_id = ? AND m.user_id = ?
                LIMIT 1
                """,
                (arxiv_id, user_id)
            ).fetchone()
            return row is not None
        except sqlite3.Error as e:
            logger.error(f"Failed to check if paper {arxiv_id} cites user work: {e}")
            return False

    def get_papers_citing_user_work(self, arxiv_ids: list[str], user_id: int) -> set[str]:
        """Return the subset of arxiv_ids that cite any of the user's registered papers."""
        if not arxiv_ids:
            return set()
        placeholders = ",".join("?" for _ in arxiv_ids)
        try:
            rows = self.conn.execute(
                f"""
                SELECT DISTINCT c.citing_arxiv_id FROM citations c
                JOIN my_papers m ON c.cited_arxiv_id = m.arxiv_id
                WHERE c.citing_arxiv_id IN ({placeholders}) AND m.user_id = ?
                """,
                arxiv_ids + [user_id]
            ).fetchall()
            return {row["citing_arxiv_id"] for row in rows}
        except sqlite3.Error as e:
            logger.error(f"Failed to get papers citing user work in batch: {e}")
            return set()

    def get_tracked_authors(self) -> list[dict]:
        """Get all tracked authors."""
        try:
            rows = self.conn.execute(
                "SELECT id, name, orcid, affiliation, relationship FROM tracked_authors ORDER BY name ASC"
            ).fetchall()
            return [dict(row) for row in rows]
        except sqlite3.Error as e:
            logger.error(f"Failed to get tracked authors: {e}")
            return []

    def get_tracked_author(self, author_id: int) -> Optional[dict]:
        """Get a tracked author by ID."""
        try:
            row = self.conn.execute(
                "SELECT id, name, orcid, affiliation, relationship FROM tracked_authors WHERE id = ?",
                (author_id,)
            ).fetchone()
            return dict(row) if row else None
        except sqlite3.Error as e:
            logger.error(f"Failed to get tracked author {author_id}: {e}")
            return None

    def add_tracked_author(
        self,
        name: str,
        orcid: Optional[str] = None,
        affiliation: Optional[str] = None,
        relationship: str = "follow",
    ) -> bool:
        """Add a tracked author and auto-tag existing papers."""
        try:
            self.conn.execute(
                "INSERT INTO tracked_authors (name, orcid, affiliation, relationship) VALUES (?, ?, ?, ?)",
                (name, orcid, affiliation, relationship),
            )
            self.conn.commit()
            self.auto_tag_all_existing_papers_by_authors()
            return True
        except sqlite3.Error as e:
            logger.error(f"Failed to add tracked author {name}: {e}")
            return False

    def delete_tracked_author(self, author_id: int) -> bool:
        """Delete a tracked author by ID and clean up tags."""
        try:
            author = self.get_tracked_author(author_id)
            if not author:
                return False
            self.conn.execute("DELETE FROM tracked_authors WHERE id = ?", (author_id,))
            self.conn.commit()
            
            # Clean up tag for this specific author
            self.conn.execute(
                "DELETE FROM tags WHERE tag = ? AND source = 'author'",
                (author["name"].strip().lower(),),
            )
            self.conn.commit()
            
            # Re-evaluate network tags ('followed_author' or 'collaborator') for all papers.
            self.conn.execute(
                "DELETE FROM tags WHERE tag IN ('followed_author', 'collaborator') AND source = 'network'"
            )
            self.conn.commit()
            self.auto_tag_all_existing_papers_by_authors()
            return True
        except sqlite3.Error as e:
            logger.error(f"Failed to delete tracked author {author_id}: {e}")
            return False

    def auto_tag_paper_authors(self, arxiv_id: str, authors: list[str]) -> None:
        """Auto-tag paper if any of its authors are tracked."""
        try:
            rows = self.conn.execute("SELECT name, relationship FROM tracked_authors").fetchall()
            tracked = {row["name"].lower().strip(): row["relationship"] for row in rows}
        except sqlite3.Error as e:
            logger.error(f"Failed to fetch tracked authors for auto-tagging: {e}")
            return

        for author in authors:
            author_clean = author.strip().lower()
            if author_clean in tracked:
                rel = tracked[author_clean]
                if rel == "follow":
                    self.add_tag(arxiv_id, "followed_author", source="network")
                elif rel == "collaborator":
                    self.add_tag(arxiv_id, "collaborator", source="network")
                self.add_tag(arxiv_id, author, source="author")

    def auto_tag_all_existing_papers_by_authors(self) -> None:
        """Find any paper that has a tracked author and tag it."""
        try:
            papers = self.conn.execute("SELECT arxiv_id, authors FROM papers").fetchall()
            for paper in papers:
                try:
                    authors = json.loads(paper["authors"])
                except Exception:
                    continue
                self.auto_tag_paper_authors(paper["arxiv_id"], authors)
        except sqlite3.Error as e:
            logger.error(f"Failed to auto-tag existing papers by authors: {e}")

    def update_repo_metadata(
        self,
        arxiv_id: str,
        repo_url: str,
        stars: int = 0,
        last_commit: Optional[str] = None,
        language: Optional[str] = None,
    ) -> bool:
        """Add or update repository metadata for a paper."""
        try:
            self.conn.execute(
                """INSERT INTO repo_metadata (arxiv_id, repo_url, stars, last_commit, language, fetched_at)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(arxiv_id) DO UPDATE SET
                       repo_url=excluded.repo_url,
                       stars=excluded.stars,
                       last_commit=excluded.last_commit,
                       language=excluded.language,
                       fetched_at=excluded.fetched_at""",
                (
                    arxiv_id,
                    repo_url,
                    stars,
                    last_commit,
                    language,
                    utcnow().isoformat(),
                ),
            )
            self.conn.commit()
            return True
        except sqlite3.Error as e:
            logger.error(f"Failed to update repository metadata for paper {arxiv_id}: {e}")
            return False

    def get_repo_metadata(self, arxiv_id: str) -> Optional[dict]:
        """Get repository metadata for a paper."""
        try:
            row = self.conn.execute(
                "SELECT repo_url, stars, last_commit, language, fetched_at FROM repo_metadata WHERE arxiv_id = ?",
                (arxiv_id,),
            ).fetchone()
            if row:
                return {
                    "repo_url": row["repo_url"],
                    "stars": row["stars"],
                    "last_commit": row["last_commit"],
                    "language": row["language"],
                    "fetched_at": row["fetched_at"],
                }
        except sqlite3.Error as e:
            logger.error(f"Failed to get repository metadata for paper {arxiv_id}: {e}")
        return None

    def register_device_token(
        self,
        user_id: int,
        device_token: str,
        platform: str = "android",
        device_name: Optional[str] = None,
    ) -> Optional[dict]:
        """Register or update an Expo device push token for a user."""
        try:
            now = utcnow().isoformat()
            self.conn.execute(
                """INSERT INTO device_push_tokens (user_id, device_token, platform, device_name, created_at, last_used_at)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(user_id, device_token) DO UPDATE SET
                       platform = excluded.platform,
                       device_name = COALESCE(excluded.device_name, device_push_tokens.device_name),
                       last_used_at = excluded.last_used_at""",
                (user_id, device_token.strip(), platform.lower(), device_name, now, now),
            )
            self.conn.commit()
            row = self.conn.execute(
                "SELECT id, user_id, device_token, platform, device_name, created_at, last_used_at "
                "FROM device_push_tokens WHERE user_id = ? AND device_token = ?",
                (user_id, device_token.strip()),
            ).fetchone()
            return dict(row) if row else None
        except sqlite3.Error as e:
            logger.error(f"Failed to register device token for user {user_id}: {e}")
            return None

    def unregister_device_token(self, user_id: int, device_token: str) -> bool:
        """Unregister a device push token for a user."""
        try:
            cur = self.conn.execute(
                "DELETE FROM device_push_tokens WHERE user_id = ? AND device_token = ?",
                (user_id, device_token.strip()),
            )
            self.conn.commit()
            return cur.rowcount > 0
        except sqlite3.Error as e:
            logger.error(f"Failed to unregister device token for user {user_id}: {e}")
            return False

    def get_user_device_tokens(self, user_id: int) -> list[dict]:
        """Get all registered push tokens for a user."""
        try:
            rows = self.conn.execute(
                "SELECT id, user_id, device_token, platform, device_name, created_at, last_used_at "
                "FROM device_push_tokens WHERE user_id = ? ORDER BY last_used_at DESC",
                (user_id,),
            ).fetchall()
            return [dict(r) for r in rows]
        except sqlite3.Error as e:
            logger.error(f"Failed to get device tokens for user {user_id}: {e}")
            return []

    def get_all_device_tokens(self) -> list[dict]:
        """Get all registered push tokens across all users."""
        try:
            rows = self.conn.execute(
                "SELECT id, user_id, device_token, platform, device_name, created_at, last_used_at "
                "FROM device_push_tokens ORDER BY last_used_at DESC"
            ).fetchall()
            return [dict(r) for r in rows]
        except sqlite3.Error as e:
            logger.error(f"Failed to get all device tokens: {e}")
            return []

    def delete_stale_device_tokens(self, tokens: list[str]) -> int:
        """Delete stale or invalidated device push tokens."""
        if not tokens:
            return 0
        try:
            clean_tokens = [t.strip() for t in tokens if t and t.strip()]
            if not clean_tokens:
                return 0
            placeholders = ",".join("?" for _ in clean_tokens)
            cur = self.conn.execute(
                f"DELETE FROM device_push_tokens WHERE device_token IN ({placeholders})",
                tuple(clean_tokens),
            )
            self.conn.commit()
            return cur.rowcount
        except sqlite3.Error as e:
            logger.error(f"Failed to delete stale device tokens: {e}")
            return 0

    # ------------------------------------------------------------------
    # Multimodal Paper Extractions & Journal Club Packs
    # ------------------------------------------------------------------

    def save_paper_extraction(
        self,
        arxiv_id: str,
        source_type: str,
        equations: list[dict],
        figures: list[dict],
        constraints: list[dict],
    ) -> bool:
        """Persist extracted figures, LaTeX equations, and cosmological parameter constraints."""
        now = utcnow().isoformat()
        try:
            self.conn.execute(
                """
                INSERT INTO paper_extractions (
                    arxiv_id, source_type, equations_json, figures_json, constraints_json, extracted_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(arxiv_id) DO UPDATE SET
                    source_type = excluded.source_type,
                    equations_json = excluded.equations_json,
                    figures_json = excluded.figures_json,
                    constraints_json = excluded.constraints_json,
                    extracted_at = excluded.extracted_at
                """,
                (
                    arxiv_id,
                    source_type,
                    json.dumps(equations),
                    json.dumps(figures),
                    json.dumps(constraints),
                    now,
                ),
            )
            self.conn.commit()
            return True
        except sqlite3.Error as e:
            logger.error(f"Failed to save paper extraction for {arxiv_id}: {e}")
            return False

    def get_paper_extraction(self, arxiv_id: str) -> Optional[dict]:
        """Retrieve cached multimodal extraction results for a paper."""
        row = self.conn.execute(
            "SELECT * FROM paper_extractions WHERE arxiv_id = ?",
            (arxiv_id,),
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        try:
            d["equations"] = json.loads(d.pop("equations_json", "[]") or "[]")
        except (json.JSONDecodeError, TypeError):
            d["equations"] = []
        try:
            d["figures"] = json.loads(d.pop("figures_json", "[]") or "[]")
        except (json.JSONDecodeError, TypeError):
            d["figures"] = []
        try:
            d["constraints"] = json.loads(d.pop("constraints_json", "[]") or "[]")
        except (json.JSONDecodeError, TypeError):
            d["constraints"] = []
        return d

    def save_journal_club_pack(
        self,
        title: str,
        week_label: str,
        paper_ids: list[str],
        markdown_content: str,
        group_id: Optional[int] = None,
        created_by: int = 1,
        markdown_filename: Optional[str] = None,
        pdf_filename: Optional[str] = None,
    ) -> Optional[int]:
        """Persist a generated journal club pack record."""
        now = utcnow().isoformat()
        try:
            cur = self.conn.execute(
                """
                INSERT INTO journal_club_packs (
                    group_id, created_by, title, week_label, paper_ids_json,
                    markdown_content, markdown_filename, pdf_filename, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    group_id,
                    created_by,
                    title,
                    week_label,
                    json.dumps(paper_ids),
                    markdown_content,
                    markdown_filename,
                    pdf_filename,
                    now,
                ),
            )
            self.conn.commit()
            return cur.lastrowid
        except sqlite3.Error as e:
            logger.error(f"Failed to save journal club pack: {e}")
            return None

    def get_journal_club_packs(
        self, group_id: Optional[int] = None, limit: int = 20
    ) -> list[dict]:
        """List saved journal club packs, optionally filtered by group."""
        if group_id is not None:
            rows = self.conn.execute(
                """
                SELECT * FROM journal_club_packs
                WHERE group_id = ?
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (group_id, limit),
            ).fetchall()
        else:
            rows = self.conn.execute(
                """
                SELECT * FROM journal_club_packs
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["paper_ids"] = json.loads(d.pop("paper_ids_json", "[]") or "[]")
            except (json.JSONDecodeError, TypeError):
                d["paper_ids"] = []
            out.append(d)
        return out

    def get_journal_club_pack(self, pack_id: int) -> Optional[dict]:
        """Retrieve a single journal club pack by ID."""
        row = self.conn.execute(
            "SELECT * FROM journal_club_packs WHERE id = ?",
            (pack_id,),
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        try:
            d["paper_ids"] = json.loads(d.pop("paper_ids_json", "[]") or "[]")
        except (json.JSONDecodeError, TypeError):
            d["paper_ids"] = []
        return d

    def delete_journal_club_pack(self, pack_id: int) -> bool:
        """Delete a journal club pack record by ID."""
        try:
            cur = self.conn.execute("DELETE FROM journal_club_packs WHERE id = ?", (pack_id,))
            self.conn.commit()
            return cur.rowcount > 0
        except sqlite3.Error as e:
            logger.error(f"Failed to delete journal club pack {pack_id}: {e}")
            return False

    def close(self) -> None:
        """Close every thread's database connection."""
        with self._connections_lock:
            self._closed = True
            for connection in list(self._connections):
                connection.close()

    def discard_unfinished_transaction(self) -> None:
        """Roll back anything this thread left uncommitted, which would block other writers."""
        connection = getattr(self._local, "conn", None)
        if connection is not None and connection.in_transaction:
            logger.warning("Rolling back a database transaction left open by a failed operation")
            connection.rollback()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()
