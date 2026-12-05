"""Issue #610: an aggregated query sorts on the expressions it selects.

PostgreSQL accepts a sort key in an aggregated query only if it is a grouped
expression, an aggregate, or built from them. The ORDER BY generator rendered
its own JSONB extraction (``data -> 'field'``) instead, which is neither, so
any ``order_by`` on a JSONB dimension or a measure failed with GroupingError.

Each key now sorts on the expression the SELECT list renders for it, as the
partial-period UNION path does (#468).
"""

from typing import Any
from unittest.mock import MagicMock

from fraiseql.db import FraiseQLRepository
from fraiseql.sql.order_by_generator import OrderBy, OrderBySet, OrderDirection

GROUP_BY = ["ip_address", "dimensions.region"]
AGGREGATIONS = {"n": "COUNT(*)", "measures.cost": "SUM(measures.cost)"}


def _sql(**kwargs: Any) -> str:
    repo = FraiseQLRepository(MagicMock())
    kwargs.setdefault("group_by", GROUP_BY)
    kwargs.setdefault("aggregations", AGGREGATIONS)
    query = repo._build_find_query("v_610", jsonb_column="data", **kwargs)
    return query.statement.as_string(None)


def _order_by(rendered: str) -> str:
    return rendered.split(" ORDER BY ", 1)[1] if " ORDER BY " in rendered else ""


def _group_by(rendered: str) -> str:
    return rendered.split(" GROUP BY ", 1)[1].split(" ORDER BY ", 1)[0]


class TestSortKeys:
    def test_jsonb_dimension_sorts_on_its_group_by_expression(self) -> None:
        rendered = _sql(order_by=[{"ip_address": "ASC"}])

        assert _order_by(rendered) == "\"data\"->>'ip_address' ASC"
        assert _group_by(rendered).startswith("\"data\"->>'ip_address'")

    def test_nested_dimension_sorts_on_its_group_by_expression(self) -> None:
        rendered = _sql(order_by=[{"dimensions.region": "DESC"}])

        assert _order_by(rendered) == "\"data\"->'dimensions'->>'region' DESC"

    def test_measure_sorts_on_its_aggregate(self) -> None:
        rendered = _sql(order_by=[{"n": "DESC"}])

        assert _order_by(rendered) == "COUNT(*) DESC"

    def test_nested_measure_sorts_on_its_aggregate(self) -> None:
        rendered = _sql(order_by=[{"measures.cost": "ASC"}])

        assert _order_by(rendered) == "SUM((\"data\"->'measures'->>'cost')::numeric) ASC"

    def test_keys_keep_their_order(self) -> None:
        rendered = _sql(order_by=[{"n": "DESC"}, {"ip_address": "ASC"}])

        assert _order_by(rendered) == "COUNT(*) DESC, \"data\"->>'ip_address' ASC"

    def test_order_by_set_is_accepted(self) -> None:
        order_by = OrderBySet([OrderBy("ip_address", OrderDirection.DESC)])

        assert _order_by(_sql(order_by=order_by)) == "\"data\"->>'ip_address' DESC"

    def test_collation_is_applied_to_the_whole_expression(self) -> None:
        """COLLATE binds tighter than ->>, so the expression is parenthesised."""
        order_by = OrderBySet([OrderBy("ip_address", collation="C")])

        assert _order_by(_sql(order_by=order_by)) == '("data"->>\'ip_address\') COLLATE "C" ASC'


class TestKeysAnAggregatedQueryCannotSort:
    def test_ungrouped_key_is_dropped(self) -> None:
        """Same as the UNION path: neither grouped nor aggregated, not sortable."""
        rendered = _sql(order_by=[{"hostname": "ASC"}, {"n": "DESC"}])

        assert _order_by(rendered) == "COUNT(*) DESC"

    def test_nothing_sortable_means_no_order_by(self) -> None:
        rendered = _sql(order_by=[{"hostname": "ASC"}])

        assert " ORDER BY " not in rendered


class TestNativeKeysAreUnchanged:
    def test_native_dimension_sorts_on_the_column(self) -> None:
        rendered = _sql(
            group_by=["date", "ip_address"],
            native_dimensions={"date"},
            order_by=[{"date": "ASC"}],
        )

        assert _order_by(rendered) == '"t"."date" ASC'
        assert _group_by(rendered).startswith('"t"."date"')

    def test_string_order_by_names_a_grouped_column(self) -> None:
        """A string order_by is a list of columns; a native dimension is one."""
        rendered = _sql(
            group_by=["date", "ip_address"],
            native_dimensions={"date"},
            order_by="date DESC",
        )

        assert _order_by(rendered) == '"date" DESC'
        assert _group_by(rendered).startswith('"t"."date"')


class TestCamelCaseAlias:
    """order_by keys are snake_cased; an alias written in camelCase still matches."""

    def test_camel_case_measure_alias(self) -> None:
        rendered = _sql(
            aggregations={"totalCount": "COUNT(*)"},
            order_by=[{"totalCount": "DESC"}],
        )

        assert _order_by(rendered) == "COUNT(*) DESC"

    def test_camel_case_nested_measure_alias(self) -> None:
        rendered = _sql(
            aggregations={"measures.totalCost": "SUM(measures.cost)"},
            order_by=[{"measures": {"totalCost": "ASC"}}],
        )

        assert _order_by(rendered) == "SUM((\"data\"->'measures'->>'cost')::numeric) ASC"
