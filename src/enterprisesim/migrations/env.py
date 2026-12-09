"""Alembic migration environment."""

from alembic import context
from sqlalchemy import engine_from_config, pool

from enterprisesim.models import Base
import enterprisesim.economics.models  # Register economic tables with Alembic.
import enterprisesim.manufacturing.models  # Register planning tables.
import enterprisesim.manufacturing.activation_models
import enterprisesim.commercial.models  # Register commercial supporting tables.
import enterprisesim.commercial.demand_models
import enterprisesim.commercial.pricing_models
import enterprisesim.commercial.quotation_models
import enterprisesim.commercial.order_models
import enterprisesim.commercial.credit_models
import enterprisesim.commercial.event_models
import enterprisesim.inventory.models
import enterprisesim.procurement.models
import enterprisesim.mrp.models
import enterprisesim.scheduling.models
import enterprisesim.execution.models

config = context.config
target_metadata = Base.metadata


def run_migrations_offline():
    context.configure(url=config.get_main_option("sqlalchemy.url"), target_metadata=target_metadata,
                      literal_binds=True, dialect_opts={"paramstyle": "named"})
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online():
    connection = config.attributes.get("connection")
    if connection is not None:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()
    else:
        engine = engine_from_config(config.get_section(config.config_ini_section), prefix="sqlalchemy.",
                                    poolclass=pool.NullPool)
        with engine.connect() as connection:
            context.configure(connection=connection, target_metadata=target_metadata)
            with context.begin_transaction():
                context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
