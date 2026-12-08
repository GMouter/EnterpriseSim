import sqlite3
from pathlib import Path

import pytest
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from enterprisesim.config import load_config
from enterprisesim.db import initialize_database, make_engine
from enterprisesim.seed import seed_database


SCENARIO_MODULES = {
    "test_commercial_events.py",
    "test_credit.py",
    "test_demand.py",
    "test_inventory.py",
    "test_mrp.py",
    "test_orders.py",
    "test_pricing.py",
    "test_procurement.py",
    "test_quotation.py",
}
UNIT_MODULES = {"test_config.py", "test_economic_ensemble.py"}
UNIT_TESTS = {
    "test_active_manufacturing.py": {"test_config_validation_and_legacy_snapshot"},
    "test_database.py": {"test_in_memory_initialisation_is_rejected"},
    "test_design_comparison.py": {
        "test_cascading_yield_and_setup",
        "test_configuration_rejects_bad_values",
    },
    "test_economics.py": {
        "test_configuration_and_invalid_matrices",
        "test_calendar_and_rate_transform",
        "test_reproducibility_independence_positive_values",
        "test_shock_timing_recovery_and_scenario_isolation",
        "test_relationships_over_multiple_seeds",
        "test_lagged_inflation_rate_wage_and_fx_links",
    },
}


def _copy_sqlite_database(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    source_connection = sqlite3.connect(source)
    destination_connection = sqlite3.connect(destination)
    try:
        source_connection.backup(destination_connection)
    finally:
        destination_connection.close()
        source_connection.close()


def _remove_sqlite_database(path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        Path(f"{path}{suffix}").unlink(missing_ok=True)


def pytest_collection_modifyitems(items):
    for item in items:
        module_name = item.path.name
        test_name = getattr(item, "originalname", item.name)
        if module_name in SCENARIO_MODULES:
            category = "scenario"
        elif module_name in UNIT_MODULES or test_name in UNIT_TESTS.get(module_name, set()):
            category = "unit"
        else:
            category = "integration"
        item.add_marker(getattr(pytest.mark, category))


@pytest.fixture(scope="session")
def database_templates(tmp_path_factory):
    directory = tmp_path_factory.mktemp("database-templates")
    schema_path = directory / "schema.db"
    initialize_database(f"sqlite:///{schema_path.as_posix()}")

    seeded_path = directory / "seeded.db"
    _copy_sqlite_database(schema_path, seeded_path)
    engine = make_engine(f"sqlite:///{seeded_path.as_posix()}")
    try:
        with Session(engine) as session:
            seed_database(session, load_config())
    finally:
        engine.dispose()
    templates = {"schema": schema_path, "seeded": seeded_path}
    try:
        yield templates
    finally:
        _remove_sqlite_database(schema_path)
        _remove_sqlite_database(seeded_path)


@pytest.fixture(scope="session")
def seeded_database_template(database_templates):
    return database_templates["seeded"]


@pytest.fixture(scope="session")
def sqlite_database_copy():
    return _copy_sqlite_database


@pytest.fixture(scope="session")
def sqlite_database_cleanup():
    return _remove_sqlite_database


@pytest.fixture
def db_url(tmp_path, sqlite_database_cleanup):
    database_path = tmp_path / "test.db"
    try:
        yield f"sqlite:///{database_path.as_posix()}"
    finally:
        sqlite_database_cleanup(database_path)


@pytest.fixture
def engine(db_url, database_templates, sqlite_database_copy):
    sqlite_database_copy(database_templates["schema"], Path(make_url(db_url).database))
    engine = make_engine(db_url)
    yield engine
    engine.dispose()


@pytest.fixture
def seeded(db_url, database_templates, sqlite_database_copy):
    sqlite_database_copy(database_templates["seeded"], Path(make_url(db_url).database))
    engine = make_engine(db_url)
    try:
        yield engine
    finally:
        engine.dispose()
