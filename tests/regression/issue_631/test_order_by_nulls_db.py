"""Issue #631 against PostgreSQL: missing values land where the direction says.

Where a row without a value sorts used to depend on how the field is stored.
``v_reading`` stores the same four rows five ways: 1 is the low value, 2 the high
one, 3 has a JSON ``null`` and 4 has no key at all (both NULL in a column).
"""

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from tests.unit.utils.test_response_utils import extract_graphql_data

import fraiseql
from fraiseql.db import FraiseQLRepository, register_type_for_view
from fraiseql.fastapi import create_fraiseql_app
from fraiseql.sql.graphql_order_by_generator import OrderByItem

pytestmark = pytest.mark.database

COLUMNS = {"id", "col", "jcol", "data"}
STORAGES = ["n", "p.n", "d", "s", "col"]
PLACED = {
    "ASC_NULLS_FIRST": [3, 4, 1, 2],
    "ASC_NULLS_LAST": [1, 2, 3, 4],
    "DESC_NULLS_FIRST": [3, 4, 2, 1],
    "DESC_NULLS_LAST": [2, 1, 3, 4],
}


@pytest_asyncio.fixture(scope="class", loop_scope="class")
async def reading_view(class_db_pool, test_schema) -> str:
    async with class_db_pool.connection() as conn:
        await conn.execute(
            f"""
            CREATE TABLE {test_schema}.tb_reading (
                id int PRIMARY KEY, col int, jcol jsonb, doc jsonb NOT NULL
            );
            INSERT INTO {test_schema}.tb_reading VALUES
                (1, 5, '5', '{{"n": 5, "p": {{"n": 5}}, "d": "2026-01-01", "s": "a"}}'),
                (2, 900, '900', '{{"n": 900, "p": {{"n": 900}}, "d": "2026-12-01", "s": "b"}}'),
                (3, NULL, 'null', '{{"n": null, "p": {{"n": null}}, "d": null, "s": null}}'),
                (4, NULL, NULL, '{{}}');
            CREATE VIEW {test_schema}.v_reading AS
                SELECT id, col, jcol,
                       doc || jsonb_build_object('id', id, 'col', col, 'jcol', jcol) AS data
                FROM {test_schema}.tb_reading;
            """
        )
        await conn.commit()
    return f"{test_schema}.v_reading"


@pytest.fixture
def reading_type(reading_view, clear_registry):
    from datetime import date

    @fraiseql.type
    class Part:
        n: int | None

    @fraiseql.type(sql_source=reading_view, jsonb_column="data")
    class Reading:
        id: int
        n: int | None
        p: Part | None
        d: date | None
        s: str | None
        col: int | None
        jcol: int | None

    register_type_for_view(
        reading_view, Reading, table_columns=COLUMNS, has_jsonb_data=True, jsonb_column="data"
    )
    return Reading


def _sort(field: str, direction: str) -> list[OrderByItem]:
    """Sort on *field*, then on id: rows without a value compare equal."""
    collation = "C" if field == "s" else None
    return [
        OrderByItem(field=field, direction=direction, collation=collation),
        OrderByItem(field="id"),
    ]


async def _find(pool, view: str, **kwargs: Any) -> list[dict[str, Any]]:
    repo = FraiseQLRepository(pool, context={"mode": "development"})
    return extract_graphql_data(await repo.find(view, **kwargs), view)


async def _ids(pool, view: str, field: str, direction: str) -> list[int]:
    return [row["id"] for row in await _find(pool, view, order_by=_sort(field, direction))]


@pytest.mark.usefixtures("test_schema", "reading_type")
class TestFind:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("field", STORAGES)
    @pytest.mark.parametrize("direction", PLACED)
    async def test_same_rows_in_the_same_place_for_every_storage(
        self, class_db_pool, reading_view, field, direction
    ) -> None:
        ids = await _ids(class_db_pool, reading_view, field, direction)

        assert ids == PLACED[direction]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("field", STORAGES)
    @pytest.mark.parametrize("direction", ["ASC", "DESC"])
    async def test_without_a_placement_the_storage_still_decides(
        self, class_db_pool, reading_view, field, direction
    ) -> None:
        if field in ("n", "p.n"):  # jsonb: a JSON null is the lowest value, an absent key SQL NULL
            expected = {"ASC": [3, 1, 2, 4], "DESC": [4, 2, 1, 3]}
        else:
            expected = {"ASC": [1, 2, 3, 4], "DESC": [3, 4, 2, 1]}

        assert await _ids(class_db_pool, reading_view, field, direction) == expected[direction]

    @pytest.mark.asyncio
    async def test_a_jsonb_column_keeps_its_json_nulls_as_values(
        self, class_db_pool, reading_view
    ) -> None:
        """Known limit: only the column's name is registered, not that it is jsonb."""
        ids = await _ids(class_db_pool, reading_view, "jcol", "ASC_NULLS_LAST")

        assert ids == [3, 1, 2, 4]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("direction", "expected"),
        [("DESC_NULLS_LAST", ["900", "5", None]), ("ASC_NULLS_FIRST", [None, "5", "900"])],
    )
    async def test_aggregated_dimension(
        self, class_db_pool, reading_view, direction, expected
    ) -> None:
        rows = await _find(
            class_db_pool,
            reading_view,
            group_by=["n"],
            aggregations={"total": "COUNT(*)"},
            order_by={"n": direction},
        )

        # The dimension is text here, so 900 sorts above 5 only as "9" > "5"
        assert [row["n"] for row in rows] == expected

    @pytest.mark.asyncio
    async def test_aggregated_measure(self, class_db_pool, reading_view) -> None:
        rows = await _find(
            class_db_pool,
            reading_view,
            group_by=["id"],
            aggregations={"top": "MAX(n)"},
            order_by=[{"top": "DESC_NULLS_LAST"}, {"id": "ASC"}],
        )

        assert [int(row["id"]) for row in rows] == [2, 1, 3, 4]


@pytest.fixture
def client(class_db_pool, reading_view, reading_type) -> TestClient:
    from fraiseql.fastapi.dependencies import set_db_pool

    @fraiseql.query
    async def readings(info, order_by=None) -> list[reading_type]:
        return await info.context["db"].find(reading_view, "readings", info, order_by=order_by)

    @fraiseql.query
    async def undeclared(info) -> list[reading_type]:
        return await info.context["db"].find(reading_view, "undeclared", info)

    set_db_pool(class_db_pool)

    async def context_getter(request, user=None):
        return {"db": FraiseQLRepository(class_db_pool), "user": user}

    app = create_fraiseql_app(
        database_url="postgresql://test/test",
        types=[reading_type],
        queries=[readings, undeclared],
        production=False,
        context_getter=context_getter,
    )
    return TestClient(app)


@pytest.mark.usefixtures("test_schema")
class TestGraphQL:
    @staticmethod
    def _post(client: TestClient, query: str, variables: dict[str, Any] | None = None) -> Any:
        response = client.post("/graphql", json={"query": query, "variables": variables})
        assert response.status_code == 200, response.text
        body = json.loads(response.text)
        assert "errors" not in body, body["errors"]
        return body["data"]

    @pytest.mark.parametrize("field", ["readings", "undeclared"])
    @pytest.mark.parametrize("direction", PLACED)
    def test_literal(self, client, field, direction) -> None:
        query = f"{{ {field}(orderBy: [{{n: {direction}}}, {{id: ASC}}]) {{ id }} }}"

        rows = self._post(client, query)[field]

        assert [row["id"] for row in rows] == PLACED[direction]

    @pytest.mark.parametrize("sort", [{"d": "DESC_NULLS_LAST"}, {"p": {"n": "DESC_NULLS_LAST"}}])
    def test_variable(self, client, sort) -> None:
        query = "query Q($o: [ReadingOrderByInput!]) { readings(orderBy: $o) { id } }"

        rows = self._post(client, query, {"o": [sort, {"id": "ASC"}]})["readings"]

        assert [row["id"] for row in rows] == [2, 1, 3, 4]


@pytest_asyncio.fixture(scope="class", loop_scope="class")
async def cost_view(class_db_pool, test_schema) -> str:
    """A monthly view and its daily one, holding the previous month and today."""
    today = datetime.now(tz=UTC).date()
    previous = (today.replace(day=1) - timedelta(days=1)).replace(day=1)
    async with class_db_pool.connection() as conn:
        for name in ("v_cost", "v_cost_day"):
            await conn.execute(
                f"""
                CREATE TABLE {test_schema}.{name} (id int, date date, data jsonb);
                INSERT INTO {test_schema}.{name} VALUES
                    (1, '{previous}', '{{"region": "a", "cost": 5}}'),
                    (2, '{previous}', '{{"region": "b", "cost": 900}}'),
                    (3, '{today}', '{{"region": null, "cost": 1}}');
                """
            )
        await conn.commit()
    return f"{test_schema}.v_cost"


@pytest.mark.usefixtures("test_schema")
class TestPartialPeriod:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("direction", "expected"),
        [("DESC_NULLS_LAST", ["b", "a", None]), ("ASC_NULLS_FIRST", [None, "a", "b"])],
    )
    async def test_sort_across_the_union(
        self, class_db_pool, cost_view, clear_registry, direction, expected
    ) -> None:
        @fraiseql.type(sql_source=cost_view, jsonb_column="data")
        class Cost:
            region: str | None
            cost: int

        register_type_for_view(
            cost_view,
            Cost,
            table_columns={"id", "date", "data"},
            has_jsonb_data=True,
            jsonb_column="data",
            aggregation={
                "native_dimensions": ["date"],
                "fine_grain_view": f"{cost_view}_day",
                "time_grain_column": "date",
                "time_grain_trunc": "month",
            },
        )
        today = datetime.now(tz=UTC).date()
        previous = (today.replace(day=1) - timedelta(days=1)).replace(day=1)

        rows = await _find(
            class_db_pool,
            cost_view,
            where={"date": {"gte": previous.isoformat()}},
            group_by=["region"],
            aggregations={"cost": "SUM(cost)"},
            order_by={"region": direction},
        )

        assert [row["region"] for row in rows] == expected
