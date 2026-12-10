import os
import uuid

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import event, inspect
from sqlalchemy.engine import make_url

from enterprisesim.db import make_engine


def _migration(connection, direction, revision):
    config = Config("alembic.ini")
    config.attributes["connection"] = connection
    getattr(command, direction)(config, revision)


@pytest.fixture(scope="module")
def postgresql_test_engine():
    dsn = os.environ.get("ENTERPRISESIM_POSTGRES_TEST_DSN")
    if os.environ.get("ENTERPRISESIM_RUN_POSTGRES_TESTS") != "1":
        pytest.skip("set ENTERPRISESIM_RUN_POSTGRES_TESTS=1 to opt in")
    if not dsn:
        pytest.fail("ENTERPRISESIM_POSTGRES_TEST_DSN is required when PostgreSQL tests are enabled")

    url = make_url(dsn)
    if url.get_backend_name() != "postgresql":
        pytest.fail("PostgreSQL test DSN must use a PostgreSQL SQLAlchemy dialect")
    if not url.database or not url.database.lower().endswith("_test"):
        pytest.fail("PostgreSQL test database name must end with '_test'")

    try:
        admin_engine = make_engine(dsn)
    except ModuleNotFoundError as exc:
        pytest.skip(f"install the optional PostgreSQL driver to run this test: {exc}")

    try:
        inspector = inspect(admin_engine)
        public_tables = inspector.get_table_names(schema="public")
        public_views = inspector.get_view_names(schema="public")
    except ModuleNotFoundError as exc:
        admin_engine.dispose()
        pytest.skip(f"install the optional PostgreSQL driver to run this test: {exc}")
    if public_tables or public_views:
        admin_engine.dispose()
        pytest.fail("PostgreSQL test database must have no tables or views in public")

    schema = f"enterprisesim_test_{uuid.uuid4().hex}"
    with admin_engine.begin() as connection:
        connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')

    engine = make_engine(dsn)

    def set_isolated_search_path(dbapi_connection, _):
        cursor = dbapi_connection.cursor()
        cursor.execute(f'SET search_path TO "{schema}"')
        cursor.close()

    event.listen(engine, "connect", set_isolated_search_path)
    try:
        with engine.connect() as connection:
            _migration(connection, "upgrade", "head")
        yield engine
        with engine.connect() as connection:
            _migration(connection, "downgrade", "base")
    finally:
        engine.dispose()
        with admin_engine.begin() as connection:
            connection.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        admin_engine.dispose()


@pytest.mark.postgresql
def test_postgresql_migrations_upgrade_and_downgrade(postgresql_test_engine):
    inspector = inspect(postgresql_test_engine)
    assert "manufacturing_execution_runs" in inspector.get_table_names()
    with postgresql_test_engine.connect() as connection:
        result = connection.exec_driver_sql("SELECT version_num FROM alembic_version")
        assert result.scalar_one()
