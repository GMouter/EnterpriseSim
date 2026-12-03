"""Engine construction and migration entry point."""

import os
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine, event
from sqlalchemy.engine import make_url

DEFAULT_URL = "sqlite:///enterprisesim.db"


def database_url() -> str:
    return os.environ.get("ENTERPRISESIM_DATABASE_URL", DEFAULT_URL)


def make_engine(url: str) -> Engine:
    engine = create_engine(url)
    if engine.dialect.name == "sqlite":
        @event.listens_for(engine, "connect")
        def enable_foreign_keys(dbapi_connection, connection_record) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()
    return engine


def initialize_database(url: str) -> None:
    parsed = make_url(url)
    if parsed.get_backend_name() == "sqlite" and (
        parsed.database in (None, "", ":memory:") or parsed.query.get("mode") == "memory"
    ):
        raise ValueError("database initialisation requires a persistent SQLite database")
    migration_dir = Path(__file__).resolve().parent / "migrations"
    if not migration_dir.is_dir():
        raise RuntimeError(f"Migration directory not found: {migration_dir}")
    config = Config()
    config.set_main_option("script_location", str(migration_dir))
    engine = make_engine(url)
    try:
        with engine.connect() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "head")
    finally:
        engine.dispose()
