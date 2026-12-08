from sqlalchemy import select
from sqlalchemy.orm import Session

from enterprisesim.db import make_engine
from enterprisesim.models import Company


def test_seeded_database_copies_are_isolated(
    tmp_path, seeded_database_template, sqlite_database_copy,
    sqlite_database_cleanup,
):
    first_path = tmp_path / "first.db"
    second_path = tmp_path / "second.db"
    sqlite_database_copy(seeded_database_template, first_path)
    sqlite_database_copy(seeded_database_template, second_path)

    first_engine = make_engine(f"sqlite:///{first_path.as_posix()}")
    try:
        with Session(first_engine) as session:
            company = session.scalar(select(Company))
            company.employee_count = 351
            session.commit()
    finally:
        first_engine.dispose()

    second_engine = make_engine(f"sqlite:///{second_path.as_posix()}")
    try:
        with Session(second_engine) as session:
            assert session.scalar(select(Company.employee_count)) == 350
    finally:
        second_engine.dispose()
        sqlite_database_cleanup(first_path)
        sqlite_database_cleanup(second_path)
