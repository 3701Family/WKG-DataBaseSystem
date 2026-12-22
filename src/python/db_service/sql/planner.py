"""Index-aware planning for single-table predicates.

The residual WHERE expression is always evaluated by the executor, so an
index plan is only a candidate generator; extra candidates (for example NULL
keys on a range) are filtered.  Queries without a usable index fall back to a
bounded ``TableStore.scan``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from db_service.catalog.models import Catalog, IndexDef, TableDef
from db_service.sql.binder import (
    BoundBetween,
    BoundBinary,
    BoundCast,
    BoundColumnRef,
    BoundConst,
    BoundInList,
    BoundSelect,
    DerivedSource,
    JoinPlan,
    ScanSource,
)


@dataclass
class IndexScanPlan:
    index_def: IndexDef
    method: str  # lookup, prefix_lookup, range, prefix_range, *_union
    keys: list[tuple] = field(default_factory=list)
    prefix_len: int | None = None
    low: tuple | None = None
    high: tuple | None = None
    low_inclusive: bool = True
    high_inclusive: bool = False
    score: int = 0


@dataclass
class _Constraints:
    equals: list[Any] = field(default_factory=list)
    in_values: list[Any] | None = None
    lower: Any | None = None
    lower_inclusive: bool = True
    upper: Any | None = None
    upper_inclusive: bool = False


class Planner:
    def __init__(self, catalog: Catalog) -> None:
        self.catalog = catalog

    def plan(self, select: BoundSelect) -> None:
        self._plan_select(select)

    def _plan_select(self, select: BoundSelect) -> None:
        if isinstance(select.source, DerivedSource):
            self._plan_select(select.source.plan)
        elif isinstance(select.source, JoinPlan):
            self._plan_source(select.source)
        elif isinstance(select.source, ScanSource):
            select.source.scan_plan = self._choose_index(
                select.source.table, select.where
            )
        # Subqueries in bound expressions are planned when executed.

    def _plan_source(self, source: Any) -> None:
        if isinstance(source, DerivedSource):
            self._plan_select(source.plan)
        elif isinstance(source, JoinPlan):
            self._plan_source(source.left)
            self._plan_source(source.right)

    def _unwrap_bool(self, expr: Any) -> Any:
        while (
            isinstance(expr, BoundCast)
            and expr.target.code == "BOOL"
            and expr.inner is not None
        ):
            expr = expr.inner
        return expr

    def _conjuncts(self, expr: Any) -> list[Any]:
        if expr is None:
            return []
        expr = self._unwrap_bool(expr)
        if isinstance(expr, BoundBinary) and expr.op == "AND":
            return self._conjuncts(expr.left) + self._conjuncts(expr.right)
        return [expr]

    @staticmethod
    def _const(node: Any) -> tuple[bool, Any]:
        if isinstance(node, BoundConst):
            return True, node.value
        return False, None

    def _collect(self, where: Any) -> dict[int, _Constraints]:
        by_column: dict[int, _Constraints] = {}
        for raw in self._conjuncts(where):
            expr = self._unwrap_bool(raw)
            if isinstance(expr, BoundBinary) and expr.op in (
                "=",
                "<",
                "<=",
                ">",
                ">=",
            ):
                left, right, op = expr.left, expr.right, expr.op
                column: BoundColumnRef | None = None
                const_ok = False
                value = None
                if isinstance(left, BoundColumnRef) and left.depth == 0:
                    const_ok, value = self._const(right)
                    if const_ok:
                        column = left
                if column is None and isinstance(right, BoundColumnRef) and right.depth == 0:
                    const_ok, value = self._const(left)
                    if const_ok:
                        column = right
                        op = {
                            "=": "=",
                            "<": ">",
                            "<=": ">=",
                            ">": "<",
                            ">=": "<=",
                        }[op]
                if column is None or value is None:
                    continue
                constraints = by_column.setdefault(column.index, _Constraints())
                if op == "=":
                    constraints.equals.append(value)
                elif op == ">":
                    constraints.lower = value
                    constraints.lower_inclusive = False
                elif op == ">=":
                    constraints.lower = value
                    constraints.lower_inclusive = True
                elif op == "<":
                    constraints.upper = value
                    constraints.upper_inclusive = False
                elif op == "<=":
                    constraints.upper = value
                    constraints.upper_inclusive = True
            elif isinstance(expr, BoundBetween) and not expr.negated:
                if (
                    isinstance(expr.expr, BoundColumnRef)
                    and expr.expr.depth == 0
                    and isinstance(expr.low, BoundConst)
                    and isinstance(expr.high, BoundConst)
                    and expr.low.value is not None
                    and expr.high.value is not None
                ):
                    constraints = by_column.setdefault(
                        expr.expr.index, _Constraints()
                    )
                    constraints.lower = expr.low.value
                    constraints.lower_inclusive = True
                    constraints.upper = expr.high.value
                    constraints.upper_inclusive = True
            elif isinstance(expr, BoundInList) and not expr.negated:
                if isinstance(expr.expr, BoundColumnRef) and expr.expr.depth == 0:
                    if all(isinstance(item, BoundConst) for item in expr.items):
                        values = [
                            item.value
                            for item in expr.items
                            if item.value is not None
                        ]
                        constraints = by_column.setdefault(
                            expr.expr.index, _Constraints()
                        )
                        constraints.in_values = values
        return by_column

    def _choose_index(
        self, table: TableDef, where: Any
    ) -> IndexScanPlan | None:
        if where is None:
            return None
        by_column = self._collect(where)
        if not by_column:
            return None
        best: IndexScanPlan | None = None
        for index_def in self.catalog.indexes_for_table(table.table_id):
            plan = self._plan_for_index(table, index_def, by_column)
            if plan is None:
                continue
            if best is None or plan.score > best.score:
                best = plan
        return best

    def _plan_for_index(
        self,
        table: TableDef,
        index_def: IndexDef,
        by_column: dict[int, _Constraints],
    ) -> IndexScanPlan | None:
        # An equality on a column can produce one prefix value or a set of values.
        prefix_options: list[Any] = []
        equality_count = 0
        pos = 0
        key_columns = [table.column_index(name) for name in index_def.columns]
        while pos < len(key_columns):
            cons = by_column.get(key_columns[pos])
            if cons is None:
                break
            if cons.equals:
                distinct = _unique_values(cons.equals)
                if len(distinct) == 1:
                    prefix_options.append(distinct[0])
                    equality_count += 1
                    pos += 1
                    continue
                # Multiple equality constants: a union of prefixes.
                break
            break

        if pos == 0:
            cons = by_column.get(key_columns[0])
            if cons is None:
                return None
            # The first column can be constrained by IN, a range, or both.
            if cons.equals:
                values = _unique_values(cons.equals)
                return self._union_plan(index_def, values, pos + 1)
            if cons.in_values is not None:
                values = _unique_values(cons.in_values)
                if not values:
                    return None
                return self._union_plan(index_def, values, 1)
            if cons.lower is not None or cons.upper is not None:
                return self._range_plan(
                    index_def,
                    prefix_len=1,
                    prefix=(),
                    lower=cons.lower,
                    lower_inclusive=cons.lower_inclusive,
                    upper=cons.upper,
                    upper_inclusive=cons.upper_inclusive,
                    equality_count=0,
                )
            return None

        # We have a non-empty equality prefix.
        if pos < len(key_columns):
            cons = by_column.get(key_columns[pos])
            if cons is not None:
                if cons.in_values is not None and cons.lower is None and cons.upper is None:
                    # Equality prefix + IN on the next column: multiple prefixes.
                    values = _unique_values(cons.in_values)
                    if not values:
                        return None
                    return self._union_plan(
                        index_def,
                        values,
                        pos + 1,
                        prefix=tuple(prefix_options),
                    )
                if cons.lower is not None or cons.upper is not None:
                    return self._range_plan(
                        index_def,
                        prefix_len=pos + 1,
                        prefix=tuple(prefix_options),
                        lower=cons.lower,
                        lower_inclusive=cons.lower_inclusive,
                        upper=cons.upper,
                        upper_inclusive=cons.upper_inclusive,
                        equality_count=equality_count,
                    )
                if cons.equals and len(_unique_values(cons.equals)) > 1:
                    values = _unique_values(cons.equals)
                    return self._union_plan(
                        index_def,
                        values,
                        pos + 1,
                        prefix=tuple(prefix_options),
                    )
        prefix = tuple(prefix_options)
        if pos >= len(key_columns):
            return IndexScanPlan(
                index_def=index_def,
                method="lookup",
                keys=[prefix],
                score=equality_count * 100 + len(index_def.columns),
            )
        return IndexScanPlan(
            index_def=index_def,
            method="prefix_lookup",
            keys=[prefix],
            prefix_len=pos,
            score=equality_count * 100 + 10,
        )

    def _range_plan(
        self,
        index_def: IndexDef,
        *,
        prefix_len: int,
        prefix: tuple,
        lower: Any,
        lower_inclusive: bool,
        upper: Any,
        upper_inclusive: bool,
        equality_count: int,
    ) -> IndexScanPlan:
        low = prefix + (lower,) if lower is not None else None
        high = prefix + (upper,) if upper is not None else None
        method = "range" if prefix_len == len(index_def.columns) else "prefix_range"
        return IndexScanPlan(
            index_def=index_def,
            method=method,
            prefix_len=prefix_len,
            low=low,
            high=high,
            low_inclusive=lower_inclusive,
            high_inclusive=upper_inclusive,
            score=equality_count * 100 + 20,
        )

    def _union_plan(
        self,
        index_def: IndexDef,
        values: list[Any],
        prefix_len: int,
        *,
        prefix: tuple = (),
    ) -> IndexScanPlan:
        keys = [prefix + (value,) for value in values]
        if prefix_len >= len(index_def.columns):
            method = "lookup_union"
        else:
            method = "prefix_lookup_union"
        return IndexScanPlan(
            index_def=index_def,
            method=method,
            keys=keys,
            prefix_len=prefix_len,
            score=50 + prefix_len,
        )


def _unique_values(values: list[Any]) -> list[Any]:
    result: list[Any] = []
    for value in values:
        if not any(_sql_equal(value, existing) for existing in result):
            result.append(value)
    return result


def _sql_equal(left: Any, right: Any) -> bool:
    if type(left) is bool or type(right) is bool:
        return type(left) is type(right) and left == right
    try:
        return bool(left == right)
    except Exception:
        return left is right
