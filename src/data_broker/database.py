"""
SQLAlchemy 2.x engine + session factory.
Uses SQLite for the prototype; swap DATABASE_URL to PostgreSQL for Azure deployment.
"""
from __future__ import annotations

from collections.abc import Generator

from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from data_broker.config import get_settings


class Base(DeclarativeBase):
    pass


_engine = None
_SessionLocal = None


def get_engine():
    global _engine
    if _engine is None:
        settings = get_settings()
        connect_args = {}
        if settings.database_url.startswith("sqlite"):
            connect_args["check_same_thread"] = False
        _engine = create_engine(
            settings.database_url,
            connect_args=connect_args,
            echo=settings.debug,
        )
        # Enable WAL mode for SQLite for better concurrency
        if settings.database_url.startswith("sqlite"):

            @event.listens_for(_engine, "connect")
            def set_wal_mode(dbapi_conn, _):
                cursor = dbapi_conn.cursor()
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.close()

    return _engine


def get_session_factory():
    global _SessionLocal
    if _SessionLocal is None:
        _SessionLocal = sessionmaker(
            bind=get_engine(),
            autocommit=False,
            autoflush=False,
        )
    return _SessionLocal


def init_db() -> None:
    """Create all tables and apply additive schema migrations."""
    from data_broker.models import db as _  # noqa: F401 — ensure models are registered

    engine = get_engine()
    Base.metadata.create_all(bind=engine)
    _run_migrations(engine)


def _run_migrations(engine) -> None:
    """
    Apply additive column additions for existing databases that pre-date a model change.
    Uses direct SQL because SQLAlchemy's create_all() skips existing tables.
    Each ALTER TABLE is wrapped in a try/except; the column already existing is fine.
    """
    from sqlalchemy import inspect, text

    insp = inspect(engine)

    # A5: pii_tags on interactions (added 2026-06)
    try:
        cols = {c["name"] for c in insp.get_columns("interactions")}
        if "pii_tags" not in cols:
            with engine.connect() as conn:
                conn.execute(text("ALTER TABLE interactions ADD COLUMN pii_tags JSON"))
                conn.commit()
    except Exception:
        pass  # table may not exist yet (fresh install handled by create_all)

    # B3: ttl column on contacts and interactions (ADR-008)
    for table in ("contacts", "interactions"):
        try:
            cols = {c["name"] for c in insp.get_columns(table)}
            if "ttl" not in cols:
                with engine.connect() as conn:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN ttl DATETIME"))
                    conn.commit()
        except Exception:
            pass

    # B7: prev_hash + entry_hash on audit_log (tamper-evident chain)
    try:
        cols = {c["name"] for c in insp.get_columns("audit_log")}
        if "prev_hash" not in cols:
            with engine.connect() as conn:
                conn.execute(text("ALTER TABLE audit_log ADD COLUMN prev_hash VARCHAR(64)"))
                conn.execute(text("ALTER TABLE audit_log ADD COLUMN entry_hash VARCHAR(64)"))
                conn.commit()
    except Exception:
        pass


def get_db() -> Generator[Session, None, None]:
    """FastAPI dependency: yields a SQLAlchemy session."""
    session_factory = get_session_factory()
    db = session_factory()
    try:
        yield db
    finally:
        db.close()
