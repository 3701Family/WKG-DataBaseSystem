"""AST node definitions for the supported SQL subset."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Union

from db_service.sql.type_system import TypeSpec


# ---------------------------------------------------------------------------
# Expressions
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Literal:
    kind: str  # INT, DECIMAL, STRING, BOOL, NULL
    value: Any


@dataclass(frozen=True)
class TypedLiteral:
    type_spec: TypeSpec
    value: str


@dataclass(frozen=True)
class ColumnRef:
    parts: tuple[str, ...]


@dataclass(frozen=True)
class Param:
    number: int


@dataclass(frozen=True)
class UnaryOp:
    op: str
    operand: Any


@dataclass(frozen=True)
class BinaryOp:
    op: str
    left: Any
    right: Any


@dataclass(frozen=True)
class IsNull:
    expr: Any
    negated: bool = False


@dataclass(frozen=True)
class IsBool:
    expr: Any
    value: bool | None  # None means UNKNOWN
    negated: bool = False


@dataclass(frozen=True)
class InList:
    expr: Any
    items: tuple[Any, ...]
    negated: bool = False


@dataclass(frozen=True)
class InSubquery:
    expr: Any
    select: "SelectStmt"
    negated: bool = False


@dataclass(frozen=True)
class Between:
    expr: Any
    low: Any
    high: Any
    negated: bool = False


@dataclass(frozen=True)
class Like:
    expr: Any
    pattern: Any
    negated: bool = False
    case_insensitive: bool = False
    escape: Any | None = None


@dataclass(frozen=True)
class FuncCall:
    name: str
    args: tuple[Any, ...] = ()
    star: bool = False
    distinct: bool = False


@dataclass(frozen=True)
class Cast:
    expr: Any
    type_spec: TypeSpec


@dataclass(frozen=True)
class SubqueryExpr:
    select: "SelectStmt"


@dataclass(frozen=True)
class ExistsExpr:
    select: "SelectStmt"


@dataclass(frozen=True)
class DefaultExpr:
    pass


# ---------------------------------------------------------------------------
# SELECT / FROM
# ---------------------------------------------------------------------------
@dataclass
class SelectItem:
    expr: Any | None
    alias: str | None = None
    star_qualifier: str | None = None
    is_star: bool = False


@dataclass
class TableRef:
    name: str
    alias: str | None = None


@dataclass
class SubqueryRef:
    select: "SelectStmt"
    alias: str | None = None


@dataclass
class JoinExpr:
    left: Any
    right: Any
    kind: str  # inner, left, cross
    on: Any | None = None


@dataclass
class OrderByItem:
    expr: Any
    descending: bool = False
    nulls_first: bool | None = None


@dataclass
class SelectStmt:
    items: list[SelectItem]
    from_items: list[Any] = field(default_factory=list)
    where: Any | None = None
    group_by: list[Any] = field(default_factory=list)
    having: Any | None = None
    order_by: list[OrderByItem] = field(default_factory=list)
    limit: Any | None = None
    offset: Any | None = None
    distinct: bool = False
    for_update: bool = False
    ctes: list[Any] = field(default_factory=list)


@dataclass
class SetOpStmt:
    kind: str  # union / intersect / except
    all: bool
    left: Any
    right: Any


# ---------------------------------------------------------------------------
# DML
# ---------------------------------------------------------------------------
@dataclass
class InsertStmt:
    table: str
    columns: list[str] | None
    rows: list[list[Any]]
    alias: str | None = None
    returning: list[SelectItem] | None = None
    default_values: bool = False


@dataclass
class Assignment:
    column: str
    expr: Any


@dataclass
class UpdateStmt:
    table: str
    alias: str | None
    assignments: list[Assignment]
    where: Any | None = None
    returning: list[SelectItem] | None = None


@dataclass
class DeleteStmt:
    table: str
    alias: str | None = None
    where: Any | None = None
    returning: list[SelectItem] | None = None


# ---------------------------------------------------------------------------
# DDL
# ---------------------------------------------------------------------------
@dataclass
class ConstraintSpec:
    kind: str  # unique, check, foreign_key
    name: str | None = None
    columns: list[str] = field(default_factory=list)
    expr_sql: str | None = None
    ref_table: str | None = None
    ref_columns: list[str] | None = None
    on_delete: str = "NO ACTION"
    on_update: str = "NO ACTION"


@dataclass
class ColumnSpec:
    name: str
    type_spec: TypeSpec
    not_null: bool = False
    primary_key: bool = False
    default_sql: str | None = None
    constraints: list[ConstraintSpec] = field(default_factory=list)
    identity: str | None = None  # "ALWAYS" / "BY DEFAULT" / None


@dataclass
class PrimaryKeyConstraint:
    name: str | None
    columns: list[str]


@dataclass
class UniqueConstraint:
    name: str | None
    columns: list[str]


@dataclass
class CheckConstraint:
    name: str | None
    expr_sql: str


@dataclass
class ForeignKeyConstraint:
    name: str | None
    columns: list[str]
    ref_table: str
    ref_columns: list[str] | None
    on_delete: str = "NO ACTION"
    on_update: str = "NO ACTION"


@dataclass
class CreateTableStmt:
    name: str
    columns: list[ColumnSpec]
    table_constraints: list[Any] = field(default_factory=list)
    if_not_exists: bool = False


@dataclass
class CreateIndexStmt:
    name: str | None
    table: str
    columns: list[str]
    unique: bool = False
    if_not_exists: bool = False


@dataclass
class DropTableStmt:
    names: list[str]
    if_exists: bool = False
    cascade: bool = False


@dataclass
class DropIndexStmt:
    names: list[str]
    if_exists: bool = False
    cascade: bool = False


@dataclass
class CreateViewStmt:
    name: str
    select: SelectStmt
    definition_sql: str
    if_not_exists: bool = False


@dataclass
class DropViewStmt:
    names: list[str]
    if_exists: bool = False
    cascade: bool = False


@dataclass
class TxStmt:
    kind: str  # begin, commit, rollback


@dataclass
class SavepointStmt:
    kind: str  # savepoint, rollback_to, release
    name: str


@dataclass
class CreateSchemaStmt:
    name: str
    if_not_exists: bool = False
    owner: str | None = None


@dataclass
class DropSchemaStmt:
    names: list[str]
    if_exists: bool = False
    cascade: bool = False


@dataclass
class RoleStmt:
    kind: str  # create_user, create_role, alter_user, drop_user, drop_role
    name: str
    password: str | None = None
    disabled: bool | None = None
    memberships: list[str] = field(default_factory=list)
    if_exists: bool = False
    cascade: bool = False


@dataclass
class GrantStmt:
    action: str  # grant / revoke
    privileges: list[str]
    object_type: str | None
    objects: list[str]
    grantees: list[str]
    grant_option: bool = False
    revoke_grant_option: bool = False
    cascade: bool = False
    grantor: str | None = None
    column_privileges: list[tuple[str, list[str]]] = field(default_factory=list)


@dataclass
class SequenceOptions:
    start: int = 1
    increment: int = 1
    min_value: int | None = None
    max_value: int | None = None
    cycle: bool = False


@dataclass
class CreateSequenceStmt:
    name: str
    options: SequenceOptions = field(default_factory=SequenceOptions)
    if_not_exists: bool = False


@dataclass
class DropSequenceStmt:
    names: list[str]
    if_exists: bool = False
    cascade: bool = False


@dataclass
class AlterTableStmt:
    table: str
    action: str
    column: str | None = None
    new_name: str | None = None
    type_spec: TypeSpec | None = None
    default_expr: Any | None = None
    default_sql: str | None = None
    constraint: Any | None = None
    constraint_name: str | None = None
    if_exists: bool = False
    cascade: bool = False


@dataclass
class SetStmt:
    name: str
    value: Any
    local: bool = False
    transaction: bool = False
    is_show: bool = False
    is_reset: bool = False


@dataclass
class CreateFunctionStmt:
    name: str
    args: list[tuple[str, TypeSpec, str | None]]
    return_type: TypeSpec
    language: str
    body: str
    volatility: str = "VOLATILE"
    security: str = "INVOKER"
    if_not_exists: bool = False


@dataclass
class DropFunctionStmt:
    name: str
    arg_types: list[TypeSpec] = field(default_factory=list)
    if_exists: bool = False
    cascade: bool = False


@dataclass
class CreateTriggerStmt:
    name: str
    table: str
    timing: str
    events: list[str]
    orientation: str
    function_name: str
    if_not_exists: bool = False


@dataclass
class DropTriggerStmt:
    name: str
    table: str
    if_exists: bool = False
    cascade: bool = False


Statement = Union[
    SelectStmt,
    InsertStmt,
    UpdateStmt,
    DeleteStmt,
    CreateTableStmt,
    CreateIndexStmt,
    DropTableStmt,
    DropIndexStmt,
    CreateViewStmt,
    DropViewStmt,
    TxStmt,
    SavepointStmt,
    CreateSchemaStmt,
    DropSchemaStmt,
    RoleStmt,
    GrantStmt,
    CreateSequenceStmt,
    DropSequenceStmt,
    AlterTableStmt,
    SetStmt,
    CreateFunctionStmt,
    DropFunctionStmt,
    CreateTriggerStmt,
    DropTriggerStmt,
]
