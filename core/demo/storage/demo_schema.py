"""Schema lifecycle for the existing Demo and research SQL migration bundle."""

from __future__ import annotations

import hashlib
from pathlib import Path
import re

DEMO_MIGRATION_ID = re.compile(r"^[0-9]{4}_[a-z0-9_]+$")


def migration_bundle(migration_dir=None):
    """加载完整迁移包；部署漏文件不能被误判为兼容旧数据库。"""
    directory = Path(migration_dir or Path(__file__).parents[3] / "database" / "demo_migrations")
    paths = sorted(directory.glob("*.sql")) if directory.is_dir() else []
    if not paths:
        raise RuntimeError("Demo migration bundle is missing or empty")
    bundle, versions = {}, set()
    for path in paths:
        migration_id = path.stem
        if not DEMO_MIGRATION_ID.fullmatch(migration_id):
            raise ValueError(f"invalid Demo migration name: {migration_id}")
        version = migration_id.split("_", 1)[0]
        if version in versions:
            raise RuntimeError(f"duplicate Demo migration version: {version}")
        versions.add(version)
        source = path.read_text(encoding="utf-8")
        bundle[migration_id] = (hashlib.sha256(source.encode("utf-8")).hexdigest(), source)
    return bundle


def validate_migration_records(existing, bundle, *, require_current=False):
    unknown = set(existing) - set(bundle)
    if unknown:
        raise RuntimeError("unknown Demo migration: " + ",".join(sorted(unknown)))
    for migration_id, checksum in existing.items():
        if bundle[migration_id][0] != checksum:
            raise RuntimeError(f"Demo migration checksum mismatch: {migration_id}")
    # 已应用较新版本而旧版本缺失，说明登记或部署已损坏，不能靠补跑掩盖。
    ids = list(bundle)
    applied = [migration_id in existing for migration_id in ids]
    if any(not present and any(applied[index + 1:])
           for index, present in enumerate(applied)):
        raise RuntimeError("Demo migration history has a gap")
    if require_current and set(existing) != set(bundle):
        raise RuntimeError("Demo migrations pending; run explicit schema setup")


def apply_migrations(conn, *, migration_dir=None):
    """显式按版本应用 Demo 专属 SQL 迁移，并拒绝历史迁移文件漂移。"""
    bundle = migration_bundle(migration_dir)
    conn.execute("""CREATE TABLE IF NOT EXISTS demo_schema_migrations (
        migration_id TEXT PRIMARY KEY,
        checksum TEXT NOT NULL,
        applied_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    existing = {row["migration_id"]: row["checksum"] for row in conn.execute(
        "SELECT migration_id,checksum FROM demo_schema_migrations ORDER BY migration_id").fetchall()}
    validate_migration_records(existing, bundle)
    applied = []
    for migration_id, (checksum, source) in bundle.items():
        if migration_id in existing:
            continue
        conn.execute(source, prepare=False)
        conn.execute(
            "INSERT INTO demo_schema_migrations (migration_id,checksum) VALUES (%s,%s)",
            (migration_id, checksum),
        )
        applied.append(migration_id)
    return applied


def ensure_demo_schema(data_store):
    """Explicitly install the existing Demo and research migration bundle."""
    with data_store._connection() as conn:
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s))", (f"demo-schema:{data_store.schema}",)
        )
        source = Path(__file__).parents[3] / "database" / "demo_schema.sql"
        conn.execute(source.read_text(encoding="utf-8"), prepare=False)
        return apply_migrations(conn)


def check_demo_schema(data_store):
    """Verify the installed bundle without changing the application schema."""
    bundle = migration_bundle()
    with data_store._connection() as conn:
        exists = conn.execute(
            "SELECT to_regclass('demo_schema_migrations') AS name"
        ).fetchone()
        if not exists or exists["name"] is None:
            raise RuntimeError("Demo migrations missing; run explicit schema setup")
        existing = {row["migration_id"]: row["checksum"] for row in conn.execute(
            "SELECT migration_id,checksum FROM demo_schema_migrations ORDER BY migration_id"
        ).fetchall()}
        validate_migration_records(existing, bundle, require_current=True)
    return True
