"""Client-side accumulation of complete SQL statements from interactive input.

The server remains authoritative for SQL parsing.  This scanner only decides
whether a top-level semicolon has been typed outside string literals, quoted
identifiers and comments, so interactive multi-line input can be sent one
statement at a time.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class SplitResult:
    statements: list[str]
    remainder: str
    has_code: bool
    incomplete: bool


def split_complete_statements(text: str) -> SplitResult:
    statements: list[str] = []
    n = len(text)
    i = 0
    start = 0
    has_code = False
    state = "normal"  # normal, single, double, line_comment, block_comment
    block_depth = 0

    while i < n:
        ch = text[i]
        if state == "normal":
            if ch == "'":
                state = "single"
                has_code = True
                i += 1
            elif ch == '"':
                state = "double"
                has_code = True
                i += 1
            elif ch == "-" and i + 1 < n and text[i + 1] == "-":
                state = "line_comment"
                i += 2
            elif ch == "/" and i + 1 < n and text[i + 1] == "*":
                state = "block_comment"
                block_depth = 1
                i += 2
            elif ch == ";":
                if has_code:
                    statements.append(text[start : i + 1].strip())
                start = i + 1
                has_code = False
                i += 1
            else:
                if not ch.isspace():
                    has_code = True
                i += 1
        elif state == "single":
            if ch == "'":
                if i + 1 < n and text[i + 1] == "'":
                    i += 2
                else:
                    state = "normal"
                    i += 1
            else:
                i += 1
        elif state == "double":
            if ch == '"':
                if i + 1 < n and text[i + 1] == '"':
                    i += 2
                else:
                    state = "normal"
                    i += 1
            else:
                i += 1
        elif state == "line_comment":
            if ch in "\r\n":
                state = "normal"
            i += 1
        else:  # block_comment
            if text.startswith("/*", i):
                block_depth += 1
                i += 2
            elif text.startswith("*/", i):
                block_depth -= 1
                i += 2
                if block_depth == 0:
                    state = "normal"
            else:
                i += 1

    remainder = text[start:]
    incomplete = state in ("single", "double", "block_comment")
    return SplitResult(
        statements=statements,
        remainder=remainder,
        has_code=has_code,
        incomplete=incomplete,
    )


class SqlInputBuffer:
    """Accumulates lines and yields statements that end with a complete ``;``."""

    def __init__(self) -> None:
        self._buffer = ""
        self._has_code = False

    @property
    def pending(self) -> bool:
        return bool(self._buffer)

    def clear(self) -> None:
        self._buffer = ""
        self._has_code = False

    def feed(self, line: str) -> list[str]:
        self._buffer += line + "\n"
        result = split_complete_statements(self._buffer)
        self._buffer = (
            result.remainder
            if (result.has_code or result.incomplete)
            else ""
        )
        self._has_code = result.has_code
        return result.statements

    def flush(self) -> list[str]:
        """Return a final statement without a trailing semicolon (EOF/-c)."""

        if not self._has_code:
            self.clear()
            return []
        text = self._buffer.strip()
        self.clear()
        return [text] if text else []
