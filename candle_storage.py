"""PostgreSQL reads for the archived OHLCV datasets."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from decimal import Decimal
from typing import Any, SupportsInt, TYPE_CHECKING

from storage_values import serializable, timestamp

if TYPE_CHECKING:
    from psycopg import Connection


def read_candles(
    connect: Callable[[], AbstractContextManager[Connection[dict[str, Any]]]],
    *,
    exchange: str,
    market: str,
    pair: str,
    timeframe: str,
    candle_type: str,
    limit: SupportsInt | str | None = 200,
    start: int | float | str | Decimal | None = None,
    end: int | float | str | Decimal | None = None,
) -> list[dict[str, Any]]:
    """Return the newest rows in the inclusive window in ascending time order."""
    query = (
        "SELECT timestamp,open,high,low,close,volume,extras FROM candles"
        " WHERE exchange=%s AND market=%s AND pair=%s AND timeframe=%s AND candle_type=%s"
    )
    params: list[str | int] = [exchange, market, pair, timeframe, candle_type]
    if start is not None:
        query += " AND timestamp >= %s"
        params.append(timestamp(start))
    if end is not None:
        query += " AND timestamp <= %s"
        params.append(timestamp(end))
    query += " ORDER BY timestamp DESC"
    if limit is not None:
        query += " LIMIT %s"
        params.append(max(0, int(limit)))

    with connect() as conn:
        rows = conn.execute(query, params).fetchall()
    return serializable(list(reversed(rows)))
