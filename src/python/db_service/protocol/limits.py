"""Default protocol limits.

The authoritative effective values come from the running service's
``Config`` and are reported by ``GET /api/v1/health``.
"""

from __future__ import annotations

MAX_REQUEST_BYTES = 1_048_576
MAX_ROWS = 10_000
DEFAULT_MAX_ROWS = 1_000
