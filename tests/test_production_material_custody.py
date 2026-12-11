import json
from datetime import date, datetime, time, timedelta
from decimal import Decimal, ROUND_DOWN
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from sqlalchemy import event, func, select, text
from sqlalchemy.orm import Session

import enterprisesim.execution.materials as material_service
from enterprisesim.execution.evidence import (
    production_operation_execution_report,
    record_operation_execution_event,
    register_outsourced_processing_job,
)
from enterprisesim.execution.materials import (
    issue_production_material,
    manufacturing_material_reconciliation_report,
    record_production_material_event,
    reverse_production_material_event,
    validate_manufacturing_materials,
)
from enterprisesim.execution.models import (
    ManufacturingExecutionRun,
    ProductionMaterialEvent,
    ProductionMaterialRequirement,
    ProductionOrderEvent,
    ProductionOrder,
    ProductionOrderOperation,
)
from enterprisesim.commercial.credit import assess_credit, generate_demonstration_snapshot
from enterprisesim.commercial.credit_config import load_credit_config
from enterprisesim.commercial.demand import simulate_demand
from enterprisesim.commercial.demand_config import load_demand_config
from enterprisesim.commercial.orders import generate_orders
from enterprisesim.commercial.pricing import run_pricing
from enterprisesim.commercial.pricing_config import load_pricing_config
from enterprisesim.commercial.quotation import generate, simulate_conversion
from enterprisesim.commercial.quotation_config import load_quotation_config
from enterprisesim.commercial.receivables import seed_opening_receivables
from enterprisesim.cli import main
from enterprisesim.config import load_config
from enterprisesim.db import make_engine
from enterprisesim.economics.config import load_economic_config
from enterprisesim.economics.store import save_simulation
from enterprisesim.execution.service import (
    cancel_released_production_order,
    create_execution_run,
    generate_production_orders,
    release_production_orders,
)
from enterprisesim.inventory.models import (
    InventoryItem,
    InventoryLocation,
    InventoryMovement,
    InventoryReservationEvent,
    InventoryRun,
    InventoryWarehouse,
)
from enterprisesim.inventory.service import receive_inventory
from enterprisesim.manufacturing.active import activate
from enterprisesim.manufacturing.design_config import load_design_config
from enterprisesim.manufacturing.models import BomLine, BomVersion, RoutingOperation
from enterprisesim.models import Company, Product, ProductDivision, Supplier
from enterprisesim.mrp.service import plan_mrp
from enterprisesim.scheduling.service import schedule_production
from test_mrp import AS_OF, mrp_reference


RUN_NAME = "material-custody-lifecycle"


@pytest.fixture
def mrp_ready(
    mrp_reference, tmp_path, sqlite_database_copy, sqlite_database_cleanup,
):
    database_path = tmp_path / "material-custody.db"
    sqlite_database_copy(mrp_reference, database_path)
    engine = make_engine(f"sqlite:///{database_path.as_posix()}")
    event.listen(
        engine, "connect",
        lambda connection, _: connection.execute("PRAGMA busy_timeout=30000"),
    )
    try:
        yield engine
    finally:
        engine.dispose()
        sqlite_database_cleanup(database_path)


def _at(hour: int, minute: int = 0) -> datetime:
    return datetime.combine(AS_OF, time(hour, minute))


def _later_at(days: int, hour: int, minute: int = 0) -> datetime:
    return datetime.combine(AS_OF + timedelta(days=days), time(hour, minute))


def _material_mapping(engine) -> int:
    with Session(engine) as session:
        company = session.scalar(select(Company))
        product = session.scalar(
            select(Product).join(
                ProductDivision, ProductDivision.id == Product.division_id,
            ).where(ProductDivision.name == "Hydraulic systems").order_by(Product.id)
        )
        assert company is not None and product is not None
        bom = session.scalar(select(BomVersion).where(
            BomVersion.product_id == product.id,
            BomVersion.effective_from <= AS_OF,
            BomVersion.effective_to.is_(None) | (BomVersion.effective_to >= AS_OF),
        ).order_by(BomVersion.effective_from.desc(), BomVersion.id.desc()))
        assert bom is not None
        lines = session.scalars(select(BomLine).where(
            BomLine.bom_id == bom.id,
        ).order_by(BomLine.id)).all()
        routes = session.scalars(select(RoutingOperation).where(
            RoutingOperation.product_id == product.id,
        ).order_by(RoutingOperation.sequence)).all()
        fractional_line = next(line for line in lines if line.unit == "kg")
        countable_line = next(line for line in lines if line.unit == "each")
        assert len(routes) >= 2
        assert routes[0].sequence == 10 and routes[1].sequence == 20
        fractional_line.operation_sequence = routes[1].sequence
        countable_line.operation_sequence = routes[0].sequence
        product_id = product.id
        company_name = company.name
        session.commit()

    design = load_design_config()
    test_design = design.model_copy(update={"version": f"{design.version}-material-custody"})
    with Session(engine) as session:
        activate(
            session, company_name, design="hybrid",
            design_config=test_design, replace=True,
        )
        session.commit()
    return product_id


def _fund_and_release_target(engine, product_id: int) -> str:
    with Session(engine) as session:
        run = session.scalar(select(ManufacturingExecutionRun).where(
            ManufacturingExecutionRun.name == RUN_NAME,
        ))
        assert run is not None
        order = session.scalar(select(ProductionOrder).where(
            ProductionOrder.execution_run_id == run.id,
            ProductionOrder.product_id == product_id,
        ).order_by(ProductionOrder.planned_start_at, ProductionOrder.reference))
        assert order is not None
        requirements = session.scalars(select(ProductionMaterialRequirement).where(
            ProductionMaterialRequirement.production_order_id == order.id,
            ProductionMaterialRequirement.requirement_type.in_(
                ("raw_material", "purchased_component"),
            ),
        ).order_by(ProductionMaterialRequirement.sequence)).all()
        reference = order.reference
        receipts = []
        for requirement in requirements:
            item = session.get(InventoryItem, requirement.inventory_item_id)
            location = session.scalar(select(InventoryLocation).join(
                InventoryWarehouse,
                InventoryWarehouse.id == InventoryLocation.warehouse_id,
            ).where(
                InventoryWarehouse.facility_id == requirement.facility_id,
                InventoryLocation.location_type.in_(
                    ("material_storage", "component_storage", "production_staging"),
                ),
            ).order_by(InventoryWarehouse.code, InventoryLocation.code))
            assert item is not None and location is not None
            receipts.append((
                item.item_code, requirement.facility_id, location.code,
                requirement.required_quantity,
            ))
        assert len(requirements) >= 2
        session.commit()

    for index, (item_code, facility_id, location_code, quantity) in enumerate(receipts):
        with Session(engine) as session:
            receive_inventory(
                session, "mrp-release-stock", item_code, facility_id, location_code,
                quantity, Decimal("1.00"), AS_OF,
                f"{RUN_NAME}-receipt-{index}", "test fixture stock",
            )
    with Session(engine) as session:
        released = release_production_orders(
            session, RUN_NAME, AS_OF, order_references=[reference],
        )
        assert released["orders_released"] == 1
        session.commit()
    with Session(engine) as session:
        repeated = release_production_orders(
            session, RUN_NAME, AS_OF, order_references=[reference],
        )
        assert repeated["orders_released"] == 0
        assert repeated["inventory_reservations_created"] == 0
        assert session.scalar(select(func.count(ProductionOrderEvent.id)).where(
            ProductionOrderEvent.production_order_id == select(
                ProductionOrder.id,
            ).where(
                ProductionOrder.execution_run_id == select(
                    ManufacturingExecutionRun.id,
                ).where(ManufacturingExecutionRun.name == RUN_NAME).scalar_subquery(),
                ProductionOrder.reference == reference,
            ).scalar_subquery(),
            ProductionOrderEvent.status == "released",
        )) == 1
        session.commit()
    return reference


def _quantum_parts(quantity: Decimal, scale: int) -> tuple[Decimal, Decimal, Decimal]:
    quantum = Decimal(1).scaleb(-scale)
    units = int((quantity / quantum).to_integral_value(rounding=ROUND_DOWN))
    assert units >= 8
    return quantum, quantum * (units // 2), quantum * (units // 4)


def _create_material_execution(engine) -> None:
    company = load_config()
    with Session(engine) as session:
        save_simulation(
            session, load_economic_config(), "baseline",
            f"{RUN_NAME}-economics", 42,
        )
    with Session(engine) as session:
        simulate_demand(
            session, company.name, f"{RUN_NAME}-economics",
            f"{RUN_NAME}-demand", date(2026, 1, 1), AS_OF, 42,
            load_demand_config(),
        )
    with Session(engine) as session:
        run_pricing(
            session, f"{RUN_NAME}-demand", f"{RUN_NAME}-pricing",
            load_pricing_config(),
        )
    with Session(engine) as session:
        generate(
            session, f"{RUN_NAME}-pricing", f"{RUN_NAME}-quotes", AS_OF,
            load_quotation_config(),
        )
        simulate_conversion(session, f"{RUN_NAME}-quotes", 42)
    with Session(engine) as session:
        generate_orders(session, f"{RUN_NAME}-quotes", f"{RUN_NAME}-orders", AS_OF)
        seed_opening_receivables(session, company.name)
        generate_demonstration_snapshot(
            session, company.name, f"{RUN_NAME}-exposure",
            date(2025, 12, 31), "normal",
        )
    with Session(engine) as session:
        assess_credit(
            session, f"{RUN_NAME}-orders", f"{RUN_NAME}-exposure",
            f"{RUN_NAME}-credit", "balanced", AS_OF, load_credit_config(),
        )
    mrp_name = f"{RUN_NAME}-mrp"
    schedule_name = f"{RUN_NAME}-schedule"
    with Session(engine) as session:
        plan_mrp(
            session, mrp_name, f"{RUN_NAME}-orders", f"{RUN_NAME}-credit",
            "mrp-release-stock", AS_OF, AS_OF + timedelta(days=30),
        )
    with Session(engine) as session:
        schedule_production(
            session, schedule_name, mrp_name, AS_OF, AS_OF + timedelta(days=30),
        )
    with Session(engine) as session:
        create_execution_run(
            session, RUN_NAME, schedule_name, release_window_days=90,
        )
        generated = generate_production_orders(session, RUN_NAME)
        assert generated["production_orders_created"] > 0


@pytest.fixture
def released_material_order(mrp_ready):
    product_id = _material_mapping(mrp_ready)
    _create_material_execution(mrp_ready)
    order_reference = _fund_and_release_target(mrp_ready, product_id)
    with Session(mrp_ready) as session:
        run = session.scalar(select(ManufacturingExecutionRun).where(
            ManufacturingExecutionRun.name == RUN_NAME,
        ))
        order = session.scalar(select(ProductionOrder).where(
            ProductionOrder.execution_run_id == run.id,
            ProductionOrder.reference == order_reference,
        ))
        requirement = session.scalar(select(ProductionMaterialRequirement).where(
            ProductionMaterialRequirement.production_order_id == order.id,
            ProductionMaterialRequirement.requirement_type.in_(
                ("raw_material", "purchased_component"),
            ),
        ).order_by(ProductionMaterialRequirement.sequence))
        assert run is not None and order is not None and requirement is not None
        yield {
            "engine": mrp_ready,
            "run_name": RUN_NAME,
            "order_reference": order_reference,
            "requirement_sequence": requirement.sequence,
            "inventory_run_id": run.inventory_run_id,
        }


def test_material_issue_rejects_replay_with_different_source_reference(
    released_material_order,
):
    scenario = released_material_order
    with Session(scenario["engine"]) as session:
        result = issue_production_material(
            session, scenario["run_name"], scenario["order_reference"],
            scenario["requirement_sequence"], Decimal("1.000"), _at(8),
            "MAT-IDEMPOTENCY-SOURCE",
            source_reference="stores-ticket-original",
            reason="replay payload integrity",
        )
        session.commit()

    with Session(scenario["engine"]) as session:
        with pytest.raises(ValueError, match="reused with different input"):
            issue_production_material(
                session, scenario["run_name"], scenario["order_reference"],
                scenario["requirement_sequence"], Decimal("1.000"), _at(8),
                "MAT-IDEMPOTENCY-SOURCE",
                source_reference="stores-ticket-changed",
                reason="replay payload integrity",
            )
        assert session.scalar(select(func.count(ProductionMaterialEvent.id)).where(
            ProductionMaterialEvent.idempotency_key == "MAT-IDEMPOTENCY-SOURCE",
        )) == 1
        assert session.scalar(select(func.count(InventoryMovement.id)).where(
            InventoryMovement.id == result["inventory_movement_id"],
        )) == 1


def test_material_issue_rolls_back_after_inventory_write_fails(
    released_material_order, monkeypatch,
):
    scenario = released_material_order

    issue_reserved_inventory = material_service.issue_reserved_inventory_in_transaction

    def fail_after_inventory_issue(*args, **kwargs):
        issue_reserved_inventory(*args, **kwargs)
        raise RuntimeError("simulated material-ledger append failure")

    monkeypatch.setattr(
        material_service,
        "issue_reserved_inventory_in_transaction",
        fail_after_inventory_issue,
    )
    with Session(scenario["engine"]) as session:
        before_issue_movements = session.scalar(select(func.count(InventoryMovement.id)).where(
            InventoryMovement.run_id == scenario["inventory_run_id"],
            InventoryMovement.movement_type == "issue",
        ))
        before_reservation_releases = session.scalar(select(
            func.count(InventoryReservationEvent.id),
        ).where(
            InventoryReservationEvent.action == "release",
        ))
        session.commit()
        with pytest.raises(RuntimeError, match="simulated material-ledger append failure"):
            issue_production_material(
                session, scenario["run_name"], scenario["order_reference"],
                scenario["requirement_sequence"], Decimal("1.000"), _at(8),
                "MAT-ROLLBACK-ISSUE",
                source_reference="stores-ticket-rollback",
                reason="verify atomic issue rollback",
            )

    with Session(scenario["engine"]) as session:
        assert session.scalar(select(func.count(InventoryMovement.id)).where(
            InventoryMovement.run_id == scenario["inventory_run_id"],
            InventoryMovement.movement_type == "issue",
        )) == before_issue_movements
        assert session.scalar(select(func.count(InventoryReservationEvent.id)).where(
            InventoryReservationEvent.action == "release",
        )) == before_reservation_releases
        assert session.scalar(select(func.count(ProductionMaterialEvent.id)).where(
            ProductionMaterialEvent.idempotency_key == "MAT-ROLLBACK-ISSUE",
        )) == 0


def test_material_validator_detects_corrupt_inventory_issue_valuation(
    released_material_order,
):
    scenario = released_material_order
    with Session(scenario["engine"]) as session:
        issue = issue_production_material(
            session, scenario["run_name"], scenario["order_reference"],
            scenario["requirement_sequence"], Decimal("1.000"), _at(8),
            "MAT-CORRUPTION-ISSUE",
            source_reference="stores-ticket-corruption",
            reason="independent validator fixture",
        )
        session.commit()

    with Session(scenario["engine"]) as session:
        session.execute(text(
            "UPDATE inventory_movements "
            "SET carrying_value = carrying_value + 1.00 "
            "WHERE id = :movement_id"
        ), {"movement_id": issue["inventory_movement_id"]})
        session.commit()

    with Session(scenario["engine"]) as session:
        validation = validate_manufacturing_materials(
            session, scenario["run_name"], AS_OF,
        )
        assert not validation["valid"]
        assert any(
            violation["code"] == "issue_movement_mismatch"
            for violation in validation["violations"]
        )


def test_operation_material_support_and_physical_custody_are_reconciled(
    mrp_ready, capsys,
):
    product_id = _material_mapping(mrp_ready)
    _create_material_execution(mrp_ready)
    with Session(mrp_ready) as session:
        assert generate_production_orders(session, RUN_NAME)["idempotent_replay"]
    order_reference = _fund_and_release_target(mrp_ready, product_id)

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
        requirements = session.scalars(select(ProductionMaterialRequirement).where(
            ProductionMaterialRequirement.production_order_id == order.id,
            ProductionMaterialRequirement.requirement_type.in_(
                ("raw_material", "purchased_component"),
            ),
        ).order_by(ProductionMaterialRequirement.sequence)).all()
        outsourced = next(operation for operation in operations if operation.outsourced)
        internal = next(operation for operation in operations if not operation.outsourced)
        external_requirement = next(
            requirement for requirement in requirements
            if requirement.operation_id == outsourced.id
        )
        internal_requirement = next(
            requirement for requirement in requirements
            if requirement.operation_id == internal.id
        )
        unmapped_requirement = next(
            requirement for requirement in requirements
            if requirement.operation_id is None
        )
        external_item = session.get(InventoryItem, external_requirement.inventory_item_id)
        internal_item = session.get(InventoryItem, internal_requirement.inventory_item_id)
        supplier = session.scalar(select(Supplier).where(
            Supplier.company_id == run.company_id,
        ).order_by(Supplier.id))
        assert external_item is not None and internal_item is not None and supplier is not None
        external_quantity = external_requirement.required_quantity
        external_input = outsourced.input_quantity
        internal_quantity = internal_requirement.required_quantity
        unmapped_quantity = unmapped_requirement.required_quantity
        internal_scale = internal_item.quantity_scale
        unmapped_item = session.get(InventoryItem, unmapped_requirement.inventory_item_id)
        assert unmapped_item is not None
        unmapped_scale = unmapped_item.quantity_scale
        unmapped_item_code = unmapped_item.item_code
        unmapped_requirement_sequence = unmapped_requirement.sequence
        external_scale = external_item.quantity_scale
        internal_item_code = internal_item.item_code
        external_item_code = external_item.item_code
        internal_facility_id = internal_requirement.facility_id
        external_sequence_number = external_requirement.sequence
        internal_sequence_number = internal_requirement.sequence
        internal_input = internal.input_quantity
        external_output = outsourced.output_quantity
        external_sequence = outsourced.sequence
        internal_sequence = internal.sequence
        supplier_id = supplier.id
        session.commit()

    with Session(mrp_ready) as session:
        job = register_outsourced_processing_job(
            session, RUN_NAME, order_reference, external_sequence, supplier_id,
            "MAT-CUSTODY-EXT-1", external_input, "operation_units",
        )
        replay = register_outsourced_processing_job(
            session, RUN_NAME, order_reference, external_sequence, supplier_id,
            "MAT-CUSTODY-EXT-1", external_input, "operation_units",
        )
        assert job["idempotent_replay"] is False
        assert replay["idempotent_replay"]
        session.commit()
    with Session(mrp_ready) as session:
        external_issue = issue_production_material(
            session, RUN_NAME, order_reference, external_sequence_number,
            external_quantity, _at(8), "MAT-CUSTODY-EXT-ISSUE",
            source_reference="stores-ticket-ext-1", reason="issue to outsourced operation",
        )
        assert not external_issue["idempotent_replay"]
        assert issue_production_material(
            session, RUN_NAME, order_reference, external_sequence_number,
            external_quantity, _at(8), "MAT-CUSTODY-EXT-ISSUE",
            source_reference="stores-ticket-ext-1", reason="issue to outsourced operation",
        )["idempotent_replay"]
        with pytest.raises(ValueError, match="exceeds the frozen authorized requirement"):
            issue_production_material(
                session, RUN_NAME, order_reference, external_sequence_number,
                Decimal(1).scaleb(-external_scale), _at(8, 1),
                "MAT-CUSTODY-EXT-OVERISSUE",
                source_reference="invalid-overissue",
                reason="must not exceed frozen BOM requirement",
            )
        with pytest.raises(ValueError, match="after material"):
            cancel_released_production_order(
                session, RUN_NAME, order_reference, AS_OF,
                "material issue is already on the production custody ledger",
            )
        external_handoff = record_production_material_event(
            session, RUN_NAME, order_reference, external_issue["material_event_id"],
            "external_handoff", external_quantity, _at(8, 1),
            "MAT-CUSTODY-EXT-HANDOFF",
            outsourced_job_reference="MAT-CUSTODY-EXT-1",
            source_reference="supplier-dispatch-1", reason="transfer material to processor",
        )
        assert not external_handoff["idempotent_replay"]
        handoff = record_operation_execution_event(
            session, RUN_NAME, order_reference, external_sequence, "handoff",
            _at(8, 2), "MAT-CUSTODY-OP-HANDOFF",
            quantity=external_input,
            outsourced_job_reference="MAT-CUSTODY-EXT-1",
            source_reference="dispatch-note-1",
        )
        assert handoff["idempotent_replay"] is False
        session.commit()

    with Session(mrp_ready) as session:
        record_operation_execution_event(
            session, RUN_NAME, order_reference, external_sequence, "supplier_started",
            _at(8, 15), "MAT-CUSTODY-OP-SUPPLIER-START",
            outsourced_job_reference="MAT-CUSTODY-EXT-1",
            source_reference="supplier-start-1",
        )
        external_issue_id = session.scalar(select(ProductionMaterialEvent.id).where(
            ProductionMaterialEvent.idempotency_key == "MAT-CUSTODY-EXT-ISSUE",
        ))
        session.commit()
        quantum, consumed_external, _ = _quantum_parts(
            external_quantity, external_scale,
        )
        returned_external = quantum * max(
            1, int((external_quantity / quantum).to_integral_value(rounding=ROUND_DOWN)) // 8,
        )
        record_production_material_event(
            session, RUN_NAME, order_reference, external_issue_id,
            "external_consumed", consumed_external, _at(8, 30),
            "MAT-CUSTODY-EXT-CONSUMED",
            outsourced_job_reference="MAT-CUSTODY-EXT-1",
            source_reference="supplier-consumption-1", reason="supplier consumed input",
        )
        record_production_material_event(
            session, RUN_NAME, order_reference, external_issue_id,
            "external_return", returned_external, _at(8, 40),
            "MAT-CUSTODY-EXT-RETURN",
            disposition="accepted", outsourced_job_reference="MAT-CUSTODY-EXT-1",
            source_reference="supplier-return-1", reason="supplier returned unused input",
        )
        record_production_material_event(
            session, RUN_NAME, order_reference, external_issue_id,
            "external_return", returned_external, _at(8, 45),
            "MAT-CUSTODY-EXT-REJECTED",
            disposition="rejected", outsourced_job_reference="MAT-CUSTODY-EXT-1",
            source_reference="supplier-rejected-return-1",
            reason="supplier returned rejected unused input",
        )
        record_operation_execution_event(
            session, RUN_NAME, order_reference, external_sequence, "returned",
            _at(9), "MAT-CUSTODY-OP-RETURN",
            quantity=external_output,
            outsourced_job_reference="MAT-CUSTODY-EXT-1",
            source_reference="operation-output-1",
        )
        record_operation_execution_event(
            session, RUN_NAME, order_reference, external_sequence, "quality_disposition",
            _at(9, 10), "MAT-CUSTODY-OP-QUALITY",
            quantity=external_output, quality_disposition="accepted",
            outsourced_job_reference="MAT-CUSTODY-EXT-1",
            source_reference="inspection-record-1",
        )
        record_operation_execution_event(
            session, RUN_NAME, order_reference, external_sequence, "completed",
            _at(9, 15), "MAT-CUSTODY-OP-COMPLETE",
            outsourced_job_reference="MAT-CUSTODY-EXT-1",
        )
        session.commit()

    barrier = Barrier(2)

    def competing_issue(index: int) -> tuple[str, object]:
        barrier.wait(timeout=10)
        try:
            with Session(mrp_ready) as worker_session:
                result = issue_production_material(
                    worker_session, RUN_NAME, order_reference,
                    internal_sequence_number, internal_quantity, _at(9, 30),
                    f"MAT-CUSTODY-INT-ISSUE-{index}",
                    source_reference=f"stores-ticket-int-{index}",
                    reason="competing full-quantity issue",
                )
                return "issued", result
        except ValueError as error:
            return "blocked", str(error)

    with ThreadPoolExecutor(max_workers=2) as pool:
        issue_outcomes = list(pool.map(competing_issue, range(2)))
    assert sorted(result[0] for result in issue_outcomes) == ["blocked", "issued"]
    blocked_issue = next(result[1] for result in issue_outcomes if result[0] == "blocked")
    assert "exceeds the frozen authorized requirement" in blocked_issue
    internal_issue = next(result[1] for result in issue_outcomes if result[0] == "issued")
    assert isinstance(internal_issue, dict)
    with Session(mrp_ready) as session:
        quantum, consumed_internal, returned_internal = _quantum_parts(
            internal_quantity, internal_scale,
        )
        record_operation_execution_event(
            session, RUN_NAME, order_reference, internal_sequence, "started",
            _at(10), "MAT-CUSTODY-OP-START",
            source_reference="work-ticket-int-1",
        )
        consumption = record_production_material_event(
            session, RUN_NAME, order_reference, internal_issue["material_event_id"],
            "consumed", consumed_internal, _at(10, 5),
            "MAT-CUSTODY-INT-CONSUMED",
            source_reference="material-consumption-int-1",
            reason="material consumed for measured progress",
        )
        progressed_quantity = (
            internal_input * consumed_internal / internal_quantity
        ).quantize(Decimal("0.000001"), rounding=ROUND_DOWN)
        assert progressed_quantity > 0
        progress = record_operation_execution_event(
            session, RUN_NAME, order_reference, internal_sequence, "progress",
            _at(10, 10), "MAT-CUSTODY-OP-PROGRESS",
            quantity=progressed_quantity,
            actual_machine_hours=Decimal("0.500000"),
            actual_labour_hours=Decimal("0.500000"),
            source_reference="operator-log-int-1",
        )
        assert progress["idempotent_replay"] is False
        with pytest.raises(ValueError, match="depends on this material event"):
            reverse_production_material_event(
                session, RUN_NAME, order_reference,
                consumption["material_event_id"], _at(10, 20),
                "MAT-CUSTODY-INT-CONSUMED-REVERSAL",
                "operation progress depends on recorded consumption",
            )
        session.rollback()

    _, consumed_unmapped, _ = _quantum_parts(unmapped_quantity, unmapped_scale)
    with Session(mrp_ready) as session:
        unmapped_issue = issue_production_material(
            session, RUN_NAME, order_reference, unmapped_requirement_sequence,
            unmapped_quantity, _at(11), "MAT-CUSTODY-UNMAPPED-ISSUE",
            source_reference="stores-ticket-unmapped-1",
            reason="issue for unmapped material",
        )
        unmapped_consumption = record_production_material_event(
            session, RUN_NAME, order_reference,
            unmapped_issue["material_event_id"], "consumed",
            consumed_unmapped, _at(11, 1), "MAT-CUSTODY-UNMAPPED-CONSUMED",
            source_reference="material-consumption-unmapped-1",
            reason="test reversible custody correction",
        )
        assert record_production_material_event(
            session, RUN_NAME, order_reference,
            unmapped_issue["material_event_id"], "consumed",
            consumed_unmapped, _at(11, 1), "MAT-CUSTODY-UNMAPPED-CONSUMED",
            source_reference="material-consumption-unmapped-1",
            reason="test reversible custody correction",
        )["idempotent_replay"]
        reversal = reverse_production_material_event(
            session, RUN_NAME, order_reference,
            unmapped_consumption["material_event_id"], _at(11, 2),
            "MAT-CUSTODY-UNMAPPED-REVERSAL",
            "correct an unlinked material consumption entry",
        )
        assert reversal["idempotent_replay"] is False
        assert reverse_production_material_event(
            session, RUN_NAME, order_reference,
            unmapped_consumption["material_event_id"], _at(11, 2),
            "MAT-CUSTODY-UNMAPPED-REVERSAL",
            "correct an unlinked material consumption entry",
        )["idempotent_replay"]
        with pytest.raises(ValueError, match="reused with different input"):
            reverse_production_material_event(
                session, RUN_NAME, order_reference,
                unmapped_consumption["material_event_id"], _at(11, 2),
                "MAT-CUSTODY-UNMAPPED-REVERSAL",
                "correct an unlinked material consumption entry",
                source_reference="different-reversal-reference",
            )
        session.commit()

    with Session(mrp_ready) as session:
        returns = [
            (returned_internal, "serviceable", None),
            (quantum * 2, "quarantined", "QUARANTINE"),
        ]
        quarantine = session.scalar(select(InventoryLocation).join(
            InventoryWarehouse,
            InventoryWarehouse.id == InventoryLocation.warehouse_id,
        ).where(
            InventoryWarehouse.facility_id == internal_facility_id,
            InventoryLocation.location_type == "quality_quarantine",
        ).order_by(InventoryLocation.code))
        assert quarantine is not None
        store_location = session.scalar(select(InventoryLocation).join(
            InventoryWarehouse,
            InventoryWarehouse.id == InventoryLocation.warehouse_id,
        ).where(
            InventoryWarehouse.facility_id == internal_facility_id,
            InventoryLocation.location_type.in_(
                ("material_storage", "component_storage", "production_staging"),
            ),
        ).order_by(InventoryWarehouse.code, InventoryLocation.code))
        assert store_location is not None
        quarantine_code = quarantine.code
        store_location_code = store_location.code
        first_return_key = "R" * 120
        session.commit()
        receive_inventory(
            session, "mrp-release-stock", internal_item_code,
            internal_facility_id, store_location_code,
            Decimal("1.000") if internal_scale >= 3 else Decimal(1),
            Decimal("4.00"), AS_OF + timedelta(days=1),
            "MAT-CUSTODY-LATER-RECEIPT", "subsequent procurement receipt",
        )
        for index, (quantity, disposition, location) in enumerate(returns):
            record_production_material_event(
                session, RUN_NAME, order_reference,
                internal_issue["material_event_id"],
                "returned", quantity, _later_at(2, 11, index),
                first_return_key if index == 0 else f"MAT-CUSTODY-INT-RETURN-{index}",
                disposition=disposition,
                quarantine_location_code=(
                    quarantine_code if location is not None else None
                ),
                source_reference=f"return-note-int-{index}",
                reason=f"{disposition} production material return",
            )
        session.commit()

    with Session(mrp_ready) as session:
        # Validate both the current material ledger and the frozen operation
        # support links before asserting independent report projections.
        report = manufacturing_material_reconciliation_report(
            session, RUN_NAME, AS_OF + timedelta(days=2),
            order_reference=order_reference,
        )
        validation = validate_manufacturing_materials(
            session, RUN_NAME, AS_OF + timedelta(days=2),
        )
        assert validation["valid"], validation["violations"]
        assert report["operational_material_values_are_not_general_ledger_postings"]
        operation_report = production_operation_execution_report(
            session, RUN_NAME, _at(10, 15),
        )
        internal_row = next(row for row in operation_report["operations"] if (
            row["production_order"] == order_reference
            and row["operation_sequence"] == internal_sequence
        ))
        external_row = next(row for row in operation_report["operations"] if (
            row["production_order"] == order_reference
            and row["operation_sequence"] == external_sequence
        ))
        assert internal_row["material_evidence_state"] == "supported"
        assert external_row["material_evidence_state"] == "supported"
        assert internal_row["material_evidence_event_ids"]
        external_material = next(
            row for row in report["rows"]
            if row["item_code"] == external_item_code
        )
        assert report["unresolved_transformation_count"] > 0
        assert external_material["unresolved_transformations"]
        assert Decimal(external_material["external_custody_quantity"]) > 0
        assert Decimal(external_material["consumed_quantity"]) == consumed_external
        assert Decimal(external_material["rejected_or_quarantined_quantity"]) == returned_external
        assert Decimal(external_material["issued_quantity"]) == external_quantity
        internal_material = next(
            row for row in report["rows"]
            if row["item_code"] == internal_item_code
        )
        assert Decimal(internal_material["returned_quantity"]) == (
            returned_internal + quantum * 2
        )
        assert Decimal(internal_material["consumed_quantity"]) == consumed_internal
        original_issue_value = Decimal(internal_material["original_issue_value_gbp"])
        returned_value = Decimal(internal_material["returned_value_gbp"])
        assert Decimal("0.00") < returned_value < original_issue_value
        assert original_issue_value == internal_quantity.quantize(Decimal("0.01"))
        returned_quantity = Decimal(internal_material["returned_quantity"])
        assert abs(returned_value - returned_quantity) <= Decimal("0.02")
        assert returned_value < returned_quantity * Decimal("4.00")
        unmapped_material = next(
            row for row in report["rows"]
            if row["item_code"] == unmapped_item_code
        )
        assert Decimal(unmapped_material["consumed_quantity"]) == 0
        returned_movement = session.scalar(select(InventoryMovement).join(
            ProductionMaterialEvent,
            ProductionMaterialEvent.inventory_movement_id == InventoryMovement.id,
        ).where(
            ProductionMaterialEvent.idempotency_key == first_return_key,
        ))
        assert returned_movement is not None
        assert len(returned_movement.idempotency_key) <= 120
        assert session.scalar(select(func.count(InventoryMovement.id)).where(
            InventoryMovement.idempotency_key == returned_movement.idempotency_key,
        )) == 1
        session.commit()

    database_url = mrp_ready.url.render_as_string(hide_password=False)
    assert main([
        "--database-url", database_url, "production-material-reconciliation-report",
        "--run", RUN_NAME, "--as-of", (AS_OF + timedelta(days=2)).isoformat(),
        "--order", order_reference,
    ]) == 0
    cli_report = json.loads(capsys.readouterr().out)
    assert cli_report["unresolved_transformation_count"] > 0
    assert main([
        "--database-url", database_url, "validate-production-materials",
        "--run", RUN_NAME, "--as-of", (AS_OF + timedelta(days=2)).isoformat(),
    ]) == 0
    assert json.loads(capsys.readouterr().out)["valid"] is True
