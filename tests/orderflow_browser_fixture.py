"""Run the real auth and order-flow HTTP Handler with a disposable PG schema."""

import os
from pathlib import Path
import socketserver
import sys
import threading
import uuid

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from data_store import DataStore
from test_orderflow_storage import maturity, observation


def isolated_dsn():
    # No implicit libpq service, defaults, network destination or production DSN.
    config = conninfo_to_dict(os.environ["QUANT_ORDERFLOW_E2E_TEST_DSN"])
    if (set(config) - {"host", "port", "dbname", "user", "password"}
            or not config.get("host", "").startswith("/tmp/")
            or "," in config["host"]
            or not Path(config["host"]).resolve().is_relative_to("/private/tmp" if sys.platform == "darwin" else "/tmp")
            or not config.get("dbname", "").endswith("_test")
            or not config.get("user")):
        raise ValueError("Use a disposable *_test database via a private /tmp Unix socket")
    return make_conninfo(**config, connect_timeout=5)


def main(directory):
    dsn = isolated_dsn()
    os.environ["QUANT_AUTH_DIR"] = str(directory / "auth")
    # Outbound Python socket use is unexpected. libpq uses the explicit Unix DSN.
    def guard_socket(event, _args):
        if event == "socket.connect":
            raise RuntimeError("The browser fixture must not connect to upstream services")

    sys.addaudithook(guard_socket)
    import auth_service

    schema = "quant_browser_test_" + uuid.uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as admin:
        if not 170000 <= admin.info.server_version < 180000:
            raise RuntimeError("Use an isolated PostgreSQL 17 test database")
        store = DataStore(root=directory, dsn=dsn, schema=schema, max_connections=2)
        try:
            store.migrate_schema()
            store.initialize()
            auth_service._store = store
            salt, password_hash = auth_service.hash_password("synthetic-orderflow-password")
            store.save_users({"users": {"synthetic-orderflow-user": {
                "salt": salt, "hash": password_hash,
            }}})
            event = observation()
            store.append_orderflow_surge(event)
            for horizon, duration_ms in (("5m", 300_000), ("30m", 1_800_000),
                                         ("1h", 3_600_000), ("4h", 14_400_000)):
                result = maturity(event, horizon)
                store.append_orderflow_surge_result(event["event_id"], {
                    **result, "future_close": 100.0, "return": 0.0,
                    "maturity_timestamp": result["entry_timestamp"] + duration_ms,
                })

            with socketserver.UnixStreamServer(str(directory / "http.sock"), auth_service.Handler) as server:
                worker = threading.Thread(target=server.serve_forever)
                worker.start()
                try:
                    print("ready", flush=True)
                    sys.stdin.read()  # Parent closes stdin after the browser assertions.
                finally:
                    server.shutdown()
                    worker.join()
        finally:
            store.close()
            admin.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve())
