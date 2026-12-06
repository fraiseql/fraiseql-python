"""Issue #609: ORDER BY reads the view's registered ``table_columns``.

``where`` already compares a top-level field registered in ``table_columns``
against its SQL column. ``order_by`` used to sort the same field on the JSONB
document, so one query filtered on an ``inet`` column and sorted its JSON text.

Every ORDER BY consumer takes its column set from ``_sort_native_columns``, so
the sort, the ``AS t`` alias and the JSONB-key collector cannot disagree.
"""

from typing import Any
from unittest.mock import MagicMock

import pytest

from fraiseql.db import (
    FraiseQLRepository,
    _sort_native_columns,
    _table_metadata,
    _type_registry,
    register_type_for_view,
)
from fraiseql.sql.order_by_generator import OrderBy, OrderBySet, OrderDirection

VIEW = "v_609_host"
COLUMNS = {"id", "ip_address", "data"}


class _Host:
    """Stand-in for the reporter's @fraise_type class."""


@pytest.fixture(autouse=True)
def _clean_registry():
    yield
    for view in [v for v in _table_metadata if v.startswith("v_609")]:
        del _table_metadata[view]
    for view in [v for v in _type_registry if v.startswith("v_609")]:
        del _type_registry[view]


def _register(view_name: str = VIEW, **extra: Any) -> None:
    register_type_for_view(view_name, _Host, table_columns=COLUMNS, has_jsonb_data=True, **extra)


def _sql(view_name: str = VIEW, **kwargs: Any) -> str:
    repo = FraiseQLRepository(MagicMock())
    query = repo._build_find_query(view_name, jsonb_column="data", **kwargs)
    return query.statement.as_string(None)


class TestSortNativeColumns:
    def test_registered_columns_minus_the_jsonb_column(self) -> None:
        _register()

        assert _sort_native_columns(VIEW, "data", None) == {"id", "ip_address"}

    def test_native_dimensions_are_kept(self) -> None:
        _register()

        assert _sort_native_columns(VIEW, "data", {"period"}) == {"id", "ip_address", "period"}

    def test_aggregated_query_uses_native_dimensions_only(self) -> None:
        """GROUP BY reads JSONB for these fields; the sort key must match it."""
        _register()

        assert _sort_native_columns(VIEW, "data", {"period"}, aggregated=True) == {"period"}

    def test_unregistered_view(self) -> None:
        assert _sort_native_columns("v_609_unknown", "data", None) is None

    def test_opt_out(self) -> None:
        _register(order_by_columns=False)

        assert _sort_native_columns(VIEW, "data", None) is None

    def test_opt_out_keeps_native_dimensions(self) -> None:
        _register(order_by_columns=False)

        assert _sort_native_columns(VIEW, "data", {"period"}) == {"period"}

    def test_opt_out_is_stored(self) -> None:
        _register(order_by_columns=False)

        assert _table_metadata[VIEW]["order_by_columns"] is False

    def test_opt_in_is_the_default(self) -> None:
        _register()

        assert _table_metadata[VIEW]["order_by_columns"] is True


class TestFindQuery:
    def test_registered_column_sorts_on_the_column(self) -> None:
        rendered = _sql(order_by=[{"ip_address": "ASC"}])

        assert rendered.endswith('ORDER BY "t"."ip_address" ASC')
        assert 'FROM "v_609_host" AS t ' in rendered

    def test_without_registration_sorts_on_jsonb(self) -> None:
        rendered = _sql("v_609_unknown", order_by=[{"ip_address": "ASC"}])

        assert rendered.endswith("ORDER BY data -> 'ip_address' ASC")
        assert " AS t" not in rendered

    def test_field_that_is_not_a_column_sorts_on_jsonb(self) -> None:
        rendered = _sql(order_by=[{"hostname": "ASC"}])

        assert rendered.endswith("ORDER BY data -> 'hostname' ASC")
        assert " AS t" not in rendered

    def test_jsonb_column_itself_is_not_a_sort_column(self) -> None:
        rendered = _sql(order_by=[{"data": "ASC"}])

        assert '"t"."data"' not in rendered

    def test_mixed_sort_keeps_each_key_in_its_shape(self) -> None:
        rendered = _sql(order_by=[{"ip_address": "DESC"}, {"hostname": "ASC"}])

        assert rendered.endswith('ORDER BY "t"."ip_address" DESC, data -> \'hostname\' ASC')

    def test_aggregated_sort_matches_the_group_by_key(self) -> None:
        """Sorting t."ip_address" while grouping on JSONB would fail to plan."""
        rendered = _sql(
            group_by=["ip_address"],
            aggregations={"n": "COUNT(*)"},
            order_by=[{"ip_address": "ASC"}],
        )

        assert '"t"."ip_address"' not in rendered

    @pytest.fixture(autouse=True)
    def _registered(self) -> None:
        _register()


class TestOptOut:
    def test_opt_out_sorts_on_jsonb(self) -> None:
        _register(order_by_columns=False)

        rendered = _sql(order_by=[{"ip_address": "ASC"}])

        assert rendered.endswith("ORDER BY data -> 'ip_address' ASC")
        assert " AS t" not in rendered


class TestJsonbKeyCollector:
    def test_registered_sort_column_is_not_a_jsonb_key(self) -> None:
        _register()
        repo = FraiseQLRepository(MagicMock())

        paths = repo._jsonb_key_paths(
            VIEW, "data", {"order_by": [{"ip_address": "ASC"}, {"hostname": "ASC"}]}
        )

        assert paths == {("data", ("hostname",))}


class TestCollatedSort:
    """A collation asks for a text sort; a registered column may not be text.

    ``COLLATE`` on an ``inet``, ``numeric`` or ``uuid`` column is an error, and
    ``default_string_collation`` adds one to every ``str`` field. A collated
    instruction on a column known only from ``table_columns`` keeps the JSONB
    text sort it had before #609.
    """

    def test_collated_registered_column_sorts_on_jsonb_text(self) -> None:
        _register()
        order_by = OrderBySet([OrderBy("ip_address", collation="C")])

        rendered = _sql(order_by=order_by)

        assert rendered.endswith("ORDER BY (data ->> 'ip_address') COLLATE \"C\" ASC")
        assert " AS t" not in rendered

    def test_uncollated_key_beside_it_still_sorts_on_the_column(self) -> None:
        _register()
        order_by = OrderBySet(
            [OrderBy("ip_address", collation="C"), OrderBy("id", OrderDirection.DESC)]
        )

        rendered = _sql(order_by=order_by)

        assert rendered.endswith(
            'ORDER BY (data ->> \'ip_address\') COLLATE "C" ASC, "t"."id" DESC'
        )

    def test_declared_native_dimension_keeps_its_collated_column(self) -> None:
        """native_dimensions is an explicit declaration; its behaviour is unchanged."""
        _register()
        order_by = OrderBySet([OrderBy("ip_address", collation="C")])

        rendered = _sql(order_by=order_by, native_dimensions={"ip_address"})

        assert rendered.endswith('ORDER BY "t"."ip_address" COLLATE "C" ASC')

    def test_helper_leaves_out_collated_fields(self) -> None:
        _register()
        order_set = OrderBySet([OrderBy("ip_address", collation="C"), OrderBy("id")])

        assert _sort_native_columns(VIEW, "data", None, order_set=order_set) == {"id"}

    def test_collector_reads_the_collated_field_from_jsonb(self) -> None:
        _register()
        repo = FraiseQLRepository(MagicMock())

        paths = repo._jsonb_key_paths(
            VIEW, "data", {"order_by": OrderBySet([OrderBy("ip_address", collation="C")])}
        )

        assert paths == {("data", ("ip_address",))}
