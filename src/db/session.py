"""
Database Session & Connection Management (TASK-FS6)
Supports Supabase / PostgreSQL with automatic SQLite local fallback.
"""
from __future__ import annotations

import os
import re
import logging
import threading
from pathlib import Path
from typing import Generator
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from dotenv import load_dotenv
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker, Session
from src.db.models import Base
import src.db.benchmark_models  # noqa: F401

load_dotenv()

logger = logging.getLogger("ai_engineer.db")

_URL_SECRET_RE = re.compile(r"://([^:/@\s]+):([^@\s]+)@")


def _redact_secrets(text: str) -> str:
    return _URL_SECRET_RE.sub(r"://\1:***@", str(text))


def _can_import_psycopg3() -> bool:
    try:
        import psycopg  # noqa: F401
        return True
    except Exception:
        return False


def _can_import_psycopg2() -> bool:
    try:
        import psycopg2  # noqa: F401
        return True
    except Exception:
        return False


def _normalize_db_url(raw_url: str) -> str:
    url = raw_url.strip().strip("'\"")
    if "://" in url:
        raw_scheme, rest = url.split("://", 1)
        scheme_lower = raw_scheme.lower()
        if scheme_lower == "postgres+psycopg2":
            url = f"postgresql+psycopg2://{rest}"
        elif scheme_lower in (
            "postgres",
            "postgresql+psycopg",
            "postgres+psycopg",
            "postgresql+psycopg_async",
            "postgres+psycopg_async",
        ):
            if scheme_lower == "postgres" or not _can_import_psycopg3():
                url = f"postgresql://{rest}"
        elif scheme_lower != raw_scheme:
            url = f"{scheme_lower}://{rest}"

    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        is_supabase = host.endswith(".supabase.co") or host.endswith(".supabase.com")
        if parsed.scheme.startswith("postgresql") and is_supabase:
            params = dict(parse_qsl(parsed.query, keep_blank_values=True))
            if "sslmode" not in params:
                params["sslmode"] = "require"
                url = urlunsplit(
                    (
                        parsed.scheme,
                        parsed.netloc,
                        parsed.path,
                        urlencode(params),
                        parsed.fragment,
                    )
                )
    except Exception:
        # Leave unparseable URLs untouched; engine creation handles errors safely.
        pass

    return url


def _resolve_sqlalchemy_db_url(raw_url: str) -> str:
    """
    Resolve a SQLAlchemy-safe PostgreSQL URL.

    SQLAlchemy 2.1+ defaults bare ``postgresql://`` URLs to ``psycopg`` (v3)
    instead of ``psycopg2``. When only ``psycopg2`` is installed, bind
    explicitly to ``postgresql+psycopg2://`` so engine creation works on both
    SQLAlchemy 2.0 and 2.1+.
    """
    url = _normalize_db_url(raw_url)
    if url.startswith("postgresql://") and not _can_import_psycopg3() and _can_import_psycopg2():
        return "postgresql+psycopg2://" + url[len("postgresql://"):]
    return url


def get_database_url() -> str:
    """
    Resolve the database URL from environment variables or fallback to SQLite.
    Normalizes 'postgres://' to 'postgresql://' for SQLAlchemy compatibility.
    """
    db_url = os.getenv("SUPABASE_DB_URL") or os.getenv("DATABASE_URL")
    if db_url:
        return _normalize_db_url(db_url)

    data_dir = Path("data")
    data_dir.mkdir(parents=True, exist_ok=True)
    sqlite_path = data_dir / "ai_engineer.db"
    return f"sqlite:///{sqlite_path.as_posix()}"


def get_benchmark_readonly_db_url() -> str:
    """Dedicated read-only DB role URL for the benchmark page (`benchmark_reader`)."""
    raw = os.getenv("BENCHMARK_READONLY_DATABASE_URL", "").strip()
    return _normalize_db_url(raw) if raw else get_database_url()


def get_benchmark_importer_db_url() -> str:
    """Dedicated writer DB role URL ONLY for the snapshot_importer CLI (`benchmark_importer`)."""
    raw = os.getenv("BENCHMARK_IMPORTER_DATABASE_URL", "").strip()
    return _normalize_db_url(raw) if raw else get_database_url()


DATABASE_URL = get_database_url()


def validate_database_url(db_url: str) -> tuple[bool, str | None]:
    """
    Validate database URL format without exposing credentials.
    Returns (is_valid, error_reason).
    """
    if not db_url or not db_url.strip():
        return False, "Database URL is empty"
    if db_url.startswith("sqlite"):
        return True, None
    try:
        parsed = urlsplit(db_url)
    except Exception as err:
        return False, f"Malformed database URL: {type(err).__name__}"

    if not parsed.scheme.startswith("postgresql"):
        return False, f"Unsupported database scheme '{parsed.scheme}'"
    if not parsed.hostname:
        return False, "Missing hostname in database URL"
    try:
        _ = parsed.port
    except ValueError:
        return False, "Invalid port in database URL"
    if not parsed.path or parsed.path == "/":
        return False, "Missing database name in URL path"
    return True, None


def _allow_sqlite_fallback() -> bool:
    from src.config.settings import get_settings

    raw = os.getenv("ALLOW_SQLITE_FALLBACK")
    if raw is not None:
        return raw.strip().lower() in ("1", "true", "yes")
    return get_settings().effective_allow_sqlite_fallback


def _sqlite_fallback_engine(sqlite_opts: dict):
    data_dir = Path("data")
    data_dir.mkdir(parents=True, exist_ok=True)
    sqlite_path = data_dir / "ai_engineer.db"
    return create_engine(
        f"sqlite:///{sqlite_path.as_posix()}",
        connect_args={"check_same_thread": False},
        execution_options=sqlite_opts,
        echo=False,
    )


def create_active_engine(
    db_url: str,
    allow_fallback: bool | None = None,
    probe_connection: bool = False,
):
    """
    Create SQLAlchemy engine cleanly without blocking module import on network I/O.
    Validates URL format, sets connect_timeout=5, and respects ALLOW_SQLITE_FALLBACK
    when engine creation (or an explicit connection probe) fails.
    """
    from sqlalchemy import event

    db_url = _normalize_db_url(db_url) if db_url else db_url
    sqlite_opts = {"schema_translate_map": {"benchmark": None}}
    if db_url.startswith("sqlite"):
        eng = create_engine(
            db_url,
            connect_args={"check_same_thread": False},
            execution_options=sqlite_opts,
            echo=False,
        )

        @event.listens_for(eng, "connect")
        def _set_sqlite_wal(dbapi_conn, _conn_record):
            try:
                cur = dbapi_conn.cursor()
                cur.execute("PRAGMA journal_mode=WAL")
                cur.close()
            except Exception:
                pass

        return eng

    is_valid, reason = validate_database_url(db_url)
    if not is_valid:
        can_fallback = _allow_sqlite_fallback() if allow_fallback is None else allow_fallback
        logger.error(
            "Invalid database URL configuration (%s): %s.",
            reason,
            _redact_secrets(db_url),
        )
        if not can_fallback:
            raise ValueError(f"Invalid database URL configuration: {reason}")
        return _sqlite_fallback_engine(sqlite_opts)

    try:
        engine_url = _resolve_sqlalchemy_db_url(db_url)
        remote_engine = create_engine(
            engine_url,
            pool_size=5,
            max_overflow=5,
            pool_timeout=10,
            pool_pre_ping=True,
            pool_recycle=300,
            connect_args={"connect_timeout": 5},
            echo=False,
        )
        if probe_connection:
            with remote_engine.connect():
                pass
        return remote_engine
    except Exception as err:
        can_fallback = _allow_sqlite_fallback() if allow_fallback is None else allow_fallback
        if not can_fallback:
            logger.error(
                "Remote database setup failed (%s) and ALLOW_SQLITE_FALLBACK=false; failing fast.",
                _redact_secrets(err),
            )
            raise
        logger.warning(
            "Remote database setup failed (%s). Falling back to local SQLite (dev/test mode only).",
            _redact_secrets(err),
        )
        return _sqlite_fallback_engine(sqlite_opts)


engine = create_active_engine(DATABASE_URL)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

_read_url = get_benchmark_readonly_db_url()
benchmark_read_engine = engine if _read_url == DATABASE_URL else create_active_engine(_read_url)
BenchmarkReadSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=benchmark_read_engine)


def _migrate_benchmark_columns(target_engine) -> None:
    """Safely adds newly introduced benchmark columns to existing research_repos table if absent."""
    from sqlalchemy import inspect, text
    try:
        inspector = inspect(target_engine)
        if "research_repos" not in inspector.get_table_names():
            return
        existing_cols = {col["name"] for col in inspector.get_columns("research_repos")}
        cols_to_add = [
            ("cve_id", "VARCHAR(50)"),
            ("user_cwe", "VARCHAR(50)"),
            ("repo_type", "VARCHAR(50) DEFAULT 'cve_fix'"),
            ("fix_commit", "VARCHAR(64)"),
            ("parent_commit", "VARCHAR(64)"),
            ("label_quality", "VARCHAR(20) DEFAULT 'provisional'"),
            ("is_excluded", "BOOLEAN DEFAULT 0"),
            ("exclusion_reason", "TEXT"),
            ("job_stage", "VARCHAR(50) DEFAULT 'done'"),
            ("job_progress", "FLOAT DEFAULT 1.0"),
            ("job_error", "TEXT"),
            ("last_heartbeat", "DATETIME"),
            ("ignored_candidates", "JSON DEFAULT '[]'"),
            ("scope_override", "JSON"),
        ]
        with target_engine.connect() as conn:
            for col_name, col_type in cols_to_add:
                if col_name not in existing_cols:
                    conn.execute(text(f"ALTER TABLE research_repos ADD COLUMN {col_name} {col_type}"))
                    conn.commit()
            if "benchmark_runs" in inspector.get_table_names():
                run_cols = {col["name"] for col in inspector.get_columns("benchmark_runs")}
                if "run_metadata" not in run_cols:
                    conn.execute(text("ALTER TABLE benchmark_runs ADD COLUMN run_metadata JSON DEFAULT '{}'"))
                    conn.commit()
                if "run_version" not in run_cols:
                    conn.execute(text("ALTER TABLE benchmark_runs ADD COLUMN run_version INTEGER DEFAULT 1"))
                    conn.commit()
                if "is_superseded" not in run_cols:
                    conn.execute(text("ALTER TABLE benchmark_runs ADD COLUMN is_superseded BOOLEAN DEFAULT 0"))
                    conn.commit()
            if "benchmark_metrics" in inspector.get_table_names():
                met_cols = {col["name"] for col in inspector.get_columns("benchmark_metrics")}
                if "run_version" not in met_cols:
                    conn.execute(text("ALTER TABLE benchmark_metrics ADD COLUMN run_version INTEGER DEFAULT 1"))
                    conn.commit()
                if "is_superseded" not in met_cols:
                    conn.execute(text("ALTER TABLE benchmark_metrics ADD COLUMN is_superseded BOOLEAN DEFAULT 0"))
                    conn.commit()
    except Exception as e:
        logger.debug("Benchmark column migration skipped or failed: %s", e)


def _migrate_indexing_jobs_columns(target_engine) -> None:
    from sqlalchemy import inspect, text
    try:
        inspector = inspect(target_engine)
        if "indexing_jobs" not in inspector.get_table_names():
            return
        existing_cols = {col["name"] for col in inspector.get_columns("indexing_jobs")}
        cols_to_add = [
            ("progress", "FLOAT DEFAULT 0.0"),
            ("total_files", "INTEGER DEFAULT 0"),
            ("processed_files", "INTEGER DEFAULT 0"),
        ]
        with target_engine.connect() as conn:
            for col_name, col_type in cols_to_add:
                if col_name not in existing_cols:
                    conn.execute(text(f"ALTER TABLE indexing_jobs ADD COLUMN {col_name} {col_type}"))
                    conn.commit()
    except Exception as e:
        logger.debug("indexing_jobs column migration skipped or failed: %s", e)


def _migrate_tenant_columns(target_engine) -> None:
    """Safely add tenant_id column to core application tables if upgrading an existing DB."""
    from sqlalchemy import inspect, text

    tables = ("repositories", "analysis_runs", "eval_experiments", "user_feedback", "audit_logs")
    try:
        inspector = inspect(target_engine)
        existing_tables = set(inspector.get_table_names())
        with target_engine.begin() as conn:
            for tbl in tables:
                if tbl not in existing_tables:
                    continue
                cols = {c["name"] for c in inspector.get_columns(tbl)}
                if "tenant_id" not in cols:
                    conn.execute(
                        text(f"ALTER TABLE {tbl} ADD COLUMN tenant_id VARCHAR(128) NOT NULL DEFAULT 'default'")
                    )
    except Exception as e:
        logger.debug("Tenant column migration notice: %s", e)


_PRIMARY_INITIALIZED = False
_PRIMARY_INIT_LOCK = threading.Lock()


def init_db(target_engine=None) -> None:
    """
    Initialize database schema (create all tables if they do not exist).
    """
    global _PRIMARY_INITIALIZED, engine
    from sqlalchemy import text
    active_engine = target_engine or engine
    logger.info("Initializing database tables on engine: %s", _redact_secrets(active_engine.url))
    if active_engine.dialect.name == "postgresql":
        try:
            with active_engine.connect() as conn:
                row = conn.execute(
                    text(
                        "SELECT to_regclass('public.alembic_version'), "
                        "to_regclass('public.users'), "
                        "to_regclass('public.analysis_jobs'), "
                        "to_regclass('public.managed_repositories'), "
                        "to_regclass('public.vector_collections'), "
                        "to_regclass('public.code_chunk_vectors'), "
                        "to_regclass('benchmark.research_repos')"
                    )
                ).fetchone()
                if row and all(r is not None for r in row):
                    if active_engine is engine:
                        _PRIMARY_INITIALIZED = True
                    logger.info("PostgreSQL schema verified via Alembic; skipping redundant DDL checks.")
                    return
        except Exception as err:
            if target_engine is None and _allow_sqlite_fallback():
                logger.warning(
                    "PostgreSQL unreachable during init_db (%s); switching active engine to local SQLite fallback.",
                    _redact_secrets(err),
                )
                active_engine = _sqlite_fallback_engine({"schema_translate_map": {"benchmark": None}})
                engine = active_engine
                SessionLocal.configure(bind=active_engine)
        if active_engine.dialect.name == "postgresql":
            with active_engine.begin() as conn:
                conn.execute(text("CREATE SCHEMA IF NOT EXISTS benchmark"))
    Base.metadata.create_all(bind=active_engine)
    _migrate_tenant_columns(active_engine)
    _migrate_benchmark_columns(active_engine)
    _migrate_indexing_jobs_columns(active_engine)
    if active_engine is engine:
        _PRIMARY_INITIALIZED = True


def get_store_session_factory(db_path: str | None = None):
    """
    Return `(SessionFactory, local_engine_or_None)` for unified store classes.
    When `db_path` is None, uses the primary `SessionLocal` (PostgreSQL in prod).
    When `db_path` is explicitly provided (e.g. unit tests in tmp_path), creates an
    isolated SQLite engine for that path with core tables initialized.
    """
    if not db_path:
        if not _PRIMARY_INITIALIZED:
            with _PRIMARY_INIT_LOCK:
                if not _PRIMARY_INITIALIZED:
                    init_db(engine)
        return SessionLocal, None

    parent = os.path.dirname(os.path.abspath(db_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    sqlite_url = f"sqlite:///{Path(db_path).resolve().as_posix()}"
    local_engine = create_engine(
        sqlite_url,
        connect_args={"check_same_thread": False},
        execution_options={"schema_translate_map": {"benchmark": None}},
        echo=False,
    )
    Base.metadata.create_all(bind=local_engine)
    return sessionmaker(autocommit=False, autoflush=False, bind=local_engine), local_engine


def get_db() -> Generator[Session, None, None]:
    """
    FastAPI dependency yielding a thread-safe database session.
    """
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def get_benchmark_read_db() -> Generator[Session, None, None]:
    """
    Read-only DB dependency for benchmark read APIs.
    Uses BENCHMARK_READONLY_DATABASE_URL (benchmark_reader role) and enforces
    read-only transaction/connection mode at the driver level.
    """
    from sqlalchemy import text
    db = BenchmarkReadSessionLocal()
    try:
        dialect = db.bind.dialect.name if db.bind is not None else ""
        if dialect == "sqlite":
            db.execute(text("PRAGMA query_only = ON"))
        elif dialect == "postgresql":
            db.execute(text("SET TRANSACTION READ ONLY"))
        yield db
    finally:
        if db.bind is not None and db.bind.dialect.name == "sqlite":
            try:
                db.execute(text("PRAGMA query_only = OFF"))
            except Exception:
                pass
        try:
            db.rollback()
        except Exception:
            pass
        db.close()


def get_benchmark_importer_session() -> tuple[Any, Session]:
    """
    Returns (importer_engine, session) using BENCHMARK_IMPORTER_DATABASE_URL
    (dedicated writer role ONLY for snapshot_importer CLI).
    """
    imp_url = get_benchmark_importer_db_url()
    imp_engine = engine if imp_url == DATABASE_URL else create_active_engine(imp_url)
    ImpSession = sessionmaker(autocommit=False, autoflush=False, bind=imp_engine)
    return imp_engine, ImpSession()
