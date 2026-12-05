"""Issue #610 against PostgreSQL: an aggregated ``order_by`` plans and sorts.

Each sale carries its region and cost in the JSONB document only. Grouped by
region: north has 3 sales for 6, south 1 for 50, west 2 for 20.
"""

import pytest
import pytest_asyncio
from tests.unit.utils.test_response_utils import extract_graphql_data

from fraiseql.db import FraiseQLRepository, register_type_for_view
from fraiseql.sql.order_by_generator import OrderBy, OrderBySet

pytestmark = pytest.mark.database

GROUP_BY = ["dimensions.region"]
AGGREGATIONS = {"n": "COUNT(*)", "measures.cost": "SUM(measures.cost)"}


@pytest_asyncio.fixture(scope="class", loop_scope="class")
async def sales_view(class_db_pool, test_schema) -> str:
    async with class_db_pool.connection() as conn:
        await conn.execute(
            f"""
            CREATE TABLE {test_schema}.tb_sale (id int PRIMARY KEY, region text, cost numeric);
            INSERT INTO {test_schema}.tb_sale VALUES
                (1, 'north', 1), (2, 'north', 2), (3, 'north', 3),
                (4, 'south', 50), (5, 'west', 5), (6, 'west', 15);
            CREATE VIEW {test_schema}.v_sale AS
                SELECT id, jsonb_build_object(
                    'id', id,
                    'dimensions', jsonb_build_object('region', region),
                    'measures', jsonb_build_object('cost', cost)
                ) AS data
                FROM {test_schema}.tb_sale;
            """
        )
        await conn.commit()
    return f"{test_schema}.v_sale"


class _Sale:
    """Stand-in for an analytics @fraise_type class."""


@pytest.fixture(autouse=True)
def _registered(sales_view, clear_registry) -> None:
    register_type_for_view(
        sales_view, _Sale, table_columns={"id", "data"}, has_jsonb_data=True, jsonb_column="data"
    )


async def _regions(pool, view: str, order_by) -> list[str]:
    repo = FraiseQLRepository(pool, context={"mode": "development"})
    result = await repo.find(view, group_by=GROUP_BY, aggregations=AGGREGATIONS, order_by=order_by)
    return [row["dimensions"]["region"] for row in extract_graphql_data(result, view)]


@pytest.mark.usefixtures("test_schema")
class TestAggregatedOrderBy:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("order_by", "expected"),
        [
            ([{"dimensions.region": "ASC"}], ["north", "south", "west"]),
            ([{"dimensions.region": "DESC"}], ["west", "south", "north"]),
            ([{"n": "DESC"}], ["north", "west", "south"]),
            ([{"measures.cost": "DESC"}], ["south", "west", "north"]),
            ([{"n": "ASC"}, {"dimensions.region": "DESC"}], ["south", "west", "north"]),
        ],
    )
    async def test_sorts_on_the_selected_expression(
        self, class_db_pool, sales_view, order_by, expected
    ) -> None:
        assert await _regions(class_db_pool, sales_view, order_by) == expected

    @pytest.mark.asyncio
    async def test_collation_plans(self, class_db_pool, sales_view) -> None:
        order_by = OrderBySet([OrderBy("dimensions.region", "desc", collation="C")])

        assert await _regions(class_db_pool, sales_view, order_by) == [
            "west",
            "south",
            "north",
        ]

    @pytest.mark.asyncio
    async def test_ungrouped_key_does_not_fail_the_query(self, class_db_pool, sales_view) -> None:
        regions = await _regions(class_db_pool, sales_view, [{"id": "ASC"}])

        assert sorted(regions) == ["north", "south", "west"]
