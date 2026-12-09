"""Optional pytest plugin for isolated PERF.3 comparison runs.

Set PERF3_REPORT to a JSON output path; set PERF3_INSTRUMENT=1 to collect
SQL timings and selected Python call counts during each test's call phase.
"""

import hashlib
import json
import os
import sqlite3
import sys
import time
from collections import Counter
from contextlib import closing
from pathlib import Path

import pytest
from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session


_active = None
_report = {}
_started = {}
_instrument = os.environ.get("PERF3_INSTRUMENT") == "1"
_functions = {
    ("pricing.py", "observation"),
    ("pricing.py", "run_pricing"),
    ("events.py", "customer_state_at"),
    ("orders.py", "order_rows"),
    ("service.py", "plan_mrp"),
    ("service.py", "schedule_production"),
    ("service.py", "release_production_orders"),
    ("event_reports.py", "compare_event_scenarios"),
}
_function_names = {name for _, name in _functions}


def _before_execute(conn, cursor, statement, parameters, context, executemany):
    if _active is not None:
        _started[id(context)] = time.perf_counter()


def _after_execute(conn, cursor, statement, parameters, context, executemany):
    if _active is not None:
        started = _started.pop(id(context), None)
        if started is not None:
            _active["sql_seconds"] += time.perf_counter() - started
            kind = statement.lstrip().split(None, 1)[0].upper()
            _active["sql"][kind] += 1


def _before_flush(session, flush_context, instances):
    if _active is not None:
        _active["flushes"] += 1


def _profile(frame, event_name, arg):
    if _active is not None and event_name == "call":
        code = frame.f_code
        if code.co_name in _function_names and "enterprisesim" in code.co_filename:
            path = Path(code.co_filename)
            if (path.name, code.co_name) in _functions:
                _active["calls"][f"{path.parent.name}/{path.name}:{code.co_name}"] += 1


def pytest_configure(config):
    if _instrument:
        event.listen(Engine, "before_cursor_execute", _before_execute)
        event.listen(Engine, "after_cursor_execute", _after_execute)
        event.listen(Session, "before_flush", _before_flush)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_call(item):
    global _active
    metrics = {"sql": Counter(), "sql_seconds": 0.0, "flushes": 0, "calls": Counter()}
    _active = metrics
    start = time.perf_counter()
    if _instrument:
        sys.setprofile(_profile)
    try:
        yield
    finally:
        if _instrument:
            sys.setprofile(None)
        metrics["wall_seconds"] = time.perf_counter() - start
        _active = None
        _report[item.nodeid] = metrics


def _snapshot(engine):
    path = engine.url.database
    if engine.dialect.name != "sqlite" or not path:
        raise ValueError("benchmark requires a file-based SQLite test database")
    tables = {}
    with closing(sqlite3.connect(path)) as connection:
        names = connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' AND name != 'alembic_version' ORDER BY name"
        ).fetchall()
        for (name,) in names:
            escaped = name.replace('"', '""')
            rows = connection.execute(f'SELECT * FROM "{escaped}" ORDER BY rowid')
            digest = hashlib.sha256()
            count = 0
            for row in rows:
                digest.update(repr(row).encode("utf-8"))
                digest.update(b"\n")
                count += 1
            tables[name] = {"rows": count, "sha256": digest.hexdigest()}
    return tables


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    result = outcome.get_result()
    if result.when != "call" or item.nodeid not in _report:
        return
    _report[item.nodeid]["outcome"] = result.outcome
    for name in ("event_demo", "mrp_ready", "ready"):
        value = item.funcargs.get(name)
        engine = value.get("engine") if isinstance(value, dict) else value
        if isinstance(engine, Engine):
            _report[item.nodeid]["tables"] = _snapshot(engine)
            savedir = os.environ.get("PERF3_SAVE_DIR")
            if savedir:
                target = Path(savedir) / f"{item.originalname}.db"
                with closing(sqlite3.connect(engine.url.database)) as source, closing(sqlite3.connect(target)) as dest:
                    source.backup(dest)
            break


def pytest_sessionfinish(session, exitstatus):
    destination = os.environ.get("PERF3_REPORT")
    if destination:
        Path(destination).write_text(
            json.dumps(_report, indent=2, sort_keys=True), encoding="utf-8"
        )
