"""Pruebas de extracción de base de datos completa e incrementalidad (DB y API)."""
import json
import os
import sqlite3
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

import psycopg2

from apisync import cli, config, runner, storage

PG_DST = dict(host="127.0.0.1", port=55432, dbname="prueba_db_sync", user="postgres", password="", schema="replica")


def _reset_pg_db(dbname):
    conn = psycopg2.connect(host="127.0.0.1", port=55432, dbname="postgres", user="postgres")
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute(f"DROP DATABASE IF EXISTS {dbname}")
        cur.execute(f"CREATE DATABASE {dbname}")
    conn.close()


def test_sqlite_full_db_incremental():
    _reset_pg_db(PG_DST["dbname"])
    with tempfile.TemporaryDirectory() as tmp:
        src_path = os.path.join(tmp, "origen.sqlite")
        cfg_path = os.path.join(tmp, "config.yaml")
        os.environ["APISYNC_CONFIG"] = cfg_path

        sc = sqlite3.connect(src_path)
        sc.executescript("""
            CREATE TABLE clientes (
                id INTEGER PRIMARY KEY,
                nombre TEXT NOT NULL,
                saldo REAL,
                updated_at TEXT NOT NULL
            );
            INSERT INTO clientes VALUES
                (1, 'Ana', 100.0, '2026-01-01T10:00:00'),
                (2, 'Luis', 200.0, '2026-01-01T11:00:00'),
                (3, 'Eva', 300.0, '2026-01-01T12:00:00');

            CREATE TABLE eventos (
                id INTEGER PRIMARY KEY,
                tipo TEXT NOT NULL
            );
            INSERT INTO eventos VALUES (1, 'login'), (2, 'compra');
        """)
        sc.commit()

        cli.main([
            "-c", cfg_path, "system", "add", "origen_sqlite",
            "--type", "database",
            "--source-engine", "sqlite", "--source-path", src_path,
            "--db-host", "127.0.0.1", "--db-port", "55432",
            "--db-name", PG_DST["dbname"], "--db-user", "postgres",
            "--db-password", "", "--db-schema", "replica",
            "--interval", "15m",
        ])

        cfg = config.load(cfg_path)
        # 1. Primera ejecución: carga inicial completa
        res1 = {r["endpoint"]: r for r in runner.run_database(cfg, "origen_sqlite")}
        assert res1["main.clientes"]["records"] == 3, res1
        assert res1["main.clientes"]["incremental_column"] == "updated_at"
        assert res1["main.eventos"]["records"] == 2, res1
        assert res1["main.eventos"]["incremental_column"] == "id"

        # 2. Segunda ejecución sin cambios: clientes con >= trae solo el borde (1), eventos con > trae 0
        res2 = {r["endpoint"]: r for r in runner.run_database(cfg, "origen_sqlite")}
        assert res2["main.eventos"]["records"] == 0, f"Esperado 0 eventos, obtuvo {res2['main.eventos']}"

        # Verificar que el upsert no marcó _api_updated_at en registros sin cambios
        pg = storage.connect(PG_DST)
        with pg.cursor() as cur:
            cur.execute("SELECT id, _api_updated_at IS NOT NULL FROM replica.clientes ORDER BY id")
            upd_flags = cur.fetchall()
            assert upd_flags == [(1, False), (2, False), (3, False)], f"No debía actualizar filas sin cambios: {upd_flags}"

        # 3. Modificar 1 cliente (id=2) e insertar 1 nuevo (id=4) + 1 nuevo evento (id=3)
        sc.execute("UPDATE clientes SET nombre='Luis Mod', saldo=250.5, updated_at='2026-01-02T09:00:00' WHERE id=2")
        sc.execute("INSERT INTO clientes VALUES (4, 'Carlos', 400.0, '2026-01-02T10:00:00')")
        sc.execute("INSERT INTO eventos VALUES (3, 'logout')")
        sc.commit()

        res3 = {r["endpoint"]: r for r in runner.run_database(cfg, "origen_sqlite")}
        # Incluye id=3 (borde >= 2026-01-01T12:00:00), id=2 (actualizado) e id=4 (nuevo); omite id=1
        assert res3["main.clientes"]["records"] == 3, f"Esperado 3 clientes incrementales, obtuvo {res3['main.clientes']}"
        assert res3["main.eventos"]["records"] == 1, f"Esperado solo 1 evento incremental, obtuvo {res3['main.eventos']}"

        with pg.cursor() as cur:
            cur.execute("SELECT id, nombre, saldo, _api_updated_at IS NOT NULL FROM replica.clientes ORDER BY id")
            rows = cur.fetchall()
            assert rows == [
                (1, "Ana", 100.0, False),
                (2, "Luis Mod", 250.5, True),
                (3, "Eva", 300.0, False),
                (4, "Carlos", 400.0, False),
            ], f"Filas inesperadas: {rows}"
            cur.execute("SELECT id, tipo FROM replica.eventos ORDER BY id")
            assert cur.fetchall() == [(1, "login"), (2, "compra"), (3, "logout")]
        pg.close()
        sc.close()
    print("OK test_sqlite_full_db_incremental")


def test_api_incremental_watermark():
    _reset_pg_db(PG_DST["dbname"])
    seen_since = []
    dataset = [
        {"id": 1, "name": "Item 1", "updated_at": "2026-01-01T00:00:00Z"},
        {"id": 2, "name": "Item 2", "updated_at": "2026-01-02T00:00:00Z"},
    ]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            q = parse_qs(urlparse(self.path).query)
            since = q.get("since", [None])[0]
            seen_since.append(since)
            out = [r for r in dataset if since is None or r["updated_at"] >= since]
            b = json.dumps({"items": out}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.yaml")
            os.environ["APISYNC_CONFIG"] = cfg_path
            cli.main([
                "-c", cfg_path, "system", "add", "api_inc",
                "--type", "api", "--base-url", f"http://127.0.0.1:{port}", "--auth-type", "none",
                "--db-host", "127.0.0.1", "--db-port", "55432",
                "--db-name", PG_DST["dbname"], "--db-user", "postgres",
                "--db-password", "", "--db-schema", "replica",
            ])
            cli.main([
                "-c", cfg_path, "endpoint", "add", "api_inc", "items",
                "--path", "/items", "--data-path", "items", "--pk", "id",
                "--interval", "10m", "--incremental-col", "updated_at", "--incremental-param", "since",
            ])
            cfg = config.load(cfg_path)
            r1 = runner.run_endpoint(cfg, "api_inc", "items")
            assert r1["records"] == 2
            assert seen_since == [None]

            dataset[1]["name"] = "Item 2 Updated"
            dataset[1]["updated_at"] = "2026-01-03T00:00:00Z"
            dataset.append({"id": 3, "name": "Item 3", "updated_at": "2026-01-04T00:00:00Z"})

            r2 = runner.run_endpoint(cfg, "api_inc", "items")
            assert r2["records"] == 2, f"Solo debía traer 2 registros desde since=2026-01-02T00:00:00Z, trajo {r2}"
            assert seen_since[1] == "2026-01-02T00:00:00Z"

            pg = storage.connect(PG_DST)
            with pg.cursor() as cur:
                cur.execute("SELECT id, name, _api_updated_at IS NOT NULL FROM replica.api_inc_items ORDER BY id")
                assert cur.fetchall() == [
                    (1, "Item 1", False),
                    (2, "Item 2 Updated", True),
                    (3, "Item 3", False),
                ]
            pg.close()
    finally:
        srv.shutdown()
    print("OK test_api_incremental_watermark")


if __name__ == "__main__":
    test_sqlite_full_db_incremental()
    test_api_incremental_watermark()
    print("ALL TESTS PASSED")
