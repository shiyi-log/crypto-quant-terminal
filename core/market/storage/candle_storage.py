"""PostgreSQL reads and writes for the archived OHLCV datasets."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from contextlib import AbstractContextManager
from decimal import Decimal
from typing import Any, SupportsInt, TYPE_CHECKING

from core.market.storage.storage_values import serializable, timestamp, number as _number

if TYPE_CHECKING:
    from psycopg import Connection
    from psycopg.sql import SQL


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


def upsert_candles(
    conn: Connection[dict[str, Any]],
    exchange: str,
    market: str,
    pair: str,
    timeframe: str,
    candle_type: str,
    rows: Iterable[dict[str, Any]],
    source_key: str | None = None,
    *,
    json_dumps: Callable[[Any], str],
) -> int:
    """K线数据写入数据库。

    使用 COPY 批量暂存，再执行 UPSERT，支持版本优先级。
    返回写入行数（插入或更新）。
    """
    from psycopg import sql

    identity = (exchange, market, pair, timeframe, candle_type)
    table_id = sql.Identifier("candles")

    # 使用传入的 JSON 序列化函数（来自 data_store._json_text，包含 _json_default 处理）
    # 必填参数：确保 extras 始终以 _json_text 的精确 JSON 字符串写入 JSONB 列。

    # 创建临时暂存表（事务结束时自动清理）
    stage_name = "_quant_batch_candles"
    stage_id = sql.Identifier(stage_name)
    exists = conn.execute(
        "SELECT to_regclass(%s) AS oid", ("pg_temp." + stage_name,)
    ).fetchone()["oid"]
    if exists is None:
        conn.execute(
            sql.SQL("CREATE TEMP TABLE {} (LIKE {} INCLUDING DEFAULTS) ON COMMIT DELETE ROWS").format(
                stage_id, table_id
            )
        )
        conn.execute(sql.SQL("ALTER TABLE {} ADD COLUMN _ordinal BIGINT").format(stage_id))

    columns = [
        "exchange",
        "market",
        "pair",
        "timeframe",
        "candle_type",
        "timestamp",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "extras",
        "source_key",
    ]
    keys = ["exchange", "market", "pair", "timeframe", "candle_type", "timestamp"]
    cols = sql.SQL(",").join(map(sql.Identifier, columns))
    key_cols = sql.SQL(",").join(map(sql.Identifier, keys))
    copy_cols = sql.SQL(",").join(map(sql.Identifier, [*columns, "_ordinal"]))

    # 构建值，包含时间戳标准化和 extras 处理
    bounds: list[int | None] = [None, None]

    def value_gen() -> Iterator[tuple[Any, ...]]:
        for row in rows:
            ts = timestamp(row["timestamp"])
            bounds[0] = ts if bounds[0] is None else min(bounds[0], ts)
            bounds[1] = ts if bounds[1] is None else max(bounds[1], ts)
            extras = row.get("extras") or {}
            if any(name in extras for name in ("live_event_timestamp", "live_snapshot_timestamp")):
                extras = dict(extras)
                for name in ("live_event_timestamp", "live_snapshot_timestamp"):
                    if name in extras:
                        extras[name] = timestamp(extras[name])
            # 使用传入的 JSON 序列化函数（包含 _json_default 处理日期/Path/NumPy）
            extras_json = json_dumps(extras)
            yield (
                *identity,
                ts,
                *(_number(row[name], name) for name in ("open", "high", "low", "close", "volume")),
                extras_json,
                source_key,
            )

    # COPY 数据到暂存表 - _ordinal 作为独立迭代器传入
    with conn.cursor().copy(
        sql.SQL("COPY {} ({}) FROM STDIN").format(stage_id, copy_cols)
    ) as writer:
        for ordinal, row in enumerate(value_gen()):
            # 写入前在行元组末尾添加 _ordinal
            writer.write_row(row + (ordinal,))

    # 构建 UPDATE 子句
    updates: list[SQL] = []
    for column in columns:
        if column not in keys:
            if column == "source_key":
                updates.append(
                    sql.SQL("{}=COALESCE(EXCLUDED.{},{}.{})").format(
                        sql.Identifier(column),
                        sql.Identifier(column),
                        table_id,
                        sql.Identifier(column),
                    )
                )
            else:
                updates.append(
                    sql.SQL("{}=EXCLUDED.{}").format(
                        sql.Identifier(column), sql.Identifier(column)
                    )
                )
    updates.append(sql.SQL("updated_at=CURRENT_TIMESTAMP"))

    # K 线版本感知更新保护：已收盘 WS K 线优先于 REST 快照
    update_guard = sql.SQL(
        """WHERE
            (EXCLUDED.extras->>'live_event_timestamp' IS NOT NULL
                AND COALESCE(EXCLUDED.extras->'closed'='true'::JSONB,false),
             GREATEST(COALESCE((EXCLUDED.extras->>'live_event_timestamp')::NUMERIC,-1),
                COALESCE((EXCLUDED.extras->>'live_snapshot_timestamp')::NUMERIC,-1)),
                COALESCE(EXCLUDED.extras->'closed'='true'::JSONB,false))
            >= (candles.extras->>'live_event_timestamp' IS NOT NULL
                AND COALESCE(candles.extras->'closed'='true'::JSONB,false),
                GREATEST(COALESCE((candles.extras->>'live_event_timestamp')::NUMERIC,-1),
                COALESCE((candles.extras->>'live_snapshot_timestamp')::NUMERIC,-1)),
                COALESCE(candles.extras->'closed'='true'::JSONB,false))"""
    )
    batch_order = sql.SQL(
        """{keys},
        (extras->>'live_event_timestamp' IS NOT NULL
            AND COALESCE(extras->'closed'='true'::JSONB,false)) DESC,
        GREATEST(COALESCE((extras->>'live_event_timestamp')::NUMERIC,-1),
            COALESCE((extras->>'live_snapshot_timestamp')::NUMERIC,-1)) DESC,
        COALESCE(extras->'closed'='true'::JSONB,false) DESC,_ordinal DESC"""
    ).format(keys=key_cols)

    # UPSERT 查询
    query = sql.SQL(
        """WITH changed AS (
        INSERT INTO {table} ({cols})
        SELECT {cols} FROM (SELECT DISTINCT ON ({keys}) {cols} FROM {stage}
            ORDER BY {batch_order}) AS latest
        ON CONFLICT ({keys}) DO UPDATE SET {updates} {update_guard}
        RETURNING xmax=0 AS inserted
    ) SELECT COUNT(*) AS written,COUNT(*) FILTER (WHERE inserted) AS inserted FROM changed"""
    ).format(
        table=table_id,
        cols=cols,
        keys=key_cols,
        stage=stage_id,
        updates=sql.SQL(",").join(updates),
        update_guard=update_guard,
        batch_order=batch_order,
    )
    result = conn.execute(query).fetchone()

    # 更新 candle_datasets 摘要（如有数据）
    inserted = int(result["inserted"])
    if bounds[0] is not None:
        summary = conn.execute(
            """UPDATE candle_datasets SET rows=rows+%s,
                first_timestamp=LEAST(first_timestamp,%s),
                last_timestamp=GREATEST(last_timestamp,%s),updated_at=CURRENT_TIMESTAMP
                WHERE exchange=%s AND market=%s AND pair=%s AND timeframe=%s AND candle_type=%s
                RETURNING rows""",
            (inserted, bounds[0], bounds[1], exchange, market, pair, timeframe, candle_type),
        ).fetchone()
        if summary is None:
            # 首次插入或摘要缺失，计算全量计数
            conn.execute(
                """INSERT INTO candle_datasets
                (exchange,market,pair,timeframe,candle_type,rows,first_timestamp,last_timestamp)
                SELECT %s,%s,%s,%s,%s,COUNT(*),MIN(timestamp),MAX(timestamp) FROM candles
                WHERE exchange=%s AND market=%s AND pair=%s AND timeframe=%s AND candle_type=%s
                ON CONFLICT (exchange,market,pair,timeframe,candle_type) DO UPDATE SET
                rows=EXCLUDED.rows,first_timestamp=EXCLUDED.first_timestamp,
                last_timestamp=EXCLUDED.last_timestamp,updated_at=CURRENT_TIMESTAMP""",
                (exchange, market, pair, timeframe, candle_type, exchange, market, pair, timeframe, candle_type),
            )

    return int(result["written"])
