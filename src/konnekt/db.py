import sqlite3
from collections.abc import Callable
from pathlib import Path

MIGRATIONS: list[str | Callable[[sqlite3.Connection], None]] = [
    """
    CREATE TABLE IF NOT EXISTS company (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        domain TEXT UNIQUE,
        source TEXT,
        invite_email_score REAL DEFAULT 0,
        created_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS job (
        id INTEGER PRIMARY KEY,
        company_id INTEGER REFERENCES company(id),
        title TEXT NOT NULL,
        url TEXT UNIQUE,
        location TEXT,
        employment_type TEXT,
        source TEXT NOT NULL,
        match_score REAL,
        first_seen TEXT NOT NULL,
        last_seen TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS person (
        id INTEGER PRIMARY KEY,
        company_id INTEGER REFERENCES company(id),
        first_name TEXT,
        last_name TEXT,
        title TEXT,
        role_class TEXT,
        status TEXT NOT NULL DEFAULT 'new',
        stop_reason TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS page (
        id INTEGER PRIMARY KEY,
        url TEXT NOT NULL,
        url_hash TEXT NOT NULL UNIQUE,
        host TEXT NOT NULL,
        tier INTEGER NOT NULL,
        status_code INTEGER,
        blocked INTEGER NOT NULL DEFAULT 0,
        fetched_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        body_path TEXT
    );

    CREATE TABLE IF NOT EXISTS evidence (
        id INTEGER PRIMARY KEY,
        person_id INTEGER REFERENCES person(id),
        company_id INTEGER REFERENCES company(id),
        page_id INTEGER REFERENCES page(id),
        kind TEXT NOT NULL,
        value TEXT NOT NULL,
        professional INTEGER NOT NULL,
        created_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS email_candidate (
        id INTEGER PRIMARY KEY,
        person_id INTEGER NOT NULL REFERENCES person(id),
        email TEXT NOT NULL,
        pattern TEXT,
        source TEXT NOT NULL,
        evidence_tier TEXT NOT NULL,
        found_on_web INTEGER NOT NULL DEFAULT 0,
        catch_all_domain INTEGER NOT NULL DEFAULT 0,
        verification_method TEXT,
        verification_verdict TEXT,
        confidence REAL NOT NULL DEFAULT 0,
        notes TEXT,
        created_at TEXT NOT NULL,
        UNIQUE(person_id, email)
    );

    CREATE TABLE IF NOT EXISTS domain_pattern (
        domain TEXT PRIMARY KEY,
        pattern TEXT NOT NULL,
        sample_count INTEGER NOT NULL,
        catch_all INTEGER,
        last_checked TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS domain_state (
        host TEXT PRIMARY KEY,
        paused_until TEXT,
        pause_reason TEXT,
        day TEXT,
        count_today INTEGER NOT NULL DEFAULT 0,
        last_request_at TEXT
    );

    CREATE TABLE IF NOT EXISTS run_log (
        id INTEGER PRIMARY KEY,
        ts TEXT NOT NULL,
        stage TEXT NOT NULL,
        level TEXT NOT NULL,
        message TEXT NOT NULL
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS llm_usage (
        day TEXT PRIMARY KEY,
        count INTEGER NOT NULL DEFAULT 0
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS domain_pattern_sample (
        domain TEXT NOT NULL,
        pattern TEXT NOT NULL,
        email TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY(domain, email)
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS outreach (
        id INTEGER PRIMARY KEY,
        person_id INTEGER NOT NULL REFERENCES person(id),
        email TEXT NOT NULL,
        sent_at TEXT NOT NULL,
        channel TEXT NOT NULL,
        outcome TEXT NOT NULL DEFAULT 'none'
            CHECK (outcome IN ('none','reply','bounce','auto_reply','opt_out')),
        follow_up_due TEXT,
        notes TEXT,
        UNIQUE(person_id, email)
    );
    CREATE INDEX IF NOT EXISTS outreach_sent_at_idx ON outreach(sent_at);

    CREATE TABLE IF NOT EXISTS suppression (
        id INTEGER PRIMARY KEY,
        kind TEXT NOT NULL CHECK (kind IN ('email','domain')),
        value TEXT NOT NULL,
        created_at TEXT NOT NULL,
        UNIQUE(kind, value)
    );
    """,
]


def _migration_add_job_intel_columns(conn: sqlite3.Connection) -> None:
    """Add job-intel columns to `job`. Idempotent - safe on live and fresh DBs."""
    existing = {row[1] for row in conn.execute("PRAGMA table_info(job)").fetchall()}
    cols = {
        "description": "TEXT",
        "salary_min": "INTEGER",
        "salary_max": "INTEGER",
        "salary_currency": "TEXT",
        "salary_period": "TEXT",
        "salary_source": "TEXT",
        "salary_raw": "TEXT",
        "salary_evidence_url": "TEXT",
        "salary_retrieved_at": "TEXT",
        "salary_extraction_method": "TEXT",
        "salary_search_status": "TEXT",
        "tech_stack_json": "TEXT",
        "reputation_score": "REAL",
        "reputation_signals_json": "TEXT",
        "enriched_at": "TEXT",
    }
    for name, sqltype in cols.items():
        if name not in existing:
            conn.execute(f"ALTER TABLE job ADD COLUMN {name} {sqltype}")
    conn.commit()


MIGRATIONS.append(_migration_add_job_intel_columns)


def _migration_add_profile_id_columns(conn: sqlite3.Connection) -> None:
    """Add profile_id to per-profile tables. Idempotent.

    Mirrors the columns that profiles.ensure_schema overlays on the live DB,
    but registers them as a formal migration so a fresh init-db is complete.
    """
    for table in (
        "company",
        "job",
        "person",
        "email_candidate",
        "outreach",
        "run_log",
    ):
        cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if cols and "profile_id" not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN profile_id TEXT")
            conn.execute(
                f"CREATE INDEX IF NOT EXISTS idx_{table}_profile ON {table}(profile_id)"
            )
            conn.execute(
                f"UPDATE {table} SET profile_id='default' WHERE profile_id IS NULL"
            )
    conn.commit()


MIGRATIONS.append(_migration_add_profile_id_columns)


def _migration_add_job_intel_llm(conn: sqlite3.Connection) -> None:
    """Add job-intel LLM columns (level, india_eligible, resume_match, reasoning)."""
    existing = {row[1] for row in conn.execute("PRAGMA table_info(job)").fetchall()}
    for name, sqltype in {
        "seniority": "TEXT",
        "india_eligible": "INTEGER",
        "resume_match_score": "REAL",
        "intel_reasoning": "TEXT",
    }.items():
        if name not in existing:
            conn.execute(f"ALTER TABLE job ADD COLUMN {name} {sqltype}")
    conn.commit()


MIGRATIONS.append(_migration_add_job_intel_llm)


def _migration_add_llm_classified_at(conn: sqlite3.Connection) -> None:
    """Add llm_classified_at marker so classification is resumable."""
    existing = {row[1] for row in conn.execute("PRAGMA table_info(job)").fetchall()}
    if "llm_classified_at" not in existing:
        conn.execute("ALTER TABLE job ADD COLUMN llm_classified_at TEXT")
        # Backfill: rows that already have india_eligible set were classified
        conn.execute(
            "UPDATE job SET llm_classified_at = COALESCE(last_seen, '') "
            "WHERE india_eligible IS NOT NULL"
        )
    conn.commit()


MIGRATIONS.append(_migration_add_llm_classified_at)


def _migration_add_research_trajectory(conn: sqlite3.Connection) -> None:
    """Persist bounded search/research runs without storing secrets."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS research_run (
            id TEXT PRIMARY KEY,
            company_id INTEGER REFERENCES company(id),
            profile_id TEXT,
            started_at TEXT NOT NULL,
            finished_at TEXT,
            stop_reason TEXT,
            queries_used INTEGER NOT NULL DEFAULT 0,
            hits_seen INTEGER NOT NULL DEFAULT 0,
            pages_fetched INTEGER NOT NULL DEFAULT 0,
            llm_tokens INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS research_event (
            id INTEGER PRIMARY KEY,
            run_id TEXT NOT NULL REFERENCES research_run(id),
            sequence INTEGER NOT NULL,
            kind TEXT NOT NULL,
            provider TEXT,
            query TEXT,
            url TEXT,
            parent_url TEXT,
            rank INTEGER,
            payload_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE(run_id, sequence)
        );
        CREATE INDEX IF NOT EXISTS research_event_run_idx
            ON research_event(run_id, sequence);
        """
    )
    conn.commit()


MIGRATIONS.append(_migration_add_research_trajectory)


def _migration_add_research_edges(conn: sqlite3.Connection) -> None:
    """Persist explicit website/person/contact edges for explainable research."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS research_edge (
            id INTEGER PRIMARY KEY,
            run_id TEXT NOT NULL REFERENCES research_run(id),
            from_kind TEXT NOT NULL,
            from_value TEXT NOT NULL,
            to_kind TEXT NOT NULL,
            to_value TEXT NOT NULL,
            reason TEXT NOT NULL,
            query TEXT,
            url TEXT,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS research_edge_run_idx
            ON research_edge(run_id, id);
        """
    )
    conn.commit()


MIGRATIONS.append(_migration_add_research_edges)


def _migration_add_salary_provenance(conn: sqlite3.Connection) -> None:
    """Add salary provenance columns to databases created before live pay research."""
    existing = {row[1] for row in conn.execute("PRAGMA table_info(job)").fetchall()}
    for name, sqltype in {
        "salary_raw": "TEXT",
        "salary_evidence_url": "TEXT",
        "salary_retrieved_at": "TEXT",
        "salary_extraction_method": "TEXT",
        "salary_search_status": "TEXT",
    }.items():
        if name not in existing:
            conn.execute(f"ALTER TABLE job ADD COLUMN {name} {sqltype}")
    conn.commit()


MIGRATIONS.append(_migration_add_salary_provenance)


def _migration_add_draft_table(conn: sqlite3.Connection) -> None:
    """Create the draft table for review/reporting on existing databases."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS draft (
            id INTEGER PRIMARY KEY,
            person_id INTEGER REFERENCES person(id),
            job_id INTEGER REFERENCES job(id),
            email_candidate_id INTEGER,
            subject TEXT NOT NULL,
            body TEXT NOT NULL,
            evidence_used_json TEXT NOT NULL DEFAULT '[]',
            quality_notes TEXT,
            draft_path TEXT,
            created_at TEXT NOT NULL,
            profile_id TEXT
        );
        """
    )
    conn.commit()


MIGRATIONS.append(_migration_add_draft_table)


def _migration_add_llm_exhausted(conn: sqlite3.Connection) -> None:
    """Track daily remote LLM exhaustion so callers stay local for the rest of the day."""
    existing = {row[1] for row in conn.execute("PRAGMA table_info(llm_usage)").fetchall()}
    if "remote_exhausted" not in existing:
        conn.execute(
            "ALTER TABLE llm_usage ADD COLUMN remote_exhausted INTEGER NOT NULL DEFAULT 0"
        )
    conn.commit()


MIGRATIONS.append(_migration_add_llm_exhausted)


def connect(path: str | Path) -> sqlite3.Connection:
    """Open a SQLite database with WAL, busy timeout, and foreign-key enforcement enabled."""
    database_path = str(path)
    if database_path != ":memory:":
        target = Path(database_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.name == "konnekt.db" and not target.exists():
            legacy = target.with_name("leadforge.db")
            if legacy.is_file():
                src_conn = sqlite3.connect(str(legacy), timeout=30.0)
                dst_conn = sqlite3.connect(str(target), timeout=30.0)
                try:
                    src_conn.backup(dst_conn)
                finally:
                    dst_conn.close()
                    src_conn.close()
    conn = sqlite3.connect(database_path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def schema_version(conn: sqlite3.Connection) -> int:
    table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_version'"
    ).fetchone()
    if table is None:
        return 0
    row = conn.execute("SELECT COALESCE(MAX(version), 0) AS version FROM schema_version").fetchone()
    return int(row["version"])


def init_schema(conn: sqlite3.Connection) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
    current = schema_version(conn)
    for version, migration in enumerate(MIGRATIONS, start=1):
        if version > current:
            if isinstance(migration, str):
                conn.executescript(migration)
            else:
                migration(conn)
            conn.execute("DELETE FROM schema_version")
            conn.execute("INSERT INTO schema_version(version) VALUES (?)", (version,))
            conn.commit()
