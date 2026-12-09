"""Alembic migration environment for CodeGuardian unified tables."""
from __future__ import annotations

import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine, pool

import src.db.models  # noqa: F401 — register unified ORM models
from src.db.session import (
    Base,
    _resolve_sqlalchemy_db_url,
    engine as active_engine,
    get_database_url,
)

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _include_object(obj, name, type_, reflected, compare_to):
    # Leave separate benchmark schema tables completely untouched
    if type_ == "table" and getattr(obj, "schema", None) == "benchmark":
        return False
    return True


def _get_url() -> str:
    override = os.getenv("ALEMBIC_DATABASE_URL", "").strip()
    if override:
        return _resolve_sqlalchemy_db_url(override)
    if active_engine is not None:
        return str(active_engine.url)
    return _resolve_sqlalchemy_db_url(get_database_url())


def run_migrations_offline() -> None:
    url = _get_url()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        include_object=_include_object,
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    override = os.getenv("ALEMBIC_DATABASE_URL", "").strip()
    if override:
        resolved_override = _resolve_sqlalchemy_db_url(override)
        connect_args = {"check_same_thread": False} if resolved_override.startswith("sqlite") else {}
        connectable = create_engine(resolved_override, poolclass=pool.NullPool, connect_args=connect_args)
    else:
        connectable = active_engine

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            include_object=_include_object,
        )

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
