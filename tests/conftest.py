import pytest
from sqlalchemy.orm import Session

from enterprisesim.config import load_config
from enterprisesim.db import initialize_database, make_engine
from enterprisesim.seed import seed_database


@pytest.fixture
def db_url(tmp_path):
    return f"sqlite:///{(tmp_path / 'test.db').as_posix()}"


@pytest.fixture
def engine(db_url):
    initialize_database(db_url)
    engine = make_engine(db_url)
    yield engine
    engine.dispose()


@pytest.fixture
def seeded(engine):
    with Session(engine) as session:
        seed_database(session, load_config())
    return engine
