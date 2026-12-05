"""Issue #609 against PostgreSQL: a registered column sorts as its SQL type.

``v_host`` carries each field twice: as a column and as a JSONB key. The JSONB
copy is text (or a JSON null), so sorting it gives a different order from the
column for every field here:

- ``ip_address`` (inet): ``10.0.0.9 < 10.0.0.10 < 10.0.0.100``; as text, 10, 100, 9.
- ``weight`` (numeric, serialised as a string): same, 9 < 10 < 100.
- ``note`` (text, NULL on host 1): SQL NULL sorts last ascending; a JSON null
  sorts before every string.
"""

import json

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from tests.unit.utils.test_response_utils import extract_graphql_data

import fraiseql
from fraiseql.db import FraiseQLRepository, register_type_for_view
from fraiseql.fastapi import create_fraiseql_app

pytestmark = pytest.mark.database

COLUMNS = {"id", "ip_address", "weight", "note", "data"}


@pytest_asyncio.fixture(scope="class", loop_scope="class")
async def host_view(class_db_pool, test_schema) -> str:
    async with class_db_pool.connection() as conn:
        await conn.execute(
            f"""
            CREATE TABLE {test_schema}.tb_host (
                id int PRIMARY KEY, ip_address inet NOT NULL, weight numeric NOT NULL,
                note text
            );
            INSERT INTO {test_schema}.tb_host VALUES
                (1, '10.0.0.9', 9, NULL),
                (2, '10.0.0.10', 10, 'b'),
                (3, '10.0.0.100', 100, 'a');
            CREATE VIEW {test_schema}.v_host AS
                SELECT id, ip_address, weight, note,
                       jsonb_build_object(
                           'id', id,
                           'ip_address', host(ip_address),
                           'weight', weight::text,
                           'note', note
                       ) AS data
                FROM {test_schema}.tb_host;
            """
        )
        await conn.commit()
    return f"{test_schema}.v_host"


@pytest.fixture
def host_type(host_view, clear_registry):
    @fraiseql.type(sql_source=host_view, jsonb_column="data")
    class Host:
        id: int
        ip_address: str
        weight: str
        note: str | None

    return Host


def _register(view: str, host_type: type, **extra) -> None:
    register_type_for_view(
        view, host_type, table_columns=COLUMNS, has_jsonb_data=True, jsonb_column="data", **extra
    )


async def _ids(pool, view: str, **kwargs) -> list[int]:
    repo = FraiseQLRepository(pool, context={"mode": "development"})
    rows = extract_graphql_data(await repo.find(view, **kwargs), view)
    return [row["id"] for row in rows]


@pytest.mark.usefixtures("test_schema")
class TestFindSortsOnTheColumn:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("field", "direction", "expected"),
        [
            ("ip_address", "ASC", [1, 2, 3]),
            ("ip_address", "DESC", [3, 2, 1]),
            ("weight", "ASC", [1, 2, 3]),
            ("note", "ASC", [3, 2, 1]),
            ("note", "DESC", [1, 2, 3]),
        ],
    )
    async def test_sorts_as_the_column_type(
        self, class_db_pool, host_view, host_type, field, direction, expected
    ) -> None:
        _register(host_view, host_type)

        ids = await _ids(class_db_pool, host_view, order_by=[{field: direction}])

        assert ids == expected

    @pytest.mark.asyncio
    async def test_where_and_order_by_read_the_same_column(
        self, class_db_pool, host_view, host_type
    ) -> None:
        _register(host_view, host_type)

        ids = await _ids(
            class_db_pool,
            host_view,
            where={"weight": {"gte": 10}},
            order_by=[{"weight": "DESC"}],
        )

        assert ids == [3, 2]


@pytest.mark.usefixtures("test_schema")
class TestCollatedSort:
    """``default_string_collation`` collates every ``str`` field, including one
    backed by an inet column, where ``COLLATE`` is an error. It sorts on the
    JSONB text instead, as it did before #609."""

    @pytest.mark.asyncio
    async def test_default_collation_on_an_inet_column(
        self, class_db_pool, host_view, host_type
    ) -> None:
        from fraiseql.fastapi.config import FraiseQLConfig

        _register(host_view, host_type)
        config = FraiseQLConfig(database_url="postgresql://test/test", default_string_collation="C")
        repo = FraiseQLRepository(class_db_pool, context={"mode": "development", "config": config})

        result = await repo.find(host_view, order_by=[{"ip_address": "ASC"}])

        assert [row["id"] for row in extract_graphql_data(result, host_view)] == [2, 3, 1]


@pytest.mark.usefixtures("test_schema")
class TestOptOut:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("field", "expected"),
        [("ip_address", [2, 3, 1]), ("weight", [2, 3, 1]), ("note", [1, 3, 2])],
    )
    async def test_sorts_on_the_jsonb_document(
        self, class_db_pool, host_view, host_type, field, expected
    ) -> None:
        _register(host_view, host_type, order_by_columns=False)

        ids = await _ids(class_db_pool, host_view, order_by=[{field: "ASC"}])

        assert ids == expected


@pytest.fixture
def client(class_db_pool, host_view, host_type) -> TestClient:
    from fraiseql.fastapi.dependencies import set_db_pool

    @fraiseql.query
    async def hosts(info, order_by=None) -> list[host_type]:
        return await info.context["db"].find(host_view, "hosts", info, order_by=order_by)

    set_db_pool(class_db_pool)

    async def context_getter(request, user=None):
        return {"db": FraiseQLRepository(class_db_pool), "user": user}

    app = create_fraiseql_app(
        database_url="postgresql://test/test",
        types=[host_type],
        queries=[hosts],
        production=False,
        context_getter=context_getter,
    )
    _register(host_view, host_type)
    return TestClient(app)


@pytest.mark.usefixtures("test_schema")
class TestGraphQLOrderBy:
    def test_order_by_input_sorts_on_the_column(self, client: TestClient) -> None:
        query = "{ hosts(orderBy: [{ipAddress: ASC}]) { id ipAddress } }"

        response = client.post("/graphql", json={"query": query})

        assert response.status_code == 200, response.text
        body = json.loads(response.text)
        assert "errors" not in body, body["errors"]
        assert [row["ipAddress"] for row in body["data"]["hosts"]] == [
            "10.0.0.9",
            "10.0.0.10",
            "10.0.0.100",
        ]
