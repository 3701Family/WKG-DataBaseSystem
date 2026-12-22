"""PostgreSQL-style lexer for the supported SQL subset.

The lexer folds unquoted identifiers to lower case, preserves quoted
identifiers, decodes SQL string literals, skips line/block comments and emits
``$n`` parameter tokens only outside literals, quoted identifiers and comments.
"""

from __future__ import annotations

from dataclasses import dataclass

from db_service.common.errors import SqlError
from db_service.sql import sql_errors


@dataclass(frozen=True)
class Token:
    kind: str  # WORD, INT, NUMERIC, STRING, PARAM, OP, PUNCT
    value: str
    raw: str
    pos: int
    quoted: bool = False


_MULTI_CHAR_OPS = ("::", "||", "<>", "!=", "<=", ">=")
_SINGLE_CHAR_OPS = set("+-*/%<>=~!@#&|^`?:")
_PUNCT = set("()[],.;")


def _syntax(message: str, near: str | None = None) -> SqlError:
    if near is not None:
        message = f'{message} at or near "{near}"'
    return SqlError(sql_errors.SYNTAX_ERROR, message)


def tokenize(sql: str) -> list[Token]:
    if not isinstance(sql, str):
        raise TypeError("sql must be a string")
    tokens: list[Token] = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch.isspace():
            i += 1
            continue
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            i += 2
            while i < n and sql[i] not in "\r\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            start = i
            i += 2
            depth = 1
            while i < n and depth:
                if sql.startswith("/*", i):
                    depth += 1
                    i += 2
                elif sql.startswith("*/", i):
                    depth -= 1
                    i += 2
                else:
                    i += 1
            if depth:
                raise SqlError(sql_errors.SYNTAX_ERROR, "unterminated /* comment")
            continue

        start = i
        if ch == "'":
            i += 1
            chars: list[str] = []
            closed = False
            while i < n:
                if sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        chars.append("'")
                        i += 2
                        continue
                    i += 1
                    closed = True
                    break
                chars.append(sql[i])
                i += 1
            if not closed:
                raise SqlError(sql_errors.SYNTAX_ERROR, "unterminated quoted string")
            tokens.append(Token("STRING", "".join(chars), sql[start:i], start))
            continue
        if ch == '"':
            i += 1
            chars = []
            closed = False
            while i < n:
                if sql[i] == '"':
                    if i + 1 < n and sql[i + 1] == '"':
                        chars.append('"')
                        i += 2
                        continue
                    i += 1
                    closed = True
                    break
                chars.append(sql[i])
                i += 1
            if not closed:
                raise SqlError(sql_errors.SYNTAX_ERROR, "unterminated quoted identifier")
            value = "".join(chars)
            if value == "":
                raise SqlError(
                    sql_errors.SYNTAX_ERROR, "zero-length delimited identifier"
                )
            tokens.append(Token("WORD", value, sql[start:i], start, quoted=True))
            continue
        if ch == "$":
            if i + 1 < n and sql[i + 1].isdigit():
                i += 1
                while i < n and sql[i].isdigit():
                    i += 1
                tokens.append(Token("PARAM", sql[start + 1 : i], sql[start:i], start))
                continue
            if i + 1 < n and (sql[i + 1].isalpha() or sql[i + 1] == "_"):
                raise SqlError(
                    sql_errors.FEATURE_NOT_SUPPORTED,
                    "dollar-quoted strings are not supported",
                )
            raise SqlError(
                sql_errors.SYNTAX_ERROR,
                f'syntax error at or near "$"',
            )
        if ch.isdigit() or (ch == "." and i + 1 < n and sql[i + 1].isdigit()):
            has_dot = False
            has_exp = False
            if ch != ".":
                while i < n and sql[i].isdigit():
                    i += 1
            if i < n and sql[i] == ".":
                has_dot = True
                i += 1
                while i < n and sql[i].isdigit():
                    i += 1
            if i < n and sql[i] in "eE":
                has_exp = True
                i += 1
                if i < n and sql[i] in "+-":
                    i += 1
                exp_start = i
                while i < n and sql[i].isdigit():
                    i += 1
                if i == exp_start:
                    raise _syntax("trailing junk after numeric literal", sql[start:i])
            if i < n and (sql[i].isalpha() or sql[i] == "_"):
                while i < n and (sql[i].isalnum() or sql[i] in "_$"):
                    i += 1
                raise _syntax("trailing junk after numeric literal", sql[start:i])
            kind = "NUMERIC" if (has_dot or has_exp) else "INT"
            tokens.append(Token(kind, sql[start:i], sql[start:i], start))
            continue
        if ch.isalpha() or ch == "_" or ord(ch) >= 128:
            i += 1
            while i < n and (sql[i].isalnum() or sql[i] in "_$" or ord(sql[i]) >= 128):
                i += 1
            raw = sql[start:i]
            tokens.append(Token("WORD", raw.lower(), raw, start))
            continue
        matched = False
        for op in _MULTI_CHAR_OPS:
            if sql.startswith(op, i):
                tokens.append(Token("OP", op, op, start))
                i += len(op)
                matched = True
                break
        if matched:
            continue
        if ch in _PUNCT:
            tokens.append(Token("PUNCT", ch, ch, start))
            i += 1
            continue
        if ch in _SINGLE_CHAR_OPS:
            tokens.append(Token("OP", ch, ch, start))
            i += 1
            continue
        if ch == "\\":
            raise SqlError(
                sql_errors.FEATURE_NOT_SUPPORTED,
                "psql meta-commands and backslash escapes are not supported",
            )
        raise SqlError(
            sql_errors.SYNTAX_ERROR,
            f'syntax error at or near "{ch}"',
        )
    return tokens


def split_statements(sql: str) -> list[list[Token]]:
    """Split on top-level semicolons and discard empty statements."""

    tokens = tokenize(sql)
    statements: list[list[Token]] = []
    current: list[Token] = []
    for token in tokens:
        if token.kind == "PUNCT" and token.value == ";":
            if current:
                statements.append(current)
                current = []
        else:
            current.append(token)
    if current:
        statements.append(current)
    return statements


def _split_raw_chunks(sql: str) -> list[str]:
    """Split on semicolons outside strings, quoted identifiers and comments.

    The splitter is deliberately tolerant: an unterminated string/comment is
    left in the final chunk so the real lexer reports the syntax error at the
    correct non-empty statement index.
    """

    chunks: list[str] = []
    start = 0
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'":
            i += 1
            while i < n:
                if sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue
        if ch == '"':
            i += 1
            while i < n:
                if sql[i] == '"':
                    if i + 1 < n and sql[i + 1] == '"':
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            i += 2
            while i < n and sql[i] not in "\r\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            depth = 1
            i += 2
            while i < n and depth:
                if sql.startswith("/*", i):
                    depth += 1
                    i += 2
                elif sql.startswith("*/", i):
                    depth -= 1
                    i += 2
                else:
                    i += 1
            continue
        if ch == ";":
            chunks.append(sql[start:i])
            start = i + 1
            i += 1
            continue
        i += 1
    chunks.append(sql[start:])
    return chunks


def split_statements_reporting(
    sql: str,
) -> tuple[list[list[Token]], SqlError | None, int | None]:
    """Split a script while reporting the non-empty index of a lexer error."""

    statements: list[list[Token]] = []
    for chunk in _split_raw_chunks(sql):
        try:
            tokens = tokenize(chunk)
        except SqlError as exc:
            return statements, exc, len(statements)
        if tokens:
            statements.append(tokens)
    return statements, None, None


def tokens_to_sql(tokens: list[Token]) -> str:
    """Reconstruct a semantically equivalent SQL fragment from tokens."""

    return " ".join(token.raw for token in tokens)
