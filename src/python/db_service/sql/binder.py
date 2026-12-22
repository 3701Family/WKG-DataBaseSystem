"""Name resolution, type binding and query-shape validation."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from db_service.catalog.models import Catalog, TableDef
from db_service.common.errors import SqlError
from db_service.result.encoder import OutputColumn
from db_service.sql import sql_errors
from db_service.sql.coercion import (
    apply_type_constraints,
    infer_param_type,
    input_param,
    input_string,
)
from db_service.sql.lexer import tokenize
from db_service.sql.nodes import (
    Between,
    BinaryOp,
    Cast,
    ColumnRef,
    DefaultExpr,
    ExistsExpr,
    FuncCall,
    InList,
    InSubquery,
    IsBool,
    IsNull,
    Like,
    Literal,
    Param,
    SubqueryExpr,
    TypedLiteral,
    UnaryOp,
)
from db_service.sql.parser import parse_select, parse_expression
from db_service.security.privileges import PrivilegeChecker, principal_for_role
from db_service.sql.context import ExecutionContext
from db_service.sql.type_system import (
    BOOL_TYPE,
    BYTES_TYPE,
    DATE_TYPE,
    TIMESTAMP_NTZ_TYPE,
    TIMESTAMP_TYPE,
    SqlType,
    decimal_type,
    int_type,
    resolve_type_spec,
    sql_type_from_column,
    text_type,
)

_AGGREGATE_NAMES = {"count", "sum", "avg", "min", "max"}


def function_sql_type(type_name: str) -> SqlType:
    name = type_name.strip().lower()
    if name in ("bool", "boolean"):
        return BOOL_TYPE
    if name in ("int", "integer", "int4"):
        return int_type(32)
    if name in ("bigint", "int8"):
        return int_type(64)
    if name in ("smallint", "int2"):
        return int_type(16)
    if name.startswith(("numeric", "decimal")):
        parts = name.replace("numeric", "").replace("decimal", "").strip("() ")
        if "," in parts:
            p, s = parts.split(",", 1)
            return decimal_type(int(p), int(s))
        return decimal_type()
    if name in ("text", "varchar", "character varying") or name.startswith(("varchar(", "character varying(")):
        return text_type()
    if name == "date":
        return DATE_TYPE
    if name in ("timestamp with time zone", "timestamptz"):
        return TIMESTAMP_TYPE
    if name in ("timestamp without time zone", "timestamp", "timestamp_ntz"):
        return TIMESTAMP_NTZ_TYPE
    if name in ("bytea", "bytes"):
        return BYTES_TYPE
    raise SqlError(sql_errors.UNDEFINED_TYPE, f'type "{type_name}" does not exist')


# ---------------------------------------------------------------------------
# Bound expression nodes
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class BoundConst:
    value: Any
    type: SqlType


@dataclass(frozen=True)
class BoundColumnRef:
    depth: int
    index: int
    name: str
    type: SqlType


@dataclass(frozen=True)
class BoundUnary:
    op: str
    operand: Any
    type: SqlType


@dataclass(frozen=True)
class BoundBinary:
    op: str
    left: Any
    right: Any
    type: SqlType


@dataclass(frozen=True)
class BoundIsNull:
    expr: Any
    negated: bool
    type: SqlType = BOOL_TYPE


@dataclass(frozen=True)
class BoundIsBool:
    expr: Any
    value: bool | None
    negated: bool
    type: SqlType = BOOL_TYPE


@dataclass(frozen=True)
class BoundInList:
    expr: Any
    items: tuple[Any, ...]
    negated: bool
    type: SqlType = BOOL_TYPE


@dataclass(frozen=True)
class BoundInSubquery:
    expr: Any
    select: "BoundSelect"
    negated: bool
    type: SqlType = BOOL_TYPE


@dataclass(frozen=True)
class BoundBetween:
    expr: Any
    low: Any
    high: Any
    negated: bool
    type: SqlType = BOOL_TYPE


@dataclass(frozen=True)
class BoundLike:
    expr: Any
    pattern: Any
    negated: bool
    case_insensitive: bool
    escape: Any | None
    type: SqlType = BOOL_TYPE


@dataclass(frozen=True)
class BoundCast:
    inner: Any
    target: SqlType
    type: SqlType = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "type", self.target)


@dataclass(frozen=True)
class BoundCurrentDate:
    type: SqlType = DATE_TYPE


@dataclass(frozen=True)
class BoundCurrentUser:
    type: SqlType = field(default_factory=text_type)


@dataclass(frozen=True)
class BoundUserFunction:
    name: str
    arg_nodes: tuple[Any, ...]
    body: Any
    type: SqlType
    security: str = "INVOKER"
    owner: str | None = None


@dataclass(frozen=True)
class BoundSpecialFunc:
    name: str
    args: tuple[Any, ...]
    type: SqlType


@dataclass(frozen=True)
class BoundCurrentTimestamp:
    with_tz: bool
    type: SqlType = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "type", TIMESTAMP_TYPE if self.with_tz else TIMESTAMP_NTZ_TYPE
        )


@dataclass(frozen=True)
class BoundScalarSubquery:
    select: "BoundSelect"
    type: SqlType


@dataclass(frozen=True)
class BoundExists:
    select: "BoundSelect"
    type: SqlType = BOOL_TYPE


@dataclass(frozen=True)
class BoundAggregate:
    index: int
    func: str
    arg: Any | None
    distinct: bool
    star: bool
    type: SqlType


@dataclass
class AggregateSpec:
    func: str
    arg: Any | None
    distinct: bool
    star: bool
    result_type: SqlType


# ---------------------------------------------------------------------------
# FROM plans and bound SELECT
# ---------------------------------------------------------------------------
@dataclass
class ScanSource:
    table: TableDef
    alias: str
    scan_plan: Any | None = None


@dataclass
class SystemSource:
    name: str
    alias: str | None = None


@dataclass
class DerivedSource:
    plan: "BoundSelect"
    alias: str | None


@dataclass
class JoinPlan:
    left: Any
    right: Any
    kind: str
    condition: Any | None


@dataclass
class BoundProjection:
    expr: Any
    name: str
    type: SqlType


@dataclass
class BoundOrderKey:
    expr: Any
    descending: bool
    nulls_first: bool | None


@dataclass
class BoundSelect:
    source: Any | None
    width: int
    scope: "Scope"
    where: Any | None
    projections: list[BoundProjection]
    aggregates: list[AggregateSpec] = field(default_factory=list)
    group_by: list[Any] = field(default_factory=list)
    having: Any | None = None
    order_by: list[BoundOrderKey] = field(default_factory=list)
    distinct: bool = False
    limit: Any | None = None
    offset: Any | None = None
    grouped: bool = False
    output_columns: list[OutputColumn] = field(default_factory=list)
    for_update: bool = False
    output_types: list[SqlType] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Scope
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class ScopeColumn:
    qualifier: str | None
    name: str
    type: SqlType
    index: int
    source_table: str | None = None
    source_owner: str | None = None


@dataclass
class Scope:
    columns: list[ScopeColumn]
    parent: "Scope | None" = None

    def resolve(self, parts: tuple[str, ...]) -> tuple[int, int, SqlType, str]:
        if len(parts) == 1:
            name = parts[0]
            matches = [column for column in self.columns if column.name == name]
            if len(matches) == 1:
                column = matches[0]
                return 0, column.index, column.type, column.name
            if len(matches) > 1:
                raise SqlError(
                    sql_errors.AMBIGUOUS_COLUMN,
                    f'column reference "{name}" is ambiguous',
                )
            if self.parent is not None:
                depth, index, type_, resolved_name = self.parent.resolve(parts)
                return depth + 1, index, type_, resolved_name
            raise SqlError(
                sql_errors.UNDEFINED_COLUMN,
                f'column "{name}" does not exist',
            )
        if len(parts) == 2:
            qualifier, name = parts
            matches = [
                column
                for column in self.columns
                if column.qualifier == qualifier and column.name == name
            ]
            if len(matches) == 1:
                column = matches[0]
                return 0, column.index, column.type, column.name
            if len(matches) > 1:
                raise SqlError(
                    sql_errors.AMBIGUOUS_COLUMN,
                    f'column reference "{qualifier}.{name}" is ambiguous',
                )
            if self.parent is not None:
                try:
                    depth, index, type_, resolved_name = self.parent.resolve(parts)
                    return depth + 1, index, type_, resolved_name
                except SqlError as exc:
                    if exc.sqlstate != sql_errors.UNDEFINED_COLUMN:
                        raise
            raise SqlError(
                sql_errors.UNDEFINED_COLUMN,
                f'column {qualifier}.{name} does not exist',
            )
        raise SqlError(
            sql_errors.FEATURE_NOT_SUPPORTED,
            "schema-qualified column references are not supported in v1",
        )


def _is_untyped_ast(node: Any) -> bool:
    return isinstance(node, Param) or (
        isinstance(node, Literal) and node.kind in ("STRING", "NULL")
    )


def expr_key(expr: Any) -> Any:
    """A hashable structural key used for GROUP BY validation."""

    if isinstance(expr, BoundConst):
        return ("const", expr.value, expr.type)
    if isinstance(expr, BoundColumnRef):
        return ("col", expr.depth, expr.index, expr.type)
    if isinstance(expr, BoundUnary):
        return ("unary", expr.op, expr_key(expr.operand), expr.type)
    if isinstance(expr, BoundBinary):
        return ("binary", expr.op, expr_key(expr.left), expr_key(expr.right), expr.type)
    if isinstance(expr, BoundIsNull):
        return ("isnull", expr_key(expr.expr), expr.negated)
    if isinstance(expr, BoundIsBool):
        return ("isbool", expr_key(expr.expr), expr.value, expr.negated)
    if isinstance(expr, BoundInList):
        return (
            "inlist",
            expr_key(expr.expr),
            tuple(expr_key(item) for item in expr.items),
            expr.negated,
        )
    if isinstance(expr, BoundInSubquery):
        return ("insubquery", expr_key(expr.expr), id(expr.select), expr.negated)
    if isinstance(expr, BoundBetween):
        return (
            "between",
            expr_key(expr.expr),
            expr_key(expr.low),
            expr_key(expr.high),
            expr.negated,
        )
    if isinstance(expr, BoundLike):
        return (
            "like",
            expr_key(expr.expr),
            expr_key(expr.pattern),
            expr.negated,
            expr.case_insensitive,
            expr_key(expr.escape) if expr.escape is not None else None,
        )
    if isinstance(expr, BoundCast):
        return ("cast", expr_key(expr.inner), expr.target)
    if isinstance(expr, BoundCurrentDate):
        return ("current_date",)
    if isinstance(expr, BoundCurrentTimestamp):
        return ("current_timestamp", expr.with_tz)
    if isinstance(expr, BoundScalarSubquery):
        return ("subquery", id(expr.select), expr.type)
    if isinstance(expr, BoundExists):
        return ("exists", id(expr.select))
    if isinstance(expr, BoundAggregate):
        return ("agg", expr.index, expr.type)
    return ("unknown", id(expr))


def contains_aggregate(expr: Any) -> bool:
    if isinstance(expr, BoundAggregate):
        return True
    if isinstance(expr, BoundUnary):
        return contains_aggregate(expr.operand)
    if isinstance(expr, BoundBinary):
        return contains_aggregate(expr.left) or contains_aggregate(expr.right)
    if isinstance(expr, (BoundIsNull, BoundIsBool, BoundCast)):
        return contains_aggregate(getattr(expr, "expr", None) or expr.inner)
    if isinstance(expr, BoundInList):
        return contains_aggregate(expr.expr) or any(
            contains_aggregate(item) for item in expr.items
        )
    if isinstance(expr, BoundBetween):
        return (
            contains_aggregate(expr.expr)
            or contains_aggregate(expr.low)
            or contains_aggregate(expr.high)
        )
    if isinstance(expr, BoundLike):
        return (
            contains_aggregate(expr.expr)
            or contains_aggregate(expr.pattern)
            or (expr.escape is not None and contains_aggregate(expr.escape))
        )
    return False


# ---------------------------------------------------------------------------
# Binder
# ---------------------------------------------------------------------------
class Binder:
    def __init__(
        self,
        catalog: Catalog,
        params: list[Any] | None = None,
        context: ExecutionContext | None = None,
    ) -> None:
        self.catalog = catalog
        self.params = list(params or [])
        self.context = context
        self.privileges = PrivilegeChecker(catalog)
        self.cte_scopes: list[dict[str, Any]] = []
        self._binding_functions: set[str] = set()

    def _search_path(self) -> tuple[str, ...]:
        if self.context is None:
            return ("public",)
        return tuple(self.context.search_path)

    def resolve_relation(self, name: str) -> str | None:
        return self.catalog.resolve_relation(name, self._search_path())

    def require_privilege(
        self,
        privilege: str,
        object_type: str,
        name: str,
        owner: str | None = None,
    ) -> None:
        if self.context is None:
            return
        if not self.privileges.has_privilege(
            self.context.principal,
            privilege,
            object_type,
            name,
            owner=owner,
        ):
            raise SqlError(
                sql_errors.INSUFFICIENT_PRIVILEGE,
                f'permission denied for {object_type} "{name}"',
            )

    # -- select --------------------------------------------------------
    def bind_select(
        self,
        stmt: Any,
        *,
        outer_scope: Scope | None = None,
        view_stack: tuple[str, ...] = (),
    ) -> BoundSelect:
        ctes = getattr(stmt, "ctes", None)
        if ctes:
            self.cte_scopes.append({})
            try:
                for name, column_names, query in ctes:
                    plan = self.bind_select(query, outer_scope=None, view_stack=view_stack)
                    if column_names is not None:
                        if len(column_names) != len(plan.output_columns):
                            raise SqlError(
                                sql_errors.SYNTAX_ERROR,
                                f'CTE "{name}" column list has the wrong length',
                            )
                        plan.output_columns = [
                            OutputColumn(column_names[i], out.type_code, out.type_name)
                            for i, out in enumerate(plan.output_columns)
                        ]
                    self.cte_scopes[-1][name] = plan
                builder = _SelectBuilder(self, outer_scope, view_stack)
                return builder.build(stmt)
            finally:
                self.cte_scopes.pop()
        builder = _SelectBuilder(self, outer_scope, view_stack)
        return builder.build(stmt)

    def cte_plan(self, name: str):
        for scope in reversed(self.cte_scopes):
            if name in scope:
                return scope[name]
        return None

    def expand_view(self, name: str, view_stack: tuple[str, ...]) -> BoundSelect:
        if name in view_stack:
            raise SqlError(
                sql_errors.INVALID_RECURSION,
                f'view "{name}" recurses within its own definition',
            )
        view = self.catalog.views.get(name)
        if view is None:
            raise SqlError(sql_errors.UNDEFINED_TABLE, f'view "{name}" does not exist')
        previous_principal = self.context.principal if self.context is not None else None
        if self.context is not None:
            owner_principal = principal_for_role(self.catalog, view.owner)
            if owner_principal is not None:
                self.context.principal = owner_principal
        try:
            try:
                parsed = parse_select(tokenize(view.definition_sql))
            except SqlError:
                raise
            return self.bind_select(
                parsed, outer_scope=None, view_stack=view_stack + (name,)
            )
        finally:
            if self.context is not None:
                self.context.principal = previous_principal

    # -- expressions ---------------------------------------------------
    def bind_expression(
        self,
        ast: Any,
        *,
        scope: Scope | None = None,
        expected: SqlType | None = None,
        allow_aggregate: bool = False,
        allow_columns: bool = True,
    ) -> Any:
        if scope is None:
            scope = Scope([])
        return self._bind_expr(
            ast,
            scope,
            expected=expected,
            allow_aggregate=allow_aggregate,
            select_ctx=None,
            view_stack=(),
            allow_columns=allow_columns,
        )

    def _bind_expr(
        self,
        ast: Any,
        scope: Scope,
        *,
        expected: SqlType | None,
        allow_aggregate: bool,
        select_ctx: "_SelectBuilder | None",
        view_stack: tuple[str, ...],
        allow_columns: bool = True,
    ) -> Any:
        if ast is None:
            raise SqlError(sql_errors.SYNTAX_ERROR, "missing expression")
        if isinstance(ast, Literal):
            return self._bind_literal(ast, expected)
        if isinstance(ast, Param):
            if ast.number <= 0:
                raise SqlError(
                    sql_errors.UNDEFINED_PARAMETER,
                    f"there is no parameter ${ast.number}",
                )
            if ast.number > len(self.params):
                raise SqlError(
                    sql_errors.PROTOCOL_VIOLATION,
                    f"there is no parameter ${ast.number} in the supplied parameters",
                )
            target = expected if expected is not None else infer_param_type(
                self.params[ast.number - 1]
            )
            value = input_param(self.params[ast.number - 1], target)
            return BoundConst(value, target)
        if isinstance(ast, FuncCall):
            name = ast.name.lower()
            if name in ("current_timestamp", "localtimestamp", "now"):
                self._require_no_args(ast)
                if name == "now":
                    with_tz = True
                elif name == "localtimestamp":
                    with_tz = False
                else:
                    with_tz = True
                    if expected is not None:
                        if expected.code == "TIMESTAMP_NTZ":
                            with_tz = False
                        elif expected.code == "TIMESTAMP":
                            with_tz = True
                        else:
                            raise self._expected_error(TIMESTAMP_TYPE, expected)
                return self._apply_expected(
                    BoundCurrentTimestamp(with_tz), expected
                )
            if name == "current_date":
                self._require_no_args(ast)
                return self._apply_expected(BoundCurrentDate(), expected)
            if name == "current_user":
                self._require_no_args(ast)
                return self._apply_expected(BoundCurrentUser(), expected)
            if name == "coalesce":
                if ast.star or ast.distinct or not ast.args:
                    raise SqlError(sql_errors.UNDEFINED_FUNCTION, "coalesce requires at least one argument")
                first = self._bind_expr(
                    ast.args[0], scope, allow_aggregate=allow_aggregate,
                    select_ctx=select_ctx, view_stack=view_stack,
                    expected=expected, allow_columns=allow_columns,
                )
                result_type = expected if expected is not None else first.type
                args = [first]
                for item in ast.args[1:]:
                    args.append(self._bind_expr(
                        item, scope, allow_aggregate=allow_aggregate,
                        select_ctx=select_ctx, view_stack=view_stack,
                        expected=result_type, allow_columns=allow_columns,
                    ))
                return BoundSpecialFunc("coalesce", tuple(args), result_type)
            if name == "nullif":
                if ast.star or ast.distinct or len(ast.args) != 2:
                    raise SqlError(sql_errors.UNDEFINED_FUNCTION, "nullif requires two arguments")
                first = self._bind_expr(
                    ast.args[0], scope, allow_aggregate=allow_aggregate,
                    select_ctx=select_ctx, view_stack=view_stack,
                    expected=expected, allow_columns=allow_columns,
                )
                target_type = expected if expected is not None else first.type
                second = self._bind_expr(
                    ast.args[1], scope, allow_aggregate=allow_aggregate,
                    select_ctx=select_ctx, view_stack=view_stack,
                    expected=target_type, allow_columns=allow_columns,
                )
                return BoundSpecialFunc("nullif", (first, second), target_type)
            if name in ("length", "char_length"):
                if ast.star or ast.distinct or len(ast.args) != 1:
                    raise SqlError(sql_errors.UNDEFINED_FUNCTION, f"function {name} takes one argument")
                arg = self._bind_expr(
                    ast.args[0], scope, allow_aggregate=allow_aggregate,
                    select_ctx=select_ctx, view_stack=view_stack,
                    expected=text_type(), allow_columns=allow_columns,
                )
                return BoundSpecialFunc("length", (arg,), int_type(64))
            if name in ("lower", "upper", "trim", "ltrim", "rtrim"):
                if ast.star or ast.distinct or len(ast.args) != 1:
                    raise SqlError(sql_errors.UNDEFINED_FUNCTION, f"function {name} takes one argument")
                arg = self._bind_expr(
                    ast.args[0], scope, allow_aggregate=allow_aggregate,
                    select_ctx=select_ctx, view_stack=view_stack,
                    expected=text_type(), allow_columns=allow_columns,
                )
                return BoundSpecialFunc(name, (arg,), text_type())
            if name == "concat":
                args = tuple(
                    self._bind_expr(
                        item, scope, allow_aggregate=allow_aggregate,
                        select_ctx=select_ctx, view_stack=view_stack,
                        expected=text_type(), allow_columns=allow_columns,
                    )
                    for item in ast.args
                )
                return BoundSpecialFunc("concat", args, text_type())
            if name == "replace":
                if ast.star or ast.distinct or len(ast.args) != 3:
                    raise SqlError(sql_errors.UNDEFINED_FUNCTION, "replace takes three text arguments")
                args = tuple(
                    self._bind_expr(
                        item, scope, allow_aggregate=allow_aggregate,
                        select_ctx=select_ctx, view_stack=view_stack,
                        expected=text_type(), allow_columns=allow_columns,
                    )
                    for item in ast.args
                )
                return BoundSpecialFunc("replace", args, text_type())
            if name == "substring":
                if ast.star or ast.distinct or len(ast.args) not in (2, 3):
                    raise SqlError(sql_errors.UNDEFINED_FUNCTION, "substring takes two or three arguments")
                first = self._bind_expr(
                    ast.args[0], scope, allow_aggregate=allow_aggregate,
                    select_ctx=select_ctx, view_stack=view_stack,
                    expected=text_type(), allow_columns=allow_columns,
                )
                rest = tuple(
                    self._bind_expr(
                        item, scope, allow_aggregate=allow_aggregate,
                        select_ctx=select_ctx, view_stack=view_stack,
                        expected=int_type(32), allow_columns=allow_columns,
                    )
                    for item in ast.args[1:]
                )
                return BoundSpecialFunc("substring", (first,) + rest, text_type())
            if name in ("abs", "ceil", "ceiling", "floor", "round", "trunc", "mod", "power"):
                if ast.star or ast.distinct or not ast.args:
                    raise SqlError(sql_errors.UNDEFINED_FUNCTION, f"invalid arguments for {name}")
                args = tuple(
                    self._bind_expr(
                        item, scope, allow_aggregate=allow_aggregate,
                        select_ctx=select_ctx, view_stack=view_stack,
                        expected=None, allow_columns=allow_columns,
                    )
                    for item in ast.args
                )
                if any(arg.type.code not in ("INT", "DECIMAL") for arg in args):
                    raise SqlError(sql_errors.DATATYPE_MISMATCH, f"numeric arguments required for {name}")
                result_type = args[0].type if len(args) == 1 else decimal_type()
                if name in ("ceil", "ceiling", "floor", "round", "trunc", "mod", "power"):
                    result_type = args[0].type if name in ("ceil", "ceiling", "floor") else decimal_type()
                return BoundSpecialFunc(name, args, result_type)
            if name in ("nextval", "currval"):
                if ast.star or len(ast.args) != 1 or ast.distinct:
                    raise SqlError(
                        sql_errors.UNDEFINED_FUNCTION,
                        f"function {name} takes one text argument",
                    )
                arg = self._bind_expr(
                    ast.args[0], scope, allow_aggregate=allow_aggregate,
                    select_ctx=select_ctx, view_stack=view_stack,
                    expected=text_type(), allow_columns=allow_columns,
                )
                return BoundSpecialFunc(name, (arg,), int_type(64))
            if name in ("encrypt", "decrypt"):
                if ast.star or len(ast.args) != 2 or ast.distinct:
                    raise SqlError(
                        sql_errors.UNDEFINED_FUNCTION,
                        f"function {name} takes two arguments",
                    )
                key_arg = self._bind_expr(
                    ast.args[0], scope, allow_aggregate=allow_aggregate,
                    select_ctx=select_ctx, view_stack=view_stack,
                    expected=text_type(), allow_columns=allow_columns,
                )
                second_type = text_type() if name == "encrypt" else BYTES_TYPE
                value_arg = self._bind_expr(
                    ast.args[1], scope, allow_aggregate=allow_aggregate,
                    select_ctx=select_ctx, view_stack=view_stack,
                    expected=second_type, allow_columns=allow_columns,
                )
                result_type = BYTES_TYPE if name == "encrypt" else text_type()
                return BoundSpecialFunc(name, (key_arg, value_arg), result_type)
            candidates = []
            if name in self.catalog.functions:
                candidates.append(self.catalog.functions[name])
            candidates.extend(
                fn for fn in self.catalog.function_overloads if fn.name == name
            )
            if candidates:
                if ast.star or ast.distinct:
                    raise SqlError(sql_errors.UNDEFINED_FUNCTION, "unsupported function call form")
                if name in self._binding_functions:
                    raise SqlError(sql_errors.INVALID_RECURSION, f'function "{name}" recursively calls itself')
                last_error = None
                for fn in candidates:
                    try:
                        return self._bind_user_function(
                            fn, ast, scope, allow_aggregate=allow_aggregate,
                            select_ctx=select_ctx, view_stack=view_stack,
                            allow_columns=allow_columns,
                        )
                    except SqlError as exc:
                        last_error = exc
                        continue
                if last_error is not None and last_error.sqlstate == sql_errors.INSUFFICIENT_PRIVILEGE:
                    raise last_error
                raise SqlError(
                    sql_errors.UNDEFINED_FUNCTION,
                    f'function "{name}" does not exist with matching argument types',
                )
            if name in _AGGREGATE_NAMES:
                return self._bind_aggregate(
                    ast,
                    scope,
                    allow_aggregate=allow_aggregate,
                    select_ctx=select_ctx,
                    view_stack=view_stack,
                    expected=expected,
                )
            raise SqlError(
                sql_errors.UNDEFINED_FUNCTION,
                f"function {name} is not supported in v1",
            )
        node = self._bind_expr_natural(
            ast,
            scope,
            allow_aggregate=allow_aggregate,
            select_ctx=select_ctx,
            view_stack=view_stack,
            expected=expected,
            allow_columns=allow_columns,
        )
        return self._apply_expected(node, expected)

    def _bind_user_function(
        self, fn, ast: FuncCall, scope: Scope, *,
        allow_aggregate: bool, select_ctx: Any, view_stack: tuple[str, ...],
        allow_columns: bool,
    ) -> BoundUserFunction:
        name = fn.name
        if fn.language.lower() != "sql" or fn.return_type.lower() == "trigger":
            raise SqlError(
                sql_errors.UNDEFINED_FUNCTION,
                f"function {name} is not a callable SQL scalar function",
            )
        if self.context is not None and not self.privileges.has_privilege(
            self.context.principal, "EXECUTE", "function", fn.name, owner=fn.owner
        ):
            raise SqlError(
                sql_errors.INSUFFICIENT_PRIVILEGE,
                f'permission denied for function "{fn.name}"',
            )
        if len(ast.args) > len(fn.args):
            raise SqlError(sql_errors.UNDEFINED_FUNCTION, f"too many arguments for function {name}")
        arg_nodes = []
        arg_columns = []
        for index, (arg_name, arg_type_name, default_sql) in enumerate(fn.args):
            arg_type = function_sql_type(arg_type_name)
            arg_columns.append(ScopeColumn(None, arg_name, arg_type, index))
            if index < len(ast.args):
                arg_nodes.append(self._bind_expr(
                    ast.args[index], scope, expected=arg_type,
                    allow_aggregate=False, select_ctx=select_ctx,
                    view_stack=view_stack, allow_columns=allow_columns,
                ))
            elif default_sql is not None:
                arg_nodes.append(self._bind_expr(
                    parse_expression(tokenize(default_sql)), Scope([]),
                    expected=arg_type, allow_aggregate=False,
                    select_ctx=None, view_stack=view_stack, allow_columns=False,
                ))
            else:
                raise SqlError(
                    sql_errors.UNDEFINED_FUNCTION,
                    f'function {name} requires more arguments',
                )
        arg_scope = Scope(arg_columns)
        return_type = function_sql_type(fn.return_type)
        body_text = fn.body.strip()
        if body_text.lower().startswith("select"):
            parsed_body = parse_select(tokenize(body_text))
            if (
                len(parsed_body.items) != 1
                or parsed_body.items[0].is_star
                or parsed_body.from_items
                or parsed_body.where is not None
                or parsed_body.group_by
                or parsed_body.having is not None
                or parsed_body.order_by
                or parsed_body.distinct
            ):
                raise SqlError(
                    sql_errors.FEATURE_NOT_SUPPORTED,
                    "SQL function body must be a single scalar SELECT expression",
                )
            body_ast = parsed_body.items[0].expr
        else:
            body_ast = parse_expression(tokenize(body_text))
        self._binding_functions.add(name)
        try:
            body_node = self._bind_expr(
                body_ast, arg_scope, expected=return_type,
                allow_aggregate=False, select_ctx=None,
                view_stack=view_stack, allow_columns=True,
            )
        finally:
            self._binding_functions.remove(name)
        return BoundUserFunction(
            name, tuple(arg_nodes), body_node, return_type,
            fn.security.upper(), fn.owner,
        )

    def _require_no_args(self, ast: FuncCall) -> None:
        if ast.args or ast.star or ast.distinct:
            raise SqlError(
                sql_errors.SYNTAX_ERROR,
                f"function {ast.name.lower()} takes no arguments",
            )

    def _bind_literal(self, ast: Literal, expected: SqlType | None) -> BoundConst:
        if ast.kind == "NULL":
            target = expected or text_type()
            return BoundConst(None, target)
        if ast.kind == "STRING":
            target = expected or text_type()
            return BoundConst(input_string(str(ast.value), target), target)
        if ast.kind == "BOOL":
            natural_type = BOOL_TYPE
            value: Any = bool(ast.value)
        elif ast.kind == "INT":
            text = str(ast.value)
            try:
                value = int(text, 10)
            except ValueError as exc:  # pragma: no cover - lexer guarantees digits
                raise SqlError(
                    sql_errors.INVALID_TEXT_REPRESENTATION,
                    f'invalid integer literal "{text}"',
                ) from exc
            if -(2**63) <= value <= 2**63 - 1:
                bits = 32 if -(2**31) <= value <= 2**31 - 1 else 64
                natural_type = int_type(bits)
            else:
                value = Decimal(text)
                natural_type = decimal_type()
        elif ast.kind == "DECIMAL":
            from db_service.sql.type_system import decimal_from_text

            value = decimal_from_text(str(ast.value))
            natural_type = decimal_type()
        else:  # pragma: no cover - parser only emits known kinds
            raise SqlError(sql_errors.SYNTAX_ERROR, "unknown literal kind")

        if expected is None:
            if natural_type.code == "INT":
                value = apply_type_constraints(value, natural_type)
            return BoundConst(value, natural_type)
        if natural_type.code == expected.code:
            return BoundConst(apply_type_constraints(value, expected), expected)
        if natural_type.code == "INT" and expected.code == "DECIMAL":
            return BoundConst(
                apply_type_constraints(Decimal(value), expected), expected
            )
        raise self._expected_error(natural_type, expected)

    def _expected_error(self, actual: SqlType, expected: SqlType) -> SqlError:
        return SqlError(
            sql_errors.DATATYPE_MISMATCH,
            f"expression of type {actual.type_name} does not match expected type "
            f"{expected.type_name}",
        )

    def _apply_expected(self, node: Any, expected: SqlType | None) -> Any:
        if expected is None:
            return node
        actual: SqlType = node.type
        if actual.code == expected.code:
            return BoundCast(node, expected)
        if actual.code == "INT" and expected.code == "DECIMAL":
            return BoundCast(node, expected)
        raise self._expected_error(actual, expected)

    def _bind_expr_natural(
        self,
        ast: Any,
        scope: Scope,
        *,
        allow_aggregate: bool,
        select_ctx: "_SelectBuilder | None",
        view_stack: tuple[str, ...],
        expected: SqlType | None = None,
        allow_columns: bool = True,
    ) -> Any:
        if isinstance(ast, TypedLiteral):
            target = resolve_type_spec(ast.type_spec)
            return BoundConst(input_string(ast.value, target), target)
        if isinstance(ast, ColumnRef):
            if not allow_columns:
                raise SqlError(
                    sql_errors.UNDEFINED_COLUMN,
                    f'column "{ast.parts[-1]}" does not exist',
                )
            depth, index, type_, name = scope.resolve(ast.parts)
            if self.context is not None:
                permission_scope = scope
                for _ in range(depth):
                    if permission_scope.parent is None:
                        break
                    permission_scope = permission_scope.parent
                source = next(
                    (
                        column
                        for column in permission_scope.columns
                        if column.index == index and column.name == name
                    ),
                    None,
                )
                if source is not None and source.source_table is not None:
                    if not self.privileges.has_column_privilege(
                        self.context.principal,
                        "SELECT",
                        "table",
                        source.source_table,
                        source.name,
                        owner=source.source_owner,
                    ):
                        raise SqlError(
                            sql_errors.INSUFFICIENT_PRIVILEGE,
                            f'permission denied for column "{source.name}"',
                        )
            return BoundColumnRef(depth, index, name, type_)
        if isinstance(ast, UnaryOp):
            if ast.op == "NOT":
                operand = self._bind_expr(
                    ast.operand,
                    scope,
                    expected=BOOL_TYPE,
                    allow_aggregate=allow_aggregate,
                    select_ctx=select_ctx,
                    view_stack=view_stack,
                    allow_columns=allow_columns,
                )
                return BoundUnary("NOT", operand, BOOL_TYPE)
            if ast.op in ("+", "-"):
                operand = self._bind_expr(
                    ast.operand,
                    scope,
                    expected=expected if expected and expected.is_numeric else None,
                    allow_aggregate=allow_aggregate,
                    select_ctx=select_ctx,
                    view_stack=view_stack,
                    allow_columns=allow_columns,
                )
                if operand.type.code not in ("INT", "DECIMAL"):
                    raise SqlError(
                        sql_errors.UNDEFINED_FUNCTION,
                        f"operator {ast.op} does not exist for type {operand.type.type_name}",
                    )
                return BoundUnary(ast.op, operand, operand.type)
            raise SqlError(
                sql_errors.SYNTAX_ERROR, f"unsupported unary operator {ast.op}"
            )
        if isinstance(ast, BinaryOp):
            return self._bind_binary(
                ast,
                scope,
                allow_aggregate=allow_aggregate,
                select_ctx=select_ctx,
                view_stack=view_stack,
                allow_columns=allow_columns,
            )
        if isinstance(ast, IsNull):
            expr = self._bind_expr(
                ast.expr,
                scope,
                expected=None,
                allow_aggregate=allow_aggregate,
                select_ctx=select_ctx,
                view_stack=view_stack,
                allow_columns=allow_columns,
            )
            return BoundIsNull(expr, ast.negated)
        if isinstance(ast, IsBool):
            expr = self._bind_expr(
                ast.expr,
                scope,
                expected=BOOL_TYPE,
                allow_aggregate=allow_aggregate,
                select_ctx=select_ctx,
                view_stack=view_stack,
                allow_columns=allow_columns,
            )
            return BoundIsBool(expr, ast.value, ast.negated)
        if isinstance(ast, InList):
            return self._bind_in_list(
                ast,
                scope,
                allow_aggregate=allow_aggregate,
                select_ctx=select_ctx,
                view_stack=view_stack,
                allow_columns=allow_columns,
            )
        if isinstance(ast, InSubquery):
            left = self._bind_expr(
                ast.expr,
                scope,
                expected=None,
                allow_aggregate=allow_aggregate,
                select_ctx=select_ctx,
                view_stack=view_stack,
                allow_columns=allow_columns,
            )
            sub = self.bind_select(
                ast.select, outer_scope=scope, view_stack=view_stack
            )
            if len(sub.output_types) != 1:
                raise SqlError(
                    sql_errors.SYNTAX_ERROR,
                    "subquery must return only one column",
                )
            left, _ = self._reconcile_comparable(
                left, BoundConst(None, sub.output_types[0])
            )
            return BoundInSubquery(left, sub, ast.negated)
        if isinstance(ast, Between):
            return self._bind_between(
                ast,
                scope,
                allow_aggregate=allow_aggregate,
                select_ctx=select_ctx,
                view_stack=view_stack,
                allow_columns=allow_columns,
            )
        if isinstance(ast, Like):
            left = self._bind_expr(
                ast.expr,
                scope,
                expected=text_type(),
                allow_aggregate=allow_aggregate,
                select_ctx=select_ctx,
                view_stack=view_stack,
                allow_columns=allow_columns,
            )
            pattern = self._bind_expr(
                ast.pattern,
                scope,
                expected=text_type(),
                allow_aggregate=allow_aggregate,
                select_ctx=select_ctx,
                view_stack=view_stack,
                allow_columns=allow_columns,
            )
            escape = None
            if ast.escape is not None:
                escape = self._bind_expr(
                    ast.escape,
                    scope,
                    expected=text_type(),
                    allow_aggregate=allow_aggregate,
                    select_ctx=select_ctx,
                    view_stack=view_stack,
                    allow_columns=allow_columns,
                )
            return BoundLike(
                left, pattern, ast.negated, ast.case_insensitive, escape
            )
        if isinstance(ast, Cast):
            target = resolve_type_spec(ast.type_spec)
            if isinstance(ast.expr, (Literal, Param)):
                return self._bind_expr(
                    ast.expr,
                    scope,
                    expected=target,
                    allow_aggregate=allow_aggregate,
                    select_ctx=select_ctx,
                    view_stack=view_stack,
                    allow_columns=allow_columns,
                )
            inner = self._bind_expr(
                ast.expr,
                scope,
                expected=None,
                allow_aggregate=allow_aggregate,
                select_ctx=select_ctx,
                view_stack=view_stack,
                allow_columns=allow_columns,
            )
            return BoundCast(inner, target)
        if isinstance(ast, SubqueryExpr):
            sub = self.bind_select(
                ast.select, outer_scope=scope, view_stack=view_stack
            )
            if len(sub.output_types) != 1:
                raise SqlError(
                    sql_errors.SYNTAX_ERROR,
                    "subquery must return only one column",
                )
            return BoundScalarSubquery(sub, sub.output_types[0])
        if isinstance(ast, ExistsExpr):
            sub = self.bind_select(
                ast.select, outer_scope=scope, view_stack=view_stack
            )
            return BoundExists(sub)
        if isinstance(ast, DefaultExpr):
            raise SqlError(
                sql_errors.SYNTAX_ERROR, "DEFAULT is not allowed in this context"
            )
        raise SqlError(sql_errors.SYNTAX_ERROR, "unsupported expression")

    def _bind_aggregate(
        self,
        ast: FuncCall,
        scope: Scope,
        *,
        allow_aggregate: bool,
        select_ctx: "_SelectBuilder | None",
        view_stack: tuple[str, ...],
        expected: SqlType | None,
    ) -> Any:
        name = ast.name.lower()
        if not allow_aggregate or select_ctx is None:
            raise SqlError(
                sql_errors.GROUPING_ERROR,
                f"aggregate functions are not allowed in this context",
            )
        if ast.star:
            if name != "count" or ast.args:
                raise SqlError(
                    sql_errors.SYNTAX_ERROR,
                    f"{name}(*) is not a valid aggregate call",
                )
            if ast.distinct:
                raise SqlError(
                    sql_errors.SYNTAX_ERROR,
                    "COUNT(DISTINCT *) is not supported",
                )
            arg = None
            result_type = int_type(64)
        else:
            if len(ast.args) != 1:
                raise SqlError(
                    sql_errors.UNDEFINED_FUNCTION,
                    f"aggregate {name} requires exactly one argument",
                )
            arg = self._bind_expr(
                ast.args[0],
                scope,
                expected=None,
                allow_aggregate=False,
                select_ctx=select_ctx,
                view_stack=view_stack,
            )
            arg_type: SqlType = arg.type
            if name == "count":
                result_type = int_type(64)
            elif name in ("sum", "avg"):
                if arg_type.code not in ("INT", "DECIMAL"):
                    raise SqlError(
                        sql_errors.UNDEFINED_FUNCTION,
                        f"function {name}({arg_type.type_name}) does not exist",
                    )
                if name == "avg":
                    result_type = decimal_type()
                elif arg_type.code == "INT" and arg_type.int_bits != 64:
                    result_type = int_type(64)
                else:
                    result_type = decimal_type()
            else:  # min / max
                if name == "min":
                    result_type = arg_type
                else:
                    result_type = arg_type
        index = len(select_ctx.aggregates)
        select_ctx.aggregates.append(
            AggregateSpec(
                func=name,
                arg=arg,
                distinct=bool(ast.distinct),
                star=bool(ast.star),
                result_type=result_type,
            )
        )
        return self._apply_expected(
            BoundAggregate(
                index=index,
                func=name,
                arg=arg,
                distinct=bool(ast.distinct),
                star=bool(ast.star),
                type=result_type,
            ),
            expected,
        )

    def _bind_binary(
        self,
        ast: BinaryOp,
        scope: Scope,
        *,
        allow_aggregate: bool,
        select_ctx: "_SelectBuilder | None",
        view_stack: tuple[str, ...],
        allow_columns: bool,
    ) -> Any:
        op = ast.op
        if op in ("AND", "OR"):
            left = self._bind_expr(
                ast.left,
                scope,
                expected=BOOL_TYPE,
                allow_aggregate=allow_aggregate,
                select_ctx=select_ctx,
                view_stack=view_stack,
                allow_columns=allow_columns,
            )
            right = self._bind_expr(
                ast.right,
                scope,
                expected=BOOL_TYPE,
                allow_aggregate=allow_aggregate,
                select_ctx=select_ctx,
                view_stack=view_stack,
                allow_columns=allow_columns,
            )
            return BoundBinary(op, left, right, BOOL_TYPE)
        if op in ("=", "<>", "!=", "<", "<=", ">", ">="):
            left, right = self._bind_comparable(
                ast.left,
                ast.right,
                scope,
                allow_aggregate=allow_aggregate,
                select_ctx=select_ctx,
                view_stack=view_stack,
            )
            return BoundBinary(op, left, right, BOOL_TYPE)
        if op in ("+", "-", "*", "/", "%"):
            left, right = self._bind_arithmetic_pair(
                ast.left,
                ast.right,
                scope,
                allow_aggregate=allow_aggregate,
                select_ctx=select_ctx,
                view_stack=view_stack,
            )
            left_type, right_type = left.type, right.type
            if left_type.code not in ("INT", "DECIMAL") or right_type.code not in (
                "INT",
                "DECIMAL",
            ):
                raise SqlError(
                    sql_errors.UNDEFINED_FUNCTION,
                    f"operator {op} does not exist for types "
                    f"{left_type.type_name} and {right_type.type_name}",
                )
            if left_type.code == "DECIMAL" or right_type.code == "DECIMAL":
                result = decimal_type()
                left = self._to_decimal(left, result)
                right = self._to_decimal(right, result)
                return BoundBinary(op, left, right, result)
            bits = max(left_type.int_bits or 32, right_type.int_bits or 32)
            result = int_type(bits)
            return BoundBinary(op, left, right, result)
        if op == "||":
            left, right = self._bind_two(
                ast.left,
                ast.right,
                scope,
                allow_aggregate=allow_aggregate,
                select_ctx=select_ctx,
                view_stack=view_stack,
            )
            has_text = left.type.code == "TEXT" or right.type.code == "TEXT"
            if not has_text:
                raise SqlError(
                    sql_errors.UNDEFINED_FUNCTION,
                    f"operator || does not exist for types "
                    f"{left.type.type_name} and {right.type.type_name}",
                )
            text = text_type()
            if left.type.code != "TEXT":
                left = BoundCast(left, text)
            if right.type.code != "TEXT":
                right = BoundCast(right, text)
            return BoundBinary("||", left, right, text)
        raise SqlError(sql_errors.SYNTAX_ERROR, f"unsupported binary operator {op}")

    def _to_decimal(self, node: Any, target: SqlType) -> Any:
        if node.type.code == "DECIMAL":
            return node
        return BoundCast(node, target)

    def _bind_two(
        self,
        left_ast: Any,
        right_ast: Any,
        scope: Scope,
        *,
        allow_aggregate: bool,
        select_ctx: "_SelectBuilder | None",
        view_stack: tuple[str, ...],
    ) -> tuple[Any, Any]:
        if _is_untyped_ast(left_ast) and not _is_untyped_ast(right_ast):
            right = self._bind_expr(
                right_ast,
                scope,
                expected=None,
                allow_aggregate=allow_aggregate,
                select_ctx=select_ctx,
                view_stack=view_stack,
            )
            left = self._bind_expr(
                left_ast,
                scope,
                expected=right.type,
                allow_aggregate=allow_aggregate,
                select_ctx=select_ctx,
                view_stack=view_stack,
            )
        elif _is_untyped_ast(right_ast) and not _is_untyped_ast(left_ast):
            left = self._bind_expr(
                left_ast,
                scope,
                expected=None,
                allow_aggregate=allow_aggregate,
                select_ctx=select_ctx,
                view_stack=view_stack,
            )
            right = self._bind_expr(
                right_ast,
                scope,
                expected=left.type,
                allow_aggregate=allow_aggregate,
                select_ctx=select_ctx,
                view_stack=view_stack,
            )
        else:
            left = self._bind_expr(
                left_ast,
                scope,
                expected=None,
                allow_aggregate=allow_aggregate,
                select_ctx=select_ctx,
                view_stack=view_stack,
            )
            right = self._bind_expr(
                right_ast,
                scope,
                expected=None,
                allow_aggregate=allow_aggregate,
                select_ctx=select_ctx,
                view_stack=view_stack,
            )
        return left, right

    def _bind_arithmetic_pair(self, left_ast, right_ast, scope, **kwargs):
        return self._bind_two(left_ast, right_ast, scope, **kwargs)

    def _bind_comparable(self, left_ast, right_ast, scope, **kwargs):
        left, right = self._bind_two(left_ast, right_ast, scope, **kwargs)
        return self._reconcile_comparable(left, right)

    def _reconcile_comparable(self, left: Any, right: Any) -> tuple[Any, Any]:
        lt, rt = left.type, right.type
        if lt.code == rt.code:
            if lt.code == "INT":
                return left, right
            if lt.code == "TEXT":
                # Comparisons use text semantics regardless of VARCHAR length.
                return left, right
            return left, right
        if lt.code in ("INT", "DECIMAL") and rt.code in ("INT", "DECIMAL"):
            decimal = decimal_type()
            if lt.code == "INT":
                left = BoundCast(left, decimal)
            if rt.code == "INT":
                right = BoundCast(right, decimal)
            return left, right
        raise SqlError(
            sql_errors.UNDEFINED_FUNCTION,
            f"operator does not exist for types {lt.type_name} and {rt.type_name}",
        )

    def _bind_in_list(self, ast: InList, scope, **kwargs):
        left = self._bind_expr(
            ast.expr,
            scope,
            expected=None,
            allow_aggregate=kwargs["allow_aggregate"],
            select_ctx=kwargs["select_ctx"],
            view_stack=kwargs["view_stack"],
            allow_columns=kwargs["allow_columns"],
        )
        items: list[Any] = []
        for item_ast in ast.items:
            item = self._bind_expr(
                item_ast,
                scope,
                expected=left.type,
                allow_aggregate=kwargs["allow_aggregate"],
                select_ctx=kwargs["select_ctx"],
                view_stack=kwargs["view_stack"],
                allow_columns=kwargs["allow_columns"],
            )
            left, item = self._reconcile_comparable(left, item)
            items = [self._reconcile_comparable(left, existing)[1] for existing in items]
            items.append(item)
        return BoundInList(left, tuple(items), ast.negated)

    def _bind_between(self, ast: Between, scope, **kwargs):
        left = self._bind_expr(
            ast.expr,
            scope,
            expected=None,
            allow_aggregate=kwargs["allow_aggregate"],
            select_ctx=kwargs["select_ctx"],
            view_stack=kwargs["view_stack"],
            allow_columns=kwargs["allow_columns"],
        )
        low = self._bind_expr(
            ast.low,
            scope,
            expected=left.type,
            allow_aggregate=kwargs["allow_aggregate"],
            select_ctx=kwargs["select_ctx"],
            view_stack=kwargs["view_stack"],
            allow_columns=kwargs["allow_columns"],
        )
        high = self._bind_expr(
            ast.high,
            scope,
            expected=left.type,
            allow_aggregate=kwargs["allow_aggregate"],
            select_ctx=kwargs["select_ctx"],
            view_stack=kwargs["view_stack"],
            allow_columns=kwargs["allow_columns"],
        )
        left, low = self._reconcile_comparable(left, low)
        left, high = self._reconcile_comparable(left, high)
        return BoundBetween(left, low, high, ast.negated)


class _SelectBuilder:
    def __init__(
        self,
        binder: Binder,
        outer_scope: Scope | None,
        view_stack: tuple[str, ...],
    ) -> None:
        self.binder = binder
        self.outer_scope = outer_scope
        self.view_stack = view_stack
        self.aggregates: list[AggregateSpec] = []
        self.scope: Scope = Scope([], outer_scope)
        self.width = 0
        self.used_aliases: set[str] = set()

    def _bind(self, ast, scope: Scope, *, expected=None, allow_aggregate=False, allow_columns=True):
        return self.binder._bind_expr(
            ast,
            scope,
            expected=expected,
            allow_aggregate=allow_aggregate,
            select_ctx=self,
            view_stack=self.view_stack,
            allow_columns=allow_columns,
        )

    def build(self, stmt) -> BoundSelect:
        from db_service.sql.nodes import JoinExpr, OrderByItem, SubqueryRef, TableRef

        plans: list[Any] = []
        all_columns: list[ScopeColumn] = []
        offset = 0
        for item in stmt.from_items:
            plan, columns = self._bind_from(item, offset)
            plans.append(plan)
            all_columns.extend(columns)
            offset += len(columns)
        source: Any | None = None
        if plans:
            source = plans[0]
            for plan in plans[1:]:
                source = JoinPlan(source, plan, "cross", None)
        self.width = offset
        self.scope = Scope(all_columns, self.outer_scope)

        where = None
        if stmt.where is not None:
            where = self._bind(
                stmt.where,
                self.scope,
                expected=BOOL_TYPE,
                allow_aggregate=False,
            )

        projections: list[BoundProjection] = []
        for item in stmt.items:
            if item.is_star:
                entries = self._star_entries(item.star_qualifier)
                for column in entries:
                    ref = BoundColumnRef(0, column.index, column.name, column.type)
                    projections.append(
                        BoundProjection(ref, column.name, column.type)
                    )
            else:
                expr = self._bind(
                    item.expr,
                    self.scope,
                    expected=None,
                    allow_aggregate=True,
                )
                name = item.alias if item.alias is not None else _derive_name(item.expr, expr)
                projections.append(BoundProjection(expr, name, expr.type))

        group_by: list[Any] = []
        for group_ast in stmt.group_by:
            if (
                isinstance(group_ast, Literal)
                and group_ast.kind == "INT"
            ):
                position = int(group_ast.value)
                if not 1 <= position <= len(projections):
                    raise SqlError(
                        sql_errors.INVALID_COLUMN_REFERENCE,
                        f"GROUP BY position {position} is not in select list",
                    )
                expr = projections[position - 1].expr
                if contains_aggregate(expr):
                    raise SqlError(
                        sql_errors.GROUPING_ERROR,
                        "aggregate functions are not allowed in GROUP BY",
                    )
                group_by.append(expr)
                continue
            if isinstance(group_ast, ColumnRef) and len(group_ast.parts) == 1:
                try:
                    expr = self._bind(
                        group_ast,
                        self.scope,
                        expected=None,
                        allow_aggregate=False,
                    )
                    group_by.append(expr)
                    continue
                except SqlError as exc:
                    if exc.sqlstate != sql_errors.UNDEFINED_COLUMN:
                        raise
                    matches = [
                        p for p in projections if p.name == group_ast.parts[0]
                    ]
                    if len(matches) == 1:
                        if contains_aggregate(matches[0].expr):
                            raise SqlError(
                                sql_errors.GROUPING_ERROR,
                                "aggregate functions are not allowed in GROUP BY",
                            )
                        group_by.append(matches[0].expr)
                        continue
                    if len(matches) > 1:
                        raise SqlError(
                            sql_errors.AMBIGUOUS_COLUMN,
                            f'GROUP BY "{group_ast.parts[0]}" is ambiguous',
                        ) from None
                    raise
            group_by.append(
                self._bind(
                    group_ast,
                    self.scope,
                    expected=None,
                    allow_aggregate=False,
                )
            )

        having = None
        if stmt.having is not None:
            having = self._bind(
                stmt.having,
                self.scope,
                expected=BOOL_TYPE,
                allow_aggregate=True,
            )

        order_by: list[BoundOrderKey] = []
        for order in stmt.order_by:
            order_ast = order.expr
            expr = None
            if isinstance(order_ast, Literal) and order_ast.kind == "INT":
                position = int(order_ast.value)
                if not 1 <= position <= len(projections):
                    raise SqlError(
                        sql_errors.INVALID_COLUMN_REFERENCE,
                        f"ORDER BY position {position} is not in select list",
                    )
                expr = projections[position - 1].expr
            elif isinstance(order_ast, ColumnRef) and len(order_ast.parts) == 1:
                matches = [p for p in projections if p.name == order_ast.parts[0]]
                if len(matches) > 1:
                    raise SqlError(
                        sql_errors.AMBIGUOUS_COLUMN,
                        f'ORDER BY "{order_ast.parts[0]}" is ambiguous',
                    )
                if len(matches) == 1:
                    expr = matches[0].expr
            if expr is None:
                expr = self._bind(
                    order_ast,
                    self.scope,
                    expected=None,
                    allow_aggregate=True,
                )
            order_by.append(
                BoundOrderKey(expr, order.descending, order.nulls_first)
            )

        limit = None
        offset_expr = None
        if stmt.limit is not None:
            limit = self._bind_limit(stmt.limit)
        if stmt.offset is not None:
            offset_expr = self._bind_limit(stmt.offset)

        grouped = bool(group_by) or bool(self.aggregates) or having is not None
        if grouped:
            group_keys = {expr_key(expr) for expr in group_by}
            simple_group_cols = {
                expr_key(expr)
                for expr in group_by
                if isinstance(expr, BoundColumnRef)
            }
            for projection in projections:
                self._check_grouped(projection.expr, group_keys, simple_group_cols)
            if having is not None:
                self._check_grouped(having, group_keys, simple_group_cols)
            for order in order_by:
                self._check_grouped(order.expr, group_keys, simple_group_cols)

        if stmt.distinct and order_by:
            projection_keys = {expr_key(p.expr) for p in projections}
            for order in order_by:
                if expr_key(order.expr) not in projection_keys:
                    raise SqlError(
                        sql_errors.INVALID_COLUMN_REFERENCE,
                        "for SELECT DISTINCT, ORDER BY expressions must appear in select list",
                    )

        output_columns = [
            OutputColumn(p.name, p.type.code, p.type.type_name) for p in projections
        ]
        output_types = [p.type for p in projections]
        return BoundSelect(
            source=source,
            width=self.width,
            scope=self.scope,
            where=where,
            projections=projections,
            aggregates=self.aggregates,
            group_by=group_by,
            having=having,
            order_by=order_by,
            distinct=stmt.distinct,
            limit=limit,
            offset=offset_expr,
            grouped=grouped,
            output_columns=output_columns,
            output_types=output_types,
            for_update=getattr(stmt, "for_update", False),
        )

    def _bind_limit(self, ast):
        empty_scope = Scope([], None)
        node = self.binder._bind_expr(
            ast,
            empty_scope,
            expected=int_type(64),
            allow_aggregate=False,
            select_ctx=None,
            view_stack=self.view_stack,
        )
        return node

    def _star_entries(self, qualifier: str | None) -> list[ScopeColumn]:
        if not self.scope.columns:
            raise SqlError(
                sql_errors.SYNTAX_ERROR,
                "SELECT * with no tables specified is not valid",
            )
        if qualifier is None:
            entries = list(self.scope.columns)
            self._check_star_privileges(entries)
            return entries
        matches = [
            column for column in self.scope.columns if column.qualifier == qualifier
        ]
        if not matches:
            raise SqlError(
                sql_errors.UNDEFINED_TABLE,
                f'missing FROM-clause entry for table "{qualifier}"',
            )
        self._check_star_privileges(matches)
        return matches

    def _check_star_privileges(self, columns: list[ScopeColumn]) -> None:
        binder = self.binder
        if binder.context is None:
            return
        for column in columns:
            if column.source_table is None:
                continue
            if not binder.privileges.has_column_privilege(
                binder.context.principal, "SELECT", "table",
                column.source_table, column.name, owner=column.source_owner,
            ):
                raise SqlError(
                    sql_errors.INSUFFICIENT_PRIVILEGE,
                    f'permission denied for column "{column.name}"',
                )

    def _bind_from(self, item: Any, offset: int) -> tuple[Any, list[ScopeColumn]]:
        from db_service.sql.nodes import JoinExpr, SubqueryRef, TableRef

        if isinstance(item, TableRef):
            if "." not in item.name:
                plan = self.binder.cte_plan(item.name)
                if plan is not None:
                    alias = item.alias or item.name
                    self._claim_alias(alias)
                    columns = [
                        ScopeColumn(alias, out.name, plan.output_types[i], offset + i)
                        for i, out in enumerate(plan.output_columns)
                    ]
                    return DerivedSource(plan, alias), columns
            if item.name.lower().startswith("information_schema."):
                from db_service.sql.system_catalog import system_view_columns
                view_columns = system_view_columns(item.name)
                if view_columns is not None:
                    alias = item.alias or item.name.split(".")[-1]
                    self._claim_alias(alias)
                    columns = [
                        ScopeColumn(alias, col_name, col_type, offset + idx)
                        for idx, (col_name, col_type) in enumerate(view_columns)
                    ]
                    return SystemSource(item.name, alias), columns
            resolved = self.binder.resolve_relation(item.name)
            kind = self.binder.catalog.relation_kind(resolved) if resolved is not None else None
            if resolved is None or kind is None:
                raise SqlError(
                    sql_errors.UNDEFINED_TABLE,
                    f'relation "{item.name}" does not exist',
                )
            alias = item.alias or resolved.split(".")[-1]
            self._claim_alias(alias)
            if kind == "table":
                table = self.binder.catalog.tables[resolved]
                if self.binder.context is not None and not self.binder.privileges.has_any_column_privilege(
                    self.binder.context.principal, "SELECT", "table", resolved, owner=table.owner
                ):
                    raise SqlError(
                        sql_errors.INSUFFICIENT_PRIVILEGE,
                        f'permission denied for table "{resolved}"',
                    )
                columns = [
                    ScopeColumn(
                        alias,
                        column.name,
                        sql_type_from_column(column),
                        offset + idx,
                        resolved,
                        table.owner,
                    )
                    for idx, column in enumerate(table.columns)
                ]
                return ScanSource(table, alias), columns
            view = self.binder.catalog.views[resolved]
            self.binder.require_privilege("SELECT", "table", resolved, view.owner)
            plan = self.binder.expand_view(resolved, self.view_stack)
            columns = [
                ScopeColumn(alias, out.name, plan.output_types[i], offset + i)
                for i, out in enumerate(plan.output_columns)
            ]
            return DerivedSource(plan, alias), columns
        if isinstance(item, SubqueryRef):
            alias = item.alias
            if alias is not None:
                self._claim_alias(alias)
            plan = self.binder.bind_select(
                item.select, outer_scope=None, view_stack=self.view_stack
            )
            columns = [
                ScopeColumn(alias, out.name, plan.output_types[i], offset + i)
                for i, out in enumerate(plan.output_columns)
            ]
            return DerivedSource(plan, alias), columns
        if isinstance(item, JoinExpr):
            left_plan, left_cols = self._bind_from(item.left, offset)
            right_plan, right_cols = self._bind_from(
                item.right, offset + len(left_cols)
            )
            combined = left_cols + right_cols
            condition = None
            if item.kind != "cross":
                join_scope = Scope(combined, self.outer_scope)
                condition = self._bind(
                    item.on,
                    join_scope,
                    expected=BOOL_TYPE,
                    allow_aggregate=False,
                )
            return JoinPlan(left_plan, right_plan, item.kind, condition), combined
        raise SqlError(sql_errors.SYNTAX_ERROR, "unsupported FROM item")

    def _claim_alias(self, alias: str) -> None:
        if alias in self.used_aliases:
            raise SqlError(
                sql_errors.DUPLICATE_ALIAS,
                f'table name "{alias}" specified more than once',
            )
        self.used_aliases.add(alias)

    def _check_grouped(
        self, expr: Any, group_keys: set, simple_group_cols: set
    ) -> None:
        if expr_key(expr) in group_keys:
            return
        if isinstance(
            expr,
            (
                BoundAggregate,
                BoundConst,
                BoundScalarSubquery,
                BoundExists,
                BoundCurrentDate,
                BoundCurrentTimestamp,
            ),
        ):
            return
        if isinstance(expr, BoundColumnRef):
            raise SqlError(
                sql_errors.GROUPING_ERROR,
                f'column "{expr.name}" must appear in the GROUP BY clause '
                "or be used in an aggregate function",
            )
        if isinstance(expr, BoundUnary):
            self._check_grouped(expr.operand, group_keys, simple_group_cols)
        elif isinstance(expr, BoundBinary):
            self._check_grouped(expr.left, group_keys, simple_group_cols)
            self._check_grouped(expr.right, group_keys, simple_group_cols)
        elif isinstance(expr, BoundIsNull):
            self._check_grouped(expr.expr, group_keys, simple_group_cols)
        elif isinstance(expr, BoundIsBool):
            self._check_grouped(expr.expr, group_keys, simple_group_cols)
        elif isinstance(expr, BoundInList):
            self._check_grouped(expr.expr, group_keys, simple_group_cols)
            for item in expr.items:
                self._check_grouped(item, group_keys, simple_group_cols)
        elif isinstance(expr, BoundInSubquery):
            self._check_grouped(expr.expr, group_keys, simple_group_cols)
        elif isinstance(expr, BoundBetween):
            self._check_grouped(expr.expr, group_keys, simple_group_cols)
            self._check_grouped(expr.low, group_keys, simple_group_cols)
            self._check_grouped(expr.high, group_keys, simple_group_cols)
        elif isinstance(expr, BoundLike):
            self._check_grouped(expr.expr, group_keys, simple_group_cols)
            self._check_grouped(expr.pattern, group_keys, simple_group_cols)
            if expr.escape is not None:
                self._check_grouped(expr.escape, group_keys, simple_group_cols)
        elif isinstance(expr, BoundCast):
            self._check_grouped(expr.inner, group_keys, simple_group_cols)


def _derive_name(ast: Any, bound: Any) -> str:
    if isinstance(ast, ColumnRef):
        return ast.parts[-1]
    if isinstance(ast, FuncCall):
        return ast.name.lower()
    if isinstance(ast, Cast):
        inner = ast.expr
        if isinstance(inner, ColumnRef):
            return inner.parts[-1]
    return "?column?"
