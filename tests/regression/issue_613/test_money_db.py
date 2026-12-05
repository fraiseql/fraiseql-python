"""Issue #613 against PostgreSQL: ``Money`` filters as a number and keeps every digit.

Each amount is a JSONB number in the view. ``123456789012345.1234`` has 19
significant digits, more than a float holds (it reads back as
``123456789012345.12``).

A query with one root field takes the Rust passthrough: the response bytes are
the JSONB digits. A query with two root fields decodes each field's rows in
Python and hands them back to Rust to merge; a number a float can't hold must
survive that round trip.
"""

import json
from decimal import Decimal

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from tests.unit.utils.test_response_utils import extract_graphql_data

import fraiseql
from fraiseql.db import FraiseQLRepository
from fraiseql.fastapi import create_fraiseql_app
from fraiseql.sql import create_graphql_where_input
from fraiseql.types import Money, Percentage

pytestmark = pytest.mark.database

_WIDE = "123456789012345.1234"
AMOUNTS = {1: "9", 2: "10", 3: "100", 4: "19.99", 5: "0.1", 6: _WIDE}


@pytest_asyncio.fixture(scope="class", loop_scope="class")
async def payment_view(class_db_pool, test_schema) -> str:
    rows = ", ".join(f"({i}, {amount}, {min(float(amount), 100)})" for i, amount in AMOUNTS.items())
    async with class_db_pool.connection() as conn:
        await conn.execute(
            f"""
            CREATE TABLE {test_schema}.tb_payment (
                id int PRIMARY KEY, amount numeric(19, 4), rate numeric(5, 2)
            );
            INSERT INTO {test_schema}.tb_payment VALUES {rows};
            CREATE VIEW {test_schema}.v_payment AS
                SELECT id, jsonb_build_object(
                    'id', id, 'amount', amount,
                    'rate', rate
                ) AS data
                FROM {test_schema}.tb_payment;
            """
        )
        await conn.commit()
    return f"{test_schema}.v_payment"


@pytest.fixture
def client(class_db_pool, test_schema, payment_view, clear_registry) -> TestClient:
    from fraiseql.fastapi.dependencies import set_db_pool

    @fraiseql.type(sql_source=payment_view, jsonb_column="data")
    class Payment:
        id: int
        amount: Money
        rate: Percentage

    payment_where = create_graphql_where_input(Payment)

    @fraiseql.query
    async def payments(info, where: payment_where | None = None) -> list[Payment]:
        return await info.context["db"].find(payment_view, "payments", info, where=where)

    set_db_pool(class_db_pool)

    async def context_getter(request, user=None):
        return {"db": FraiseQLRepository(class_db_pool), "user": user}

    app = create_fraiseql_app(
        database_url="postgresql://test/test",
        types=[Payment],
        queries=[payments],
        production=False,
        context_getter=context_getter,
    )
    return TestClient(app)


def _post(client: TestClient, query: str) -> dict:
    response = client.post("/graphql", json={"query": query})
    assert response.status_code == 200, response.text
    body = json.loads(response.text, parse_float=Decimal)  # response.json() makes floats
    assert "errors" not in body, body["errors"]
    return body["data"]


def _amounts(rows: list[dict]) -> dict[int, Decimal]:
    return {row["id"]: Decimal(str(row["amount"])) for row in rows}


def _ids(rows: list[dict]) -> list[int]:
    return sorted(row["id"] for row in rows)


EXPECTED = {i: Decimal(amount) for i, amount in AMOUNTS.items()}


@pytest.mark.usefixtures("test_schema")
class TestMoneyAgainstPostgres:
    @pytest.mark.parametrize(
        ("where", "expected"),
        [
            ('{amount: {gt: "9"}}', [2, 3, 4, 6]),  # as text, "10" and "100" sort before "9"
            ('{amount: {lt: "10"}}', [1, 5]),
            ('{amount: {gte: "10", lte: "100"}}', [2, 3, 4]),
            ('{amount: {eq: "19.99"}}', [4]),
            ('{amount: {eq: "19.9900"}}', [4]),
            ('{amount: {in: ["9", "100"]}}', [1, 3]),
            (f'{{amount: {{eq: "{_WIDE}"}}}}', [6]),
            ('{rate: {gt: "9"}}', [2, 3, 4, 6]),
        ],
    )
    def test_where_compares_as_numbers(self, client: TestClient, where: str, expected) -> None:
        data = _post(client, f"{{ payments(where: {where}) {{ id }} }}")

        assert _ids(data["payments"]) == expected

    def test_rust_passthrough_keeps_every_digit(self, client: TestClient) -> None:
        data = _post(client, "{ payments { id amount } }")

        assert _amounts(data["payments"]) == EXPECTED

    def test_multi_field_query_keeps_every_digit(self, client: TestClient) -> None:
        data = _post(client, "{ payments { id amount } again: payments { id amount } }")

        assert _amounts(data["payments"]) == EXPECTED
        assert _amounts(data["again"]) == EXPECTED

    @pytest.mark.asyncio
    async def test_repository_find_keeps_every_digit(self, class_db_pool, payment_view) -> None:
        repo = FraiseQLRepository(class_db_pool, context={"mode": "development"})
        result = await repo.find(payment_view, "payments")

        body = json.loads(bytes(result), parse_float=Decimal)
        assert _amounts(body["data"]["payments"]) == EXPECTED
        assert extract_graphql_data(result, "payments")
