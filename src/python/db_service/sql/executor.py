"""Tree-walking executor backed by the EngineGateway.

The executor never imports ``db_hotpath``.  It works with bound expressions,
calls the gateway for every table/index operation, and updates the in-memory
catalog only after physical DDL has succeeded inside the current transaction.
"""

from __future__ import annotations

import re
import copy
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any

from db_service.catalog.bootstrap import persist_catalog
from db_service.catalog.constraints import (
    has_unique_key,
    normalize_and_check_row,
    referencing_foreign_keys,
)
from db_service.catalog.models import (
    Catalog,
    CheckDef,
    ColumnDef,
    ForeignKeyDef,
    FunctionDef,
    GrantDef,
    IndexDef,
    RoleDef,
    SchemaDef,
    SequenceDef,
    TableDef,
    TriggerDef,
    UniqueDef,
    ViewDef,
)
from db_service.common.errors import SqlError
from db_service.result.encoder import ExecutionResult, OutputColumn
from db_service.sql import sql_errors
from db_service.sql.context import ExecutionContext
from db_service.sql.binder import (
    AggregateSpec,
    Binder,
    BoundAggregate,
    BoundBetween,
    BoundBinary,
    BoundCast,
    BoundColumnRef,
    BoundConst,
    BoundCurrentDate,
    BoundCurrentTimestamp,
    BoundCurrentUser,
    BoundUserFunction,
    BoundSpecialFunc,
    BoundExists,
    BoundInList,
    BoundInSubquery,
    BoundIsBool,
    BoundIsNull,
    BoundLike,
    BoundOrderKey,
    BoundProjection,
    BoundScalarSubquery,
    BoundSelect,
    BoundUnary,
    DerivedSource,
    JoinPlan,
    ScanSource,
    SystemSource,
    Scope,
    ScopeColumn,
    _derive_name,
    function_sql_type,
)
from db_service.sql.coercion import (
    apply_type_constraints,
    cast_value,
    format_timestamp_naive,
    format_timestamp_utc,
)
from db_service.sql.lexer import tokenize, split_statements
from db_service.sql.parser import parse_expression, parse_statement, parse_select
from db_service.sql.planner import IndexScanPlan, Planner
from db_service.sql.nodes import (
    AlterTableStmt,
    CheckConstraint,
    CreateFunctionStmt,
    CreateIndexStmt,
    CreateSchemaStmt,
    CreateSequenceStmt,
    CreateTableStmt,
    CreateTriggerStmt,
    CreateViewStmt,
    DefaultExpr,
    DeleteStmt,
    DropFunctionStmt,
    DropIndexStmt,
    DropSchemaStmt,
    DropSequenceStmt,
    DropTableStmt,
    DropTriggerStmt,
    DropViewStmt,
    ForeignKeyConstraint,
    GrantStmt,
    InsertStmt,
    PrimaryKeyConstraint,
    RoleStmt,
    SavepointStmt,
    SelectStmt,
    SetStmt,
    SetOpStmt,
    UniqueConstraint,
    UpdateStmt,
)
from db_service.security.privileges import PrivilegeChecker
from db_service.sql.type_system import (
    BOOL_TYPE,
    DATE_TYPE,
    TIMESTAMP_NTZ_TYPE,
    TIMESTAMP_TYPE,
    SqlType,
    decimal_type,
    int_type,
    int_bounds,
    resolve_type_spec,
    sql_type_from_column,
    text_type,
)
from db_service.storage.engine_gateway import EngineGateway
from db_service.storage.index_maintainer import IndexMaintainer


@dataclass
class EvalEnv:
    row: tuple
    parent: "EvalEnv | None" = None
    agg_values: list[Any] | None = None


def _command_result() -> ExecutionResult:
    return ExecutionResult(kind="command", affected_rows=None)


class SqlExecutor:
    def __init__(self, catalog: Catalog, gateway: EngineGateway) -> None:
        self.catalog = catalog
        self.gateway = gateway
        self.index_maintainer = IndexMaintainer(gateway)
        self.planner = Planner(catalog)
        self.context: ExecutionContext | None = None
        self._privileges = PrivilegeChecker(catalog)

    # -- entry point ---------------------------------------------------
    def execute(self, ast: Any, params: list[Any] | None = None) -> ExecutionResult:
        params = list(params or [])
        if self.context is not None and self.context.read_only and isinstance(
            ast,
            (
                InsertStmt, UpdateStmt, DeleteStmt, CreateTableStmt,
                CreateIndexStmt, DropTableStmt, DropIndexStmt, CreateViewStmt,
                DropViewStmt, AlterTableStmt, CreateSchemaStmt, DropSchemaStmt,
                RoleStmt, GrantStmt, CreateSequenceStmt, DropSequenceStmt,
                CreateFunctionStmt, DropFunctionStmt, CreateTriggerStmt,
                DropTriggerStmt,
            ),
        ):
            raise SqlError(
                sql_errors.READ_ONLY_SQL_TRANSACTION,
                "cannot execute write operation in a read-only transaction",
            )
        if isinstance(ast, SelectStmt):
            binder = Binder(self.catalog, params, self.context)
            bound = binder.bind_select(ast)
            self.planner.plan(bound)
            rows = self._execute_select(bound)
            return ExecutionResult(
                kind="rows",
                columns=[
                    OutputColumn(p.name, p.type.code, p.type.type_name)
                    for p in bound.projections
                ],
                rows=rows,
                affected_rows=None,
            )
        if isinstance(ast, SetOpStmt):
            return self._execute_setop(ast, params)
        if isinstance(ast, InsertStmt):
            self._authorize_table(ast.table, "INSERT")
            return self._execute_insert(ast, params)
        if isinstance(ast, UpdateStmt):
            self._authorize_table(ast.table, "UPDATE")
            return self._execute_update(ast, params)
        if isinstance(ast, DeleteStmt):
            self._authorize_table(ast.table, "DELETE")
            return self._execute_delete(ast, params)
        if isinstance(ast, CreateTableStmt):
            return self._execute_create_table(ast)
        if isinstance(ast, CreateIndexStmt):
            return self._execute_create_index(ast)
        if isinstance(ast, DropTableStmt):
            return self._execute_drop_table(ast)
        if isinstance(ast, DropIndexStmt):
            return self._execute_drop_index(ast)
        if isinstance(ast, CreateViewStmt):
            return self._execute_create_view(ast)
        if isinstance(ast, DropViewStmt):
            return self._execute_drop_view(ast)
        if isinstance(ast, CreateSchemaStmt):
            return self._execute_create_schema(ast)
        if isinstance(ast, DropSchemaStmt):
            return self._execute_drop_schema(ast)
        if isinstance(ast, RoleStmt):
            return self._execute_role(ast)
        if isinstance(ast, GrantStmt):
            return self._execute_grant(ast)
        if isinstance(ast, CreateSequenceStmt):
            return self._execute_create_sequence(ast)
        if isinstance(ast, DropSequenceStmt):
            return self._execute_drop_sequence(ast)
        if isinstance(ast, AlterTableStmt):
            return self._execute_alter_table(ast)
        if isinstance(ast, CreateFunctionStmt):
            return self._execute_create_function(ast)
        if isinstance(ast, DropFunctionStmt):
            return self._execute_drop_function(ast)
        if isinstance(ast, CreateTriggerStmt):
            return self._execute_create_trigger(ast)
        if isinstance(ast, DropTriggerStmt):
            return self._execute_drop_trigger(ast)
        raise SqlError(
            sql_errors.FEATURE_NOT_SUPPORTED,
            f"statement type {type(ast).__name__} is not supported",
        )

    def _execute_setop(self, stmt: Any, params: list[Any]) -> ExecutionResult:
        def run(node):
            if isinstance(node, SetOpStmt):
                bound, rows = run(node.left)
                right_bound, right_rows = run(node.right)
                if len(bound.output_types) != len(right_bound.output_types):
                    raise SqlError(
                        sql_errors.SYNTAX_ERROR,
                        "each set-operation query must have the same number of columns",
                    )
                for left_type, right_type in zip(bound.output_types, right_bound.output_types):
                    if left_type.code != right_type.code:
                        raise SqlError(
                            sql_errors.DATATYPE_MISMATCH,
                            "set-operation columns have incompatible types",
                        )
                if node.kind == "union":
                    combined = list(rows) + list(right_rows)
                elif node.kind == "intersect":
                    right_set = set(right_rows)
                    combined = [row for row in rows if row in right_set]
                else:
                    right_set = set(right_rows)
                    combined = [row for row in rows if row not in right_set]
                if not node.all:
                    seen = set()
                    unique = []
                    for row in combined:
                        if row not in seen:
                            seen.add(row)
                            unique.append(row)
                    combined = unique
                return bound, combined
            binder = Binder(self.catalog, params, self.context)
            bound = binder.bind_select(node)
            self.planner.plan(bound)
            return bound, self._execute_select(bound)

        bound, rows = run(stmt)
        return ExecutionResult(
            kind="rows",
            columns=[
                OutputColumn(p.name, p.type.code, p.type.type_name)
                for p in bound.projections
            ],
            rows=rows,
            affected_rows=None,
        )

    # -- SELECT execution ----------------------------------------------
    def _execute_select(
        self, select: BoundSelect, outer_env: EvalEnv | None = None
    ) -> list[tuple]:
        if getattr(select, "for_update", False) and self.context is not None and self.context.read_only:
            raise SqlError(
                sql_errors.READ_ONLY_SQL_TRANSACTION,
                "cannot use FOR UPDATE in a read-only transaction",
            )
        self.planner.plan(select)
        rows = self._eval_from(select.source, outer_env)
        if select.where is not None:
            filtered: list[tuple] = []
            for row in rows:
                value = self._eval(select.where, EvalEnv(row, outer_env))
                if value is True:
                    filtered.append(row)
            rows = filtered

        records: list[tuple[tuple, tuple]] = []
        if not select.grouped:
            for row in rows:
                env = EvalEnv(row, outer_env)
                output = tuple(self._eval(p.expr, env) for p in select.projections)
                order_values = tuple(
                    self._eval(order.expr, env) for order in select.order_by
                )
                records.append((output, order_values))
        else:
            groups: list[list[tuple]]
            if select.group_by:
                grouped: dict[tuple, list[tuple]] = {}
                for row in rows:
                    env = EvalEnv(row, outer_env)
                    key = tuple(self._eval(expr, env) for expr in select.group_by)
                    grouped.setdefault(key, []).append(row)
                groups = list(grouped.values())
            else:
                groups = [rows]

            for group_rows in groups:
                representative = (
                    group_rows[0]
                    if group_rows
                    else tuple([None] * select.width)
                )
                agg_values = [
                    self._compute_aggregate(spec, group_rows, outer_env)
                    for spec in select.aggregates
                ]
                env = EvalEnv(
                    representative,
                    outer_env,
                    agg_values=agg_values if select.aggregates else None,
                )
                if select.having is not None:
                    if self._eval(select.having, env) is not True:
                        continue
                output = tuple(self._eval(p.expr, env) for p in select.projections)
                order_values = tuple(
                    self._eval(order.expr, env) for order in select.order_by
                )
                records.append((output, order_values))

        if select.distinct:
            seen: set[tuple] = set()
            distinct_records: list[tuple[tuple, tuple]] = []
            for record in records:
                if record[0] in seen:
                    continue
                seen.add(record[0])
                distinct_records.append(record)
            records = distinct_records

        offset = self._eval_limit(select.offset, "OFFSET", is_offset=True)
        limit = self._eval_limit(select.limit, "LIMIT", is_offset=False)
        start = offset or 0
        if select.order_by and records:
            keys = [record[1] for record in records]
            fields = [
                (order.descending, order.nulls_first) for order in select.order_by
            ]
            sort_limit = None
            if limit is not None:
                needed = start + limit
                if needed < len(records):
                    sort_limit = needed
            permutation = self.gateway.sort_indices(
                keys, fields, limit=sort_limit
            )
            records = [records[index] for index in permutation]

        if limit is None:
            records = records[start:]
        else:
            records = records[start : start + limit]
        return [record[0] for record in records]

    def _eval_limit(
        self, expr: Any, clause: str, *, is_offset: bool
    ) -> int | None:
        if expr is None:
            return None if not is_offset else 0
        value = self._eval(expr, EvalEnv((), None))
        if value is None:
            return None if not is_offset else 0
        if type(value) is not int:
            raise SqlError(
                sql_errors.DATATYPE_MISMATCH,
                f"argument of {clause} must be an integer",
            )
        if value < 0:
            raise SqlError(
                "2201W" if not is_offset else "2201X",
                f"invalid {clause.lower()} value: must not be negative",
            )
        return value

    def _eval_from(
        self, source: Any, outer_env: EvalEnv | None
    ) -> list[tuple]:
        if source is None:
            return [()]
        if isinstance(source, ScanSource):
            return self._scan_source(source)
        if isinstance(source, SystemSource):
            from db_service.sql.system_catalog import system_view_rows
            return list(system_view_rows(self.catalog, source.name))
        if isinstance(source, DerivedSource):
            return self._execute_select(source.plan, None)
        if isinstance(source, JoinPlan):
            left_rows = self._eval_from(source.left, outer_env)
            right_rows = self._eval_from(source.right, outer_env)
            if source.kind == "cross" or source.kind == "inner":
                result: list[tuple] = []
                for left in left_rows:
                    for right in right_rows:
                        combined = left + right
                        if source.kind == "cross" or source.condition is None:
                            result.append(combined)
                        else:
                            if (
                                self._eval(
                                    source.condition,
                                    EvalEnv(combined, outer_env),
                                )
                                is True
                            ):
                                result.append(combined)
                return result
            if source.kind == "left":
                right_width = self._plan_width(source.right)
                result = []
                for left in left_rows:
                    matched = False
                    for right in right_rows:
                        combined = left + right
                        if (
                            source.condition is None
                            or self._eval(
                                source.condition, EvalEnv(combined, outer_env)
                            )
                            is True
                        ):
                            result.append(combined)
                            matched = True
                    if not matched:
                        result.append(left + tuple([None] * right_width))
                return result
            if source.kind == "right":
                left_width = self._plan_width(source.left)
                result = []
                for right in right_rows:
                    matched = False
                    for left in left_rows:
                        combined = left + right
                        if source.condition is None or self._eval(
                            source.condition, EvalEnv(combined, outer_env)
                        ) is True:
                            result.append(combined)
                            matched = True
                    if not matched:
                        result.append(tuple([None] * left_width) + right)
                return result
            if source.kind == "full":
                left_width = self._plan_width(source.left)
                right_width = self._plan_width(source.right)
                result = []
                matched_rights: set[int] = set()
                for left in left_rows:
                    matched = False
                    for right_index, right in enumerate(right_rows):
                        combined = left + right
                        if source.condition is None or self._eval(
                            source.condition, EvalEnv(combined, outer_env)
                        ) is True:
                            result.append(combined)
                            matched = True
                            matched_rights.add(right_index)
                    if not matched:
                        result.append(left + tuple([None] * right_width))
                for right_index, right in enumerate(right_rows):
                    if right_index not in matched_rights:
                        result.append(tuple([None] * left_width) + right)
                return result
        raise RuntimeError(f"unknown FROM plan {type(source).__name__}")

    def _plan_width(self, plan: Any) -> int:
        if isinstance(plan, ScanSource):
            return len(plan.table.columns)
        if isinstance(plan, SystemSource):
            from db_service.sql.system_catalog import system_view_columns
            return len(system_view_columns(plan.name) or [])
        if isinstance(plan, DerivedSource):
            return len(plan.plan.output_columns)
        if isinstance(plan, JoinPlan):
            return self._plan_width(plan.left) + self._plan_width(plan.right)
        return 0

    def _scan_source(self, source: ScanSource) -> list[tuple]:
        table = source.table
        column_types = table.column_types
        plan: IndexScanPlan | None = source.scan_plan
        if plan is None:
            return [
                row
                for _, row in self.gateway.table_scan(
                    table.table_id, column_types, after_rid=None, limit=None
                )
            ]
        index_def = plan.index_def
        key_types = table.key_types(index_def.columns)
        rids: list[int] = []
        seen: set[int] = set()

        def add(values: tuple[int, ...]) -> None:
            for rid in values:
                if rid not in seen:
                    seen.add(rid)
                    rids.append(rid)

        if plan.method == "lookup":
            for key in plan.keys:
                add(
                    self.gateway.index_lookup(
                        index_def.index_id, key_types, index_def.unique, key
                    )
                )
        elif plan.method == "prefix_lookup":
            for key in plan.keys:
                add(
                    self.gateway.index_prefix_lookup(
                        index_def.index_id, key_types, index_def.unique, key
                    )
                )
        elif plan.method == "lookup_union":
            for key in plan.keys:
                add(
                    self.gateway.index_lookup(
                        index_def.index_id, key_types, index_def.unique, key
                    )
                )
        elif plan.method == "prefix_lookup_union":
            for key in plan.keys:
                add(
                    self.gateway.index_prefix_lookup(
                        index_def.index_id, key_types, index_def.unique, key
                    )
                )
        elif plan.method in ("range", "prefix_range"):
            if plan.prefix_len is None:
                raise RuntimeError("range plan is missing prefix_len")
            if plan.method == "range":
                rids_raw = self.gateway.index_range(
                    index_def.index_id,
                    key_types,
                    index_def.unique,
                    plan.low,
                    plan.high,
                    low_inclusive=plan.low_inclusive,
                    high_inclusive=plan.high_inclusive,
                    limit=None,
                )
            else:
                rids_raw = self.gateway.index_prefix_range(
                    index_def.index_id,
                    key_types,
                    index_def.unique,
                    plan.prefix_len,
                    plan.low,
                    plan.high,
                    low_inclusive=plan.low_inclusive,
                    high_inclusive=plan.high_inclusive,
                    limit=None,
                )
            add(rids_raw)
        else:
            raise RuntimeError(f"unknown index scan method {plan.method!r}")
        if not rids:
            return []
        rows = self.gateway.table_get_many(table.table_id, column_types, rids)
        return [row for row in rows if row is not None]

    # -- expression evaluation ----------------------------------------
    def _eval(self, expr: Any, env: EvalEnv) -> Any:
        if isinstance(expr, BoundConst):
            return expr.value
        if isinstance(expr, BoundColumnRef):
            target_env = env
            for _ in range(expr.depth):
                if target_env.parent is None:
                    raise RuntimeError("missing outer row for correlated column")
                target_env = target_env.parent
            return target_env.row[expr.index]
        if isinstance(expr, BoundAggregate):
            if env.agg_values is None:
                raise RuntimeError("aggregate value used outside grouped evaluation")
            return env.agg_values[expr.index]
        if isinstance(expr, BoundUnary):
            value = self._eval(expr.operand, env)
            if expr.op == "NOT":
                if value is None:
                    return None
                return not bool(value)
            if value is None:
                return None
            if expr.op == "+":
                return apply_type_constraints(value, expr.type)
            if expr.op == "-":
                return apply_type_constraints(-value, expr.type)
            raise RuntimeError(f"unknown unary op {expr.op}")
        if isinstance(expr, BoundBinary):
            return self._eval_binary(expr, env)
        if isinstance(expr, BoundIsNull):
            value = self._eval(expr.expr, env)
            result = value is None
            return not result if expr.negated else result
        if isinstance(expr, BoundIsBool):
            value = self._eval(expr.expr, env)
            if expr.value is None:
                result = value is None
            elif value is None:
                result = False
            else:
                result = bool(value) is expr.value
            return not result if expr.negated else result
        if isinstance(expr, BoundInList):
            return self._eval_in_list(expr, env)
        if isinstance(expr, BoundInSubquery):
            return self._eval_in_subquery(expr, env)
        if isinstance(expr, BoundBetween):
            value = self._eval(expr.expr, env)
            low = self._eval(expr.low, env)
            high = self._eval(expr.high, env)
            first = self._compare(">=", value, low)
            second = self._compare("<=", value, high)
            result = self._and3(first, second)
            if expr.negated:
                result = None if result is None else not result
            return result
        if isinstance(expr, BoundLike):
            return self._eval_like(expr, env)
        if isinstance(expr, BoundCast):
            value = self._eval(expr.inner, env)
            return cast_value(value, expr.inner.type, expr.target)
        if isinstance(expr, BoundCurrentDate):
            return datetime.now().astimezone().date()
        if isinstance(expr, BoundCurrentUser):
            return (
                self.context.principal.name
                if self.context is not None and self.context.principal is not None
                else None
            )
        if isinstance(expr, BoundCurrentTimestamp):
            now = datetime.now().astimezone()
            if expr.with_tz:
                return now
            return now.replace(tzinfo=None)
        if isinstance(expr, BoundSpecialFunc):
            return self._eval_special_func(expr, env)
        if isinstance(expr, BoundUserFunction):
            values = tuple(self._eval(arg, env) for arg in expr.arg_nodes)
            context = self.context
            previous = context.principal if context is not None else None
            if expr.security == "DEFINER" and context is not None:
                from db_service.security.privileges import principal_for_role
                definer = principal_for_role(self.catalog, expr.owner or "")
                if definer is None:
                    raise SqlError(
                        sql_errors.UNDEFINED_OBJECT,
                        f'function owner "{expr.owner}" does not exist',
                    )
                context.principal = definer
            try:
                return self._eval(expr.body, EvalEnv(values, None))
            finally:
                if context is not None:
                    context.principal = previous
        if isinstance(expr, BoundScalarSubquery):
            rows = self._execute_select(expr.select, env)
            if not rows:
                return None
            if len(rows) > 1:
                raise SqlError(
                    sql_errors.CARDINALITY_VIOLATION,
                    "more than one row returned by a subquery used as an expression",
                )
            return rows[0][0]
        if isinstance(expr, BoundExists):
            rows = self._execute_select(expr.select, env)
            return bool(rows)
        raise RuntimeError(f"cannot evaluate bound expression {type(expr).__name__}")

    def _eval_special_func(self, expr: BoundSpecialFunc, env: EvalEnv) -> Any:
        values = [self._eval(arg, env) for arg in expr.args]
        name = expr.name
        if name == "coalesce":
            return next((value for value in values if value is not None), None)
        if name == "nullif":
            if len(values) != 2:
                raise SqlError(sql_errors.UNDEFINED_FUNCTION, "nullif requires two arguments")
            return None if values[0] == values[1] else values[0]
        if any(value is None for value in values):
            return None
        if name == "length":
            return len(str(values[0]))
        if name == "lower":
            return str(values[0]).lower()
        if name == "upper":
            return str(values[0]).upper()
        if name == "trim":
            return str(values[0]).strip()
        if name == "ltrim":
            return str(values[0]).lstrip()
        if name == "rtrim":
            return str(values[0]).rstrip()
        if name == "concat":
            return "".join(str(value) for value in values)
        if name == "replace":
            return str(values[0]).replace(str(values[1]), str(values[2]))
        if name == "substring":
            text = str(values[0])
            start = max(int(values[1]) - 1, 0)
            if len(values) == 2:
                return text[start:]
            length = max(int(values[2]), 0)
            return text[start : start + length]
        if name in ("abs", "ceil", "ceiling", "floor", "round", "trunc", "mod", "power"):
            from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_DOWN, ROUND_HALF_UP
            nums = [Decimal(str(v)) if not isinstance(v, Decimal) else v for v in values]
            if name == "abs":
                result = abs(nums[0])
            elif name in ("ceil", "ceiling"):
                result = nums[0].to_integral_value(rounding=ROUND_CEILING)
            elif name == "floor":
                result = nums[0].to_integral_value(rounding=ROUND_FLOOR)
            elif name == "trunc":
                result = nums[0].to_integral_value(rounding=ROUND_DOWN)
            elif name == "round":
                digits = int(nums[1]) if len(nums) > 1 else 0
                quantum = Decimal(1).scaleb(-digits)
                result = nums[0].quantize(quantum, rounding=ROUND_HALF_UP)
            elif name == "mod":
                result = nums[0] % nums[1]
            else:
                result = nums[0] ** nums[1]
            if expr.type.code == "INT" or all(isinstance(v, int) for v in values):
                return int(result)
            return result
        if name in ("nextval", "currval"):
            raw_name = str(values[0])
            search_path = (
                self.context.search_path if self.context is not None else ("public",)
            )
            resolved = self.catalog.resolve_sequence(raw_name, search_path)
            if resolved is None:
                raise SqlError(
                    sql_errors.UNDEFINED_OBJECT,
                    f'sequence "{raw_name}" does not exist',
                )
            seq = self.catalog.sequences[resolved]
            if name == "nextval" and self.context is not None and self.context.read_only:
                raise SqlError(
                    sql_errors.READ_ONLY_SQL_TRANSACTION,
                    "cannot execute nextval in a read-only transaction",
                )
            self._check_privilege("USAGE", "sequence", resolved, seq.owner)
            currvals = (
                self.context.extra.setdefault("currvals", {})
                if self.context is not None
                else {}
            )
            if name == "currval":
                if resolved not in currvals:
                    raise SqlError(
                        sql_errors.OBJECT_NOT_IN_PREREQUISITE_STATE,
                        f'currval of sequence "{resolved}" is not yet defined in this session',
                    )
                return int(currvals[resolved])
            value = int(seq.next_value)
            if seq.increment > 0 and value > seq.max_value:
                if not seq.cycle:
                    raise SqlError(
                        sql_errors.SEQUENCE_LIMIT,
                        f'nextval: reached maximum value of sequence "{resolved}"',
                    )
                value = seq.min_value
            elif seq.increment < 0 and value < seq.min_value:
                if not seq.cycle:
                    raise SqlError(
                        sql_errors.SEQUENCE_LIMIT,
                        f'nextval: reached minimum value of sequence "{resolved}"',
                    )
                value = seq.max_value
            seq.next_value = value + seq.increment
            persist_catalog(self.gateway, self.catalog)
            currvals[resolved] = value
            return value
        if name in ("encrypt", "decrypt"):
            provider = self.context.column_keys if self.context is not None else None
            if provider is None or not provider.enabled:
                raise SqlError(
                    sql_errors.FEATURE_NOT_SUPPORTED,
                    "column encryption is not enabled",
                )
            key_name = str(values[0])
            self._check_privilege("USAGE", "key", key_name)
            if not provider.has_key(key_name):
                raise SqlError(
                    sql_errors.UNDEFINED_OBJECT,
                    f'encryption key "{key_name}" does not exist',
                )
            try:
                if name == "encrypt":
                    return provider.encrypt(key_name, str(values[1]))
                if not isinstance(values[1], (bytes, bytearray)):
                    raise SqlError(
                        sql_errors.DATATYPE_MISMATCH,
                        "decrypt requires a BYTES ciphertext",
                    )
                return provider.decrypt(key_name, bytes(values[1]))
            except SqlError:
                raise
            except (ValueError, TypeError):
                raise SqlError(
                    sql_errors.DATA_EXCEPTION,
                    "ciphertext authentication failed or invalid ciphertext",
                ) from None
        raise SqlError(
            sql_errors.UNDEFINED_FUNCTION,
            f"function {name} is not supported",
        )

    @staticmethod
    def _and3(left: bool | None, right: bool | None) -> bool | None:
        if left is False or right is False:
            return False
        if left is True and right is True:
            return True
        return None

    @staticmethod
    def _or3(left: bool | None, right: bool | None) -> bool | None:
        if left is True or right is True:
            return True
        if left is False and right is False:
            return False
        return None

    def _compare(self, op: str, left: Any, right: Any) -> bool | None:
        if left is None or right is None:
            return None
        try:
            if op == "=":
                return left == right
            if op in ("<>", "!="):
                return left != right
            if op == "<":
                return left < right
            if op == "<=":
                return left <= right
            if op == ">":
                return left > right
            if op == ">=":
                return left >= right
        except TypeError as exc:
            raise SqlError(
                sql_errors.DATATYPE_MISMATCH,
                f"cannot compare values of types {type(left).__name__} and "
                f"{type(right).__name__}",
            ) from exc
        raise RuntimeError(f"unknown comparison operator {op}")

    def _eval_binary(self, expr: BoundBinary, env: EvalEnv) -> Any:
        op = expr.op
        if op == "AND":
            left = self._eval(expr.left, env)
            if left is False:
                return False
            right = self._eval(expr.right, env)
            return self._and3(left, right)
        if op == "OR":
            left = self._eval(expr.left, env)
            if left is True:
                return True
            right = self._eval(expr.right, env)
            return self._or3(left, right)
        left = self._eval(expr.left, env)
        right = self._eval(expr.right, env)
        if op in ("=", "<>", "!=", "<", "<=", ">", ">="):
            return self._compare(op, left, right)
        if op == "||":
            if left is None or right is None:
                return None
            return left + right
        if left is None or right is None:
            return None
        if expr.type.code == "INT":
            a, b = int(left), int(right)
            if op == "+":
                result = a + b
            elif op == "-":
                result = a - b
            elif op == "*":
                result = a * b
            elif op == "/":
                if b == 0:
                    raise SqlError(sql_errors.DIVISION_BY_ZERO, "division by zero")
                result = self._trunc_div(a, b)
            elif op == "%":
                if b == 0:
                    raise SqlError(sql_errors.DIVISION_BY_ZERO, "division by zero")
                result = a - self._trunc_div(a, b) * b
            else:
                raise RuntimeError(f"unknown arithmetic operator {op}")
            return apply_type_constraints(result, expr.type)
        if expr.type.code == "DECIMAL":
            a = left if isinstance(left, Decimal) else Decimal(left)
            b = right if isinstance(right, Decimal) else Decimal(right)
            with localcontext() as ctx:
                ctx.prec = 80
                try:
                    if op == "+":
                        result = a + b
                    elif op == "-":
                        result = a - b
                    elif op == "*":
                        result = a * b
                    elif op == "/":
                        if b == 0:
                            raise SqlError(
                                sql_errors.DIVISION_BY_ZERO, "division by zero"
                            )
                        result = a / b
                    elif op == "%":
                        if b == 0:
                            raise SqlError(
                                sql_errors.DIVISION_BY_ZERO, "division by zero"
                            )
                        result = a % b
                    else:
                        raise RuntimeError(f"unknown arithmetic operator {op}")
                except InvalidOperation as exc:
                    raise SqlError(
                        sql_errors.NUMERIC_VALUE_OUT_OF_RANGE,
                        "numeric operation failed",
                    ) from exc
            return apply_type_constraints(result, expr.type)
        raise RuntimeError(f"arithmetic on type {expr.type.code}")

    @staticmethod
    def _trunc_div(a: int, b: int) -> int:
        quotient = abs(a) // abs(b)
        return -quotient if (a < 0) != (b < 0) else quotient

    def _eval_in_list(self, expr: BoundInList, env: EvalEnv) -> bool | None:
        left = self._eval(expr.expr, env)
        items = [self._eval(item, env) for item in expr.items]
        if left is None:
            return None
        has_null = False
        for item in items:
            if item is None:
                has_null = True
                continue
            if left == item:
                return not expr.negated
        if has_null:
            return None
        return expr.negated

    def _eval_in_subquery(self, expr: BoundInSubquery, env: EvalEnv) -> bool | None:
        left = self._eval(expr.expr, env)
        rows = self._execute_select(expr.select, env)
        if not rows:
            return expr.negated
        if left is None:
            return None
        has_null = False
        for row in rows:
            item = row[0]
            if item is None:
                has_null = True
                continue
            if left == item:
                return not expr.negated
        if has_null:
            return None
        return expr.negated

    def _eval_like(self, expr: BoundLike, env: EvalEnv) -> bool | None:
        value = self._eval(expr.expr, env)
        pattern = self._eval(expr.pattern, env)
        if expr.escape is not None:
            escape = self._eval(expr.escape, env)
            if escape is None:
                return None
            if len(escape) != 1:
                raise SqlError(
                    sql_errors.INVALID_ESCAPE,
                    "LIKE ESCAPE string must be exactly one character",
                )
            escape_char = escape
        else:
            escape_char = "\\"
        if value is None or pattern is None:
            return None
        regex = self._like_to_regex(pattern, escape_char)
        flags = re.DOTALL | (re.IGNORECASE if expr.case_insensitive else 0)
        matched = re.match(regex, value, flags) is not None
        return not matched if expr.negated else matched

    @staticmethod
    def _like_to_regex(pattern: str, escape_char: str) -> str:
        pieces: list[str] = ["\\A"]
        i = 0
        while i < len(pattern):
            ch = pattern[i]
            if ch == escape_char:
                if i + 1 >= len(pattern):
                    raise SqlError(
                        sql_errors.INVALID_ESCAPE,
                        "LIKE pattern must not end with escape character",
                    )
                pieces.append(re.escape(pattern[i + 1]))
                i += 2
                continue
            if ch == "%":
                pieces.append(".*")
            elif ch == "_":
                pieces.append(".")
            else:
                pieces.append(re.escape(ch))
            i += 1
        pieces.append("\\Z")
        return "".join(pieces)

    # -- aggregates ----------------------------------------------------
    def _compute_aggregate(
        self, spec: AggregateSpec, rows: list[tuple], outer_env: EvalEnv | None
    ) -> Any:
        if spec.star:
            return len(rows)
        assert spec.arg is not None
        values: list[Any] = []
        for row in rows:
            value = self._eval(spec.arg, EvalEnv(row, outer_env))
            if value is not None:
                values.append(value)
        if spec.distinct:
            values = self._dedupe_values(values)
        if spec.func == "count":
            return len(values)
        if not values:
            return None
        if spec.func == "sum":
            target = spec.result_type
            if target.code == "INT":
                total_int = sum(int(value) for value in values)
                return apply_type_constraints(total_int, target)
            with localcontext() as ctx:
                ctx.prec = 80
                total = Decimal(0)
                for value in values:
                    total += value if isinstance(value, Decimal) else Decimal(value)
            return total
        if spec.func == "avg":
            with localcontext() as ctx:
                ctx.prec = 60
                total = Decimal(0)
                for value in values:
                    total += value if isinstance(value, Decimal) else Decimal(value)
                return total / Decimal(len(values))
        if spec.func == "min":
            best = values[0]
            for value in values[1:]:
                if self._compare("<", value, best) is True:
                    best = value
            return best
        if spec.func == "max":
            best = values[0]
            for value in values[1:]:
                if self._compare(">", value, best) is True:
                    best = value
            return best
        raise RuntimeError(f"unknown aggregate {spec.func}")

    @staticmethod
    def _dedupe_values(values: list[Any]) -> list[Any]:
        result: list[Any] = []
        for value in values:
            if not any(
                type(value) is type(existing) and value == existing
                if (type(value) is bool or type(existing) is bool)
                else value == existing
                for existing in result
            ):
                result.append(value)
        return result

    # -- DML helpers ---------------------------------------------------
    def _principal(self):
        return self.context.principal if self.context is not None else None

    def _check_privilege(
        self, privilege: str, object_type: str, name: str, owner: str | None = None,
        *, grant_option: bool = False,
    ) -> None:
        if self.context is None:
            return
        if not self._privileges.has_privilege(
            self.context.principal, privilege, object_type, name,
            owner=owner, grant_option=grant_option,
        ):
            raise SqlError(
                sql_errors.INSUFFICIENT_PRIVILEGE,
                f'permission denied for {object_type} "{name}"',
            )

    def _resolve_relation(self, name: str) -> str | None:
        search_path = self.context.search_path if self.context is not None else ("public",)
        return self.catalog.resolve_relation(name, search_path)

    def _authorize_table(self, name: str, privilege: str) -> str:
        resolved = self._resolve_relation(name)
        if resolved is None:
            raise SqlError(sql_errors.UNDEFINED_TABLE, f'relation "{name}" does not exist')
        kind = self.catalog.relation_kind(resolved)
        if kind != "table":
            if kind == "view":
                raise SqlError(
                    sql_errors.FEATURE_NOT_SUPPORTED,
                    f'view "{resolved}" is read-only',
                )
            raise SqlError(sql_errors.WRONG_OBJECT_TYPE, f'"{resolved}" is not a table')
        table = self.catalog.tables[resolved]
        if privilege == "UPDATE" and self.context is not None:
            if not self._privileges.has_any_column_privilege(
                self.context.principal, "UPDATE", "table", resolved, owner=table.owner
            ):
                raise SqlError(
                    sql_errors.INSUFFICIENT_PRIVILEGE,
                    f'permission denied for table "{resolved}"',
                )
        else:
            self._check_privilege(privilege, "table", resolved, table.owner)
        return resolved

    def _target_table(self, name: str, alias: str | None) -> TableDef:
        resolved = self._resolve_relation(name)
        kind = self.catalog.relation_kind(resolved) if resolved is not None else None
        if kind is None:
            raise SqlError(
                sql_errors.UNDEFINED_TABLE, f'relation "{name}" does not exist'
            )
        if kind == "view":
            raise SqlError(
                sql_errors.FEATURE_NOT_SUPPORTED,
                f'view "{name}" is read-only',
            )
        return self.catalog.tables[resolved]

    @staticmethod
    def _target_scope(table: TableDef, alias: str) -> Scope:
        return Scope(
            [
                ScopeColumn(
                    alias,
                    column.name,
                    sql_type_from_column(column),
                    index,
                )
                for index, column in enumerate(table.columns)
            ]
        )

    def _compile_returning(
        self,
        items: Any,
        table: TableDef,
        alias: str,
        binder: Binder,
    ) -> tuple[list[BoundProjection] | None, list[OutputColumn] | None]:
        if items is None:
            return None, None
        scope = self._target_scope(table, alias)
        projections: list[BoundProjection] = []
        for item in items:
            if item.is_star:
                if item.star_qualifier is not None and item.star_qualifier != alias:
                    raise SqlError(
                        sql_errors.UNDEFINED_TABLE,
                        f'missing FROM-clause entry for table "{item.star_qualifier}"',
                    )
                for index, column in enumerate(table.columns):
                    sql_type = sql_type_from_column(column)
                    projections.append(
                        BoundProjection(
                            BoundColumnRef(0, index, column.name, sql_type),
                            column.name,
                            sql_type,
                        )
                    )
            else:
                bound = binder.bind_expression(
                    item.expr,
                    scope=scope,
                    expected=None,
                    allow_aggregate=False,
                )
                name = item.alias if item.alias is not None else _derive_name(item.expr, bound)
                projections.append(BoundProjection(bound, name, bound.type))
        columns = [
            OutputColumn(p.name, p.type.code, p.type.type_name) for p in projections
        ]
        return projections, columns

    def _compile_checks(
        self, table: TableDef, binder: Binder
    ) -> list[tuple[CheckDef, Any]]:
        if not table.checks:
            return []
        scope = Scope(
            [
                ScopeColumn(
                    table.name,
                    column.name,
                    sql_type_from_column(column),
                    index,
                )
                for index, column in enumerate(table.columns)
            ]
        )
        compiled: list[tuple[CheckDef, Any]] = []
        for check in table.checks:
            ast = parse_expression(tokenize(check.expression_sql))
            bound = binder.bind_expression(
                ast,
                scope=scope,
                expected=BOOL_TYPE,
                allow_aggregate=False,
            )
            compiled.append((check, bound))
        return compiled

    def _compile_default(
        self, binder: Binder, column: ColumnDef
    ) -> Any | None:
        if column.default_sql is None:
            return None
        ast = parse_expression(tokenize(column.default_sql))
        return binder.bind_expression(
            ast,
            scope=Scope([]),
            expected=sql_type_from_column(column),
            allow_aggregate=False,
            allow_columns=False,
        )

    def _run_checks(
        self, table: TableDef, compiled: list[tuple[CheckDef, Any]], row: tuple
    ) -> None:
        env = EvalEnv(row)
        for check, bound in compiled:
            if self._eval(bound, env) is False:
                raise SqlError(
                    sql_errors.CHECK_VIOLATION,
                    f'new row for relation "{table.name}" violates check constraint '
                    f'"{check.name}"',
                )

    def _returning_row(
        self, projections: list[BoundProjection], row: tuple
    ) -> tuple:
        env = EvalEnv(row)
        return tuple(self._eval(p.expr, env) for p in projections)

    def _find_index_for_columns(
        self, table: TableDef, columns: list[str], *, unique_only: bool = False
    ) -> IndexDef | None:
        for index in self.catalog.indexes_for_table(table.table_id):
            if index.columns == list(columns) and (index.unique or not unique_only):
                return index
        return None

    def _parent_key_exists(
        self, parent: TableDef, columns: list[str], values: tuple
    ) -> bool:
        index = self._find_index_for_columns(parent, columns, unique_only=True)
        if index is not None:
            return bool(
                self.gateway.index_lookup(
                    index.index_id,
                    parent.key_types(index.columns),
                    index.unique,
                    values,
                )
            )
        column_indices = [parent.column_index(name) for name in columns]
        for _, row in self.gateway.table_scan(
            parent.table_id, parent.column_types, after_rid=None, limit=None
        ):
            if tuple(row[i] for i in column_indices) == values:
                return True
        return False

    def _has_referencing_rows(
        self, child: TableDef, fk: ForeignKeyDef, key_values: tuple
    ) -> bool:
        index = self._find_index_for_columns(child, fk.columns)
        if index is not None:
            return bool(
                self.gateway.index_lookup(
                    index.index_id,
                    child.key_types(index.columns),
                    index.unique,
                    key_values,
                )
            )
        column_indices = [child.column_index(name) for name in fk.columns]
        for _, row in self.gateway.table_scan(
            child.table_id, child.column_types, after_rid=None, limit=None
        ):
            current = tuple(row[i] for i in column_indices)
            if any(value is None for value in current):
                continue
            if current == key_values:
                return True
        return False

    def _referencing_rows(
        self, child: TableDef, fk: ForeignKeyDef, key_values: tuple
    ) -> list[tuple[int, tuple]]:
        column_indices = [child.column_index(name) for name in fk.columns]
        matches = []
        for rid, row in self.gateway.table_scan(
            child.table_id, child.column_types, after_rid=None, limit=None
        ):
            current = tuple(row[i] for i in column_indices)
            if any(value is None for value in current):
                continue
            if current == key_values:
                matches.append((rid, row))
        return matches

    def _apply_fk_update(
        self, child: TableDef, fk: ForeignKeyDef, rows: list[tuple[int, tuple]],
        action: str, parent_key: tuple | None, new_key: tuple | None = None,
    ) -> None:
        indexes = self.catalog.indexes_for_table(child.table_id)
        for rid, old_row in rows:
            new_values = list(old_row)
            for position, column_name in enumerate(fk.columns):
                index = child.column_index(column_name)
                if action == "CASCADE" and new_key is not None:
                    new_values[index] = new_key[position]
                elif action == "SET NULL":
                    new_values[index] = None
                elif action == "SET DEFAULT":
                    column = child.columns[index]
                    if column.default_sql is None:
                        new_values[index] = None
                    else:
                        binder = Binder(self.catalog, [], self.context)
                        bound = binder.bind_expression(
                            parse_expression(tokenize(column.default_sql)),
                            scope=Scope([]),
                            expected=sql_type_from_column(column),
                            allow_aggregate=False,
                            allow_columns=False,
                        )
                        new_values[index] = self._eval(bound, EvalEnv((), None))
            new_row = normalize_and_check_row(child, tuple(new_values))
            if not self.gateway.table_update(child.table_id, child.column_types, rid, new_row):
                raise RuntimeError(f"row {rid} disappeared during foreign-key action")
            self.index_maintainer.update_row(child, indexes, rid, old_row, new_row)

    def _delete_referencing_rows(self, child: TableDef, rows: list[tuple[int, tuple]], depth: int = 0) -> None:
        if depth > 16:
            raise SqlError(sql_errors.PROGRAM_LIMIT_EXCEEDED, "foreign key cascade depth exceeded")
        indexes = self.catalog.indexes_for_table(child.table_id)
        for rid, old_row in rows:
            for grandchild, fk in referencing_foreign_keys(self.catalog, child.name):
                if grandchild.name == child.name:
                    continue
                indices = [child.column_index(name) for name in fk.ref_columns]
                key = tuple(old_row[i] for i in indices)
                if any(value is None for value in key):
                    continue
                found = self._referencing_rows(grandchild, fk, key)
                if not found:
                    continue
                action = fk.on_delete.upper()
                if action == "CASCADE":
                    self._delete_referencing_rows(grandchild, found, depth + 1)
                elif action in ("SET NULL", "SET DEFAULT"):
                    self._apply_fk_update(grandchild, fk, found, action, key)
                else:
                    raise self._inbound_violation("delete", child, grandchild, fk)
            self.index_maintainer.delete_row(child, indexes, rid, old_row)
            self.gateway.table_delete(child.table_id, child.column_types, rid)

    def _validate_outgoing_fks(
        self, table: TableDef, rows: list[tuple]
    ) -> None:
        for fk in table.foreign_keys:
            local_indices = [table.column_index(name) for name in fk.columns]
            parent = self.catalog.tables[fk.ref_table]
            for row in rows:
                values = tuple(row[i] for i in local_indices)
                if any(value is None for value in values):
                    continue
                if not self._parent_key_exists(parent, fk.ref_columns, values):
                    raise SqlError(
                        sql_errors.FOREIGN_KEY_VIOLATION,
                        f'insert or update on table "{table.name}" violates foreign '
                        f'key constraint "{fk.name}"',
                    )

    @staticmethod
    def _inbound_violation(
        action: str, parent: TableDef, child: TableDef, fk: ForeignKeyDef
    ) -> SqlError:
        return SqlError(
            sql_errors.FOREIGN_KEY_VIOLATION,
            f'{action} on table "{parent.name}" violates foreign key constraint '
            f'"{fk.name}" on table "{child.name}"',
        )

    # -- INSERT --------------------------------------------------------
    def _execute_insert(self, stmt: InsertStmt, params: list[Any]) -> ExecutionResult:
        binder = Binder(self.catalog, params, self.context)
        table = self._target_table(stmt.table, stmt.alias)
        alias = stmt.alias or table.name
        if stmt.columns is not None:
            seen: set[str] = set()
            for name in stmt.columns:
                if table.column(name) is None:
                    raise SqlError(
                        sql_errors.UNDEFINED_COLUMN,
                        f'column "{name}" of relation "{table.name}" does not exist',
                    )
                if name in seen:
                    raise SqlError(
                        sql_errors.DUPLICATE_COLUMN,
                        f'column "{name}" specified more than once',
                    )
                seen.add(name)
            target_names = list(stmt.columns)
        else:
            target_names = [column.name for column in table.columns]

        if stmt.default_values:
            bound_rows: list[list[Any]] = [[None] * len(target_names)]
        else:
            bound_rows = []
            for row_ast in stmt.rows:
                if len(row_ast) != len(target_names):
                    raise SqlError(
                        sql_errors.SYNTAX_ERROR,
                        f"INSERT has {len(row_ast)} expressions but "
                        f"{len(target_names)} target columns",
                    )
                values: list[Any] = []
                for name, expr_ast in zip(target_names, row_ast):
                    column = table.column(name)
                    assert column is not None
                    if isinstance(expr_ast, DefaultExpr):
                        values.append(None)
                    else:
                        values.append(
                            binder.bind_expression(
                                expr_ast,
                                scope=Scope([]),
                                expected=sql_type_from_column(column),
                                allow_aggregate=False,
                                allow_columns=False,
                            )
                        )
                bound_rows.append(values)

        bindings: list[Any] = [None] * len(table.columns)
        for target_index, name in enumerate(target_names):
            column_index = table.column_index(name)
            # Each row binds the same target column list in the same order.
            bindings[column_index] = [
                row[target_index] for row in bound_rows
            ]

        default_plans: dict[int, Any] = {}
        for index, column in enumerate(table.columns):
            values_for_col = bindings[index]
            if values_for_col is None:
                default_plans[index] = self._compile_default(binder, column)
            else:
                for bound in values_for_col:
                    if bound is None and column.default_sql is not None:
                        default_plans[index] = self._compile_default(binder, column)
                        break

        checks = self._compile_checks(table, binder)
        returning_projection, returning_columns = self._compile_returning(
            stmt.returning, table, alias, binder
        )
        indexes = self.catalog.indexes_for_table(table.table_id)

        inserted: list[tuple[tuple, tuple]] = []
        self._fire_statement_triggers(table, "BEFORE", "INSERT")
        for row_index in range(len(bound_rows)):
            full: list[Any] = []
            for column_index, column in enumerate(table.columns):
                column_bindings = bindings[column_index]
                if column_bindings is None:
                    bound = None
                else:
                    bound = column_bindings[row_index]
                if bound is None:
                    default_plan = default_plans.get(column_index)
                    value = (
                        self._eval(default_plan, EvalEnv((), None))
                        if default_plan is not None
                        else None
                    )
                else:
                    value = self._eval(bound, EvalEnv((), None))
                full.append(value)
            row_tuple = normalize_and_check_row(table, tuple(full))
            self._run_checks(table, checks, row_tuple)
            row_tuple = self._fire_row_triggers(table, "BEFORE", "INSERT", None, row_tuple)
            if row_tuple is None:
                continue
            row_tuple = normalize_and_check_row(table, row_tuple)
            self._run_checks(table, checks, row_tuple)
            rid = self.gateway.table_insert(
                table.table_id, table.column_types, row_tuple
            )
            self.index_maintainer.insert_row(table, indexes, rid, row_tuple)
            inserted.append((rid, row_tuple))
            self._fire_row_triggers(table, "AFTER", "INSERT", None, row_tuple)

        if inserted:
            self._validate_outgoing_fks(table, [row for _, row in inserted])
        self._fire_statement_triggers(table, "AFTER", "INSERT")

        if returning_projection is not None:
            rows_out = [
                self._returning_row(returning_projection, row)
                for _, row in inserted
            ]
            return ExecutionResult(
                kind="rows",
                columns=returning_columns or [],
                rows=rows_out,
                affected_rows=len(inserted),
            )
        return ExecutionResult(
            kind="command", columns=[], rows=[], affected_rows=len(inserted)
        )

    # -- UPDATE --------------------------------------------------------
    def _execute_update(self, stmt: UpdateStmt, params: list[Any]) -> ExecutionResult:
        binder = Binder(self.catalog, params, self.context)
        table = self._target_table(stmt.table, stmt.alias)
        alias = stmt.alias or table.name
        scope = self._target_scope(table, alias)
        where = (
            binder.bind_expression(
                stmt.where,
                scope=scope,
                expected=BOOL_TYPE,
                allow_aggregate=False,
            )
            if stmt.where is not None
            else None
        )
        seen_targets: set[str] = set()
        assignment_plans: list[tuple[int, Any]] = []
        for assignment in stmt.assignments:
            column = table.column(assignment.column)
            if column is None:
                raise SqlError(
                    sql_errors.UNDEFINED_COLUMN,
                    f'column "{assignment.column}" of relation "{table.name}" does not exist',
                )
            if self.context is not None and not self._privileges.has_column_privilege(
                self.context.principal,
                "UPDATE",
                "table",
                table.name,
                assignment.column,
                owner=table.owner,
            ):
                raise SqlError(
                    sql_errors.INSUFFICIENT_PRIVILEGE,
                    f'permission denied for column "{assignment.column}"',
                )
            if assignment.column in seen_targets:
                raise SqlError(
                    sql_errors.SYNTAX_ERROR,
                    f'multiple assignments to same column "{assignment.column}"',
                )
            seen_targets.add(assignment.column)
            column_index = table.column_index(assignment.column)
            if isinstance(assignment.expr, DefaultExpr):
                plan = self._compile_default(binder, column)
                assignment_plans.append((column_index, ("default", plan)))
            else:
                bound = binder.bind_expression(
                    assignment.expr,
                    scope=scope,
                    expected=sql_type_from_column(column),
                    allow_aggregate=False,
                )
                assignment_plans.append((column_index, ("expr", bound)))
        checks = self._compile_checks(table, binder)
        returning_projection, returning_columns = self._compile_returning(
            stmt.returning, table, alias, binder
        )
        indexes = self.catalog.indexes_for_table(table.table_id)
        mutated: list[tuple[int, tuple, tuple]] = []
        self._fire_statement_triggers(table, "BEFORE", "UPDATE")
        for rid, old_row in self.gateway.table_scan(
            table.table_id, table.column_types, after_rid=None, limit=None
        ):
            env = EvalEnv(old_row)
            if where is not None and self._eval(where, env) is not True:
                continue
            new_values = list(old_row)
            for column_index, (kind, plan) in assignment_plans:
                if kind == "default":
                    value = (
                        self._eval(plan, EvalEnv((), None))
                        if plan is not None
                        else None
                    )
                else:
                    value = self._eval(plan, env)
                new_values[column_index] = value
            new_row = normalize_and_check_row(table, tuple(new_values))
            self._run_checks(table, checks, new_row)
            triggered = self._fire_row_triggers(
                table, "BEFORE", "UPDATE", old_row, new_row
            )
            if triggered is None:
                continue
            new_row = normalize_and_check_row(table, triggered)
            self._run_checks(table, checks, new_row)
            if not self.gateway.table_update(
                table.table_id, table.column_types, rid, new_row
            ):
                raise RuntimeError(f"row {rid} disappeared during UPDATE")
            self.index_maintainer.update_row(table, indexes, rid, old_row, new_row)
            mutated.append((rid, old_row, new_row))
            self._fire_row_triggers(table, "AFTER", "UPDATE", old_row, new_row)

        if mutated:
            new_rows = [item[2] for item in mutated]
            self._validate_outgoing_fks(table, new_rows)
            for child, fk in referencing_foreign_keys(self.catalog, table.name):
                parent_indices = [table.column_index(name) for name in fk.ref_columns]
                for _, old_row, new_row in mutated:
                    old_key = tuple(old_row[i] for i in parent_indices)
                    new_key = tuple(new_row[i] for i in parent_indices)
                    if old_key == new_key:
                        continue
                    if any(value is None for value in old_key):
                        continue
                    if child.name == table.name:
                        continue
                    found = self._referencing_rows(child, fk, old_key)
                    if not found:
                        continue
                    action = fk.on_update.upper()
                    if action == "CASCADE":
                        self._apply_fk_update(child, fk, found, action, old_key, new_key)
                    elif action in ("SET NULL", "SET DEFAULT"):
                        self._apply_fk_update(child, fk, found, action, old_key)
                    else:
                        raise self._inbound_violation("update", table, child, fk)
        self._fire_statement_triggers(table, "AFTER", "UPDATE")

        if returning_projection is not None:
            rows_out = [
                self._returning_row(returning_projection, new_row)
                for _, _, new_row in mutated
            ]
            return ExecutionResult(
                kind="rows",
                columns=returning_columns or [],
                rows=rows_out,
                affected_rows=len(mutated),
            )
        return ExecutionResult(
            kind="command", columns=[], rows=[], affected_rows=len(mutated)
        )

    # -- DELETE --------------------------------------------------------
    def _execute_delete(self, stmt: DeleteStmt, params: list[Any]) -> ExecutionResult:
        binder = Binder(self.catalog, params, self.context)
        table = self._target_table(stmt.table, stmt.alias)
        alias = stmt.alias or table.name
        scope = self._target_scope(table, alias)
        where = (
            binder.bind_expression(
                stmt.where,
                scope=scope,
                expected=BOOL_TYPE,
                allow_aggregate=False,
            )
            if stmt.where is not None
            else None
        )
        returning_projection, returning_columns = self._compile_returning(
            stmt.returning, table, alias, binder
        )
        indexes = self.catalog.indexes_for_table(table.table_id)
        deleted: list[tuple] = []
        self._fire_statement_triggers(table, "BEFORE", "DELETE")
        for rid, old_row in self.gateway.table_scan(
            table.table_id, table.column_types, after_rid=None, limit=None
        ):
            if where is not None and self._eval(where, EvalEnv(old_row)) is not True:
                continue
            triggered = self._fire_row_triggers(table, "BEFORE", "DELETE", old_row, None)
            if triggered is None:
                continue
            for child, fk in referencing_foreign_keys(self.catalog, table.name):
                if child.name == table.name:
                    continue
                parent_indices = [table.column_index(name) for name in fk.ref_columns]
                key = tuple(old_row[i] for i in parent_indices)
                if any(value is None for value in key):
                    continue
                found = self._referencing_rows(child, fk, key)
                if not found:
                    continue
                action = fk.on_delete.upper()
                if action == "CASCADE":
                    self._delete_referencing_rows(child, found)
                elif action in ("SET NULL", "SET DEFAULT"):
                    self._apply_fk_update(child, fk, found, action, key)
                else:
                    raise self._inbound_violation("delete", table, child, fk)
            self.index_maintainer.delete_row(table, indexes, rid, old_row)
            if not self.gateway.table_delete(
                table.table_id, table.column_types, rid
            ):
                raise RuntimeError(f"row {rid} disappeared during DELETE")
            deleted.append(old_row)
            self._fire_row_triggers(table, "AFTER", "DELETE", old_row, None)

        if deleted:
            for child, fk in referencing_foreign_keys(self.catalog, table.name):
                parent_indices = [table.column_index(name) for name in fk.ref_columns]
                for old_row in deleted:
                    old_key = tuple(old_row[i] for i in parent_indices)
                    if any(value is None for value in old_key):
                        continue
                    if self._has_referencing_rows(child, fk, old_key):
                        raise self._inbound_violation(
                            "delete", table, child, fk
                        )
        self._fire_statement_triggers(table, "AFTER", "DELETE")

        if returning_projection is not None:
            rows_out = [
                self._returning_row(returning_projection, old_row)
                for old_row in deleted
            ]
            return ExecutionResult(
                kind="rows",
                columns=returning_columns or [],
                rows=rows_out,
                affected_rows=len(deleted),
            )
        return ExecutionResult(
            kind="command", columns=[], rows=[], affected_rows=len(deleted)
        )

    # -- DDL helpers ---------------------------------------------------
    def _relation_name_taken(self, catalog: Catalog, name: str) -> bool:
        return (
            name in catalog.tables
            or name in catalog.views
            or name in catalog.indexes
        )

    @staticmethod
    def _generate_relation_name(base: str, used: set[str]) -> str:
        candidate = base
        suffix = 2
        while candidate in used:
            candidate = f"{base}_{suffix}"
            suffix += 1
        return candidate

    @staticmethod
    def _generate_local_name(base: str, used: set[str]) -> str:
        candidate = base
        suffix = 2
        while candidate in used:
            candidate = f"{base}_{suffix}"
            suffix += 1
        return candidate

    @staticmethod
    def _validate_columns_exist(
        table: TableDef, columns: list[str], *, duplicate_sqlstate: str = "42701"
    ) -> None:
        names = {column.name for column in table.columns}
        seen: set[str] = set()
        for name in columns:
            if name not in names:
                raise SqlError(
                    sql_errors.UNDEFINED_COLUMN,
                    f'column "{name}" named in key does not exist',
                )
            if name in seen:
                raise SqlError(
                    duplicate_sqlstate,
                    f'column "{name}" appears more than once',
                )
            seen.add(name)

    def _validate_default_definition(
        self, column: ColumnDef, binder: Binder
    ) -> Any:
        assert column.default_sql is not None
        ast = parse_expression(tokenize(column.default_sql))
        return binder.bind_expression(
            ast,
            scope=Scope([]),
            expected=sql_type_from_column(column),
            allow_aggregate=False,
            allow_columns=False,
        )

    def _validate_check_definition(
        self, table: TableDef, expression_sql: str, binder: Binder
    ) -> Any:
        scope = Scope(
            [
                ScopeColumn(
                    table.name,
                    column.name,
                    sql_type_from_column(column),
                    index,
                )
                for index, column in enumerate(table.columns)
            ]
        )
        ast = parse_expression(tokenize(expression_sql))
        return binder.bind_expression(
            ast,
            scope=scope,
            expected=BOOL_TYPE,
            allow_aggregate=False,
        )

    # -- CREATE TABLE --------------------------------------------------
    def _execute_create_table(self, stmt: CreateTableStmt) -> ExecutionResult:
        existing = self.catalog.relation_kind(stmt.name)
        if existing is not None:
            if stmt.if_not_exists:
                return _command_result()
            raise SqlError(
                sql_errors.DUPLICATE_TABLE,
                f'relation "{stmt.name}" already exists',
            )
        new_catalog = self.catalog.clone()
        binder = Binder(new_catalog, [])
        column_names: set[str] = set()
        for spec in stmt.columns:
            if spec.name in column_names:
                raise SqlError(
                    sql_errors.DUPLICATE_COLUMN,
                    f'column "{spec.name}" specified more than once',
                )
            column_names.add(spec.name)
        if not stmt.columns:
            raise SqlError(
                sql_errors.INVALID_TABLE_DEFINITION,
                "table must have at least one column",
            )

        primary_defs: list[list[str]] = []
        inline_primary = [spec.name for spec in stmt.columns if spec.primary_key]
        if inline_primary:
            primary_defs.append(inline_primary)
        unique_specs: list[tuple[str | None, list[str]]] = []
        fk_specs: list[tuple[str | None, list[str], str, list[str] | None, str, str]] = []
        check_specs: list[tuple[str | None, str | None]] = []
        for spec in stmt.columns:
            for constraint in spec.constraints:
                if constraint.kind == "unique":
                    unique_specs.append(
                        (constraint.name, [spec.name])
                    )
                elif constraint.kind == "check":
                    check_specs.append((constraint.name, constraint.expr_sql))
                elif constraint.kind == "foreign_key":
                    fk_specs.append(
                        (
                            constraint.name,
                            [spec.name],
                            constraint.ref_table or "",
                            constraint.ref_columns,
                            getattr(constraint, "on_delete", "NO ACTION"),
                            getattr(constraint, "on_update", "NO ACTION"),
                        )
                    )
        for constraint in stmt.table_constraints:
            if isinstance(constraint, PrimaryKeyConstraint):
                primary_defs.append(list(constraint.columns))
            elif isinstance(constraint, UniqueConstraint):
                unique_specs.append((constraint.name, list(constraint.columns)))
            elif isinstance(constraint, CheckConstraint):
                check_specs.append((constraint.name, constraint.expr_sql))
            elif isinstance(constraint, ForeignKeyConstraint):
                fk_specs.append(
                    (
                        constraint.name,
                        list(constraint.columns),
                        constraint.ref_table,
                        None
                        if constraint.ref_columns is None
                        else list(constraint.ref_columns),
                        constraint.on_delete,
                        constraint.on_update,
                    )
                )
        if len(primary_defs) > 1:
            raise SqlError(
                sql_errors.INVALID_TABLE_DEFINITION,
                f'multiple primary keys for table "{stmt.name}" are not allowed',
            )
        pk_columns = list(primary_defs[0]) if primary_defs else []
        if pk_columns:
            if len(set(pk_columns)) != len(pk_columns):
                raise SqlError(
                    sql_errors.DUPLICATE_COLUMN,
                    "primary key column appears more than once",
                )
            for name in pk_columns:
                if name not in column_names:
                    raise SqlError(
                        sql_errors.UNDEFINED_COLUMN,
                        f'column "{name}" named in primary key does not exist',
                    )

        table_id = new_catalog.allocate_table_id()
        columns: list[ColumnDef] = []
        used_sequence_names = set(new_catalog.sequences) | set(new_catalog.tables) | set(new_catalog.views)
        for spec in stmt.columns:
            serial_bits = {"smallserial": 16, "serial": 32, "bigserial": 64}.get(
                getattr(spec.type_spec, "name", "").lower()
            )
            implicit_not_null = False
            default_sql = spec.default_sql
            if serial_bits is not None:
                sql_type = int_type(serial_bits)
            else:
                sql_type = resolve_type_spec(spec.type_spec)
            if serial_bits is not None or spec.identity is not None:
                if spec.identity is not None and sql_type.code != "INT":
                    raise SqlError(
                        sql_errors.DATATYPE_MISMATCH,
                        "IDENTITY column must use an integer type",
                    )
                sequence_name = self._generate_relation_name(
                    f"__seq_{stmt.name}_{spec.name}", used_sequence_names
                )
                used_sequence_names.add(sequence_name)
                min_value, max_value = (
                    int_bounds(sql_type.int_bits or 64)
                    if sql_type.int_bits else (-(2**63), 2**63 - 1)
                )
                new_catalog.sequences[sequence_name] = SequenceDef(
                    name=sequence_name, start_value=1, increment=1,
                    min_value=min_value, max_value=max_value, cycle=False,
                    next_value=1, owner=self._current_username(),
                )
                default_sql = "nextval('" + sequence_name.replace("'", "''") + "')"
                implicit_not_null = True
            columns.append(
                ColumnDef(
                    name=spec.name,
                    type_code=sql_type.code,
                    type_name=sql_type.type_name,
                    nullable=not (spec.not_null or spec.name in pk_columns or implicit_not_null),
                    length=sql_type.length,
                    precision=sql_type.precision,
                    scale=sql_type.scale,
                    int_bits=sql_type.int_bits,
                    default_sql=default_sql,
                )
            )
        draft = TableDef(
            table_id=table_id,
            name=stmt.name,
            columns=columns,
            primary_key=pk_columns,
        )
        for column in columns:
            if column.default_sql is not None:
                self._validate_default_definition(column, binder)

        used_names: set[str] = set(new_catalog.tables) | set(new_catalog.views) | set(
            new_catalog.indexes
        )
        auto_indexes: list[IndexDef] = []
        if pk_columns:
            pk_name = self._generate_relation_name(f"__pk_{stmt.name}", used_names)
            used_names.add(pk_name)
            auto_indexes.append(
                IndexDef(
                    index_id=new_catalog.allocate_index_id(),
                    name=pk_name,
                    table_id=table_id,
                    columns=list(pk_columns),
                    unique=True,
                    constraint="primary_key",
                    constraint_name=pk_name,
                )
            )
        for explicit_name, cols in unique_specs:
            if not cols:
                raise SqlError(
                    sql_errors.INVALID_TABLE_DEFINITION,
                    "UNIQUE constraint requires at least one column",
                )
            self._validate_columns_exist(draft, cols)
            if explicit_name is not None:
                name = explicit_name
                if name in used_names:
                    raise SqlError(
                        sql_errors.DUPLICATE_TABLE,
                        f'relation "{name}" already exists',
                    )
            else:
                name = self._generate_relation_name(f"__uq_{stmt.name}", used_names)
            used_names.add(name)
            draft.uniques.append(UniqueDef(name=name, columns=list(cols)))
            auto_indexes.append(
                IndexDef(
                    index_id=new_catalog.allocate_index_id(),
                    name=name,
                    table_id=table_id,
                    columns=list(cols),
                    unique=True,
                    constraint="unique",
                    constraint_name=name,
                )
            )

        constraint_names: set[str] = set()
        for explicit_name, cols, ref_table_name, ref_columns, on_delete, on_update in fk_specs:
            if not cols:
                raise SqlError(
                    sql_errors.INVALID_TABLE_DEFINITION,
                    "FOREIGN KEY constraint requires at least one column",
                )
            self._validate_columns_exist(draft, cols)
            if ref_table_name == stmt.name:
                ref_table = draft
            else:
                ref_table = new_catalog.tables.get(ref_table_name)
            if ref_table is None:
                raise SqlError(
                    sql_errors.UNDEFINED_TABLE,
                    f'relation "{ref_table_name}" does not exist',
                )
            if ref_columns is None:
                ref_columns = list(ref_table.primary_key)
                if not ref_columns:
                    raise SqlError(
                        "42830",
                        f'there is no primary key for referenced table "{ref_table.name}"',
                    )
            if len(ref_columns) != len(cols):
                raise SqlError(
                    "42830",
                    "number of referencing and referenced columns for foreign key disagree",
                )
            ref_names = {column.name for column in ref_table.columns}
            if any(name not in ref_names for name in ref_columns):
                raise SqlError(
                    sql_errors.UNDEFINED_COLUMN,
                    f'foreign key references a column that does not exist in '
                    f'"{ref_table.name}"',
                )
            for local_name, remote_name in zip(cols, ref_columns):
                local_type = draft.column(local_name)
                remote_type = ref_table.column(remote_name)
                assert local_type is not None and remote_type is not None
                if local_type.type_code != remote_type.type_code:
                    raise SqlError(
                        sql_errors.DATATYPE_MISMATCH,
                        f"foreign key columns {local_name} and {remote_name} "
                        "are of incompatible types",
                    )
            if ref_table is draft:
                unique_ok = draft.primary_key == list(ref_columns) or any(
                    unique.columns == list(ref_columns) for unique in draft.uniques
                )
            else:
                unique_ok = has_unique_key(new_catalog, ref_table, list(ref_columns))
            if not unique_ok:
                raise SqlError(
                    "42830",
                    f'there is no unique constraint matching given keys for '
                    f'referenced table "{ref_table.name}"',
                )
            fk_name = (
                explicit_name
                if explicit_name is not None
                else self._generate_local_name(f"__fk_{stmt.name}", constraint_names)
            )
            constraint_names.add(fk_name)
            draft.foreign_keys.append(
                ForeignKeyDef(
                    name=fk_name,
                    columns=list(cols),
                    ref_table=ref_table.name,
                    ref_columns=list(ref_columns),
                    on_delete=on_delete,
                    on_update=on_update,
                )
            )

        for explicit_name, expression_sql in check_specs:
            if expression_sql is None:
                raise SqlError(sql_errors.SYNTAX_ERROR, "CHECK expression is missing")
            self._validate_check_definition(draft, expression_sql, binder)
            check_name = (
                explicit_name
                if explicit_name is not None
                else self._generate_local_name(f"__ck_{stmt.name}", constraint_names)
            )
            constraint_names.add(check_name)
            draft.checks.append(
                CheckDef(name=check_name, expression_sql=expression_sql)
            )

        for index_def in auto_indexes:
            new_catalog.indexes[index_def.name] = index_def
        new_catalog.tables[stmt.name] = draft
        persist_catalog(self.gateway, new_catalog)
        self.gateway.create_table(table_id, draft.column_types)
        for index_def in auto_indexes:
            self.gateway.create_index(
                index_def.index_id,
                draft.key_types(index_def.columns),
                index_def.unique,
            )
        self.catalog.replace(new_catalog)
        return _command_result()

    # -- CREATE INDEX --------------------------------------------------
    def _execute_create_index(self, stmt: CreateIndexStmt) -> ExecutionResult:
        kind = self.catalog.relation_kind(stmt.table)
        if kind is None:
            raise SqlError(
                sql_errors.UNDEFINED_TABLE,
                f'relation "{stmt.table}" does not exist',
            )
        if kind == "view":
            raise SqlError(
                sql_errors.WRONG_OBJECT_TYPE,
                f'"{stmt.table}" is not a table',
            )
        if stmt.name is not None and self._relation_name_taken(self.catalog, stmt.name):
            if stmt.if_not_exists:
                return _command_result()
            raise SqlError(
                sql_errors.DUPLICATE_TABLE,
                f'relation "{stmt.name}" already exists',
            )
        table = self.catalog.tables[stmt.table]
        self._validate_columns_exist(table, stmt.columns)
        new_catalog = self.catalog.clone()
        cloned_table = new_catalog.tables[stmt.table]
        used_names: set[str] = (
            set(new_catalog.tables)
            | set(new_catalog.views)
            | set(new_catalog.indexes)
        )
        name = (
            stmt.name
            if stmt.name is not None
            else self._generate_relation_name(f"idx_{table.name}", used_names)
        )
        index_id = new_catalog.allocate_index_id()
        index_def = IndexDef(
            index_id=index_id,
            name=name,
            table_id=cloned_table.table_id,
            columns=list(stmt.columns),
            unique=stmt.unique,
            constraint=None,
            constraint_name=None,
        )
        new_catalog.indexes[name] = index_def
        persist_catalog(self.gateway, new_catalog)
        self.gateway.create_index(
            index_id,
            cloned_table.key_types(index_def.columns),
            index_def.unique,
        )
        existing_rows = self.gateway.table_scan(
            cloned_table.table_id,
            cloned_table.column_types,
            after_rid=None,
            limit=None,
        )
        self.index_maintainer.populate_new_index(
            cloned_table, index_def, existing_rows
        )
        self.catalog.replace(new_catalog)
        return _command_result()

    # -- DROP TABLE / INDEX -------------------------------------------
    def _execute_drop_table(self, stmt: DropTableStmt) -> ExecutionResult:
        new_catalog = self.catalog.clone()
        dropped_tables: list[TableDef] = []
        dropped_indexes: list[IndexDef] = []
        for name in stmt.names:
            table = new_catalog.tables.get(name)
            if table is not None:
                inbound = [
                    (child, fk)
                    for child, fk in referencing_foreign_keys(new_catalog, name)
                    if child.name != name
                ]
                if inbound and not stmt.cascade:
                    raise SqlError(
                        sql_errors.DEPENDENT_OBJECTS_STILL_EXIST,
                        f'cannot drop table "{name}" because other objects depend on it',
                    )
                if stmt.cascade:
                    for child, fk in inbound:
                        child.foreign_keys = [
                            item for item in child.foreign_keys if item is not fk
                        ]
                for index_def in new_catalog.indexes_for_table(table.table_id):
                    del new_catalog.indexes[index_def.name]
                    dropped_indexes.append(index_def)
                del new_catalog.tables[name]
                dropped_tables.append(table)
            elif name in new_catalog.views:
                if stmt.if_exists:
                    continue
                raise SqlError(
                    sql_errors.WRONG_OBJECT_TYPE,
                    f'"{name}" is a view, not a table',
                )
            elif stmt.if_exists:
                continue
            else:
                raise SqlError(
                    sql_errors.UNDEFINED_TABLE,
                    f'table "{name}" does not exist',
                )
        if not dropped_tables:
            return _command_result()
        persist_catalog(self.gateway, new_catalog)
        for index_def in dropped_indexes:
            self.gateway.drop_index(index_def.index_id)
        for table in dropped_tables:
            self.gateway.drop_table(table.table_id)
        self.catalog.replace(new_catalog)
        return _command_result()

    def _execute_drop_index(self, stmt: DropIndexStmt) -> ExecutionResult:
        new_catalog = self.catalog.clone()
        dropped: list[IndexDef] = []
        for name in stmt.names:
            index_def = new_catalog.indexes.get(name)
            if index_def is None:
                if stmt.if_exists:
                    continue
                if name in new_catalog.tables or name in new_catalog.views:
                    raise SqlError(
                        sql_errors.WRONG_OBJECT_TYPE,
                        f'"{name}" is not an index',
                    )
                raise SqlError(
                    sql_errors.UNDEFINED_TABLE,
                    f'index "{name}" does not exist',
                )
            if index_def.constraint is not None:
                raise SqlError(
                    sql_errors.DEPENDENT_OBJECTS_STILL_EXIST,
                    f'cannot drop index "{name}" because a constraint requires it',
                )
            del new_catalog.indexes[name]
            dropped.append(index_def)
        if not dropped:
            return _command_result()
        persist_catalog(self.gateway, new_catalog)
        for index_def in dropped:
            self.gateway.drop_index(index_def.index_id)
        self.catalog.replace(new_catalog)
        return _command_result()

    # -- VIEWS ---------------------------------------------------------
    def _execute_create_view(self, stmt: CreateViewStmt) -> ExecutionResult:
        if self.catalog.relation_kind(stmt.name) is not None:
            if stmt.if_not_exists:
                return _command_result()
            raise SqlError(
                sql_errors.DUPLICATE_TABLE,
                f'relation "{stmt.name}" already exists',
            )
        # Validate the definition now (also rejects parameter placeholders).
        Binder(self.catalog, [], self.context).bind_select(stmt.select)
        new_catalog = self.catalog.clone()
        new_catalog.views[stmt.name] = ViewDef(
            name=stmt.name, definition_sql=stmt.definition_sql
        )
        persist_catalog(self.gateway, new_catalog)
        self.catalog.replace(new_catalog)
        return _command_result()

    def _execute_drop_view(self, stmt: DropViewStmt) -> ExecutionResult:
        new_catalog = self.catalog.clone()
        dropped = False
        for name in stmt.names:
            if name in new_catalog.views:
                del new_catalog.views[name]
                dropped = True
            elif name in new_catalog.tables:
                if stmt.if_exists:
                    continue
                raise SqlError(
                    sql_errors.WRONG_OBJECT_TYPE,
                    f'"{name}" is a table, not a view',
                )
            elif stmt.if_exists:
                continue
            else:
                raise SqlError(
                    sql_errors.UNDEFINED_TABLE,
                    f'view "{name}" does not exist',
                )
        if not dropped:
            return _command_result()
        persist_catalog(self.gateway, new_catalog)
        self.catalog.replace(new_catalog)
        return _command_result()

    # -- v2 security/schema/sequence DDL -------------------------------
    def _current_username(self) -> str:
        if self.context is not None and self.context.principal is not None:
            return self.context.principal.name
        return "wkg_admin"

    def _require_superuser(self) -> None:
        if self.context is not None and not self.context.principal.superuser:
            raise SqlError(
                sql_errors.INSUFFICIENT_PRIVILEGE,
                "permission denied: administrator role required",
            )

    def _execute_create_schema(self, stmt: CreateSchemaStmt) -> ExecutionResult:
        self._require_superuser()
        if stmt.name in self.catalog.schemas:
            if stmt.if_not_exists:
                return _command_result()
            raise SqlError(
                sql_errors.DUPLICATE_OBJECT,
                f'schema "{stmt.name}" already exists',
            )
        owner = stmt.owner or self._current_username()
        if owner not in self.catalog.roles:
            raise SqlError(
                sql_errors.UNDEFINED_OBJECT,
                f'role "{owner}" does not exist',
            )
        new_catalog = self.catalog.clone()
        new_catalog.schemas[stmt.name] = SchemaDef(stmt.name, owner)
        persist_catalog(self.gateway, new_catalog)
        self.catalog.replace(new_catalog)
        return _command_result()

    def _execute_drop_schema(self, stmt: DropSchemaStmt) -> ExecutionResult:
        new_catalog = self.catalog.clone()
        drop_tables: list[TableDef] = []
        drop_indexes: list[IndexDef] = []
        for name in stmt.names:
            schema = new_catalog.schemas.get(name)
            if schema is None:
                if stmt.if_exists:
                    continue
                raise SqlError(
                    sql_errors.UNDEFINED_OBJECT,
                    f'schema "{name}" does not exist',
                )
            if name == "public":
                raise SqlError(
                    sql_errors.DEPENDENT_OBJECTS_STILL_EXIST,
                    'cannot drop schema "public"',
                )
            if self.context is not None and not self.context.principal.superuser and self.context.principal.name != schema.owner:
                raise SqlError(sql_errors.INSUFFICIENT_PRIVILEGE, f'permission denied for schema "{name}"')
            prefix = name + "."
            tables = [item for key, item in new_catalog.tables.items() if key.startswith(prefix)]
            views = [key for key in new_catalog.views if key.startswith(prefix)]
            seqs = [key for key in new_catalog.sequences if key.startswith(prefix)]
            funcs = [key for key in new_catalog.functions if key.startswith(prefix)]
            triggers = [key for key, item in new_catalog.triggers.items() if item.table_name.startswith(prefix) or key.startswith(prefix)]
            if (tables or views or seqs or funcs or triggers) and not stmt.cascade:
                raise SqlError(
                    sql_errors.DEPENDENT_OBJECTS_STILL_EXIST,
                    f'cannot drop schema "{name}" because objects depend on it',
                )
            for table in tables:
                for index in new_catalog.indexes_for_table(table.table_id):
                    new_catalog.indexes.pop(index.name, None)
                    drop_indexes.append(index)
                new_catalog.tables.pop(table.name, None)
                drop_tables.append(table)
            for key in views:
                new_catalog.views.pop(key, None)
            for key in seqs:
                new_catalog.sequences.pop(key, None)
            for key in funcs:
                new_catalog.functions.pop(key, None)
            for key in triggers:
                new_catalog.triggers.pop(key, None)
            new_catalog.grants = [g for g in new_catalog.grants if not (g.object_type == "schema" and g.object_name == name)]
            del new_catalog.schemas[name]
        persist_catalog(self.gateway, new_catalog)
        for index in drop_indexes:
            self.gateway.drop_index(index.index_id)
        for table in drop_tables:
            self.gateway.drop_table(table.table_id)
        self.catalog.replace(new_catalog)
        return _command_result()

    def _execute_role(self, stmt: RoleStmt) -> ExecutionResult:
        new_catalog = self.catalog.clone()
        name = stmt.name
        if stmt.kind in ("create_user", "create_role"):
            self._require_superuser()
            if name in new_catalog.roles:
                if stmt.if_exists:
                    return _command_result()
                raise SqlError(sql_errors.DUPLICATE_OBJECT, f'role "{name}" already exists')
            if stmt.kind == "create_user":
                if not stmt.password:
                    raise SqlError(sql_errors.INVALID_PARAMETER_VALUE, "CREATE USER requires PASSWORD")
                from db_service.security.passwords import hash_password
                new_catalog.roles[name] = RoleDef(
                    name=name, can_login=True,
                    password_hash=hash_password(stmt.password),
                )
            else:
                new_catalog.roles[name] = RoleDef(name=name, can_login=False)
            persist_catalog(self.gateway, new_catalog)
            self.catalog.replace(new_catalog)
            return _command_result()
        if stmt.kind == "alter_user":
            existing = new_catalog.roles.get(name)
            if existing is None or not existing.can_login:
                raise SqlError(sql_errors.UNDEFINED_OBJECT, f'user "{name}" does not exist')
            caller = self._current_username()
            if self.context is not None and not self.context.principal.superuser and caller != name:
                raise SqlError(sql_errors.INSUFFICIENT_PRIVILEGE, f'permission denied for user "{name}"')
            if stmt.password is not None:
                from db_service.security.passwords import hash_password
                existing.password_hash = hash_password(stmt.password)
            if stmt.disabled is not None:
                if self.context is not None and not self.context.principal.superuser:
                    raise SqlError(sql_errors.INSUFFICIENT_PRIVILEGE, "permission denied")
                existing.disabled = bool(stmt.disabled)
            persist_catalog(self.gateway, new_catalog)
            self.catalog.replace(new_catalog)
            return _command_result()
        if stmt.kind in ("drop_user", "drop_role"):
            self._require_superuser()
            existing = new_catalog.roles.get(name)
            if existing is None:
                if stmt.if_exists:
                    return _command_result()
                raise SqlError(sql_errors.UNDEFINED_OBJECT, f'role "{name}" does not exist')
            if name in ("wkg_admin", "public"):
                raise SqlError(sql_errors.DEPENDENT_OBJECTS_STILL_EXIST, f'cannot drop built-in role "{name}"')
            if stmt.kind == "drop_user" and not existing.can_login:
                raise SqlError(sql_errors.WRONG_OBJECT_TYPE, f'"{name}" is not a user')
            if stmt.kind == "drop_role" and existing.can_login:
                raise SqlError(sql_errors.WRONG_OBJECT_TYPE, f'"{name}" is a user, not a role')
            owners = []
            for table in new_catalog.tables.values():
                if table.owner == name: owners.append(table)
            for view in new_catalog.views.values():
                if view.owner == name: owners.append(view)
            for seq in new_catalog.sequences.values():
                if seq.owner == name: owners.append(seq)
            for obj in new_catalog.functions.values():
                if obj.owner == name: owners.append(obj)
            for obj in new_catalog.triggers.values():
                if obj.owner == name: owners.append(obj)
            for obj in new_catalog.schemas.values():
                if obj.owner == name: owners.append(obj)
            members = [r for r in new_catalog.roles.values() if name in r.memberships]
            grants = [g for g in new_catalog.grants if g.grantee == name or g.grantor == name]
            if (owners or members or grants) and not stmt.cascade:
                raise SqlError(
                    sql_errors.DEPENDENT_OBJECTS_STILL_EXIST,
                    f'cannot drop role "{name}" because objects or privileges depend on it',
                )
            replacement = self._current_username() if self._current_username() != name else "wkg_admin"
            for obj in owners:
                obj.owner = replacement
            for role in new_catalog.roles.values():
                role.memberships = [item for item in role.memberships if item != name]
            new_catalog.grants = [g for g in new_catalog.grants if g.grantee != name]
            del new_catalog.roles[name]
            persist_catalog(self.gateway, new_catalog)
            self.catalog.replace(new_catalog)
            return _command_result()
        raise SqlError(sql_errors.FEATURE_NOT_SUPPORTED, f"unsupported role operation {stmt.kind}")

    def _execute_grant(self, stmt: GrantStmt) -> ExecutionResult:
        new_catalog = self.catalog.clone()
        action = stmt.action
        for grantee in stmt.grantees:
            if grantee not in new_catalog.roles:
                raise SqlError(sql_errors.UNDEFINED_OBJECT, f'role "{grantee}" does not exist')
        if stmt.object_type is None:
            self._require_superuser()
            for role_name in stmt.privileges:
                if role_name not in new_catalog.roles:
                    raise SqlError(sql_errors.UNDEFINED_OBJECT, f'role "{role_name}" does not exist')
                for grantee in stmt.grantees:
                    role = new_catalog.roles[grantee]
                    if action == "grant":
                        if role_name not in role.memberships:
                            role.memberships.append(role_name)
                    else:
                        role.memberships = [item for item in role.memberships if item != role_name]
            persist_catalog(self.gateway, new_catalog)
            self.catalog.replace(new_catalog)
            return _command_result()
        object_type = "table" if stmt.object_type == "view" else stmt.object_type
        resolved_objects: list[tuple[str, str, str | None]] = []
        for obj in stmt.objects:
            owner: str | None = None
            resolved = obj
            if object_type == "table":
                resolved = self.catalog.resolve_relation(obj, self.context.search_path if self.context else ("public",))
                if resolved is None:
                    raise SqlError(sql_errors.UNDEFINED_TABLE, f'relation "{obj}" does not exist')
                kind = self.catalog.relation_kind(resolved)
                if kind == "table":
                    owner = self.catalog.tables[resolved].owner
                elif kind == "view":
                    owner = self.catalog.views[resolved].owner
                else:
                    raise SqlError(sql_errors.UNDEFINED_TABLE, f'relation "{obj}" does not exist')
            elif object_type == "sequence":
                resolved = self.catalog.resolve_sequence(obj, self.context.search_path if self.context else ("public",))
                if resolved is None:
                    raise SqlError(sql_errors.UNDEFINED_OBJECT, f'sequence "{obj}" does not exist')
                owner = self.catalog.sequences[resolved].owner
            elif object_type == "schema":
                if obj not in self.catalog.schemas:
                    raise SqlError(sql_errors.UNDEFINED_OBJECT, f'schema "{obj}" does not exist')
                owner = self.catalog.schemas[obj].owner
            elif object_type == "function":
                candidates = []
                if obj in self.catalog.functions:
                    candidates.append(self.catalog.functions[obj])
                candidates.extend(
                    item for item in self.catalog.function_overloads if item.name == obj
                )
                if not candidates:
                    raise SqlError(sql_errors.UNDEFINED_FUNCTION, f'function "{obj}" does not exist')
                owner = candidates[0].owner
            elif object_type == "key":
                provider = self.context.column_keys if self.context is not None else None
                # A key grant may be configured before the key is loaded; no owner.
                owner = None
            else:
                raise SqlError(sql_errors.FEATURE_NOT_SUPPORTED, f"GRANT on {object_type} is not supported")
            resolved_objects.append((resolved, object_type, owner))
        caller = self._current_username()
        changed = False
        if stmt.column_privileges:
            if object_type != "table":
                raise SqlError(
                    sql_errors.FEATURE_NOT_SUPPORTED,
                    "column privileges are only supported on tables",
                )
            for resolved, obj_type, owner in resolved_objects:
                table = new_catalog.tables.get(resolved)
                if table is None:
                    raise SqlError(
                        sql_errors.WRONG_OBJECT_TYPE,
                        f'"{resolved}" is not a table',
                    )
                for privilege, cols in stmt.column_privileges:
                    privilege = privilege.upper()
                    if privilege not in ("SELECT", "UPDATE"):
                        raise SqlError(
                            sql_errors.FEATURE_NOT_SUPPORTED,
                            "column privileges support only SELECT and UPDATE",
                        )
                    for col in cols:
                        if table.column(col) is None:
                            raise SqlError(
                                sql_errors.UNDEFINED_COLUMN,
                                f'column "{col}" of relation "{resolved}" does not exist',
                            )
                    for grantee in stmt.grantees:
                        if action == "grant":
                            if self.context is not None and not self._privileges.has_privilege(
                                self.context.principal, privilege, "table", resolved,
                                owner=owner, grant_option=True,
                            ):
                                raise SqlError(
                                    sql_errors.INSUFFICIENT_PRIVILEGE,
                                    "permission denied: cannot grant column privilege",
                                )
                            found = next(
                                (
                                    g for g in new_catalog.grants
                                    if g.grantee == grantee
                                    and g.privilege == privilege
                                    and g.object_type == "table"
                                    and g.object_name == resolved
                                    and set(g.columns) == set(cols)
                                ),
                                None,
                            )
                            if found is None:
                                new_catalog.grants.append(GrantDef(
                                    grantee=grantee, privilege=privilege,
                                    object_type="table", object_name=resolved,
                                    grant_option=stmt.grant_option, grantor=caller,
                                    columns=list(cols),
                                ))
                            elif stmt.grant_option:
                                found.grant_option = True
                            changed = True
                        else:
                            if self.context is not None and not self.context.principal.superuser and not (
                                owner is not None and owner in self.context.principal.roles
                            ):
                                raise SqlError(
                                    sql_errors.INSUFFICIENT_PRIVILEGE,
                                    "permission denied: cannot revoke column privilege",
                                )
                            before = len(new_catalog.grants)
                            if stmt.revoke_grant_option:
                                for g in new_catalog.grants:
                                    if (g.grantee == grantee and g.privilege == privilege
                                        and g.object_name == resolved and set(g.columns) == set(cols)):
                                        g.grant_option = False
                            else:
                                new_catalog.grants = [
                                    g for g in new_catalog.grants
                                    if not (g.grantee == grantee and g.privilege == privilege
                                            and g.object_type == "table"
                                            and g.object_name == resolved
                                            and set(g.columns) == set(cols))
                                ]
                            if len(new_catalog.grants) != before or stmt.revoke_grant_option:
                                changed = True
        for resolved, obj_type, owner in resolved_objects:
            for privilege in stmt.privileges:
                for grantee in stmt.grantees:
                    if action == "grant":
                        if self.context is not None and not self._privileges.has_privilege(
                            self.context.principal, privilege, obj_type, resolved,
                            owner=owner, grant_option=True,
                        ):
                            raise SqlError(sql_errors.INSUFFICIENT_PRIVILEGE, "permission denied: cannot grant privilege")
                        found = None
                        for grant in new_catalog.grants:
                            if (grant.grantee == grantee and grant.privilege == privilege
                                and grant.object_type == obj_type and grant.object_name == resolved
                                and not grant.columns):
                                found = grant; break
                        if found is None:
                            new_catalog.grants.append(GrantDef(
                                grantee=grantee, privilege=privilege,
                                object_type=obj_type, object_name=resolved,
                                grant_option=stmt.grant_option, grantor=caller,
                            ))
                        elif stmt.grant_option:
                            found.grant_option = True
                        changed = True
                    else:
                        if self.context is not None and not (
                            self.context.principal.superuser or (owner is not None and owner in self.context.principal.roles)
                        ):
                            raise SqlError(sql_errors.INSUFFICIENT_PRIVILEGE, "permission denied: cannot revoke privilege")
                        before = len(new_catalog.grants)
                        if stmt.revoke_grant_option:
                            for grant in new_catalog.grants:
                                if (grant.grantee == grantee and grant.privilege == privilege
                                    and grant.object_type == obj_type and grant.object_name == resolved
                                    and not grant.columns):
                                    grant.grant_option = False
                        else:
                            new_catalog.grants = [
                                g for g in new_catalog.grants
                                if not (g.grantee == grantee and g.privilege == privilege
                                        and g.object_type == obj_type and g.object_name == resolved
                                        and not g.columns)
                            ]
                        if len(new_catalog.grants) != before or stmt.revoke_grant_option:
                            changed = True
        if changed:
            persist_catalog(self.gateway, new_catalog)
            self.catalog.replace(new_catalog)
        return _command_result()

    def _execute_create_sequence(self, stmt: CreateSequenceStmt) -> ExecutionResult:
        name = self.catalog.qualify_new(
            stmt.name, self.context.search_path if self.context else ("public",)
        )
        schema = self.catalog.schema_of(name)
        if schema not in self.catalog.schemas:
            raise SqlError(sql_errors.UNDEFINED_OBJECT, f'schema "{schema}" does not exist')
        if name in self.catalog.sequences:
            if stmt.if_not_exists:
                return _command_result()
            raise SqlError(sql_errors.DUPLICATE_OBJECT, f'sequence "{name}" already exists')
        opt = stmt.options
        if opt.increment == 0:
            raise SqlError(sql_errors.INVALID_PARAMETER_VALUE, "INCREMENT must not be zero")
        min_value = opt.min_value if opt.min_value is not None else (1 if opt.increment > 0 else -(2**63))
        max_value = opt.max_value if opt.max_value is not None else ((2**63 - 1) if opt.increment > 0 else -1)
        start = opt.start
        if min_value >= max_value or start < min_value or start > max_value:
            raise SqlError(sql_errors.INVALID_PARAMETER_VALUE, "invalid sequence bounds")
        new_catalog = self.catalog.clone()
        new_catalog.sequences[name] = SequenceDef(
            name=name, start_value=start, increment=opt.increment,
            min_value=min_value, max_value=max_value, cycle=opt.cycle,
            next_value=start, owner=self._current_username(),
        )
        persist_catalog(self.gateway, new_catalog)
        self.catalog.replace(new_catalog)
        return _command_result()

    def _execute_drop_sequence(self, stmt: DropSequenceStmt) -> ExecutionResult:
        new_catalog = self.catalog.clone()
        dropped = False
        for raw_name in stmt.names:
            name = self.catalog.resolve_sequence(
                raw_name, self.context.search_path if self.context else ("public",)
            )
            if name is None:
                if stmt.if_exists:
                    continue
                raise SqlError(sql_errors.UNDEFINED_OBJECT, f'sequence "{raw_name}" does not exist')
            seq = new_catalog.sequences[name]
            if self.context is not None and not self.context.principal.superuser and self.context.principal.name != seq.owner:
                raise SqlError(sql_errors.INSUFFICIENT_PRIVILEGE, f'permission denied for sequence "{name}"')
            del new_catalog.sequences[name]
            new_catalog.grants = [g for g in new_catalog.grants if not (g.object_type == "sequence" and g.object_name == name)]
            dropped = True
        if dropped:
            persist_catalog(self.gateway, new_catalog)
            self.catalog.replace(new_catalog)
        return _command_result()

    def _execute_alter_table(self, stmt: AlterTableStmt) -> ExecutionResult:
        resolved = self._resolve_relation(stmt.table)
        if resolved is None or resolved not in self.catalog.tables:
            raise SqlError(sql_errors.UNDEFINED_TABLE, f'relation "{stmt.table}" does not exist')
        old_table = self.catalog.tables[resolved]
        if self.context is not None and not self.context.principal.superuser and old_table.owner not in self.context.principal.roles:
            raise SqlError(sql_errors.INSUFFICIENT_PRIVILEGE, f'permission denied for table "{resolved}"')
        action = stmt.action
        new_catalog = self.catalog.clone()
        draft = new_catalog.tables[resolved]
        binder = Binder(new_catalog, [], self.context)
        if action == "rename_table":
            new_name = stmt.new_name or ""
            if "." not in new_name:
                schema = self.catalog.schema_of(resolved)
                new_name = new_name if schema == "public" else schema + "." + new_name
            if self._relation_name_taken(new_catalog, new_name) or new_name in new_catalog.indexes:
                raise SqlError(sql_errors.DUPLICATE_TABLE, f'relation "{new_name}" already exists')
            del new_catalog.tables[resolved]
            draft.name = new_name
            new_catalog.tables[new_name] = draft
            for table in new_catalog.tables.values():
                for fk in table.foreign_keys:
                    if fk.ref_table == resolved:
                        fk.ref_table = new_name
            persist_catalog(self.gateway, new_catalog)
            self.catalog.replace(new_catalog)
            return _command_result()
        if action == "owner":
            if stmt.new_name not in new_catalog.roles:
                raise SqlError(sql_errors.UNDEFINED_OBJECT, f'role "{stmt.new_name}" does not exist')
            draft.owner = stmt.new_name
            persist_catalog(self.gateway, new_catalog)
            self.catalog.replace(new_catalog)
            return _command_result()
        if action == "rename_column":
            old_name, new_name = stmt.column, stmt.new_name
            column = draft.column(old_name or "")
            if column is None:
                raise SqlError(sql_errors.UNDEFINED_COLUMN, f'column "{old_name}" does not exist')
            if draft.column(new_name or "") is not None:
                raise SqlError(sql_errors.DUPLICATE_COLUMN, f'column "{new_name}" already exists')
            column.name = new_name
            draft.primary_key = [new_name if c == old_name else c for c in draft.primary_key]
            for item in draft.uniques:
                item.columns = [new_name if c == old_name else c for c in item.columns]
            for fk in draft.foreign_keys:
                fk.columns = [new_name if c == old_name else c for c in fk.columns]
            for table in new_catalog.tables.values():
                for fk in table.foreign_keys:
                    if fk.ref_table == resolved:
                        fk.ref_columns = [new_name if c == old_name else c for c in fk.ref_columns]
            for idx in new_catalog.indexes_for_table(draft.table_id):
                idx.columns = [new_name if c == old_name else c for c in idx.columns]
            persist_catalog(self.gateway, new_catalog)
            self.catalog.replace(new_catalog)
            return _command_result()
        if action in ("set_default", "drop_default", "set_not_null", "drop_not_null"):
            column = draft.column(stmt.column or "")
            if column is None:
                raise SqlError(sql_errors.UNDEFINED_COLUMN, f'column "{stmt.column}" does not exist')
            if action == "set_default":
                if stmt.default_sql is None:
                    raise SqlError(sql_errors.SYNTAX_ERROR, "default expression is missing")
                old = column.default_sql
                column.default_sql = stmt.default_sql
                try:
                    self._validate_default_definition(column, binder)
                except SqlError:
                    column.default_sql = old
                    raise
            elif action == "drop_default":
                column.default_sql = None
            elif action == "set_not_null":
                idx = draft.column_index(column.name)
                rows = self.gateway.table_scan(
                    old_table.table_id, old_table.column_types, after_rid=None, limit=None
                )
                if any(row[idx] is None for _rid, row in rows):
                    raise SqlError(sql_errors.NOT_NULL_VIOLATION,
                                   f'column "{column.name}" contains null values')
                column.nullable = False
            else:
                if column.name in draft.primary_key:
                    raise SqlError(sql_errors.FEATURE_NOT_SUPPORTED,
                                   "cannot drop NOT NULL from a primary-key column")
                column.nullable = True
            persist_catalog(self.gateway, new_catalog)
            self.catalog.replace(new_catalog)
            return _command_result()
        if action == "alter_type":
            column = draft.column(stmt.column or "")
            if column is None:
                raise SqlError(sql_errors.UNDEFINED_COLUMN, f'column "{stmt.column}" does not exist')
            if stmt.type_spec is None:
                raise SqlError(sql_errors.SYNTAX_ERROR, "ALTER COLUMN TYPE is missing a type")
            target = resolve_type_spec(stmt.type_spec)
            old_column = copy.deepcopy(column)
            column.type_code = target.code
            column.type_name = target.type_name
            column.length = target.length
            column.precision = target.precision
            column.scale = target.scale
            column.int_bits = target.int_bits
            if column.default_sql is not None:
                try:
                    self._validate_default_definition(column, binder)
                except SqlError:
                    column.default_sql = old_column.default_sql
                    raise
            old_type = sql_type_from_column(old_column)
            new_type = sql_type_from_column(column)
            new_table = copy.deepcopy(draft)
            position = old_table.column_index(old_column.name)

            def cast_column(row):
                values = list(row)
                if values[position] is not None:
                    values[position] = cast_value(values[position], old_type, new_type)
                return tuple(values)

            self._rebuild_table(new_catalog, resolved, new_table, old_table, cast_column)
            return _command_result()
        if action == "add_column":
            spec = stmt.constraint
            if not hasattr(spec, "type_spec"):
                raise SqlError(sql_errors.FEATURE_NOT_SUPPORTED, "unsupported ADD COLUMN form")
            if draft.column(spec.name) is not None:
                if stmt.if_exists:
                    return _command_result()
                raise SqlError(sql_errors.DUPLICATE_COLUMN, f'column "{spec.name}" already exists')
            if spec.primary_key or spec.constraints or spec.identity is not None:
                raise SqlError(sql_errors.FEATURE_NOT_SUPPORTED,
                               "ADD COLUMN supports only NOT NULL and DEFAULT")
            sql_type = resolve_type_spec(spec.type_spec)
            column = ColumnDef(
                name=spec.name, type_code=sql_type.code, type_name=sql_type.type_name,
                nullable=not spec.not_null, length=sql_type.length,
                precision=sql_type.precision, scale=sql_type.scale,
                int_bits=sql_type.int_bits, default_sql=spec.default_sql,
            )
            plan = None
            if column.default_sql is not None:
                plan = self._validate_default_definition(column, binder)
            if not column.nullable and plan is None:
                existing = self.gateway.table_scan(
                    old_table.table_id, old_table.column_types, after_rid=None, limit=None
                )
                if existing:
                    raise SqlError(sql_errors.NOT_NULL_VIOLATION,
                                   f'column "{column.name}" contains null values')
            draft.columns.append(column)
            new_table = copy.deepcopy(draft)
            def add_transform(row):
                return tuple(row) + ((self._eval(plan, EvalEnv((), None)) if plan is not None else None),)
            self._rebuild_table(new_catalog, resolved, new_table, old_table, add_transform)
            return _command_result()
        if action == "drop_column":
            name = stmt.column or ""
            column = draft.column(name)
            if column is None:
                if stmt.if_exists:
                    return _command_result()
                raise SqlError(sql_errors.UNDEFINED_COLUMN, f'column "{name}" does not exist')
            refs = (
                name in draft.primary_key
                or any(name in u.columns for u in draft.uniques)
                or any(name in f.columns for f in draft.foreign_keys)
                or any(name in i.columns for i in new_catalog.indexes_for_table(draft.table_id))
                or any(f.ref_table == resolved and name in f.ref_columns
                       for t in new_catalog.tables.values() for f in t.foreign_keys)
            )
            if refs and not stmt.cascade:
                raise SqlError(sql_errors.DEPENDENT_OBJECTS_STILL_EXIST,
                               f'cannot drop column "{name}" because objects depend on it')
            if refs:
                draft.primary_key = [c for c in draft.primary_key if c != name]
                draft.uniques = [u for u in draft.uniques if name not in u.columns]
                draft.foreign_keys = [f for f in draft.foreign_keys if name not in f.columns]
                for idx_name in [i.name for i in new_catalog.indexes_for_table(draft.table_id)
                                 if name in i.columns]:
                    del new_catalog.indexes[idx_name]
                for table in new_catalog.tables.values():
                    for fk in list(table.foreign_keys):
                        if fk.ref_table == resolved and name in fk.ref_columns:
                            table.foreign_keys.remove(fk)
            idx = draft.column_index(name)
            draft.columns = [c for c in draft.columns if c.name != name]
            new_table = copy.deepcopy(draft)
            def drop_transform(row):
                return tuple(v for i, v in enumerate(row) if i != idx)
            self._rebuild_table(new_catalog, resolved, new_table, old_table, drop_transform)
            return _command_result()
        if action == "drop_constraint":
            name = stmt.constraint_name or ""
            found = False
            before = len(draft.checks)
            draft.checks = [c for c in draft.checks if c.name != name]
            found = len(draft.checks) != before
            before = len(draft.uniques)
            draft.uniques = [u for u in draft.uniques if u.name != name]
            found = found or len(draft.uniques) != before
            before = len(draft.foreign_keys)
            draft.foreign_keys = [f for f in draft.foreign_keys if f.name != name]
            found = found or len(draft.foreign_keys) != before
            dropped_indexes = []
            for idx in list(new_catalog.indexes_for_table(draft.table_id)):
                if idx.constraint in ("primary_key", "unique") and idx.constraint_name == name:
                    if idx.constraint == "primary_key":
                        draft.primary_key = []
                    del new_catalog.indexes[idx.name]
                    dropped_indexes.append(idx)
                    found = True
            if not found:
                if stmt.if_exists:
                    return _command_result()
                raise SqlError(sql_errors.UNDEFINED_OBJECT, f'constraint "{name}" does not exist')
            persist_catalog(self.gateway, new_catalog)
            for idx in dropped_indexes:
                self.gateway.drop_index(idx.index_id)
            self.catalog.replace(new_catalog)
            return _command_result()
        if action == "add_constraint":
            constraint = stmt.constraint
            existing_names = (
                {u.name for u in draft.uniques}
                | {f.name for f in draft.foreign_keys}
                | {c.name for c in draft.checks}
            )
            name = getattr(constraint, "name", None)
            if isinstance(constraint, PrimaryKeyConstraint):
                columns = list(constraint.columns)
                self._validate_columns_exist(draft, columns)
                if draft.primary_key:
                    raise SqlError(sql_errors.INVALID_TABLE_DEFINITION, "table already has a primary key")
                rows = self.gateway.table_scan(
                    old_table.table_id, old_table.column_types, after_rid=None, limit=None
                )
                indices = [draft.column_index(col) for col in columns]
                if any(row[i] is None for _rid, row in rows for i in indices):
                    raise SqlError(sql_errors.NOT_NULL_VIOLATION, "primary key columns contain null values")
                for col in columns:
                    draft.column(col).nullable = False
                draft.primary_key = columns
                index_name = name or self._generate_relation_name(f"__pk_{resolved}", set(new_catalog.indexes) | set(new_catalog.tables))
                if index_name in new_catalog.indexes or index_name in new_catalog.tables:
                    raise SqlError(sql_errors.DUPLICATE_TABLE, f'relation "{index_name}" already exists')
                idx = IndexDef(
                    index_id=new_catalog.allocate_index_id(), name=index_name,
                    table_id=draft.table_id, columns=columns, unique=True,
                    constraint="primary_key", constraint_name=index_name,
                )
                new_catalog.indexes[index_name] = idx
                persist_catalog(self.gateway, new_catalog)
                self.gateway.create_index(idx.index_id, draft.key_types(columns), True)
                self.index_maintainer.populate_new_index(draft, idx, rows)
                self.catalog.replace(new_catalog)
                return _command_result()
            if isinstance(constraint, UniqueConstraint):
                columns = list(constraint.columns)
                self._validate_columns_exist(draft, columns)
                if name is not None and (name in new_catalog.indexes or name in existing_names):
                    raise SqlError(sql_errors.DUPLICATE_OBJECT, f'constraint "{name}" already exists')
                index_name = name or self._generate_relation_name(f"__uq_{resolved}", set(new_catalog.indexes) | set(new_catalog.tables))
                rows = self.gateway.table_scan(
                    old_table.table_id, old_table.column_types, after_rid=None, limit=None
                )
                draft.uniques.append(UniqueDef(name=index_name, columns=columns))
                idx = IndexDef(
                    index_id=new_catalog.allocate_index_id(), name=index_name,
                    table_id=draft.table_id, columns=columns, unique=True,
                    constraint="unique", constraint_name=index_name,
                )
                new_catalog.indexes[index_name] = idx
                persist_catalog(self.gateway, new_catalog)
                self.gateway.create_index(idx.index_id, draft.key_types(columns), True)
                try:
                    self.index_maintainer.populate_new_index(draft, idx, rows)
                except SqlError:
                    raise
                self.catalog.replace(new_catalog)
                return _command_result()
            if isinstance(constraint, CheckConstraint):
                if name is None:
                    name = self._generate_local_name(f"__ck_{resolved}", existing_names)
                if name in existing_names:
                    raise SqlError(sql_errors.DUPLICATE_OBJECT, f'constraint "{name}" already exists')
                bound = self._validate_check_definition(draft, constraint.expr_sql or "", binder)
                for _rid, row in self.gateway.table_scan(
                    old_table.table_id, old_table.column_types, after_rid=None, limit=None
                ):
                    result = self._eval(bound, EvalEnv(row))
                    if result is False:
                        raise SqlError(sql_errors.CHECK_VIOLATION, f'check constraint "{name}" is violated by existing row')
                draft.checks.append(CheckDef(name=name, expression_sql=constraint.expr_sql or ""))
                persist_catalog(self.gateway, new_catalog)
                self.catalog.replace(new_catalog)
                return _command_result()
            if isinstance(constraint, ForeignKeyConstraint):
                columns = list(constraint.columns)
                self._validate_columns_exist(draft, columns)
                ref_table_name = self.catalog.resolve_relation(
                    constraint.ref_table, self.context.search_path if self.context else ("public",)
                )
                if ref_table_name is None or ref_table_name not in new_catalog.tables:
                    raise SqlError(sql_errors.UNDEFINED_TABLE, f'relation "{constraint.ref_table}" does not exist')
                ref_table = new_catalog.tables[ref_table_name]
                ref_columns = list(constraint.ref_columns) if constraint.ref_columns is not None else list(ref_table.primary_key)
                if not ref_columns or len(ref_columns) != len(columns):
                    raise SqlError("42830", "foreign key column count does not match referenced key")
                for ref_col in ref_columns:
                    if ref_table.column(ref_col) is None:
                        raise SqlError(sql_errors.UNDEFINED_COLUMN, f'column "{ref_col}" does not exist')
                if not has_unique_key(new_catalog, ref_table, ref_columns):
                    raise SqlError("42830", "there is no unique constraint matching referenced columns")
                fk_name = name or self._generate_local_name(f"__fk_{resolved}", existing_names)
                if fk_name in existing_names:
                    raise SqlError(sql_errors.DUPLICATE_OBJECT, f'constraint "{fk_name}" already exists')
                fk = ForeignKeyDef(
                    name=fk_name, columns=columns, ref_table=ref_table_name,
                    ref_columns=ref_columns,
                    on_delete=getattr(constraint, "on_delete", "NO ACTION"),
                    on_update=getattr(constraint, "on_update", "NO ACTION"),
                )
                draft.foreign_keys.append(fk)
                rows = self.gateway.table_scan(
                    old_table.table_id, old_table.column_types, after_rid=None, limit=None
                )
                self._validate_outgoing_fks(draft, [row for _rid, row in rows])
                persist_catalog(self.gateway, new_catalog)
                self.catalog.replace(new_catalog)
                return _command_result()
            raise SqlError(sql_errors.FEATURE_NOT_SUPPORTED, "unsupported constraint type")
        raise SqlError(sql_errors.FEATURE_NOT_SUPPORTED, f"ALTER TABLE {action} is not supported")

    def _rebuild_table(self, new_catalog, resolved, new_table, old_table, transform):
        old_indexes = self.catalog.indexes_for_table(old_table.table_id)
        new_table.table_id = new_catalog.allocate_table_id()
        new_indexes = []
        for index in list(new_catalog.indexes_for_table(old_table.table_id)):
            del new_catalog.indexes[index.name]
            rebuilt = copy.deepcopy(index)
            rebuilt.index_id = new_catalog.allocate_index_id()
            rebuilt.table_id = new_table.table_id
            new_catalog.indexes[rebuilt.name] = rebuilt
            new_indexes.append(rebuilt)
        new_catalog.tables[resolved] = new_table
        persist_catalog(self.gateway, new_catalog)
        self.gateway.create_table(new_table.table_id, new_table.column_types)
        for index in new_indexes:
            self.gateway.create_index(
                index.index_id, new_table.key_types(index.columns), index.unique
            )
        rows = self.gateway.table_scan(
            old_table.table_id, old_table.column_types, after_rid=None, limit=None
        )
        for _rid, row in rows:
            new_row = normalize_and_check_row(new_table, transform(row))
            new_rid = self.gateway.table_insert(
                new_table.table_id, new_table.column_types, new_row
            )
            self.index_maintainer.insert_row(new_table, new_indexes, new_rid, new_row)
        for index in old_indexes:
            self.gateway.drop_index(index.index_id)
        self.gateway.drop_table(old_table.table_id)
        self.catalog.replace(new_catalog)

    def _execute_create_function(self, stmt: CreateFunctionStmt) -> ExecutionResult:
        language = stmt.language.lower()
        is_trigger_function = getattr(stmt.return_type, "name", "").lower() == "trigger"
        if is_trigger_function:
            if language not in ("plpgsql",):
                raise SqlError(
                    sql_errors.FEATURE_NOT_SUPPORTED,
                    "trigger functions require LANGUAGE plpgsql",
                )
            if stmt.args:
                raise SqlError(
                    sql_errors.SYNTAX_ERROR,
                    "trigger functions take no arguments",
                )
        elif language != "sql":
            raise SqlError(
                sql_errors.FEATURE_NOT_SUPPORTED,
                "only LANGUAGE sql scalar functions and plpgsql trigger functions are supported",
            )
        if not stmt.body.strip():
            raise SqlError(sql_errors.SYNTAX_ERROR, "function body must not be empty")
        arg_defs = []
        seen_args = set()
        for arg_name, arg_type_spec, default_sql in stmt.args:
            if arg_name in seen_args:
                raise SqlError(sql_errors.DUPLICATE_COLUMN, f'duplicate argument "{arg_name}"')
            seen_args.add(arg_name)
            arg_type = resolve_type_spec(arg_type_spec)
            arg_defs.append((arg_name, arg_type.type_name, default_sql))
        signature_types = tuple(arg[1].lower() for arg in arg_defs)
        existing_candidates = []
        primary = self.catalog.functions.get(stmt.name)
        if primary is not None:
            existing_candidates.append(primary)
        existing_candidates.extend(
            item for item in self.catalog.function_overloads if item.name == stmt.name
        )
        if any(tuple(arg[1].lower() for arg in item.args) == signature_types for item in existing_candidates):
            raise SqlError(sql_errors.DUPLICATE_OBJECT, f'function "{stmt.name}" with the same argument types already exists')
        return_type_name = (
            "trigger" if is_trigger_function
            else resolve_type_spec(stmt.return_type).type_name
        )
        new_catalog = self.catalog.clone()
        definition = FunctionDef(
            name=stmt.name,
            args=arg_defs,
            return_type=return_type_name,
            language="plpgsql" if is_trigger_function else "sql",
            body=stmt.body,
            volatility=stmt.volatility,
            security=stmt.security,
            owner=self._current_username(),
        )
        if stmt.name not in new_catalog.functions:
            new_catalog.functions[stmt.name] = definition
        else:
            new_catalog.function_overloads.append(definition)
        persist_catalog(self.gateway, new_catalog)
        self.catalog.replace(new_catalog)
        return _command_result()

    def _execute_drop_function(self, stmt: DropFunctionStmt) -> ExecutionResult:
        name = stmt.name
        target_types = None
        if stmt.arg_types:
            target_types = tuple(
                resolve_type_spec(spec).type_name.lower() for spec in stmt.arg_types
            )
        new_catalog = self.catalog.clone()
        primary = new_catalog.functions.get(name)
        overloads = [item for item in new_catalog.function_overloads if item.name == name]
        removed = False
        if target_types is None:
            if primary is not None:
                del new_catalog.functions[name]
                removed = True
            if overloads:
                new_catalog.function_overloads = [
                    item for item in new_catalog.function_overloads if item.name != name
                ]
                removed = True
        elif primary is not None and tuple(arg[1].lower() for arg in primary.args) == target_types:
            del new_catalog.functions[name]
            removed = True
            remaining = [item for item in new_catalog.function_overloads if item.name == name]
            if remaining:
                new_catalog.functions[name] = remaining[0]
                new_catalog.function_overloads.remove(remaining[0])
        else:
            match = next(
                (
                    item for item in new_catalog.function_overloads
                    if item.name == name
                    and tuple(arg[1].lower() for arg in item.args) == target_types
                ),
                None,
            )
            if match is not None:
                new_catalog.function_overloads.remove(match)
                removed = True
        if not removed:
            if stmt.if_exists:
                return _command_result()
            raise SqlError(sql_errors.UNDEFINED_FUNCTION, f'function "{name}" does not exist')
        if name not in new_catalog.functions and not any(
            item.name == name for item in new_catalog.function_overloads
        ):
            new_catalog.grants = [
                grant for grant in new_catalog.grants
                if not (grant.object_type == "function" and grant.object_name == name)
            ]
        persist_catalog(self.gateway, new_catalog)
        self.catalog.replace(new_catalog)
        return _command_result()

    def _execute_create_trigger(self, stmt: CreateTriggerStmt) -> ExecutionResult:
        resolved = self._resolve_relation(stmt.table)
        if resolved is None or resolved not in self.catalog.tables:
            raise SqlError(sql_errors.UNDEFINED_TABLE, f'relation "{stmt.table}" does not exist')
        table = self.catalog.tables[resolved]
        if stmt.name in self.catalog.triggers:
            raise SqlError(sql_errors.DUPLICATE_OBJECT, f'trigger "{stmt.name}" already exists')
        function = self.catalog.functions.get(stmt.function_name)
        if function is None or function.return_type.lower() != "trigger":
            raise SqlError(
                sql_errors.UNDEFINED_FUNCTION,
                f'function "{stmt.function_name}" is not a trigger function',
            )
        new_catalog = self.catalog.clone()
        new_catalog.triggers[stmt.name] = TriggerDef(
            name=stmt.name,
            table_name=resolved,
            timing=stmt.timing.upper(),
            events=[event.upper() for event in stmt.events],
            orientation=stmt.orientation.upper(),
            function_name=stmt.function_name,
            owner=self._current_username(),
        )
        persist_catalog(self.gateway, new_catalog)
        self.catalog.replace(new_catalog)
        return _command_result()

    def _execute_drop_trigger(self, stmt: DropTriggerStmt) -> ExecutionResult:
        trigger = self.catalog.triggers.get(stmt.name)
        if trigger is None:
            if stmt.if_exists:
                return _command_result()
            raise SqlError(sql_errors.UNDEFINED_OBJECT, f'trigger "{stmt.name}" does not exist')
        new_catalog = self.catalog.clone()
        del new_catalog.triggers[stmt.name]
        persist_catalog(self.gateway, new_catalog)
        self.catalog.replace(new_catalog)
        return _command_result()

    # -- row-level triggers --------------------------------------------
    def _fire_statement_triggers(self, table, timing, event):
        for trig in sorted(self.catalog.triggers.values(), key=lambda item: item.name):
            if (
                trig.table_name == table.name
                and trig.timing.upper() == timing
                and event in trig.events
                and trig.orientation.upper() == "STATEMENT"
            ):
                self._run_trigger_function(trig, table, None, None, event)

    def _fire_row_triggers(self, table, timing, event, old_row, new_row):
        triggers = [
            trig for trig in sorted(self.catalog.triggers.values(), key=lambda item: item.name)
            if trig.table_name == table.name
            and trig.timing.upper() == timing
            and event in trig.events
            and trig.orientation.upper() == "ROW"
        ]
        if not triggers:
            if timing == "BEFORE" and new_row is None:
                return old_row
            return new_row
        if timing == "BEFORE":
            current = new_row
            for trig in triggers:
                result = self._run_trigger_function(trig, table, old_row, current, event)
                if result is None:
                    return None
                current = result
            return current
        for trig in triggers:
            self._run_trigger_function(trig, table, old_row, new_row, event)
        return new_row

    def _run_trigger_function(self, trig, table, old_row, new_row, event):
        function = self.catalog.functions.get(trig.function_name)
        if function is None or function.return_type.lower() != "trigger":
            raise SqlError(
                sql_errors.UNDEFINED_FUNCTION,
                f'function "{trig.function_name}" is not a trigger function',
            )
        depth = self.context.trigger_depth if self.context is not None else 0
        if depth >= 16:
            raise SqlError(sql_errors.PROGRAM_LIMIT_EXCEEDED, "trigger recursion limit exceeded")
        columns = table.columns
        old_tuple = old_row if old_row is not None else tuple([None] * len(columns))
        new_tuple = new_row if new_row is not None else tuple([None] * len(columns))
        scope_columns = [
            ScopeColumn("old", col.name, sql_type_from_column(col), idx)
            for idx, col in enumerate(columns)
        ] + [
            ScopeColumn("new", col.name, sql_type_from_column(col), len(columns) + idx)
            for idx, col in enumerate(columns)
        ]
        trigger_scope = Scope(scope_columns)
        values = list(old_tuple) + list(new_tuple)
        new_values = list(new_tuple)
        tokens = tokenize(re.sub(r"\.\.", " TO ", function.body))
        position = 0
        no_return = object()
        local_values: list[Any] = []
        local_types: list[Any] = []
        local_defaults: list[Any] = []
        variable_positions: dict[str, int] = {}

        def is_word(word):
            return (
                position < len(tokens)
                and tokens[position].kind == "WORD"
                and tokens[position].value.lower() == word
            )

        def is_semicolon():
            return (
                position < len(tokens)
                and tokens[position].kind == "PUNCT"
                and tokens[position].value == ";"
            )

        if is_word("declare"):
            position += 1
            while position < len(tokens) and not is_word("begin"):
                if is_semicolon():
                    position += 1
                    continue
                variable_name = tokens[position].value
                position += 1
                type_start = position
                while (
                    position < len(tokens)
                    and not is_semicolon()
                    and not (tokens[position].kind == "OP" and tokens[position].value in ("=", ":"))
                ):
                    position += 1
                type_tokens = tokens[type_start:position]
                default_tokens = None
                if position < len(tokens) and tokens[position].kind == "OP":
                    if tokens[position].value == ":":
                        position += 1
                    if position < len(tokens) and tokens[position].kind == "OP" and tokens[position].value == "=":
                        position += 1
                    default_start = position
                    while position < len(tokens) and not is_semicolon():
                        position += 1
                    default_tokens = tokens[default_start:position]
                if is_semicolon():
                    position += 1
                if not type_tokens:
                    raise SqlError(sql_errors.SYNTAX_ERROR, "variable declaration is missing a type")
                type_name = " ".join(token.value for token in type_tokens)
                try:
                    variable_type = function_sql_type(type_name)
                except SqlError:
                    variable_type = function_sql_type(type_tokens[0].value.lower())
                local_index = len(local_values)
                variable_positions[variable_name.lower()] = local_index
                trigger_scope.columns.append(ScopeColumn(
                    None, variable_name, variable_type,
                    2 * len(columns) + local_index,
                ))
                local_values.append(None)
                local_types.append(variable_type)
                local_defaults.append(default_tokens)
            if is_word("begin"):
                position += 1

        def parse_block(stop_words):
            nonlocal position
            statements = []
            while position < len(tokens):
                if is_semicolon():
                    position += 1
                    continue
                token = tokens[position]
                if token.kind != "WORD":
                    raise SqlError(sql_errors.SYNTAX_ERROR, "unsupported trigger statement")
                word = token.value.lower()
                if word in stop_words:
                    break
                if word in ("begin", "declare", "null"):
                    position += 1
                    continue
                if word == "if":
                    position += 1
                    condition_start = position
                    while position < len(tokens) and not is_word("then"):
                        position += 1
                    if position >= len(tokens):
                        raise SqlError(sql_errors.SYNTAX_ERROR, "IF is missing THEN")
                    condition = tokens[condition_start:position]
                    position += 1
                    branches = [(condition, parse_block({"elsif", "else", "end"}))]
                    while is_word("elsif"):
                        position += 1
                        condition_start = position
                        while position < len(tokens) and not is_word("then"):
                            position += 1
                        if position >= len(tokens):
                            raise SqlError(sql_errors.SYNTAX_ERROR, "ELSIF is missing THEN")
                        condition = tokens[condition_start:position]
                        position += 1
                        branches.append((condition, parse_block({"elsif", "else", "end"})))
                    else_statements = []
                    if is_word("else"):
                        position += 1
                        else_statements = parse_block({"end"})
                    if not is_word("end"):
                        raise SqlError(sql_errors.SYNTAX_ERROR, "IF is missing END IF")
                    position += 1
                    if is_word("if"):
                        position += 1
                    statements.append(("if", branches, else_statements))
                    continue
                if word == "while":
                    position += 1
                    condition_start = position
                    while position < len(tokens) and not is_word("loop"):
                        position += 1
                    if position >= len(tokens):
                        raise SqlError(sql_errors.SYNTAX_ERROR, "WHILE is missing LOOP")
                    condition = tokens[condition_start:position]
                    position += 1
                    body = parse_block({"end"})
                    if not is_word("end"):
                        raise SqlError(sql_errors.SYNTAX_ERROR, "WHILE is missing END LOOP")
                    position += 1
                    if not is_word("loop"):
                        raise SqlError(sql_errors.SYNTAX_ERROR, "WHILE is missing LOOP")
                    position += 1
                    statements.append(("while", condition, body))
                    continue
                if word == "for":
                    position += 1
                    if position >= len(tokens) or tokens[position].kind != "WORD":
                        raise SqlError(sql_errors.SYNTAX_ERROR, "FOR is missing a loop variable")
                    loop_variable = tokens[position].value.lower()
                    position += 1
                    if not is_word("in"):
                        raise SqlError(sql_errors.SYNTAX_ERROR, "FOR is missing IN")
                    position += 1
                    reverse = False
                    if is_word("reverse"):
                        reverse = True
                        position += 1
                    range_start = position
                    while position < len(tokens) and not is_word("loop"):
                        position += 1
                    if position >= len(tokens):
                        raise SqlError(sql_errors.SYNTAX_ERROR, "FOR is missing LOOP")
                    range_tokens = tokens[range_start:position]
                    to_index = next(
                        (
                            idx for idx, token in enumerate(range_tokens)
                            if token.kind == "WORD" and token.value.lower() == "to"
                        ),
                        None,
                    )
                    if to_index is None or to_index == 0 or to_index == len(range_tokens) - 1:
                        raise SqlError(sql_errors.SYNTAX_ERROR, "FOR range must use start TO end or start..end")
                    start_tokens = range_tokens[:to_index]
                    end_tokens = range_tokens[to_index + 1:]
                    position += 1
                    body = parse_block({"end"})
                    if not is_word("end"):
                        raise SqlError(sql_errors.SYNTAX_ERROR, "FOR is missing END LOOP")
                    position += 1
                    if not is_word("loop"):
                        raise SqlError(sql_errors.SYNTAX_ERROR, "FOR is missing LOOP")
                    position += 1
                    if loop_variable not in variable_positions:
                        variable_type = int_type(32)
                        local_index = len(local_values)
                        variable_positions[loop_variable] = local_index
                        trigger_scope.columns.append(ScopeColumn(
                            None, loop_variable, variable_type,
                            2 * len(columns) + local_index,
                        ))
                        local_values.append(None)
                        local_types.append(variable_type)
                        local_defaults.append(None)
                    statements.append(("for", loop_variable, start_tokens, end_tokens, reverse, body))
                    continue
                if word in ("elsif", "else"):
                    raise SqlError(sql_errors.SYNTAX_ERROR, "unexpected branch keyword")
                start = position
                while position < len(tokens) and not is_semicolon():
                    position += 1
                statement_tokens = tokens[start:position]
                if is_semicolon():
                    position += 1
                if word == "return":
                    target = (
                        statement_tokens[1].value.lower()
                        if len(statement_tokens) > 1 and statement_tokens[1].kind == "WORD"
                        else "new"
                    )
                    statements.append(("return", target))
                elif word in ("new", "old"):
                    statements.append(("assign", statement_tokens))
                elif word == "raise":
                    statements.append(("raise", statement_tokens))
                elif word in variable_positions:
                    statements.append(("assign_var", statement_tokens))
                elif word == "select":
                    into_index = next(
                        (
                            idx for idx, token in enumerate(statement_tokens)
                            if token.kind == "WORD" and token.value.lower() == "into"
                        ),
                        None,
                    )
                    if into_index is None or into_index + 1 >= len(statement_tokens):
                        raise SqlError(
                            sql_errors.FEATURE_NOT_SUPPORTED,
                            "SELECT in trigger functions requires INTO a local variable",
                        )
                    target_variable = statement_tokens[into_index + 1].value.lower()
                    if target_variable not in variable_positions:
                        raise SqlError(
                            sql_errors.UNDEFINED_OBJECT,
                            f'variable "{target_variable}" does not exist',
                        )
                    select_tokens = (
                        statement_tokens[:into_index]
                        + statement_tokens[into_index + 2:]
                    )
                    statements.append(("select_into", target_variable, select_tokens))
                elif word in ("insert", "update", "delete"):
                    statements.append(("sql", statement_tokens))
                elif word == "end":
                    break
                else:
                    raise SqlError(
                        sql_errors.FEATURE_NOT_SUPPORTED,
                        "unsupported statement in trigger function",
                    )
            return statements

        program = parse_block({"end"})

        def bind_tokens(expr_tokens, expected):
            ast = parse_expression(expr_tokens)
            binder = Binder(self.catalog, [], self.context)
            return binder._bind_expr(
                ast, trigger_scope, expected=expected,
                allow_aggregate=False, select_ctx=None,
                view_stack=(), allow_columns=True,
            )

        def trigger_sql_literal(value: Any) -> str:
            if value is None:
                return "NULL"
            if isinstance(value, bool):
                return "TRUE" if value else "FALSE"
            if isinstance(value, (int, Decimal)):
                return str(value)
            if isinstance(value, str):
                return "'" + value.replace("'", "''") + "'"
            if isinstance(value, datetime):
                return "'" + value.isoformat() + "'"
            if isinstance(value, date):
                return "'" + value.isoformat() + "'"
            if isinstance(value, (bytes, bytearray)):
                return "decode('" + bytes(value).hex() + "', 'hex')"
            return "'" + str(value).replace("'", "''") + "'"

        def expand_trigger_sql(statement_tokens):
            parts = []
            index = 0
            while index < len(statement_tokens):
                token = statement_tokens[index]
                if token.kind == "WORD":
                    lowered = token.value.lower()
                    if (
                        lowered in ("new", "old")
                        and index + 2 < len(statement_tokens)
                        and statement_tokens[index + 1].value == "."
                        and statement_tokens[index + 2].kind == "WORD"
                    ):
                        column_name = statement_tokens[index + 2].value
                        try:
                            column_index = table.column_index(column_name)
                        except KeyError:
                            raise SqlError(
                                sql_errors.UNDEFINED_COLUMN,
                                f'column "{column_name}" does not exist',
                            ) from None
                        source = new_values if lowered == "new" else old_tuple
                        parts.append(trigger_sql_literal(source[column_index]))
                        index += 3
                        continue
                    if lowered in variable_positions:
                        parts.append(trigger_sql_literal(local_values[variable_positions[lowered]]))
                        index += 1
                        continue
                    if lowered == "tg_op":
                        parts.append(trigger_sql_literal(event))
                        index += 1
                        continue
                    if lowered == "tg_table_name":
                        parts.append(trigger_sql_literal(table.name))
                        index += 1
                        continue
                parts.append(token.raw)
                index += 1
            return tokenize(" ".join(parts))

        def env_values():
            return tuple(list(old_tuple) + new_values + local_values)

        for local_index, default_tokens in enumerate(local_defaults):
            if default_tokens is not None:
                bound_default = bind_tokens(default_tokens, local_types[local_index])
                local_values[local_index] = self._eval(bound_default, EvalEnv(env_values()))

        def execute_block(statements):
            for statement in statements:
                kind = statement[0]
                if kind == "if":
                    _, branches, else_statements = statement
                    env = EvalEnv(env_values())
                    chosen = None
                    for condition_tokens, body_statements in branches:
                        if self._eval(bind_tokens(condition_tokens, BOOL_TYPE), env) is True:
                            chosen = execute_block(body_statements)
                            break
                    if chosen is None:
                        chosen = execute_block(else_statements)
                    if chosen is not no_return:
                        return chosen
                elif kind == "return":
                    target = statement[1]
                    if target == "null":
                        return None
                    if target == "old":
                        return tuple(old_tuple) if old_row is not None else None
                    return tuple(new_values)
                elif kind == "while":
                    _, condition_tokens, body_statements = statement
                    iterations = 0
                    while self._eval(
                        bind_tokens(condition_tokens, BOOL_TYPE), EvalEnv(env_values())
                    ) is True:
                        iterations += 1
                        if iterations > 10000:
                            raise SqlError(
                                sql_errors.PROGRAM_LIMIT_EXCEEDED,
                                "WHILE loop iteration limit exceeded",
                            )
                        result = execute_block(body_statements)
                        if result is not no_return:
                            return result
                elif kind == "for":
                    _, variable_name, start_tokens, end_tokens, reverse, body_statements = statement
                    local_index = variable_positions[variable_name]
                    start_value = self._eval(
                        bind_tokens(start_tokens, local_types[local_index]), EvalEnv(env_values())
                    )
                    end_value = self._eval(
                        bind_tokens(end_tokens, local_types[local_index]), EvalEnv(env_values())
                    )
                    if (
                        isinstance(start_value, bool)
                        or isinstance(end_value, bool)
                        or not isinstance(start_value, int)
                        or not isinstance(end_value, int)
                    ):
                        raise SqlError(
                            sql_errors.DATATYPE_MISMATCH,
                            "FOR range bounds must be integers",
                        )
                    values_to_iterate = (
                        range(start_value, end_value - 1, -1)
                        if reverse
                        else range(start_value, end_value + 1)
                    )
                    iterations = 0
                    for loop_value in values_to_iterate:
                        iterations += 1
                        if iterations > 10000:
                            raise SqlError(
                                sql_errors.PROGRAM_LIMIT_EXCEEDED,
                                "FOR loop iteration limit exceeded",
                            )
                        local_values[local_index] = loop_value
                        result = execute_block(body_statements)
                        if result is not no_return:
                            return result
                elif kind == "raise":
                    message = next(
                        (str(token.value) for token in statement[1] if token.kind == "STRING"),
                        "trigger raised an exception",
                    )
                    raise SqlError("P0001", message)
                elif kind == "assign":
                    stmt_tokens = statement[1]
                    first = stmt_tokens[0].value.lower()
                    if first == "old":
                        raise SqlError(
                            sql_errors.FEATURE_NOT_SUPPORTED,
                            "assignments to OLD are not supported",
                        )
                    if len(stmt_tokens) < 5 or stmt_tokens[1].value != "." or stmt_tokens[2].kind != "WORD":
                        raise SqlError(sql_errors.SYNTAX_ERROR, "invalid trigger assignment")
                    column_name = stmt_tokens[2].value
                    try:
                        column_index = table.column_index(column_name)
                    except KeyError:
                        raise SqlError(
                            sql_errors.UNDEFINED_COLUMN,
                            f'column "{column_name}" does not exist',
                        ) from None
                    expr_start = 4
                    if stmt_tokens[3].value == ":" and len(stmt_tokens) > 4 and stmt_tokens[4].value == "=":
                        expr_start = 5
                    elif stmt_tokens[3].value != "=":
                        raise SqlError(sql_errors.SYNTAX_ERROR, "expected = or := in trigger assignment")
                    bound = bind_tokens(
                        stmt_tokens[expr_start:],
                        sql_type_from_column(table.columns[column_index]),
                    )
                    new_values[column_index] = self._eval(
                        bound, EvalEnv(env_values())
                    )
                elif kind == "assign_var":
                    stmt_tokens = statement[1]
                    variable_name = stmt_tokens[0].value.lower()
                    local_index = variable_positions[variable_name]
                    if len(stmt_tokens) < 3:
                        raise SqlError(sql_errors.SYNTAX_ERROR, "invalid variable assignment")
                    if stmt_tokens[1].value == ":":
                        if len(stmt_tokens) < 4 or stmt_tokens[2].value != "=":
                            raise SqlError(sql_errors.SYNTAX_ERROR, "expected := in variable assignment")
                        expr_start = 3
                    elif stmt_tokens[1].value == "=":
                        expr_start = 2
                    else:
                        raise SqlError(sql_errors.SYNTAX_ERROR, "expected = or := in variable assignment")
                    bound = bind_tokens(stmt_tokens[expr_start:], local_types[local_index])
                    local_values[local_index] = self._eval(bound, EvalEnv(env_values()))
                elif kind == "sql":
                    sql_tokens = expand_trigger_sql(statement[1])
                    sql_ast = parse_statement(sql_tokens)
                    self.execute(sql_ast, [])
                elif kind == "select_into":
                    target_variable, select_tokens = statement[1], statement[2]
                    sql_tokens = expand_trigger_sql(select_tokens)
                    select_ast = parse_select(sql_tokens)
                    select_binder = Binder(self.catalog, [], self.context)
                    bound_select = select_binder.bind_select(select_ast)
                    if len(bound_select.output_columns) != 1:
                        raise SqlError(
                            sql_errors.CARDINALITY_VIOLATION,
                            "SELECT INTO requires exactly one result column",
                        )
                    self.planner.plan(bound_select)
                    selected_rows = self._execute_select(bound_select)
                    if len(selected_rows) > 1:
                        raise SqlError(
                            sql_errors.CARDINALITY_VIOLATION,
                            "SELECT INTO returned more than one row",
                        )
                    local_values[variable_positions[target_variable]] = (
                        selected_rows[0][0] if selected_rows else None
                    )
            return no_return

        if self.context is not None:
            self.context.trigger_depth = depth + 1
        try:
            result = execute_block(program)
        finally:
            if self.context is not None:
                self.context.trigger_depth = depth
        if result is not no_return:
            return result
        if new_row is None:
            return tuple(old_tuple) if old_row is not None else None
        return tuple(new_values)
