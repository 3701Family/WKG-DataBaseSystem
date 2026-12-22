"""Recursive-descent parser for the v1 PostgreSQL-style SQL subset.

Unsupported PostgreSQL features are reported as ``0A000`` where they are
recognisable; malformed input is ``42601``.
"""

from __future__ import annotations

from db_service.common.errors import SqlError
from db_service.sql import sql_errors
from db_service.sql.lexer import Token, tokens_to_sql
from db_service.sql.nodes import (
    Assignment,
    Between,
    BinaryOp,
    Cast,
    CheckConstraint,
    ColumnRef,
    ColumnSpec,
    ConstraintSpec,
    CreateIndexStmt,
    CreateTableStmt,
    CreateViewStmt,
    DefaultExpr,
    DeleteStmt,
    DropIndexStmt,
    DropTableStmt,
    DropViewStmt,
    ExistsExpr,
    ForeignKeyConstraint,
    FuncCall,
    InList,
    InSubquery,
    InsertStmt,
    IsBool,
    IsNull,
    JoinExpr,
    Like,
    Literal,
    OrderByItem,
    Param,
    PrimaryKeyConstraint,
    SelectItem,
    SelectStmt,
    SubqueryExpr,
    SubqueryRef,
    TableRef,
    TxStmt,
    TypedLiteral,
    UnaryOp,
    UniqueConstraint,
    UpdateStmt,
)
from db_service.sql.type_system import TypeSpec

_STRICT_RESERVED = {
    "all",
    "and",
    "as",
    "asc",
    "begin",
    "between",
    "by",
    "case",
    "cast",
    "check",
    "collate",
    "commit",
    "constraint",
    "create",
    "cross",
    "current_date",
    "current_timestamp",
    "default",
    "delete",
    "desc",
    "distinct",
    "drop",
    "else",
    "end",
    "except",
    "exists",
    "false",
    "fetch",
    "first",
    "for",
    "foreign",
    "from",
    "full",
    "group",
    "having",
    "ilike",
    "in",
    "index",
    "inner",
    "insert",
    "intersect",
    "into",
    "is",
    "join",
    "last",
    "left",
    "like",
    "limit",
    "localtimestamp",
    "natural",
    "not",
    "null",
    "nulls",
    "offset",
    "on",
    "only",
    "or",
    "order",
    "outer",
    "primary",
    "references",
    "returning",
    "right",
    "rollback",
    "select",
    "set",
    "similar",
    "start",
    "table",
    "then",
    "to",
    "transaction",
    "true",
    "union",
    "unique",
    "update",
    "using",
    "values",
    "view",
    "when",
    "where",
    "window",
    "with",
    "work",
}

_UNSUPPORTED_LEADING = {
    "alter",
    "analyze",
    "cluster",
    "comment",
    "copy",
    "deallocate",
    "discard",
    "do",
    "execute",
    "explain",
    "grant",
    "listen",
    "load",
    "lock",
    "merge",
    "notify",
    "prepare",
    "reassign",
    "refresh",
    "reindex",
    "release",
    "reset",
    "revoke",
    "savepoint",
    "security",
    "show",
    "truncate",
    "unlisten",
    "vacuum",
    "values",
}

_ALIAS_STOP = _STRICT_RESERVED | {
    "from",
    "returning",
    "limit",
    "offset",
    "fetch",
    "for",
    "group",
    "having",
    "order",
    "where",
    "union",
    "intersect",
    "except",
    "on",
    "using",
    "join",
    "inner",
    "left",
    "right",
    "full",
    "cross",
    "natural",
    "when",
    "then",
    "else",
    "end",
}


def _syntax(message: str, token: Token | None = None) -> SqlError:
    if token is not None:
        shown = token.raw if token.raw else "end of input"
        message = f'{message} at or near "{shown}"'
    return SqlError(sql_errors.SYNTAX_ERROR, message)


def _unsupported(message: str) -> SqlError:
    return SqlError(sql_errors.FEATURE_NOT_SUPPORTED, message)


class Parser:
    def __init__(self, tokens: list[Token]) -> None:
        self.tokens = tokens
        self.pos = 0

    # -- token helpers -------------------------------------------------
    def at_end(self) -> bool:
        return self.pos >= len(self.tokens)

    def peek(self, offset: int = 0) -> Token | None:
        idx = self.pos + offset
        if 0 <= idx < len(self.tokens):
            return self.tokens[idx]
        return None

    def current(self) -> Token | None:
        return self.peek(0)

    def advance(self) -> Token:
        token = self.peek()
        if token is None:
            raise _syntax("unexpected end of input")
        self.pos += 1
        return token

    def is_kw(self, keyword: str, offset: int = 0) -> bool:
        token = self.peek(offset)
        return (
            token is not None
            and token.kind == "WORD"
            and not token.quoted
            and token.value == keyword
        )

    def match_kw(self, keyword: str) -> bool:
        if self.is_kw(keyword):
            self.pos += 1
            return True
        return False

    def expect_kw(self, keyword: str) -> None:
        if not self.match_kw(keyword):
            raise _syntax(f'expected "{keyword.upper()}"', self.current())

    def is_op(self, op: str, offset: int = 0) -> bool:
        token = self.peek(offset)
        return token is not None and token.kind == "OP" and token.value == op

    def match_op(self, op: str) -> bool:
        if self.is_op(op):
            self.pos += 1
            return True
        return False

    def expect_op(self, op: str) -> None:
        if not self.match_op(op):
            raise _syntax(f'expected "{op}"', self.current())

    def is_punct(self, value: str, offset: int = 0) -> bool:
        token = self.peek(offset)
        return (
            token is not None
            and token.kind == "PUNCT"
            and token.value == value
        )

    def match_punct(self, value: str) -> bool:
        if self.is_punct(value):
            self.pos += 1
            return True
        return False

    def expect_punct(self, value: str) -> None:
        if not self.match_punct(value):
            raise _syntax(f'expected "{value}"', self.current())

    def parse_identifier(self) -> str:
        token = self.current()
        if token is None or token.kind != "WORD":
            raise _syntax("expected identifier", token)
        if not token.quoted and token.value in _STRICT_RESERVED:
            raise _syntax("expected identifier", token)
        self.pos += 1
        return token.value

    def _is_alias_candidate(self) -> bool:
        token = self.current()
        if token is None or token.kind != "WORD":
            return False
        if token.quoted:
            return True
        return token.value not in _ALIAS_STOP

    def _parse_alias(self) -> str | None:
        if self.match_kw("as"):
            return self.parse_identifier()
        if self._is_alias_candidate():
            return self.parse_identifier()
        return None

    def _finish(self) -> None:
        if not self.at_end():
            raise _syntax("syntax error", self.current())

    # -- statement dispatch -------------------------------------------
    def parse_statement(self):
        token = self.current()
        if token is None:
            raise _syntax("empty statement")
        if token.kind != "WORD":
            raise _syntax("syntax error", token)
        word = token.value if not token.quoted else ""
        if word == "select":
            stmt = self.parse_select()
        elif word == "insert":
            stmt = self.parse_insert()
        elif word == "update":
            stmt = self.parse_update()
        elif word == "delete":
            stmt = self.parse_delete()
        elif word == "create":
            stmt = self.parse_create()
        elif word == "drop":
            stmt = self.parse_drop()
        elif word == "start":
            self.advance()
            self.expect_kw("transaction")
            self._finish()
            stmt = TxStmt("begin")
        elif word == "begin":
            self.advance()
            if not self.match_kw("work"):
                self.match_kw("transaction")
            self._finish()
            stmt = TxStmt("begin")
        elif word in ("commit", "end"):
            self.advance()
            if not self.match_kw("work"):
                self.match_kw("transaction")
            self._finish()
            stmt = TxStmt("commit")
        elif word == "rollback":
            self.advance()
            if self.is_kw("to") or self.is_kw("prepared"):
                raise _unsupported("ROLLBACK TO/SAVEPOINT is not supported in v1")
            if not self.match_kw("work"):
                self.match_kw("transaction")
            self._finish()
            stmt = TxStmt("rollback")
        elif word in ("savepoint", "release"):
            raise _unsupported(f"{word.upper()} is not supported in v1")
        elif word == "with":
            raise _unsupported("common table expressions are not supported in v1")
        elif word in _UNSUPPORTED_LEADING:
            raise _unsupported(f"{word.upper()} is not supported in v1")
        else:
            raise _syntax("syntax error", token)
        if not self.at_end():
            if self.is_kw("union") or self.is_kw("intersect") or self.is_kw("except"):
                raise _unsupported("set operations are not supported in v1")
            raise _syntax("syntax error", self.current())
        return stmt

    # -- expressions ---------------------------------------------------
    def parse_expr(self):
        return self._parse_or()

    def _parse_or(self):
        left = self._parse_and()
        while self.match_kw("or"):
            right = self._parse_and()
            left = BinaryOp("OR", left, right)
        return left

    def _parse_and(self):
        left = self._parse_not()
        while self.match_kw("and"):
            right = self._parse_not()
            left = BinaryOp("AND", left, right)
        return left

    def _parse_not(self):
        if self.match_kw("not"):
            return UnaryOp("NOT", self._parse_not())
        return self._parse_comparison()

    def _parse_comparison(self):
        left = self._parse_concat()
        while True:
            if self.match_kw("is"):
                negated = self.match_kw("not")
                if self.match_kw("null"):
                    left = IsNull(left, negated)
                elif self.match_kw("true"):
                    left = IsBool(left, True, negated)
                elif self.match_kw("false"):
                    left = IsBool(left, False, negated)
                elif self.match_kw("unknown"):
                    left = IsBool(left, None, negated)
                elif self.is_kw("distinct"):
                    raise _unsupported("IS [NOT] DISTINCT FROM is not supported in v1")
                else:
                    raise _syntax("syntax error after IS", self.current())
                continue
            negated = False
            if self.is_kw("not") and (
                self.is_kw("in", 1)
                or self.is_kw("between", 1)
                or self.is_kw("like", 1)
                or self.is_kw("ilike", 1)
            ):
                self.advance()
                negated = True
            if self.match_kw("in"):
                self.expect_punct("(")
                if self.is_kw("select"):
                    select = self.parse_select()
                    self.expect_punct(")")
                    left = InSubquery(left, select, negated)
                else:
                    items = [self.parse_expr()]
                    while self.match_punct(","):
                        items.append(self.parse_expr())
                    self.expect_punct(")")
                    left = InList(left, tuple(items), negated)
                continue
            if self.match_kw("between"):
                low = self._parse_concat()
                self.expect_kw("and")
                high = self._parse_concat()
                left = Between(left, low, high, negated)
                continue
            if self.match_kw("like") or self.match_kw("ilike"):
                # The tested token is the one just consumed; peek(0) is now after it.
                # _match above cannot tell which matched, so decide via previous token.
                previous = self.tokens[self.pos - 1]
                case_insensitive = previous.value == "ilike"
                pattern = self._parse_concat()
                escape = None
                if self.match_kw("escape"):
                    escape = self._parse_concat()
                left = Like(left, pattern, negated, case_insensitive, escape)
                continue
            token = self.current()
            if token is not None and token.kind == "OP" and token.value in (
                "=",
                "<>",
                "!=",
                "<",
                "<=",
                ">",
                ">=",
            ):
                self.advance()
                right = self._parse_concat()
                left = BinaryOp(token.value, left, right)
                continue
            break
        return left

    def _parse_concat(self):
        left = self._parse_additive()
        while self.match_op("||"):
            right = self._parse_additive()
            left = BinaryOp("||", left, right)
        return left

    def _parse_additive(self):
        left = self._parse_multiplicative()
        while True:
            token = self.current()
            if token is not None and token.kind == "OP" and token.value in ("+", "-"):
                self.advance()
                right = self._parse_multiplicative()
                left = BinaryOp(token.value, left, right)
            else:
                break
        return left

    def _parse_multiplicative(self):
        left = self._parse_unary()
        while True:
            token = self.current()
            if token is not None and token.kind == "OP" and token.value in (
                "*",
                "/",
                "%",
            ):
                self.advance()
                right = self._parse_unary()
                left = BinaryOp(token.value, left, right)
            else:
                break
        return left

    def _parse_unary(self):
        token = self.current()
        if token is not None and token.kind == "OP" and token.value in ("+", "-"):
            if (
                token.value == "-"
                and self.peek(1) is not None
                and self.peek(1).kind == "INT"
                and self.peek(1).value == "9223372036854775808"
            ):
                self.pos += 2
                return Literal("INT", "-9223372036854775808")
            self.advance()
            operand = self._parse_unary()
            return UnaryOp(token.value, operand)
        return self._parse_postfix()

    def _parse_postfix(self):
        node = self._parse_primary()
        while self.match_op("::"):
            node = Cast(node, self.parse_type_spec())
        return node

    def _parse_primary(self):
        token = self.current()
        if token is None:
            raise _syntax("syntax error", token)
        if token.kind == "STRING":
            self.advance()
            return Literal("STRING", token.value)
        if token.kind == "INT":
            self.advance()
            return Literal("INT", token.value)
        if token.kind == "NUMERIC":
            self.advance()
            return Literal("DECIMAL", token.value)
        if token.kind == "PARAM":
            self.advance()
            return Param(int(token.value))
        if token.kind == "PUNCT" and token.value == "(":
            self.advance()
            if self.is_kw("select"):
                select = self.parse_select()
                self.expect_punct(")")
                return SubqueryExpr(select)
            expr = self.parse_expr()
            self.expect_punct(")")
            return expr
        if token.kind == "WORD":
            value = token.value
            if not token.quoted:
                if value == "true":
                    self.advance()
                    return Literal("BOOL", True)
                if value == "false":
                    self.advance()
                    return Literal("BOOL", False)
                if value == "null":
                    self.advance()
                    return Literal("NULL", None)
                if value == "cast":
                    self.advance()
                    self.expect_punct("(")
                    expr = self.parse_expr()
                    self.expect_kw("as")
                    type_spec = self.parse_type_spec()
                    self.expect_punct(")")
                    return Cast(expr, type_spec)
                if value == "exists":
                    self.advance()
                    self.expect_punct("(")
                    if self.is_kw("select"):
                        select = self.parse_select()
                    else:
                        raise _unsupported("EXISTS over non-SELECT is not supported")
                    self.expect_punct(")")
                    return ExistsExpr(select)
                if value == "case":
                    raise _unsupported("CASE expressions are not supported in v1")
                if value in ("array", "row", "interval"):
                    raise _unsupported(f"{value.upper()} expressions are not supported in v1")
                if value in ("current_date", "current_timestamp", "localtimestamp"):
                    self.advance()
                    if self.match_punct("("):
                        # PostgreSQL allows an optional precision for the timestamp forms.
                        if self.peek() is not None and self.peek().kind == "INT":
                            self.advance()
                        self.expect_punct(")")
                    return FuncCall(value, ())
                if value in ("date", "timestamp", "timestamptz"):
                    typed = self._try_typed_literal()
                    if typed is not None:
                        return typed
            name = self.parse_identifier()
            if self.match_punct("("):
                return self._parse_function_call(name)
            parts = [name]
            while self.match_punct("."):
                if self.is_op("*"):
                    raise _syntax(".* is only allowed in a select list", self.current())
                parts.append(self.parse_identifier())
            return ColumnRef(tuple(parts))
        raise _syntax("syntax error", token)

    def _try_typed_literal(self):
        start = self.pos
        token = self.current()
        name = token.value
        # DATE '...'
        if name == "date" and self.peek(1) is not None and self.peek(1).kind == "STRING":
            self.pos += 2
            return TypedLiteral(TypeSpec("date"), self.tokens[self.pos - 1].value)
        if name in ("timestamp", "timestamptz"):
            if self.peek(1) is not None and self.peek(1).kind == "STRING":
                self.pos += 2
                return TypedLiteral(
                    TypeSpec(
                        "timestamp",
                        with_time_zone=(name == "timestamptz"),
                    ),
                    self.tokens[self.pos - 1].value,
                )
            if name == "timestamp" and self.is_kw("with", 1) or (
                name == "timestamp" and self.is_kw("without", 1)
            ):
                with_tz = self.is_kw("with", 1)
                # WITH/WITHOUT TIME ZONE 'literal'
                if (
                    self.is_kw("time", 2)
                    and self.is_kw("zone", 3)
                    and self.peek(4) is not None
                    and self.peek(4).kind == "STRING"
                ):
                    value = self.peek(4).value
                    self.pos += 5
                    return TypedLiteral(
                        TypeSpec("timestamp", with_time_zone=with_tz), value
                    )
        self.pos = start
        return None

    def _parse_function_call(self, name: str) -> FuncCall:
        # opening parenthesis has already been consumed
        if self.match_punct(")"):
            return FuncCall(name, ())
        if self.is_op("*"):
            self.advance()
            self.expect_punct(")")
            return FuncCall(name, (), star=True)
        distinct = self.match_kw("distinct")
        if not distinct:
            self.match_kw("all")
        args = [self.parse_expr()]
        while self.match_punct(","):
            args.append(self.parse_expr())
        self.expect_punct(")")
        return FuncCall(name, tuple(args), distinct=distinct)

    def parse_type_spec(self) -> TypeSpec:
        token = self.current()
        if token is None or token.kind != "WORD":
            raise _syntax("expected type name", token)
        # Quoted type names are not part of the v1 subset; keep them as-is so
        # the resolver reports an undefined type.
        self.advance()
        name = token.value if token.quoted else token.value.lower()
        if name == "character":
            if self.match_kw("varying"):
                name = "character varying"
            else:
                name = "character"
        elif name == "double":
            self.expect_kw("precision")
            name = "double precision"
        modifiers: list[int] = []
        if self.match_punct("("):
            while True:
                number = self.current()
                if number is None or number.kind != "INT":
                    raise _syntax("expected integer type modifier", number)
                self.advance()
                modifiers.append(int(number.value))
                if self.match_punct(","):
                    continue
                break
            self.expect_punct(")")
        with_tz: bool | None = None
        if name in ("timestamp", "time") and (
            self.is_kw("with") or self.is_kw("without")
        ):
            with_tz = self.match_kw("with")
            if not with_tz:
                self.expect_kw("without")
            self.expect_kw("time")
            self.expect_kw("zone")
        elif name == "timestamptz":
            with_tz = True
        return TypeSpec(name=name, modifiers=tuple(modifiers), with_time_zone=with_tz)

    # -- SELECT --------------------------------------------------------
    def parse_select(self) -> SelectStmt:
        self.expect_kw("select")
        distinct = False
        if self.match_kw("distinct"):
            if self.is_kw("on"):
                raise _unsupported("DISTINCT ON is not supported in v1")
            distinct = True
        else:
            self.match_kw("all")
        items = self.parse_select_list()
        from_items = []
        if self.match_kw("from"):
            from_items.append(self.parse_from_item())
            while self.match_punct(","):
                from_items.append(self.parse_from_item())
        where = None
        if self.match_kw("where"):
            where = self.parse_expr()
        group_by = []
        if self.match_kw("group"):
            self.expect_kw("by")
            group_by.append(self.parse_expr())
            while self.match_punct(","):
                group_by.append(self.parse_expr())
        having = None
        if self.match_kw("having"):
            having = self.parse_expr()
        order_by = []
        if self.match_kw("order"):
            self.expect_kw("by")
            order_by.append(self.parse_order_by_item())
            while self.match_punct(","):
                order_by.append(self.parse_order_by_item())
        limit = None
        offset = None
        seen_limit = False
        seen_offset = False
        while True:
            if self.match_kw("limit"):
                if seen_limit:
                    raise _syntax("multiple LIMIT clauses", self.current())
                seen_limit = True
                if self.match_kw("all"):
                    limit = None
                else:
                    limit = self.parse_expr()
                continue
            if self.match_kw("offset"):
                if seen_offset:
                    raise _syntax("multiple OFFSET clauses", self.current())
                seen_offset = True
                offset = self.parse_expr()
                if not self.match_kw("row"):
                    self.match_kw("rows")
                continue
            if self.match_kw("fetch"):
                raise _unsupported("FETCH FIRST is not supported in v1")
            break
        if self.is_kw("for"):
            raise _unsupported("row locking clauses are not supported in v1")
        if self.is_kw("union") or self.is_kw("intersect") or self.is_kw("except"):
            raise _unsupported("set operations are not supported in v1")
        if self.is_kw("into"):
            raise _unsupported("SELECT INTO is not supported in v1")
        return SelectStmt(
            items=items,
            from_items=from_items,
            where=where,
            group_by=group_by,
            having=having,
            order_by=order_by,
            limit=limit,
            offset=offset,
            distinct=distinct,
        )

    def parse_select_list(self) -> list[SelectItem]:
        items = [self.parse_select_item()]
        while self.match_punct(","):
            items.append(self.parse_select_item())
        return items

    def parse_select_item(self) -> SelectItem:
        if self.match_op("*"):
            return SelectItem(None, is_star=True)
        first = self.current()
        if (
            first is not None
            and first.kind == "WORD"
            and self.is_punct(".", 1)
            and self.is_op("*", 2)
        ):
            self.pos += 1
            self.expect_punct(".")
            self.expect_op("*")
            qualifier = first.value if first.quoted else first.value.lower()
            return SelectItem(None, star_qualifier=qualifier, is_star=True)
        expr = self.parse_expr()
        alias = None
        if self.match_kw("as"):
            alias = self.parse_identifier()
        elif self._is_alias_candidate():
            alias = self.parse_identifier()
        return SelectItem(expr, alias=alias)

    def parse_order_by_item(self) -> OrderByItem:
        expr = self.parse_expr()
        descending = False
        if self.match_kw("asc"):
            descending = False
        elif self.match_kw("desc"):
            descending = True
        nulls_first: bool | None = None
        if self.match_kw("nulls"):
            if self.match_kw("first"):
                nulls_first = True
            elif self.match_kw("last"):
                nulls_first = False
            else:
                raise _syntax("expected FIRST or LAST after NULLS", self.current())
        return OrderByItem(expr, descending, nulls_first)

    # -- FROM ----------------------------------------------------------
    def parse_from_item(self):
        left = self.parse_from_primary()
        while True:
            if self.match_kw("join"):
                kind = "inner"
            elif self.match_kw("inner"):
                self.expect_kw("join")
                kind = "inner"
            elif self.match_kw("left"):
                self.match_kw("outer")
                self.expect_kw("join")
                kind = "left"
            elif self.match_kw("cross"):
                self.expect_kw("join")
                kind = "cross"
            elif self.is_kw("right") or self.is_kw("full"):
                raise _unsupported("RIGHT/FULL OUTER JOIN is not supported in v1")
            elif self.is_kw("natural"):
                raise _unsupported("NATURAL JOIN is not supported in v1")
            else:
                break
            right = self.parse_from_primary()
            on = None
            if kind != "cross":
                if self.match_kw("on"):
                    on = self.parse_expr()
                elif self.is_kw("using"):
                    raise _unsupported("JOIN ... USING is not supported in v1")
                else:
                    raise _syntax("JOIN requires an ON condition", self.current())
            left = JoinExpr(left, right, kind, on)
        return left

    def parse_from_primary(self):
        if self.match_punct("("):
            if not self.is_kw("select"):
                raise _unsupported("parenthesized joins are not supported in v1")
            select = self.parse_select()
            self.expect_punct(")")
            alias = self._parse_alias()
            return SubqueryRef(select, alias)
        name = self.parse_identifier()
        if self.match_punct("."):
            raise _unsupported("schema-qualified table names are not supported in v1")
        if self.is_punct("("):
            raise _unsupported("table functions are not supported in v1")
        alias = self._parse_alias()
        return TableRef(name, alias)

    # -- DML -----------------------------------------------------------
    def parse_insert(self) -> InsertStmt:
        self.expect_kw("insert")
        self.expect_kw("into")
        table = self.parse_identifier()
        if self.match_punct("."):
            raise _unsupported("schema-qualified table names are not supported")
        alias = None
        if self.match_kw("as"):
            alias = self.parse_identifier()
        columns: list[str] | None = None
        if self.match_punct("("):
            columns = [self.parse_identifier()]
            while self.match_punct(","):
                columns.append(self.parse_identifier())
            self.expect_punct(")")
        if self.is_kw("select"):
            raise _unsupported("INSERT ... SELECT is not supported in v1")
        if self.match_kw("default"):
            self.expect_kw("values")
            if columns is not None:
                raise _unsupported("column list with DEFAULT VALUES is not supported")
            rows: list[list] = [[]]
            default_values = True
        else:
            self.expect_kw("values")
            default_values = False
            rows = []
            while True:
                self.expect_punct("(")
                row = [self._parse_insert_value()]
                while self.match_punct(","):
                    row.append(self._parse_insert_value())
                self.expect_punct(")")
                rows.append(row)
                if not self.match_punct(","):
                    break
        returning = None
        if self.match_kw("returning"):
            returning = self.parse_select_list()
        if self.is_kw("on") or self.is_kw("overriding"):
            raise _unsupported("INSERT ... ON CONFLICT/OVERRIDING is not supported in v1")
        if default_values:
            # Represent DEFAULT VALUES as a row of DefaultExpr markers.  The
            # executor expands the markers to the target table's columns.
            rows = [[DefaultExpr()]]
        return InsertStmt(
            table=table,
            columns=columns,
            rows=rows,
            alias=alias,
            returning=returning,
        )

    def _parse_insert_value(self):
        if self.match_kw("default"):
            return DefaultExpr()
        return self.parse_expr()

    def parse_update(self) -> UpdateStmt:
        self.expect_kw("update")
        self.match_kw("only")
        table = self.parse_identifier()
        if self.match_punct("."):
            raise _unsupported("schema-qualified table names are not supported")
        alias = self._parse_alias()
        self.expect_kw("set")
        assignments: list[Assignment] = []
        while True:
            column = self.parse_identifier()
            if self.is_punct("."):
                raise _unsupported("qualified assignment targets are not supported")
            self.expect_op("=")
            if self.match_kw("default"):
                expr = DefaultExpr()
            else:
                expr = self.parse_expr()
            assignments.append(Assignment(column, expr))
            if not self.match_punct(","):
                break
        where = None
        if self.match_kw("where"):
            where = self.parse_expr()
        returning = None
        if self.match_kw("returning"):
            returning = self.parse_select_list()
        if self.is_kw("from"):
            raise _unsupported("UPDATE ... FROM is not supported in v1")
        return UpdateStmt(table, alias, assignments, where, returning)

    def parse_delete(self) -> DeleteStmt:
        self.expect_kw("delete")
        self.expect_kw("from")
        self.match_kw("only")
        table = self.parse_identifier()
        if self.match_punct("."):
            raise _unsupported("schema-qualified table names are not supported")
        alias = self._parse_alias()
        where = None
        if self.match_kw("where"):
            where = self.parse_expr()
        returning = None
        if self.match_kw("returning"):
            returning = self.parse_select_list()
        if self.is_kw("using"):
            raise _unsupported("DELETE ... USING is not supported in v1")
        return DeleteStmt(table, alias, where, returning)

    # -- DDL -----------------------------------------------------------
    def parse_create(self):
        self.expect_kw("create")
        if self.match_kw("unique"):
            self.expect_kw("index")
            return self.parse_create_index(unique=True)
        if self.match_kw("index"):
            return self.parse_create_index(unique=False)
        if self.match_kw("table"):
            return self.parse_create_table()
        if self.match_kw("view"):
            return self.parse_create_view()
        token = self.current()
        if token is not None and token.kind == "WORD":
            if token.value in ("temp", "temporary", "unlogged", "or", "global", "local"):
                raise _unsupported("this CREATE variant is not supported in v1")
            raise _unsupported(f"CREATE {token.value.upper()} is not supported in v1")
        raise _syntax("syntax error after CREATE", token)

    def parse_create_table(self) -> CreateTableStmt:
        if_not_exists = False
        if self.is_kw("if"):
            self.advance()
            self.expect_kw("not")
            self.expect_kw("exists")
            if_not_exists = True
        name = self.parse_identifier()
        if self.match_punct("."):
            raise _unsupported("schema-qualified table names are not supported")
        if self.match_kw("as"):
            raise _unsupported("CREATE TABLE AS is not supported in v1")
        self.expect_punct("(")
        columns: list[ColumnSpec] = []
        table_constraints: list = []
        if self.match_punct(")"):
            raise _syntax("table must have at least one column", self.current())
        while True:
            if (
                self.is_kw("constraint")
                or self.is_kw("primary")
                or self.is_kw("unique")
                or self.is_kw("check")
                or self.is_kw("foreign")
            ):
                table_constraints.append(self._parse_table_constraint())
            else:
                columns.append(self._parse_column_spec())
            if self.match_punct(","):
                continue
            break
        self.expect_punct(")")
        return CreateTableStmt(
            name=name,
            columns=columns,
            table_constraints=table_constraints,
            if_not_exists=if_not_exists,
        )

    def _parse_column_spec(self) -> ColumnSpec:
        name = self.parse_identifier()
        type_spec = self.parse_type_spec()
        spec = ColumnSpec(name=name, type_spec=type_spec)
        while not self.is_punct(",") and not self.is_punct(")"):
            constraint_name: str | None = None
            if self.match_kw("constraint"):
                constraint_name = self.parse_identifier()
            if self.match_kw("not"):
                self.expect_kw("null")
                spec.not_null = True
                continue
            if self.match_kw("null"):
                continue
            if self.match_kw("default"):
                if spec.default_sql is not None:
                    raise _syntax("multiple default values specified for column", self.current())
                start = self.pos
                self.parse_expr()
                spec.default_sql = tokens_to_sql(self.tokens[start : self.pos])
                continue
            if self.match_kw("primary"):
                self.expect_kw("key")
                spec.primary_key = True
                continue
            if self.match_kw("unique"):
                spec.constraints.append(
                    ConstraintSpec(
                        kind="unique", name=constraint_name, columns=[name]
                    )
                )
                continue
            if self.match_kw("check"):
                self.expect_punct("(")
                start = self.pos
                expr = self.parse_expr()
                expr_sql = tokens_to_sql(self.tokens[start : self.pos])
                self.expect_punct(")")
                spec.constraints.append(
                    ConstraintSpec(
                        kind="check",
                        name=constraint_name,
                        expr_sql=expr_sql,
                    )
                )
                continue
            if self.match_kw("references"):
                ref_table = self.parse_identifier()
                if self.match_punct("."):
                    raise _unsupported("schema-qualified table names are not supported")
                ref_columns = None
                if self.match_punct("("):
                    ref_columns = [self.parse_identifier()]
                    while self.match_punct(","):
                        ref_columns.append(self.parse_identifier())
                    self.expect_punct(")")
                self._parse_reference_actions()
                spec.constraints.append(
                    ConstraintSpec(
                        kind="foreign_key",
                        name=constraint_name,
                        columns=[name],
                        ref_table=ref_table,
                        ref_columns=ref_columns,
                    )
                )
                continue
            token = self.current()
            if token is not None and token.kind == "WORD" and token.value in (
                "collate",
                "generated",
                "identity",
            ):
                raise _unsupported(f"column option {token.value.upper()} is not supported")
            raise _syntax("invalid column constraint", token)
        return spec

    def _parse_reference_actions(self) -> None:
        if self.match_kw("match"):
            if self.match_kw("simple"):
                pass
            else:
                raise _unsupported("only MATCH SIMPLE is supported for foreign keys")
        while True:
            if self.match_kw("on"):
                if not (self.match_kw("delete") or self.match_kw("update")):
                    raise _syntax("expected DELETE or UPDATE after ON", self.current())
                if self.match_kw("no"):
                    self.expect_kw("action")
                elif self.match_kw("restrict"):
                    pass
                else:
                    raise _unsupported(
                        "only NO ACTION / RESTRICT foreign-key actions are supported in v1"
                    )
                continue
            if self.is_kw("deferrable") or self.is_kw("not") and self.is_kw("deferrable", 1):
                raise _unsupported("deferrable constraints are not supported in v1")
            if self.is_kw("initially"):
                raise _unsupported("deferrable constraints are not supported in v1")
            break

    def _parse_table_constraint(self):
        name: str | None = None
        if self.match_kw("constraint"):
            name = self.parse_identifier()
        if self.match_kw("primary"):
            self.expect_kw("key")
            columns = self._parse_name_list()
            return PrimaryKeyConstraint(name, columns)
        if self.match_kw("unique"):
            if self.is_kw("nulls"):
                raise _unsupported("UNIQUE NULLS NOT DISTINCT is not supported")
            columns = self._parse_name_list()
            return UniqueConstraint(name, columns)
        if self.match_kw("check"):
            self.expect_punct("(")
            start = self.pos
            self.parse_expr()
            expr_sql = tokens_to_sql(self.tokens[start : self.pos])
            self.expect_punct(")")
            return CheckConstraint(name, expr_sql)
        if self.match_kw("foreign"):
            self.expect_kw("key")
            columns = self._parse_name_list()
            self.expect_kw("references")
            ref_table = self.parse_identifier()
            if self.match_punct("."):
                raise _unsupported("schema-qualified table names are not supported")
            ref_columns = None
            if self.match_punct("("):
                ref_columns = self._parse_name_list()
            self._parse_reference_actions()
            return ForeignKeyConstraint(name, columns, ref_table, ref_columns)
        raise _unsupported("unsupported table constraint")

    def _parse_name_list(self) -> list[str]:
        self.expect_punct("(")
        names = [self.parse_identifier()]
        while self.match_punct(","):
            names.append(self.parse_identifier())
        self.expect_punct(")")
        return names

    def parse_create_index(self, unique: bool) -> CreateIndexStmt:
        if self.match_kw("concurrently"):
            raise _unsupported("CREATE INDEX CONCURRENTLY is not supported in v1")
        if_not_exists = False
        if self.is_kw("if"):
            self.advance()
            self.expect_kw("not")
            self.expect_kw("exists")
            if_not_exists = True
        name: str | None = None
        if not self.is_kw("on"):
            name = self.parse_identifier()
        self.expect_kw("on")
        table = self.parse_identifier()
        if self.match_punct("."):
            raise _unsupported("schema-qualified table names are not supported")
        if self.match_kw("using"):
            method = self.parse_identifier()
            if method != "btree":
                raise _unsupported("only the default btree index method is supported")
        self.expect_punct("(")
        columns: list[str] = []
        while True:
            column = self.parse_identifier()
            if self.is_punct("("):
                raise _unsupported("expression indexes are not supported in v1")
            columns.append(column)
            if self.match_kw("asc"):
                pass
            elif self.match_kw("desc"):
                raise _unsupported("descending indexes are not supported in v1")
            if self.match_kw("nulls"):
                if self.match_kw("first"):
                    raise _unsupported("NULLS FIRST indexes are not supported in v1")
                self.expect_kw("last")
            if self.is_kw("collate") or self.is_kw("include") or self.is_kw("where"):
                raise _unsupported("collation/include/predicate indexes are not supported")
            if not self.match_punct(","):
                break
        self.expect_punct(")")
        if self.is_kw("where") or self.is_kw("include") or self.is_kw("with"):
            raise _unsupported("partial/covering indexes are not supported in v1")
        return CreateIndexStmt(
            name=name,
            table=table,
            columns=columns,
            unique=unique,
            if_not_exists=if_not_exists,
        )

    def parse_create_view(self) -> CreateViewStmt:
        if_not_exists = False
        if self.is_kw("if"):
            self.advance()
            self.expect_kw("not")
            self.expect_kw("exists")
            if_not_exists = True
        name = self.parse_identifier()
        if self.match_punct("."):
            raise _unsupported("schema-qualified view names are not supported")
        if self.is_punct("("):
            raise _unsupported("explicit view column lists are not supported in v1")
        self.expect_kw("as")
        start = self.pos
        select = self.parse_select()
        definition_sql = tokens_to_sql(self.tokens[start : self.pos])
        if self.is_kw("with"):
            raise _unsupported("WITH CHECK OPTION is not supported in v1")
        return CreateViewStmt(
            name=name,
            select=select,
            definition_sql=definition_sql,
            if_not_exists=if_not_exists,
        )

    def parse_drop(self):
        self.expect_kw("drop")
        if self.match_kw("table"):
            return self._parse_drop_common(DropTableStmt)
        if self.match_kw("index"):
            if self.is_kw("concurrently"):
                raise _unsupported("DROP INDEX CONCURRENTLY is not supported in v1")
            return self._parse_drop_common(DropIndexStmt)
        if self.match_kw("view"):
            return self._parse_drop_common(DropViewStmt)
        token = self.current()
        if token is not None and token.kind == "WORD":
            raise _unsupported(f"DROP {token.value.upper()} is not supported in v1")
        raise _syntax("syntax error after DROP", token)

    def _parse_drop_common(self, cls):
        if_exists = False
        if self.is_kw("if"):
            self.advance()
            self.expect_kw("exists")
            if_exists = True
        names = [self.parse_identifier()]
        while self.match_punct(","):
            names.append(self.parse_identifier())
        cascade = False
        if self.match_kw("cascade"):
            cascade = True
        elif self.match_kw("restrict"):
            cascade = False
        return cls(names=names, if_exists=if_exists, cascade=cascade)


def parse_statement(tokens: list[Token]):
    parser = Parser(tokens)
    return parser.parse_statement()


def parse_expression(tokens: list[Token]):
    parser = Parser(tokens)
    expr = parser.parse_expr()
    parser._finish()
    return expr


def parse_select(tokens: list[Token]) -> SelectStmt:
    parser = Parser(tokens)
    stmt = parser.parse_select()
    parser._finish()
    return stmt
