# -*- coding: utf-8 -*-
"""Alembic environment.

This module uses the project's single ORM Base from backend.database.orm_base.
Importing that module and the models has no database/settings side effects.
Alembic never imports backend.config or the runtime database engine and only
uses the URL explicitly supplied through the Alembic Config.
"""
import os
import sys
from logging.config import fileConfig
from pathlib import Path

from sqlalchemy import engine_from_config, pool
from alembic import context

# Project root: backend/alembic/env.py -> backend/alembic -> backend -> root.
PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

# The unique project Base and all model registrations.
from backend.database.orm_base import Base  # noqa: E402
from backend import models  # noqa: E402,F401  (registers all ORM models)

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _database_url() -> str:
    """Return an explicitly configured URL, never an application default."""
    url = (config.get_main_option('sqlalchemy.url', '') or '').strip()
    if not url:
        raise RuntimeError(
            'Alembic sqlalchemy.url is empty. Supply an explicit temporary '
            'SQLite URL via the Alembic Config; refusing to use a project '
            'application database.'
        )
    return url


def run_migrations_offline() -> None:
    """Run migrations in offline mode using the explicit configured URL."""
    context.configure(
        url=_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={'paramstyle': 'named'},
        render_as_batch=True,
        compare_type=True,
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations online using the explicit configured URL."""
    configuration = config.get_section(config.config_ini_section, {})
    configuration['sqlalchemy.url'] = _database_url()
    connectable = engine_from_config(
        configuration,
        prefix='sqlalchemy.',
        poolclass=pool.NullPool,
    )

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            render_as_batch=True,
            compare_type=True,
        )

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()