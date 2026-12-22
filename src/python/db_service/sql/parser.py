"""Recursive-descent parser for the v1 PostgreSQL-style SQL subset.

Unsupported PostgreSQL features are reported as ``0A000`` where they are
recognisable; malformed input is ``42601``.
"""

from __future__ import annotations

from db_service.common.errors import SqlError
from db_service.sql import sql_errors
from db_service.sql.lexer import Token, tokens_to_sql
from db_service.sql.nodes import (
    AlterTableStmt,
    Assignment,
    Between,
    BinaryOp,
    Cast,
    CheckConstraint,
    ColumnRef,
    ColumnSpec,
    ConstraintSpec,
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
    ExistsExpr,
    ForeignKeyConstraint,
    FuncCall,
    GrantStmt,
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
    SetOpStmt,
    RoleStmt,
    SavepointStmt,
    SequenceOptions,
    SetStmt,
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
    "current_user",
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
        elif word == "alter":
            stmt = self.parse_alter()
        elif word in ("grant", "revoke"):
            stmt = self.parse_grant(word)
        elif word == "savepoint":
            self.advance()
            name = self.parse_identifier()
            self._finish()
            stmt = SavepointStmt("savepoint", name)
        elif word == "release":
            self.advance()
            self.match_kw("savepoint")
            name = self.parse_identifier()
            self._finish()
            stmt = SavepointStmt("release", name)
        elif word in ("set", "show", "reset"):
            stmt = self.parse_set_command(word)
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
            if self.match_kw("to"):
                self.match_kw("savepoint")
                name = self.parse_identifier()
                self._finish()
                stmt = SavepointStmt("rollback_to", name)
                return stmt
            if self.is_kw("prepared"):
                raise _unsupported("ROLLBACK PREPARED is not supported")
            if not self.match_kw("work"):
                self.match_kw("transaction")
            self._finish()
            stmt = TxStmt("rollback")
        elif word in ("savepoint", "release"):
            raise _unsupported(f"{word.upper()} is not supported")
        elif word == "with":
            stmt = self.parse_with_select()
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
    def parse_with_select(self):
        self.expect_kw("with")
        if self.match_kw("recursive"):
            raise _unsupported("recursive CTEs are not supported")
        ctes = []
        while True:
            name = self.parse_identifier()
            column_names = None
            if self.match_punct("("):
                column_names = [self.parse_identifier()]
                while self.match_punct(","):
                    column_names.append(self.parse_identifier())
                self.expect_punct(")")
            self.expect_kw("as")
            self.expect_punct("(")
            query = self.parse_select()
            self.expect_punct(")")
            ctes.append((name, column_names, query))
            if not self.match_punct(","):
                break
        main = self.parse_select()
        if isinstance(main, SelectStmt):
            main.ctes = ctes
            return main
        raise _unsupported("set operations after WITH are not supported")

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
                if value in ("current_date", "current_timestamp", "localtimestamp", "current_user"):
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
        for_update = False
        if self.match_kw("for"):
            if self.match_kw("update"):
                for_update = True
            else:
                raise _unsupported("only FOR UPDATE row locking is supported")
        if self.is_kw("into"):
            raise _unsupported("SELECT INTO is not supported in v1")
        stmt = SelectStmt(
            items=items,
            from_items=from_items,
            where=where,
            group_by=group_by,
            having=having,
            order_by=order_by,
            limit=limit,
            offset=offset,
            distinct=distinct,
            for_update=for_update,
        )
        while self.is_kw("union") or self.is_kw("intersect") or self.is_kw("except"):
            kind = self.current().value.lower()
            self.advance()
            all_rows = self.match_kw("all")
            right = self.parse_select()
            stmt = SetOpStmt(kind=kind, all=all_rows, left=stmt, right=right)
        return stmt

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
            elif self.match_kw("right"):
                self.match_kw("outer")
                self.expect_kw("join")
                kind = "right"
            elif self.match_kw("full"):
                self.match_kw("outer")
                self.expect_kw("join")
                kind = "full"
            elif self.match_kw("cross"):
                self.expect_kw("join")
                kind = "cross"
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

    def parse_object_name(self) -> str:
        name = self.parse_identifier()
        if self.match_punct("."):
            name = name + "." + self.parse_identifier()
        return name

    def _parse_any_word(self) -> str:
        token = self.current()
        if token is None or token.kind != "WORD":
            raise _syntax("expected identifier", token)
        self.pos += 1
        return token.value if token.quoted else token.value.lower()

    def parse_from_primary(self):
        if self.match_punct("("):
            if not self.is_kw("select"):
                raise _unsupported("parenthesized joins are not supported in v1")
            select = self.parse_select()
            self.expect_punct(")")
            alias = self._parse_alias()
            return SubqueryRef(select, alias)
        name = self.parse_object_name()
        if self.is_punct("("):
            raise _unsupported("table functions are not supported in v1")
        alias = self._parse_alias()
        return TableRef(name, alias)

    # -- DML -----------------------------------------------------------
    def parse_insert(self) -> InsertStmt:
        self.expect_kw("insert")
        self.expect_kw("into")
        table = self.parse_object_name()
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
            rows: list[list] = []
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
        return InsertStmt(
            table=table,
            columns=columns,
            rows=rows,
            alias=alias,
            returning=returning,
            default_values=default_values,
        )

    def _parse_insert_value(self):
        if self.match_kw("default"):
            return DefaultExpr()
        return self.parse_expr()

    def parse_update(self) -> UpdateStmt:
        self.expect_kw("update")
        self.match_kw("only")
        table = self.parse_object_name()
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
        table = self.parse_object_name()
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
        if self.match_kw("schema"):
            return self.parse_create_schema()
        if self.match_kw("user"):
            return self.parse_create_role(True)
        if self.match_kw("role"):
            return self.parse_create_role(False)
        if self.match_kw("sequence"):
            return self.parse_create_sequence()
        if self.match_kw("function"):
            return self.parse_create_function()
        if self.match_kw("trigger"):
            return self.parse_create_trigger()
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
        name = self.parse_object_name()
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
        while not self.at_end() and not self.is_punct(",") and not self.is_punct(")"):
            constraint_name: str | None = None
            if self.match_kw("constraint"):
                constraint_name = self.parse_identifier()
            if self.match_kw("generated"):
                if self.match_kw("always"):
                    spec.identity = "ALWAYS"
                elif self.match_kw("by"):
                    self.expect_kw("default")
                    spec.identity = "BY DEFAULT"
                else:
                    raise _syntax("expected ALWAYS or BY DEFAULT after GENERATED", self.current())
                self.expect_kw("as")
                self.expect_kw("identity")
                if self.match_punct("("):
                    depth = 1
                    while depth:
                        tok = self.current()
                        if tok is None:
                            raise _syntax("unterminated identity options", tok)
                        self.advance()
                        if tok.kind == "PUNCT" and tok.value == "(":
                            depth += 1
                        elif tok.kind == "PUNCT" and tok.value == ")":
                            depth -= 1
                continue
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
                on_delete, on_update = self._parse_reference_actions()
                spec.constraints.append(
                    ConstraintSpec(
                        kind="foreign_key",
                        name=constraint_name,
                        columns=[name],
                        ref_table=ref_table,
                        ref_columns=ref_columns,
                        on_delete=on_delete,
                        on_update=on_update,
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

    def _parse_reference_actions(self) -> tuple[str, str]:
        on_delete = "NO ACTION"
        on_update = "NO ACTION"
        if self.match_kw("match"):
            if self.match_kw("simple"):
                pass
            else:
                raise _unsupported("only MATCH SIMPLE is supported for foreign keys")
        while True:
            if self.match_kw("on"):
                is_delete = self.match_kw("delete")
                is_update = False if is_delete else self.match_kw("update")
                if not (is_delete or is_update):
                    raise _syntax("expected DELETE or UPDATE after ON", self.current())
                if self.match_kw("no"):
                    self.expect_kw("action")
                    action = "NO ACTION"
                elif self.match_kw("restrict"):
                    action = "RESTRICT"
                elif self.match_kw("cascade"):
                    action = "CASCADE"
                elif self.match_kw("set"):
                    if self.match_kw("null"):
                        action = "SET NULL"
                    elif self.match_kw("default"):
                        action = "SET DEFAULT"
                    else:
                        raise _syntax("expected NULL or DEFAULT after SET", self.current())
                else:
                    raise _unsupported(
                        "unsupported foreign-key action"
                    )
                if is_delete:
                    on_delete = action
                else:
                    on_update = action
                continue
            if self.is_kw("deferrable") or self.is_kw("not") and self.is_kw("deferrable", 1):
                raise _unsupported("deferrable constraints are not supported in v1")
            if self.is_kw("initially"):
                raise _unsupported("deferrable constraints are not supported in v1")
            break
        return on_delete, on_update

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
            if self.is_punct("("):
                ref_columns = self._parse_name_list()
            on_delete, on_update = self._parse_reference_actions()
            return ForeignKeyConstraint(name, columns, ref_table, ref_columns, on_delete, on_update)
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
            name = self.parse_object_name()
        self.expect_kw("on")
        table = self.parse_object_name()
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
        name = self.parse_object_name()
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

    # -- v2 DDL and session syntax ------------------------------------
    def parse_create_schema(self) -> CreateSchemaStmt:
        if_not_exists = False
        if self.is_kw("if"):
            self.advance(); self.expect_kw("not"); self.expect_kw("exists")
            if_not_exists = True
        name = self.parse_identifier()
        owner = None
        if self.match_kw("authorization"):
            owner = self.parse_identifier()
        return CreateSchemaStmt(name=name, if_not_exists=if_not_exists, owner=owner)

    def parse_create_role(self, is_user: bool) -> RoleStmt:
        if_exists = False
        if self.is_kw("if"):
            self.advance(); self.expect_kw("not"); self.expect_kw("exists")
            if_exists = True
        name = self.parse_identifier()
        password = None
        self.match_kw("with")
        while not self.at_end():
            if self.match_kw("password"):
                tok = self.current()
                if tok is None or tok.kind != "STRING":
                    raise _syntax("PASSWORD requires a string literal", tok)
                self.advance(); password = tok.value
            elif self.match_kw("enable"):
                pass
            elif self.match_kw("disable"):
                pass
            else:
                raise _syntax("unsupported role option", self.current())
        if is_user and password is None:
            raise _syntax("CREATE USER requires PASSWORD", self.current())
        return RoleStmt(
            kind="create_user" if is_user else "create_role",
            name=name, password=password, if_exists=if_exists,
        )

    def parse_alter(self):
        self.expect_kw("alter")
        if self.match_kw("table"):
            return self.parse_alter_table()
        if self.match_kw("user"):
            name = self.parse_identifier()
            self.match_kw("with")
            if self.match_kw("password"):
                tok = self.current()
                if tok is None or tok.kind != "STRING":
                    raise _syntax("PASSWORD requires a string literal", tok)
                self.advance()
                return RoleStmt("alter_user", name, password=tok.value)
            if self.match_kw("enable"):
                return RoleStmt("alter_user", name, disabled=False)
            if self.match_kw("disable"):
                return RoleStmt("alter_user", name, disabled=True)
            raise _syntax("expected PASSWORD, ENABLE or DISABLE", self.current())
        raise _unsupported("only ALTER TABLE and ALTER USER are supported")

    def parse_alter_table(self) -> AlterTableStmt:
        self.match_kw("only")
        table = self.parse_object_name()
        if self.match_kw("add"):
            if self.match_kw("column"):
                pass
            if_not_exists = False
            if self.is_kw("if"):
                self.advance(); self.expect_kw("not"); self.expect_kw("exists")
                if_not_exists = True
            if self.is_kw("constraint") or self.is_kw("primary") or self.is_kw("unique") or self.is_kw("check") or self.is_kw("foreign"):
                constraint = self._parse_table_constraint()
                return AlterTableStmt(table, "add_constraint", constraint=constraint)
            spec = self._parse_column_spec()
            return AlterTableStmt(table, "add_column", constraint=spec, if_exists=if_not_exists)
        if self.match_kw("drop"):
            if self.match_kw("constraint"):
                if_exists = False
                if self.is_kw("if"):
                    self.advance(); self.expect_kw("exists"); if_exists = True
                name = self.parse_identifier()
                cascade = self.match_kw("cascade")
                if not cascade:
                    self.match_kw("restrict")
                return AlterTableStmt(table, "drop_constraint", constraint_name=name, if_exists=if_exists, cascade=cascade)
            self.match_kw("column")
            if_exists = False
            if self.is_kw("if"):
                self.advance(); self.expect_kw("exists"); if_exists = True
            name = self.parse_identifier()
            cascade = self.match_kw("cascade")
            if not cascade:
                self.match_kw("restrict")
            return AlterTableStmt(table, "drop_column", column=name, if_exists=if_exists, cascade=cascade)
        if self.match_kw("rename"):
            if self.match_kw("to"):
                return AlterTableStmt(table, "rename_table", new_name=self.parse_identifier())
            self.match_kw("column")
            old = self.parse_identifier()
            self.expect_kw("to")
            return AlterTableStmt(table, "rename_column", column=old, new_name=self.parse_identifier())
        if self.match_kw("alter"):
            self.match_kw("column")
            column = self.parse_identifier()
            if self.match_kw("set"):
                if self.match_kw("data"):
                    self.expect_kw("type")
                    return AlterTableStmt(table, "alter_type", column=column, type_spec=self.parse_type_spec())
                if self.match_kw("default"):
                    start = self.pos
                    expr = self.parse_expr()
                    return AlterTableStmt(
                        table, "set_default", column=column,
                        default_expr=expr,
                        default_sql=tokens_to_sql(self.tokens[start:self.pos]),
                    )
                if self.match_kw("not"):
                    self.expect_kw("null")
                    return AlterTableStmt(table, "set_not_null", column=column)
            if self.match_kw("type"):
                return AlterTableStmt(table, "alter_type", column=column, type_spec=self.parse_type_spec())
            if self.match_kw("drop"):
                if self.match_kw("default"):
                    return AlterTableStmt(table, "drop_default", column=column)
                if self.match_kw("not"):
                    self.expect_kw("null")
                    return AlterTableStmt(table, "drop_not_null", column=column)
            raise _syntax("expected SET/DROP/TYPE for ALTER COLUMN", self.current())
        if self.match_kw("owner"):
            self.expect_kw("to")
            return AlterTableStmt(table, "owner", new_name=self.parse_identifier())
        raise _unsupported("this ALTER TABLE action is not supported")

    def parse_grant(self, action: str):
        self.advance()
        revoke_grant_option = False
        if action == "revoke" and self.match_kw("grant"):
            self.expect_kw("option"); self.expect_kw("for")
            revoke_grant_option = True
        raw_privileges: list[str] = []
        column_privileges: list[tuple[str, list[str]]] = []
        while True:
            word = self._parse_any_word()
            if self.match_punct("("):
                cols = [self.parse_identifier()]
                while self.match_punct(","):
                    cols.append(self.parse_identifier())
                self.expect_punct(")")
                column_privileges.append((word.upper(), cols))
            else:
                raw_privileges.append(word)
            if not self.match_punct(","):
                break
        object_type: str | None = None
        objects: list[str] = []
        if self.match_kw("on"):
            if self.current() is not None and self.current().kind == "WORD" and self.current().value.lower() in {"table", "view", "sequence", "schema", "function", "key"}:
                object_type = self._parse_any_word().lower()
            else:
                object_type = "table"
            while True:
                obj = self.parse_object_name()
                if object_type == "function" and self.match_punct("("):
                    depth = 1
                    while depth:
                        tok = self.current()
                        if tok is None:
                            raise _syntax("unterminated function signature", tok)
                        self.advance()
                        if tok.kind == "PUNCT" and tok.value == "(":
                            depth += 1
                        elif tok.kind == "PUNCT" and tok.value == ")":
                            depth -= 1
                objects.append(obj)
                if not self.match_punct(","):
                    break
        if action == "grant":
            self.expect_kw("to")
        else:
            self.expect_kw("from")
        grantees = [self._parse_any_word()]
        while self.match_punct(","):
            grantees.append(self._parse_any_word())
        grant_option = False
        cascade = False
        if action == "grant":
            if self.match_kw("with"):
                self.expect_kw("grant"); self.expect_kw("option")
                grant_option = True
        else:
            if self.match_kw("cascade"):
                cascade = True
            else:
                self.match_kw("restrict")
        privileges = (
            [item.upper() for item in raw_privileges]
            if object_type is not None
            else raw_privileges
        )
        return GrantStmt(
            action=action, privileges=privileges, object_type=object_type,
            objects=objects, grantees=grantees, grant_option=grant_option,
            revoke_grant_option=revoke_grant_option, cascade=cascade,
            column_privileges=column_privileges,
        )

    def parse_create_sequence(self) -> CreateSequenceStmt:
        if_not_exists = False
        if self.is_kw("if"):
            self.advance(); self.expect_kw("not"); self.expect_kw("exists")
            if_not_exists = True
        name = self.parse_object_name()
        options = SequenceOptions()
        while not self.at_end():
            if self.match_kw("increment"):
                self.match_kw("by")
                options.increment = self._parse_signed_int("INCREMENT")
            elif self.match_kw("minvalue"):
                options.min_value = self._parse_signed_int("MINVALUE")
            elif self.match_kw("maxvalue"):
                options.max_value = self._parse_signed_int("MAXVALUE")
            elif self.match_kw("start"):
                self.match_kw("with")
                options.start = self._parse_signed_int("START")
            elif self.match_kw("cycle"):
                options.cycle = True
            elif self.match_kw("no"):
                if self.match_kw("cycle"):
                    options.cycle = False
                elif self.match_kw("minvalue"):
                    options.min_value = None
                elif self.match_kw("maxvalue"):
                    options.max_value = None
                else:
                    raise _syntax("unsupported NO option", self.current())
            else:
                raise _syntax("unsupported sequence option", self.current())
        return CreateSequenceStmt(name=name, options=options, if_not_exists=if_not_exists)

    def _parse_signed_int(self, what: str) -> int:
        sign = -1 if self.match_op("-") else 1
        if sign == 1:
            self.match_op("+")
        tok = self.current()
        if tok is None or tok.kind != "INT":
            raise _syntax(f"{what} requires an integer", tok)
        self.advance()
        return sign * int(tok.value)

    def parse_create_function(self) -> CreateFunctionStmt:
        if self.match_kw("or"):
            self.expect_kw("replace")
        name = self.parse_object_name()
        self.expect_punct("(")
        args: list[tuple[str, TypeSpec, str | None]] = []
        if not self.match_punct(")"):
            while True:
                arg_name = self.parse_identifier()
                arg_type = self.parse_type_spec()
                default_sql = None
                if self.match_kw("default") or self.match_op("="):
                    start = self.pos
                    self.parse_expr()
                    default_sql = tokens_to_sql(self.tokens[start:self.pos])
                args.append((arg_name, arg_type, default_sql))
                if self.match_punct(","):
                    continue
                self.expect_punct(")")
                break
        self.expect_kw("returns")
        return_type = self.parse_type_spec()
        language = "plpgsql"
        body: str | None = None
        volatility = "VOLATILE"
        security = "INVOKER"
        while not self.at_end():
            if self.match_kw("language"):
                language = self._parse_any_word().lower()
            elif self.match_kw("immutable"):
                volatility = "IMMUTABLE"
            elif self.match_kw("stable"):
                volatility = "STABLE"
            elif self.match_kw("volatile"):
                volatility = "VOLATILE"
            elif self.match_kw("security"):
                if self.match_kw("definer"):
                    security = "DEFINER"
                elif self.match_kw("invoker"):
                    security = "INVOKER"
                else:
                    raise _syntax("expected DEFINER or INVOKER", self.current())
            elif self.match_kw("as"):
                tok = self.current()
                if tok is None or tok.kind != "STRING":
                    raise _syntax("function body requires a string literal", tok)
                self.advance()
                body = tok.value
                while self.current() is not None and self.current().kind == "STRING":
                    body += self.current().value
                    self.advance()
            else:
                raise _syntax("unsupported function option", self.current())
        if body is None:
            raise _syntax("CREATE FUNCTION requires AS body", self.current())
        return CreateFunctionStmt(
            name=name, args=args, return_type=return_type, language=language,
            body=body, volatility=volatility, security=security,
        )

    def parse_drop_function(self) -> DropFunctionStmt:
        if_exists = False
        if self.is_kw("if"):
            self.advance(); self.expect_kw("exists"); if_exists = True
        name = self.parse_object_name()
        arg_types: list[TypeSpec] = []
        if self.match_punct("("):
            if not self.match_punct(")"):
                while True:
                    arg_types.append(self.parse_type_spec())
                    if self.match_punct(","):
                        continue
                    self.expect_punct(")")
                    break
        cascade = self.match_kw("cascade")
        if not cascade:
            self.match_kw("restrict")
        return DropFunctionStmt(name=name, arg_types=arg_types, if_exists=if_exists, cascade=cascade)

    def parse_create_trigger(self) -> CreateTriggerStmt:
        if self.is_kw("if"):
            self.advance(); self.expect_kw("not"); self.expect_kw("exists")
        name = self.parse_identifier()
        tok = self.current()
        if tok is None or tok.kind != "WORD" or tok.value.lower() not in ("before", "after"):
            raise _syntax("expected BEFORE or AFTER", tok)
        timing = self._parse_any_word().upper()
        events: list[str] = []
        while True:
            event = self._parse_any_word().upper()
            if event not in ("INSERT", "UPDATE", "DELETE"):
                raise _syntax("invalid trigger event", self.current())
            events.append(event)
            if not self.match_kw("or"):
                break
        self.expect_kw("on")
        table = self.parse_object_name()
        orientation = "STATEMENT"
        if self.match_kw("for"):
            self.expect_kw("each")
            orientation = self._parse_any_word().upper()
            if orientation not in ("ROW", "STATEMENT"):
                raise _syntax("expected ROW or STATEMENT", self.current())
        if self.match_kw("execute"):
            if not (self.match_kw("function") or self.match_kw("procedure")):
                raise _syntax("expected FUNCTION after EXECUTE", self.current())
        else:
            raise _syntax("expected EXECUTE FUNCTION", self.current())
        function_name = self.parse_object_name()
        self.match_punct("("); self.match_punct(")")
        return CreateTriggerStmt(
            name=name, table=table, timing=timing, events=events,
            orientation=orientation, function_name=function_name,
        )

    def parse_drop_trigger(self) -> DropTriggerStmt:
        if_exists = False
        if self.is_kw("if"):
            self.advance(); self.expect_kw("exists"); if_exists = True
        name = self.parse_identifier()
        self.expect_kw("on")
        table = self.parse_object_name()
        cascade = self.match_kw("cascade")
        if not cascade:
            self.match_kw("restrict")
        return DropTriggerStmt(name=name, table=table, if_exists=if_exists, cascade=cascade)

    def _parse_drop_role(self, kind: str) -> RoleStmt:
        if_exists = False
        if self.is_kw("if"):
            self.advance(); self.expect_kw("exists"); if_exists = True
        name = self.parse_identifier()
        cascade = self.match_kw("cascade")
        if not cascade:
            self.match_kw("restrict")
        if self.match_punct(","):
            raise _unsupported("dropping multiple users/roles at once is not supported")
        return RoleStmt(kind=kind, name=name, if_exists=if_exists, cascade=cascade)

    def parse_set_command(self, word: str) -> SetStmt:
        self.advance()
        if word == "show":
            name = self._parse_any_word().lower()
            self._finish()
            return SetStmt(name=name, value=None, is_show=True)
        if word == "reset":
            name = self._parse_any_word().lower()
            self._finish()
            return SetStmt(name=name, value=None, is_reset=True)
        local = self.match_kw("local")
        if not local:
            self.match_kw("session")
        if self.match_kw("transaction"):
            if self.match_kw("read"):
                if self.match_kw("only"):
                    return SetStmt(name="transaction_read_only", value=True, transaction=True, local=local)
                if self.match_kw("write"):
                    return SetStmt(name="transaction_read_only", value=False, transaction=True, local=local)
            if self.match_kw("isolation"):
                self.expect_kw("level")
                parts = [self._parse_any_word().lower()]
                while not self.at_end():
                    parts.append(self._parse_any_word().lower())
                return SetStmt(name="transaction_isolation", value=" ".join(parts), transaction=True, local=local)
            raise _syntax("expected READ ONLY/WRITE or ISOLATION LEVEL", self.current())
        if self.match_kw("role"):
            if self.match_kw("none"):
                role_value = None
            else:
                role_value = self._parse_any_word()
            self._finish()
            return SetStmt(name="role", value=role_value, local=local)
        name = self._parse_any_word().lower()
        if not self.match_op("=") and not self.match_kw("to"):
            raise _syntax("expected TO or =", self.current())
        if name == "search_path":
            values = [self._parse_any_word()]
            while self.match_punct(","):
                values.append(self._parse_any_word())
            self._finish()
            return SetStmt(name=name, value=values, local=local)
        tok = self.current()
        if tok is None:
            raise _syntax("missing SET value", tok)
        if name == "statement_timeout":
            if tok.kind == "INT":
                self.advance(); value = int(tok.value)
            elif tok.kind == "STRING" and tok.value.isdigit():
                self.advance(); value = int(tok.value)
            elif tok.kind == "WORD" and tok.value.lower() in ("default", "reset"):
                self.advance(); value = 0
            else:
                raise _syntax("statement_timeout requires integer milliseconds", tok)
        elif tok.kind in ("STRING", "WORD"):
            self.advance(); value = tok.value
        elif tok.kind == "INT":
            self.advance(); value = int(tok.value)
        else:
            raise _syntax("unsupported SET value", tok)
        self._finish()
        return SetStmt(name=name, value=value, local=local)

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
        if self.match_kw("schema"):
            return self._parse_drop_common(DropSchemaStmt)
        if self.match_kw("user"):
            return self._parse_drop_role("drop_user")
        if self.match_kw("role"):
            return self._parse_drop_role("drop_role")
        if self.match_kw("sequence"):
            return self._parse_drop_common(DropSequenceStmt)
        if self.match_kw("function"):
            return self.parse_drop_function()
        if self.match_kw("trigger"):
            return self.parse_drop_trigger()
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
        names = [self.parse_object_name()]
        while self.match_punct(","):
            names.append(self.parse_object_name())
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
