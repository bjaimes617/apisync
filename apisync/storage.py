"""Persistencia en PostgreSQL con evolución automática del esquema.

- Cada endpoint escribe en su propia tabla (se crea si no existe).
- Las claves JSON nuevas se agregan como columnas (ALTER TABLE ADD COLUMN).
- Si un tipo deja de ser compatible se amplía (BIGINT -> DOUBLE -> TEXT).
- Cada cambio de esquema queda registrado en apisync_meta.schema_changes.
"""
import datetime as dt
import decimal
import json
import logging
import uuid

import psycopg2
from psycopg2 import sql
from psycopg2.extras import Json, execute_values

from .utils import limit_ident

log = logging.getLogger("apisync.storage")

META = "apisync_meta"
COL_INGESTED = "_api_ingested_at"
COL_UPDATED = "_api_updated_at"
COL_RAW = "_api_raw"

KIND_PG = {"bool": "BOOLEAN", "int": "BIGINT", "numeric": "NUMERIC", "float": "DOUBLE PRECISION",
           "json": "JSONB", "text": "TEXT"}
NUMS = {"int", "float", "numeric"}


# ---------------------------------------------------------------- conexión
def _params(db, dbname=None):
    return dict(host=db.get("host", "localhost"), port=int(db.get("port", 5432)),
                dbname=dbname or db["dbname"], user=db.get("user", "postgres"),
                password=db.get("password") or None, connect_timeout=int(db.get("connect_timeout", 10)),
                sslmode=db.get("sslmode", "prefer"), application_name="apisync")


def ensure_database(db):
    try:
        psycopg2.connect(**_params(db)).close()
        return False
    except psycopg2.OperationalError as original:
        try:
            admin = psycopg2.connect(**_params(db, db.get("maintenance_db", "postgres")))
        except psycopg2.OperationalError:
            raise original
        admin.autocommit = True
        try:
            with admin.cursor() as cur:
                cur.execute("SELECT 1 FROM pg_database WHERE datname=%s", (db["dbname"],))
                if cur.fetchone():
                    raise original
                cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db["dbname"])))
                log.info("Base de datos '%s' creada", db["dbname"])
                return True
        finally:
            admin.close()


def connect(db):
    if db.get("create_if_missing", True):
        ensure_database(db)
    conn = psycopg2.connect(**_params(db))
    conn.autocommit = False
    return conn


def ensure_meta(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('apisync_meta'))")
        cur.execute(f"""
            CREATE SCHEMA IF NOT EXISTS {META};
            CREATE TABLE IF NOT EXISTS {META}.runs(
                id BIGSERIAL PRIMARY KEY,
                system TEXT NOT NULL,
                endpoint TEXT NOT NULL,
                target_table TEXT,
                started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                finished_at TIMESTAMPTZ,
                status TEXT NOT NULL DEFAULT 'running',
                records INTEGER DEFAULT 0,
                pages INTEGER DEFAULT 0,
                new_columns TEXT[],
                error TEXT);
            CREATE INDEX IF NOT EXISTS runs_sys_ep_idx ON {META}.runs(system, endpoint, started_at DESC);
            CREATE TABLE IF NOT EXISTS {META}.schema_changes(
                id BIGSERIAL PRIMARY KEY,
                system TEXT, endpoint TEXT,
                table_schema TEXT, table_name TEXT,
                column_name TEXT, change TEXT, data_type TEXT, sample TEXT,
                detected_at TIMESTAMPTZ NOT NULL DEFAULT now());
            CREATE TABLE IF NOT EXISTS {META}.watermarks(
                system TEXT NOT NULL,
                endpoint TEXT NOT NULL,
                column_name TEXT,
                last_value TEXT,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                PRIMARY KEY (system, endpoint));
        """)
    conn.commit()


def get_watermark(conn, system, endpoint):
    with conn.cursor() as cur:
        cur.execute(f"SELECT column_name, last_value FROM {META}.watermarks WHERE system=%s AND endpoint=%s",
                    (system, endpoint))
        return cur.fetchone()


def set_watermark(conn, system, endpoint, column_name, last_value):
    with conn.cursor() as cur:
        cur.execute(f"""
            INSERT INTO {META}.watermarks(system, endpoint, column_name, last_value, updated_at)
            VALUES (%s, %s, %s, %s, now())
            ON CONFLICT (system, endpoint) DO UPDATE SET
                column_name = EXCLUDED.column_name,
                last_value = EXCLUDED.last_value,
                updated_at = now()
        """, (system, endpoint, column_name, str(last_value) if last_value is not None else None))
    conn.commit()


def last_success(conn, system, endpoint):
    with conn.cursor() as cur:
        cur.execute(f"SELECT max(started_at) FROM {META}.runs WHERE system=%s AND endpoint=%s AND status='ok'",
                    (system, endpoint))
        return cur.fetchone()[0]


def start_run(conn, system, endpoint, target):
    with conn.cursor() as cur:
        cur.execute(f"INSERT INTO {META}.runs(system, endpoint, target_table) VALUES (%s,%s,%s) RETURNING id",
                    (system, endpoint, target))
        rid = cur.fetchone()[0]
    conn.commit()
    return rid


def finish_run(conn, run_id, status, records, pages, new_columns, error):
    with conn.cursor() as cur:
        cur.execute(f"""UPDATE {META}.runs SET finished_at=now(), status=%s, records=%s, pages=%s,
                        new_columns=%s, error=%s WHERE id=%s""",
                    (status, records, pages, new_columns or None, error, run_id))
    conn.commit()


# ---------------------------------------------------------------- tipos
def _json_dumps(obj):
    return json.dumps(obj, ensure_ascii=False, default=str).replace("\x00", "")


def py_kind(v):
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, int):
        return "int" if -(2 ** 63) <= v < 2 ** 63 else "numeric"
    if isinstance(v, decimal.Decimal):
        return "numeric"
    if isinstance(v, float):
        return "float"
    if isinstance(v, (dict, list)):
        return "json"
    return "text"


def merge_kind(a, b):
    if a is None:
        return b
    if b is None or a == b:
        return a
    if a in NUMS and b in NUMS:
        return "numeric" if "numeric" in (a, b) else "float"
    if "json" in (a, b):
        return "json"
    return "text"


def pg_category(data_type):
    dt = (data_type or "").lower()
    if dt in ("bigint", "integer", "smallint"):
        return "int"
    if dt in ("double precision", "real"):
        return "float"
    if dt == "numeric":
        return "numeric"
    if dt == "boolean":
        return "bool"
    if dt in ("json", "jsonb"):
        return "json"
    if dt in ("text", "character varying", "character"):
        return "text"
    return "other"


def accepts(cat, kind):
    if cat in ("other", "text", "json"):
        return True
    if cat == "bool":
        return kind == "bool"
    if cat == "int":
        return kind == "int"
    if cat == "float":
        return kind in ("int", "float")
    if cat == "numeric":
        return kind in NUMS
    return False


def widen(cat, kind):
    if cat in NUMS and kind in NUMS:
        if "numeric" in (cat, kind):
            return "numeric"
        return "float"
    return "text"


def _clean_str(s):
    return s.replace("\x00", "")


def coerce(cat, v):
    if v is None:
        return None
    if isinstance(v, (bytes, bytearray, memoryview)):
        v = bytes(v).hex()
    elif isinstance(v, uuid.UUID):
        v = str(v)
    elif isinstance(v, (dt.datetime, dt.date, dt.time)):
        v = v.isoformat()
    if cat == "json":
        return Json(v, dumps=_json_dumps)
    if cat == "text":
        if isinstance(v, (dict, list)):
            return _clean_str(json.dumps(v, ensure_ascii=False, default=str))
        if isinstance(v, bool):
            return "true" if v else "false"
        return _clean_str(str(v))
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False, default=str)
    if isinstance(v, str):
        return _clean_str(v)
    return v


# ---------------------------------------------------------------- escritura
def get_columns(cur, schema, table):
    cur.execute("""SELECT column_name, data_type FROM information_schema.columns
                   WHERE table_schema=%s AND table_name=%s""", (schema, table))
    return {r[0]: r[1] for r in cur.fetchall()}


def _sample(v):
    s = json.dumps(v, ensure_ascii=False, default=str) if not isinstance(v, str) else v
    return s[:200]


def write(conn, schema, table, rows, *, raws=None, pk=None, mode="append",
          system="", endpoint="", truncate=False):
    """Escribe filas aplanadas. Devuelve lista de cambios de esquema realizados."""
    pk = pk or []
    T = sql.Identifier(schema, table)
    changes = []
    with conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"{schema}.{table}",))
        cur.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(schema)))
        cur.execute(sql.SQL("CREATE TABLE IF NOT EXISTS {} ({} TIMESTAMPTZ NOT NULL DEFAULT now(), "
                            "{} TIMESTAMPTZ, {} JSONB)").format(
            T, sql.Identifier(COL_INGESTED), sql.Identifier(COL_UPDATED), sql.Identifier(COL_RAW)))
        cols = get_columns(cur, schema, table)

        # tipos presentes en este lote
        kinds, samples = {}, {}
        for r in rows:
            for k, v in r.items():
                if v is None:
                    kinds.setdefault(k, None)
                    continue
                kinds[k] = merge_kind(kinds.get(k), py_kind(v))
                samples.setdefault(k, v)

        for col, kind in kinds.items():
            if col not in cols:
                if kind is None:  # siempre null: se creará cuando llegue un valor
                    continue
                pgt = KIND_PG[kind]
                cur.execute(sql.SQL("ALTER TABLE {} ADD COLUMN IF NOT EXISTS {} " + pgt).format(T, sql.Identifier(col)))
                changes.append((col, "added", pgt, _sample(samples.get(col))))
                log.info("[%s.%s] nueva columna %s.%s %s", system, endpoint, table, col, pgt)
            elif kind is not None:
                cat = pg_category(cols[col])
                if not accepts(cat, kind):
                    pgt = KIND_PG[widen(cat, kind)]
                    cur.execute(sql.SQL("ALTER TABLE {} ALTER COLUMN {} TYPE " + pgt + " USING {}::" + pgt).format(
                        T, sql.Identifier(col), sql.Identifier(col)))
                    changes.append((col, "type_changed", f"{cols[col]} -> {pgt}", _sample(samples.get(col))))
                    log.warning("[%s.%s] columna %s.%s cambiada %s -> %s", system, endpoint, table, col, cols[col], pgt)

        if changes:
            cols = get_columns(cur, schema, table)
            execute_values(cur, sql.SQL(
                "INSERT INTO {}.schema_changes(system, endpoint, table_schema, table_name, column_name, change, data_type, sample) VALUES %s"
            ).format(sql.Identifier(META)).as_string(cur),
                [(system, endpoint, schema, table, c, ch, t, s) for c, ch, t, s in changes])

        if mode == "upsert":
            missing = [c for c in pk if c not in cols]
            if missing:
                raise ValueError(f"Las columnas de clave primaria {missing} no existen en la respuesta (revisa primary_key)")
            idx = limit_ident(f"ux_{table}_apisync_pk")
            cur.execute(sql.SQL("CREATE UNIQUE INDEX IF NOT EXISTS {} ON {} ({})").format(
                sql.Identifier(idx), T, sql.SQL(", ").join(map(sql.Identifier, pk))))

        if truncate:
            cur.execute(sql.SQL("TRUNCATE {}").format(T))

        data_cols = sorted(c for c in kinds if c in cols)
        if not data_cols or not rows:
            return changes
        raws = raws if raws is not None else [None] * len(rows)
        pairs = list(zip(rows, raws))
        if mode == "upsert":  # evita "ON CONFLICT ... cannot affect row a second time"
            dedup = {}
            for r, raw in pairs:
                dedup[tuple(json.dumps(r.get(c), sort_keys=True, default=str) for c in pk)] = (r, raw)
            pairs = list(dedup.values())

        cats = {c: pg_category(cols[c]) for c in data_cols}
        values = [[coerce(cats[c], r.get(c)) for c in data_cols] +
                  [Json(raw, dumps=_json_dumps) if raw is not None else None]
                  for r, raw in pairs]
        ins_cols = data_cols + [COL_RAW]
        q = sql.SQL("INSERT INTO {} AS tgt ({}) VALUES %s").format(T, sql.SQL(", ").join(map(sql.Identifier, ins_cols)))
        if mode == "upsert":
            upd = [c for c in ins_cols if c not in pk]
            if not upd:
                q += sql.SQL(" ON CONFLICT ({}) DO NOTHING").format(
                    sql.SQL(", ").join(map(sql.Identifier, pk)))
            else:
                sets = [sql.SQL("{} = EXCLUDED.{}").format(sql.Identifier(c), sql.Identifier(c)) for c in upd]
                sets.append(sql.SQL("{} = now()").format(sql.Identifier(COL_UPDATED)))
                cmp_cols = [c for c in data_cols if c not in pk] or upd
                tgt_tuple = sql.SQL(", ").join(sql.SQL("tgt.{}").format(sql.Identifier(c)) for c in cmp_cols)
                exc_tuple = sql.SQL(", ").join(sql.SQL("EXCLUDED.{}").format(sql.Identifier(c)) for c in cmp_cols)
                q += sql.SQL(" ON CONFLICT ({}) DO UPDATE SET {} WHERE ({}) IS DISTINCT FROM ({})").format(
                    sql.SQL(", ").join(map(sql.Identifier, pk)),
                    sql.SQL(", ").join(sets),
                    tgt_tuple,
                    exc_tuple)
        execute_values(cur, q.as_string(cur), values, page_size=500)
    return changes
