"""Performance benchmarks for field selection filtering."""

import json
import time

import pytest

from fraiseql import _get_fraiseql_rs
from tests.unit.mutations.selection_document import legacy_document


@pytest.fixture
def fraiseql_rs():
    """Get Rust module."""
    rs = _get_fraiseql_rs()
    if rs is None:
        pytest.skip("Rust extension not available")
    return rs


def test_performance_small_response_field_filtering(fraiseql_rs):
    """Benchmark field filtering on small response (5 fields, request 2)."""
    fake_result = {
        "status": "success",
        "message": "Created",
        "entity_id": "123",
        "entity_type": "Machine",
        "entity": {"id": "123", "name": "Test"},
        "updated_fields": ["name"],
        "cascade": None,
        "metadata": None,
        "is_simple_format": False,
    }

    selected_fields = ["status", "machine"]

    def run_filtering():
        return fraiseql_rs.build_mutation_response(
            json.dumps(fake_result),
            "createMachine",
            "CreateMachineSuccess",
            "CreateMachineError",
            "machine",
            "Machine",
            None,
            True,
            None,
            None,
            legacy_document(selected_fields, None, "machine", None),
        )

    start = time.perf_counter()
    iterations = 10000
    for _ in range(iterations):
        run_filtering()
    end = time.perf_counter()
    avg_time = (end - start) / iterations
    print(f"✅ Small response: {avg_time * 1000:.3f}ms avg ({iterations} iterations)")


def test_performance_medium_response_field_filtering(fraiseql_rs):
    """Benchmark field filtering on medium response (20 fields, request 5)."""
    # Create response with many auto-injected fields + entity
    fake_result = {
        "status": "success",
        "message": "Machine created with full configuration",
        "entity_id": "123",
        "entity_type": "Machine",
        "entity": {
            "id": "123",
            "name": "Machine X",
            "serial_number": "SN-001",
            "model": "Model A",
            "manufacturer": "Manufacturer B",
            "location": {"id": "loc1", "name": "Warehouse A"},
            "contract": {"id": "c1", "name": "Contract 1"},
            "status": "active",
            "notes": "Some notes here",
            "metadata": {"key1": "value1", "key2": "value2"},
        },
        "updated_fields": ["name", "serial_number", "model", "location_id"],
        "cascade": {"deleted": {}, "updated": {}},
        "metadata": None,
        "is_simple_format": False,
    }

    # Request only 5 fields out of many available
    selected_fields = ["status", "message", "machine", "updatedFields", "id"]

    def run_filtering():
        return fraiseql_rs.build_mutation_response(
            json.dumps(fake_result),
            "createMachine",
            "CreateMachineSuccess",
            "CreateMachineError",
            "machine",
            "Machine",
            None,
            True,
            None,
            None,
            legacy_document(selected_fields, None, "machine", None),
        )

    start = time.perf_counter()
    iterations = 5000
    for _ in range(iterations):
        run_filtering()
    end = time.perf_counter()
    avg_time = (end - start) / iterations
    print(f"✅ Medium response: {avg_time * 1000:.3f}ms avg ({iterations} iterations)")


def test_performance_large_cascade_field_filtering(fraiseql_rs):
    """Benchmark field filtering on response with large cascade (100 entities)."""
    # Create 100 reservation entities in cascade
    cascade_entities = [
        {"id": f"r{i}", "name": f"Reservation {i}", "status": "cancelled"} for i in range(100)
    ]

    fake_result = {
        "status": "success",
        "message": "Machine deleted with cascade",
        "entity_id": "123",
        "entity_type": "Machine",
        "entity": {"id": "123", "name": "Machine X"},
        "updated_fields": [],
        "cascade": {"deleted": {"Reservation": cascade_entities}, "updated": {}},
        "metadata": None,
        "is_simple_format": False,
    }

    # Request cascade but filter entity fields
    selected_fields = ["status", "machine", "cascade"]
    cascade_selections = {
        "fields": ["deleted"],
        "deleted": {
            "fields": ["Reservation"],
            "Reservation": {
                "fields": ["id", "status"]  # Don't request 'name'
            },
        },
    }

    def run_filtering():
        return fraiseql_rs.build_mutation_response(
            json.dumps(fake_result),
            "deleteMachine",
            "DeleteMachineSuccess",
            "DeleteMachineError",
            "machine",
            "Machine",
            json.dumps(cascade_selections),
            True,
            None,
            None,
            legacy_document(selected_fields, None, "machine", None),
        )

    start = time.perf_counter()
    iterations = 1000
    for _ in range(iterations):
        run_filtering()
    end = time.perf_counter()
    avg_time = (end - start) / iterations
    print(f"✅ Large cascade: {avg_time * 1000:.3f}ms avg ({iterations} iterations)")


def test_performance_no_filtering_vs_filtering(fraiseql_rs):
    """Compare performance: filtering vs no filtering.

    Timed in thread CPU time, not wall time, so time the thread spends descheduled
    (pytest-xdist workers, CI neighbours) isn't counted: on a saturated machine wall time
    put the overhead anywhere from -36% to +47%. CPU time still varies when other
    processes share the core, so the two variants run in alternating batches, each scored
    by its fastest batch, and the comparison is re-measured up to three times. A real
    regression fails every attempt; a burst of contention doesn't.

    Filtering costs about a microsecond on a 4-7 microsecond call: 15% on an idle
    machine, up to 20% with every core busy, since contention slows both variants
    and the gap with them. The bound is 50%, so that cost passes on a loaded runner
    while a filter that adds another two microseconds still fails.
    """
    fake_result = json.dumps(
        {
            "status": "success",
            "message": "Created",
            "entity_id": "123",
            "entity_type": "Test",
            "entity": {"id": "123", "name": "Test", "serial": "SN-001", "model": "A"},
            "updated_fields": ["name", "serial"],
            "cascade": None,
            "metadata": None,
            "is_simple_format": False,
        }
    )

    def run(selected_fields, iterations):
        document = legacy_document(selected_fields, None, "machine", None)
        start = time.thread_time()
        for _ in range(iterations):
            fraiseql_rs.build_mutation_response(
                fake_result,
                "createMachine",
                "CreateMachineSuccess",
                "CreateMachineError",
                "machine",
                "Machine",
                None,
                True,
                None,
                None,
                document,
            )
        return time.thread_time() - start

    max_overhead = 0.5
    batches, batch_size = 10, 2000
    for _attempt in range(3):
        no_filter_time = with_filter_time = float("inf")
        for _ in range(batches):
            no_filter_time = min(no_filter_time, run(None, batch_size))
            with_filter_time = min(with_filter_time, run(["status", "machine"], batch_size))

        no_filter_avg = (no_filter_time / batch_size) * 1000
        with_filter_avg = (with_filter_time / batch_size) * 1000
        overhead = with_filter_avg - no_filter_avg
        if overhead < no_filter_avg * max_overhead:
            break

    print(f"✅ No filtering: {no_filter_avg:.3f}ms avg")
    print(f"✅ With filtering: {with_filter_avg:.3f}ms avg")
    print(f"✅ Overhead: {overhead:.3f}ms ({(overhead / no_filter_avg) * 100:.1f}%)")

    assert overhead < no_filter_avg * max_overhead, (
        f"Field filtering overhead too high: {overhead:.3f}ms ({(overhead / no_filter_avg) * 100:.1f}%)"
    )


def test_performance_canary():
    """Canary: Field filtering performance regression detector."""
    from fraiseql import _get_fraiseql_rs

    fraiseql_rs = _get_fraiseql_rs()
    if fraiseql_rs is None:
        pytest.skip("Rust extension not available")

    fake_result = {
        "status": "success",
        "message": "Test",
        "entity_id": "123",
        "entity_type": "Test",
        "entity": {"id": "123"},
        "updated_fields": [],
        "cascade": None,
        "metadata": None,
        "is_simple_format": False,
    }

    # Single call should be < 1ms
    start = time.perf_counter()
    fraiseql_rs.build_mutation_response(
        json.dumps(fake_result),
        "test",
        "TestSuccess",
        "TestError",
        "entity",
        "Test",
        None,
        True,
        None,
        None,
        legacy_document(["status"], None, "entity", None),
    )
    elapsed = (time.perf_counter() - start) * 1000

    print(f"✅ Single call: {elapsed:.3f}ms")

    # If this fails, field filtering has severe performance regression
    assert elapsed < 5.0, f"Field filtering is too slow: {elapsed:.3f}ms (expected < 5ms)"
