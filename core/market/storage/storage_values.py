"""Conversions shared by PostgreSQL repositories and legacy store callers."""

import math
from datetime import datetime
from decimal import Decimal


def number(value, name):
    if isinstance(value, bool):
        raise ValueError(f"{name} 必须是有限数值")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} 必须是有限数值")
    return result


def timestamp(value):
    result = int(value)
    if isinstance(value, bool) or float(value) != result or result < 0:
        raise ValueError("timestamp 必须是非负整数毫秒")
    return result


def serializable(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: serializable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [serializable(item) for item in value]
    return value
