import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from decimal import Decimal
from threading import Barrier

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import event, inspect, select
from sqlalchemy.orm import Session

from enterprisesim.execution.evidence import (
    production_operation_execution_report,
    record_operation_execution_event,
    register_outsourced_processing_job,
)
from enterprisesim.execution.models import (
    ExecutionPlanRevision,
    ManufacturingExecutionRun,
    OutsourcedProcessingJob,
    ProductionOperationExecutionEvent,
    ProductionOrder,
    ProductionOrderEvent,
    ProductionOrderOperation,
)
from enterprisesim.execution.service import (
    cancel_released_production_order,
)
from enterprisesim.db import make_engine
from enterprisesim.cli import main
from enterprisesim.models import Supplier
from test_execution_plan_revision import (
    _create_execution_with_horizon,
    _fund_and_release_order,
)
from test_mrp import AS_OF, mrp_reference


RUN_NAME = "operation-evidence-lifecycle"
EVIDENCE_DAY = AS_OF.isoformat()


def _at(hour: int, minute: int = 0) -> datetime:
    return datetime.fromisoformat(f"{EVIDENCE_DAY}T{hour:02}:{minute:02}:00")


@pytest.fixture
def mrp_ready(mrp_reference, tmp_path, sqlite_database_copy, sqlite_database_cleanup):
    database_path = tmp_path / "operation-evidence.db"
    sqlite_database_copy(mrp_reference, database_path)
    engine = make_engine(f"sqlite:///{database_path.as_posix()}")
    event.listen(
        engine,
        "connect",
        lambda connection, _: connection.execute("PRAGMA busy_timeout=30000"),
    )
    try:
        yield engine
    finally:
        engine.dispose()
        sqlite_database_cleanup(database_path)


def _record(
    session: Session,
    order_reference: str,
    sequence: int,
    event_type: str,
    timestamp: datetime,
    key: str,
    **kwargs,
) -> dict[str, object]:
    return record_operation_execution_event(
        session, RUN_NAME, order_reference, sequence,
        event_type, timestamp, key, **kwargs,
    )


def test_internal_and_outsourced_execution_lifecycle_is_immutable_and_dated(
    mrp_ready, capsys,
):
    with Session(mrp_ready) as session:
        _create_execution_with_horizon(session, RUN_NAME)
        session.commit()
    order_reference = _fund_and_release_order(mrp_ready, RUN_NAME)

    with Session(mrp_ready) as session:
        run = session.scalar(select(ManufacturingExecutionRun).where(
            ManufacturingExecutionRun.name == RUN_NAME,
        ))
        order = session.scalar(select(ProductionOrder).where(
            ProductionOrder.execution_run_id == run.id,
            ProductionOrder.reference == order_reference,
        ))
        operations = session.scalars(select(ProductionOrderOperation).where(
            ProductionOrderOperation.production_order_id == order.id,
        ).order_by(ProductionOrderOperation.sequence)).all()
        assert len(operations) >= 3
        external_operation, internal_operation, downstream_operation = operations[:3]
        assert external_operation.outsourced is True
        assert internal_operation.outsourced is False
        assert downstream_operation.sequence == internal_operation.sequence + 1
        supplier = session.scalar(select(Supplier).where(
            Supplier.company_id == run.company_id,
        ).order_by(Supplier.id))
        assert supplier is not None
        revision = session.get(ExecutionPlanRevision, order.plan_revision_id)
        assert revision is not None
        revision_id = revision.id
        external_output = external_operation.output_quantity
        external_input = external_operation.input_quantity
        external_sequence = external_operation.sequence
        internal_input = internal_operation.input_quantity
        first_progress_quantity = (
            internal_input / Decimal("2")
        ).quantize(Decimal("0.000001"))
        if first_progress_quantity <= 0 or first_progress_quantity >= internal_input:
            first_progress_quantity = internal_input - Decimal("0.000001")
        remaining_progress_quantity = internal_input - first_progress_quantity
        internal_output = internal_operation.output_quantity
        internal_machine = internal_operation.machine_hours
        internal_labour = internal_operation.labour_hours
        internal_sequence = internal_operation.sequence
        internal_operation_id = internal_operation.id
        downstream_sequence = downstream_operation.sequence
        supplier_id = supplier.id
        session.commit()

    with Session(mrp_ready) as session:
        with pytest.raises(ValueError, match="linked external processing job"):
            _record(
                session, order_reference, external_sequence, "handoff", _at(8),
                "operation-evidence-missing-job",
                quantity=external_input,
            )
        future = datetime.now().replace(microsecond=0)
        with pytest.raises(ValueError, match="future"):
            _record(
                session, order_reference, internal_sequence, "started",
                future.replace(year=future.year + 1),
                "operation-evidence-future-event",
            )
        session.rollback()

    with Session(mrp_ready) as session:
        job_result = register_outsourced_processing_job(
            session, RUN_NAME, order_reference, external_sequence,
            supplier_id, "EXT-JOB-OP-EVIDENCE-1",
            external_input, "operation_units",
        )
        assert job_result["idempotent_replay"] is False
        job_replay = register_outsourced_processing_job(
            session, RUN_NAME, order_reference, external_sequence,
            supplier_id, "EXT-JOB-OP-EVIDENCE-1",
            external_input, "operation_units",
        )
        assert job_replay["idempotent_replay"] is True
        external_operation_id = session.scalar(select(
            ProductionOrderOperation.id,
        ).where(
            ProductionOrderOperation.production_order_id == session.scalar(
                select(ProductionOrder.id).where(
                    ProductionOrder.reference == order_reference,
                )
            ),
            ProductionOrderOperation.sequence == external_sequence,
        ))
        assert session.scalar(select(OutsourcedProcessingJob.id).where(
            OutsourcedProcessingJob.operation_id == external_operation_id,
        )) == job_result["job_id"]
        session.commit()

    with Session(mrp_ready) as session:
        handoff = _record(
            session, order_reference, external_sequence, "handoff", _at(8),
            "operation-evidence-handoff",
            quantity=external_input,
            outsourced_job_reference="EXT-JOB-OP-EVIDENCE-1",
            source_reference="dispatch-note-001",
        )
        assert handoff["idempotent_replay"] is False
        replay = _record(
            session, order_reference, external_sequence, "handoff", _at(8),
            "operation-evidence-handoff",
            quantity=external_input,
            outsourced_job_reference="EXT-JOB-OP-EVIDENCE-1",
            source_reference="dispatch-note-001",
        )
        assert replay["idempotent_replay"] is True
        with pytest.raises(ValueError, match="idempotency key"):
            _record(
                session, order_reference, external_sequence, "handoff", _at(8),
                "operation-evidence-handoff",
                quantity=external_input - Decimal("1"),
                outsourced_job_reference="EXT-JOB-OP-EVIDENCE-1",
                source_reference="dispatch-note-001",
            )
        session.rollback()

    with Session(mrp_ready) as session:
        _record(
            session, order_reference, external_sequence, "supplier_started", _at(9),
            "operation-evidence-supplier-start",
            outsourced_job_reference="EXT-JOB-OP-EVIDENCE-1",
            source_reference="supplier-confirmation-001",
        )
        _record(
            session, order_reference, external_sequence, "returned", _at(10),
            "operation-evidence-return",
            quantity=external_output,
            outsourced_job_reference="EXT-JOB-OP-EVIDENCE-1",
            source_reference="return-note-001",
        )
        with pytest.raises(ValueError, match="returned quantity exceeds"):
            _record(
                session, order_reference, external_sequence, "returned", _at(10, 5),
                "operation-evidence-excess-return",
                quantity=external_output + Decimal("1"),
                outsourced_job_reference="EXT-JOB-OP-EVIDENCE-1",
                source_reference="invalid-return-note",
            )
        session.rollback()

    with Session(mrp_ready) as session:
        with pytest.raises(ValueError, match="complete quality disposition"):
            _record(
                session, order_reference, external_sequence, "completed", _at(10, 10),
                "operation-evidence-complete-before-inspection",
                outsourced_job_reference="EXT-JOB-OP-EVIDENCE-1",
            )
        session.rollback()

    with Session(mrp_ready) as session:
        pending = production_operation_execution_report(
            session, RUN_NAME, _at(10, 15),
        )
        external_pending = next(
            row for row in pending["operations"]
            if row["operation_sequence"] == external_sequence
            and row["production_order"] == order_reference
        )
        assert external_pending["state"] == "partially_completed"
        assert Decimal(external_pending["quantity_awaiting_disposition"]) == external_output
        session.commit()
        _record(
            session, order_reference, external_sequence, "quality_disposition", _at(10, 30),
            "operation-evidence-outsourced-accepted",
            quantity=external_output,
            quality_disposition="accepted",
            outsourced_job_reference="EXT-JOB-OP-EVIDENCE-1",
            source_reference="inspection-record-001",
        )
        _record(
            session, order_reference, external_sequence, "completed", _at(10, 45),
            "operation-evidence-outsourced-complete",
            outsourced_job_reference="EXT-JOB-OP-EVIDENCE-1",
        )
        with pytest.raises(ValueError, match="predecessor"):
            _record(
                session, order_reference, internal_sequence, "started", _at(10, 40),
                "operation-evidence-internal-too-early",
            )
        session.rollback()

    with Session(mrp_ready) as session:
        _record(
            session, order_reference, internal_sequence, "started", _at(11),
            "operation-evidence-internal-start",
            source_reference="work-ticket-001",
        )
        barrier = Barrier(2)

        def concurrent_progress() -> dict[str, object]:
            barrier.wait(timeout=10)
            with Session(mrp_ready) as worker_session:
                return _record(
                    worker_session, order_reference, 2, "progress", _at(11, 15),
                    "operation-evidence-internal-progress",
                    quantity=first_progress_quantity,
                    actual_machine_hours=internal_machine,
                    actual_labour_hours=internal_labour,
                    source_reference="operator-log-001",
                )

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(lambda _: concurrent_progress(), range(2)))
        assert sorted(row["idempotent_replay"] for row in outcomes) == [False, True]
        session.expire_all()
        progress_rows = session.scalars(select(
            ProductionOperationExecutionEvent,
        ).where(
            ProductionOperationExecutionEvent.operation_id == internal_operation_id,
            ProductionOperationExecutionEvent.event_type == "progress",
        )).all()
        assert len(progress_rows) == 1
        assert progress_rows[0].machine_hours == internal_machine
        session.commit()

        with pytest.raises(ValueError, match="entered chronologically"):
            _record(
                session, order_reference, internal_sequence, "suspended", _at(11, 10),
                "operation-evidence-out-of-order",
                reason="must be rejected",
            )
        session.rollback()
        historical = production_operation_execution_report(
            session, RUN_NAME, _at(11, 20),
        )
        internal_at_progress = next(
            row for row in historical["operations"]
            if row["production_order"] == order_reference
            and row["operation_sequence"] == 2
        )
        assert internal_at_progress["state"] == "partially_completed"
        assert internal_at_progress["actual_machine_hours"] == str(internal_machine)
        session.commit()
        _record(
            session, order_reference, 2, "suspended", _at(11, 30),
            "operation-evidence-internal-suspend",
            reason="operator break",
        )
        with pytest.raises(ValueError, match="active internal operation"):
            _record(
                session, order_reference, 2, "progress", _at(11, 45),
                "operation-evidence-progress-while-suspended",
                quantity=Decimal("1"),
                actual_machine_hours=Decimal("0"),
                actual_labour_hours=Decimal("0"),
            )
        session.rollback()
        suspended_report = production_operation_execution_report(
            session, RUN_NAME, _at(11, 40),
        )
        suspended_operation = next(
            row for row in suspended_report["operations"]
            if row["production_order"] == order_reference
            and row["operation_sequence"] == internal_sequence
        )
        assert suspended_operation["state"] == "suspended"
        assert suspended_operation["suspension_periods"][0]["resumed_at"] is None
        session.commit()

    with Session(mrp_ready) as session:
        _record(
            session, order_reference, 2, "resumed", _at(12),
            "operation-evidence-internal-resume",
            source_reference="supervisor-log-001",
        )
        _record(
            session, order_reference, 2, "progress", _at(12, 5),
            "operation-evidence-internal-progress-continued",
            quantity=remaining_progress_quantity,
            actual_machine_hours=Decimal("0"),
            actual_labour_hours=Decimal("0"),
            source_reference="operator-log-002",
        )
        rejected = (internal_output * Decimal("0.1")).quantize(
            Decimal("0.000001"),
        )
        if rejected <= 0 or rejected >= internal_output:
            rejected = (internal_output / Decimal("2")).quantize(
                Decimal("0.000001"),
            )
        accepted = internal_output - rejected
        database_url = mrp_ready.url.render_as_string(hide_password=False)
        assert main([
            "--database-url", database_url,
            "record-operation-quality-disposition",
            "--run", RUN_NAME,
            "--order", order_reference,
            "--operation-sequence", str(internal_sequence),
            "--effective-at", _at(12, 10).isoformat(),
            "--idempotency-key", "operation-evidence-internal-accepted",
            "--quantity", str(accepted),
            "--disposition", "accepted",
            "--source-reference", "inspection-record-002",
        ]) == 0
        assert json.loads(capsys.readouterr().out)["idempotent_replay"] is False
        _record(
            session, order_reference, 2, "quality_disposition", _at(12, 11),
            "operation-evidence-internal-rejected",
            quantity=rejected,
            quality_disposition="rejected",
            source_reference="inspection-record-002",
        )
        _record(
            session, order_reference, 2, "completed", _at(12, 15),
            "operation-evidence-internal-complete",
        )
        with pytest.raises(ValueError, match="accepted output matching"):
            _record(
                session, order_reference, downstream_sequence, "started", _at(12, 20),
                "operation-evidence-downstream-rejected-material",
            )
        completed_at = production_operation_execution_report(
            session, RUN_NAME, _at(12, 20),
        )
        internal_complete = next(
            row for row in completed_at["operations"]
            if row["production_order"] == order_reference
            and row["operation_sequence"] == 2
        )
        assert internal_complete["state"] == "completed"
        assert Decimal(internal_complete["accepted_quantity"]) == accepted
        assert Decimal(internal_complete["rejected_quantity"]) == rejected
        assert internal_complete["quantity_reconciled"] is True
        assert internal_complete["suspension_periods"][0]["duration_seconds"] == 1800
        assert internal_complete["inventory_reconciled"] is False
        session.rollback()

    with Session(mrp_ready) as session:
        complete_event = session.scalar(select(
            ProductionOperationExecutionEvent,
        ).where(
            ProductionOperationExecutionEvent.operation_id == internal_operation_id,
            ProductionOperationExecutionEvent.event_type == "completed",
        ))
        assert complete_event is not None
        complete_event_id = complete_event.id
        session.commit()
        with pytest.raises(ValueError, match="active internal operation"):
            _record(
                session, order_reference, 2, "progress", _at(12, 25),
                "operation-evidence-after-complete",
                quantity=Decimal("1"),
                actual_machine_hours=Decimal("0"),
                actual_labour_hours=Decimal("0"),
            )
        session.rollback()

    with Session(mrp_ready) as session:
        before_reversal = production_operation_execution_report(
            session, RUN_NAME, _at(12, 20),
        )
        state_before_reversal = next(
            row["state"] for row in before_reversal["operations"]
            if row["production_order"] == order_reference
            and row["operation_sequence"] == 2
        )
        assert state_before_reversal == "completed"
        session.commit()
        _record(
            session, order_reference, 2, "reversal", _at(12, 30),
            "operation-evidence-reverse-completion",
            reverses_event_id=complete_event_id,
            reason="correct completion timestamp and re-enter evidence",
            source_reference="correction-001",
        )
        corrected = production_operation_execution_report(
            session, RUN_NAME, _at(12, 35),
        )
        corrected_state = next(
            row["state"] for row in corrected["operations"]
            if row["production_order"] == order_reference
            and row["operation_sequence"] == 2
        )
        assert corrected_state == "partially_completed"
        session.commit()
        recompleted = _record(
            session, order_reference, 2, "completed", _at(12, 40),
            "operation-evidence-internal-recompleted",
            reason="completion evidence corrected",
        )
        historical = production_operation_execution_report(
            session, RUN_NAME, _at(12, 20),
        )
        final = production_operation_execution_report(
            session, RUN_NAME, _at(12, 45),
        )
        assert next(
            row["state"] for row in historical["operations"]
            if row["production_order"] == order_reference
            and row["operation_sequence"] == 2
        ) == "completed"
        assert next(
            row["state"] for row in final["operations"]
            if row["production_order"] == order_reference
            and row["operation_sequence"] == 2
        ) == "completed"
        session.commit()
        _record(
            session, order_reference, 2, "reversal", _at(12, 50),
            "operation-evidence-reverse-corrected-completion",
            reverses_event_id=recompleted["event_id"],
            reason="demonstrate a cancellation after recorded progress",
            source_reference="correction-002",
        )
        _record(
            session, order_reference, 2, "cancelled", _at(13),
            "operation-evidence-internal-cancelled",
            reason="work stopped for a controlled test",
        )
        cancelled_projection = production_operation_execution_report(
            session, RUN_NAME, _at(13, 5),
        )
        cancelled_state = next(
            row for row in cancelled_projection["operations"]
            if row["production_order"] == order_reference
            and row["operation_sequence"] == 2
        )
        assert cancelled_state["state"] == "cancelled"
        assert Decimal(cancelled_state["processed_input_quantity"]) == internal_input
        assert Decimal(cancelled_state["accepted_quantity"]) == accepted
        assert Decimal(cancelled_state["rejected_quantity"]) == rejected
        assert cancelled_state["actual_finished_at"] == _at(13).isoformat()
        session.commit()
        with pytest.raises(ValueError, match="after operation execution evidence"):
            cancel_released_production_order(
                session, RUN_NAME, order_reference, AS_OF, "not allowed after work",
            )
        session.rollback()
    database_url = mrp_ready.url.render_as_string(hide_password=False)
    assert main([
        "--database-url", database_url,
        "production-operation-execution-report",
        "--run", RUN_NAME,
        "--as-of", _at(12, 45).isoformat(),
    ]) == 0
    cli_report = json.loads(capsys.readouterr().out)
    assert cli_report["execution_evidence_is_operational_only"] is True
    assert any(
        row["production_order"] == order_reference
        and row["operation_sequence"] == 2
        and row["state"] == "completed"
        for row in cli_report["operations"]
    )

    with Session(mrp_ready) as session:
        elapsed = production_operation_execution_report(
            session, RUN_NAME, datetime(2026, 12, 11),
        )
        downstream_state = next(
            row for row in elapsed["operations"]
            if row["production_order"] == order_reference
            and row["operation_sequence"] == downstream_sequence
        )
        assert downstream_state["elapsed_without_sufficient_evidence"] is True
        evidence = session.scalars(select(
            ProductionOperationExecutionEvent,
        ).where(
            ProductionOperationExecutionEvent.production_order_id
            == session.scalar(select(ProductionOrder.id).where(
                ProductionOrder.reference == order_reference,
            )),
        ).order_by(ProductionOperationExecutionEvent.sequence)).all()
        assert len(evidence) == 17
        assert all(row.plan_revision_id == revision_id for row in evidence)
        sequence_by_operation = {}
        for row in evidence:
            sequence_by_operation.setdefault(row.operation_id, []).append(row.sequence)
        assert all(
            values == list(range(1, len(values) + 1))
            for values in sequence_by_operation.values()
        )
        event_row = evidence[0]
        event_row.reason = "mutated"
        with pytest.raises(ValueError, match="immutable"):
            session.flush()
        session.rollback()


def test_operation_event_serializes_with_order_cancellation(mrp_ready):
    run_name = "operation-evidence-cancel-race"
    with Session(mrp_ready) as session:
        _create_execution_with_horizon(session, run_name)
        session.commit()
    order_reference = _fund_and_release_order(mrp_ready, run_name)
    with Session(mrp_ready) as session:
        run = session.scalar(select(ManufacturingExecutionRun).where(
            ManufacturingExecutionRun.name == run_name,
        ))
        order = session.scalar(select(ProductionOrder).where(
            ProductionOrder.execution_run_id == run.id,
            ProductionOrder.reference == order_reference,
        ))
        operation = session.scalar(select(ProductionOrderOperation).where(
            ProductionOrderOperation.production_order_id == order.id,
            ProductionOrderOperation.sequence == 1,
        ))
        supplier_id = session.scalar(select(Supplier.id).where(
            Supplier.company_id == run.company_id,
        ).order_by(Supplier.id))
        assert operation is not None and supplier_id is not None
        is_outsourced = operation.outsourced
        operation_sequence = operation.sequence
        operation_input = operation.input_quantity
        session.commit()

    job_reference = f"{run_name}-external-job"
    if is_outsourced:
        with Session(mrp_ready) as session:
            register_outsourced_processing_job(
                session, run_name, order_reference, operation_sequence,
                supplier_id, job_reference, operation_input, "operation_units",
            )

    barrier = Barrier(2)

    def attempt_cancel() -> str:
        barrier.wait(timeout=10)
        with Session(mrp_ready) as session:
            try:
                cancel_released_production_order(
                    session, run_name, order_reference, AS_OF,
                    "concurrent cancellation test",
                )
                return "succeeded"
            except ValueError:
                return "blocked"

    def attempt_event() -> str:
        barrier.wait(timeout=10)
        with Session(mrp_ready) as session:
            try:
                record_operation_execution_event(
                    session, run_name, order_reference, operation_sequence,
                    "handoff" if is_outsourced else "started",
                    _at(8), f"{run_name}-first-event",
                    quantity=operation_input if is_outsourced else None,
                    outsourced_job_reference=job_reference if is_outsourced else None,
                    source_reference="race-evidence",
                )
                return "succeeded"
            except ValueError:
                return "blocked"

    with ThreadPoolExecutor(max_workers=2) as pool:
        cancel_future = pool.submit(attempt_cancel)
        event_future = pool.submit(attempt_event)
        outcomes = (cancel_future.result(), event_future.result())
    assert sorted(outcomes) == ["blocked", "succeeded"]

    with Session(mrp_ready) as session:
        order_id = session.scalar(select(ProductionOrder.id).where(
            ProductionOrder.reference == order_reference,
        ))
        cancellations = session.scalar(select(
            ProductionOrderEvent.id,
        ).where(
            ProductionOrderEvent.production_order_id == order_id,
            ProductionOrderEvent.status == "cancelled",
        ))
        events = session.scalar(select(
            ProductionOperationExecutionEvent.id,
        ).where(
            ProductionOperationExecutionEvent.production_order_id == order_id,
        ))
        assert (cancellations is None) != (events is None)


def test_operation_event_migration_round_trips_without_evidence(tmp_path):
    database_path = tmp_path / "operation-evidence-migration.db"
    engine = make_engine(f"sqlite:///{database_path.as_posix()}")
    config = Config("alembic.ini")
    try:
        with engine.connect() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "head")
            command.check(config)
            assert {
                "outsourced_processing_jobs",
                "production_operation_execution_events",
                "production_material_events",
                "production_operation_material_evidence",
            } <= set(inspect(connection).get_table_names())
            assert "operation_sequence" in {
                column["name"] for column in inspect(connection).get_columns(
                    "bom_lines",
                )
            }
            command.downgrade(config, "base")
            assert "outsourced_processing_jobs" not in inspect(
                connection,
            ).get_table_names()
            assert "production_material_events" not in inspect(
                connection,
            ).get_table_names()
            command.upgrade(config, "head")
            command.check(config)
            assert {
                "outsourced_processing_jobs",
                "production_operation_execution_events",
                "production_material_events",
                "production_operation_material_evidence",
            } <= set(inspect(connection).get_table_names())
            assert "operation_sequence" in {
                column["name"] for column in inspect(connection).get_columns(
                    "bom_lines",
                )
            }
    finally:
        engine.dispose()
