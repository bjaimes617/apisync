"""Extracción de bases de datos completas (PostgreSQL, SQLite, MySQL) con soporte incremental."""
import fnmatch
import logging
import sqlite3

log = logging.getLogger("apisync.db_source")

DEFAULT_INCREMENTAL_CANDIDATES = (
    "updated_at",
    "modified_at",
    "fecha_actualizacion",
    "updated",
    "last_updated",
    "created_at",
    "fecha_creacion",
    "id",
)

INT_TYPES = ("int", "bigint", "integer", "smallint", "serial", "bigserial", "mediumint", "tinyint")
TS_TYPES = ("timestamp", "timestamptz", "datetime", "date")


def normalize_engine(engine):
    e = (engine or "postgres").strip().lower()
    if e in ("pg", "postgres", "postgresql"):
        return "postgres"
    if e in ("sqlite", "sqlite3"):
        return "sqlite"
    if e in ("mysql", "mariadb"):
        return "mysql"
    raise ValueError(f"Motor de base de datos origen no soportado: {engine} (usa postgres|sqlite|mysql)")


def connect_source(src_cfg):
    engine = normalize_engine(src_cfg.get("engine"))
    if engine == "postgres":
        import psycopg2
        conn = psycopg2.connect(
            host=src_cfg.get("host", "localhost"),
            port=int(src_cfg.get("port", 5432)),
            dbname=src_cfg["dbname"],
            user=src_cfg.get("user", "postgres"),
            password=src_cfg.get("password") or None,
            connect_timeout=int(src_cfg.get("connect_timeout", 10)),
            sslmode=src_cfg.get("sslmode", "prefer"),
            application_name="apisync-source",
        )
        conn.set_session(readonly=True, autocommit=True)
        return conn
    if engine == "sqlite":
        path = src_cfg.get("path") or src_cfg.get("dbname")
        if not path:
            raise ValueError("source_database.path (o dbname) es obligatorio para SQLite")
        return sqlite3.connect(path)
    if engine == "mysql":
        try:
            import pymysql
        except ImportError as e:
            raise RuntimeError("Para extraer desde MySQL/MariaDB instala pymysql: pip install pymysql") from e
        return pymysql.connect(
            host=src_cfg.get("host", "localhost"),
            port=int(src_cfg.get("port", 3306)),
            database=src_cfg["dbname"],
            user=src_cfg.get("user", "root"),
            password=src_cfg.get("password") or "",
            connect_timeout=int(src_cfg.get("connect_timeout", 10)),
            read_timeout=int(src_cfg.get("read_timeout", 60)),
            charset="utf8mb4",
        )


def _match_any(patterns, schema, table):
    if not patterns:
        return False
    full = f"{schema}.{table}"
    return any(fnmatch.fnmatchcase(table, p) or fnmatch.fnmatchcase(full, p) for p in patterns)


def list_tables(conn, src_cfg, include=None, exclude=None):
    engine = normalize_engine(src_cfg.get("engine"))
    schema = src_cfg.get("schema")
    tables = []
    cur = conn.cursor()
    try:
        if engine == "postgres":
            if schema and schema != "*":
                cur.execute(
                    """SELECT table_schema, table_name FROM information_schema.tables
                       WHERE table_type='BASE TABLE' AND table_schema=%s
                       ORDER BY table_schema, table_name""",
                    (schema,),
                )
            else:
                cur.execute(
                    """SELECT table_schema, table_name FROM information_schema.tables
                       WHERE table_type='BASE TABLE'
                         AND table_schema NOT IN ('pg_catalog', 'information_schema', 'apisync_meta')
                         AND table_schema NOT LIKE 'pg_toast%%'
                       ORDER BY table_schema, table_name"""
                )
            tables = [(r[0], r[1]) for r in cur.fetchall()]
        elif engine == "sqlite":
            cur.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
            tables = [("main", r[0]) for r in cur.fetchall()]
        elif engine == "mysql":
            dbname = src_cfg["dbname"]
            cur.execute(
                """SELECT table_schema, table_name FROM information_schema.tables
                   WHERE table_type='BASE TABLE' AND table_schema=%s
                   ORDER BY table_name""",
                (dbname,),
            )
            tables = [(r[0], r[1]) for r in cur.fetchall()]
    finally:
        cur.close()

    out = []
    for sc, tb in tables:
        if include and not _match_any(include, sc, tb):
            continue
        if exclude and _match_any(exclude, sc, tb):
            continue
        out.append((sc, tb))
    return out


def get_table_metadata(conn, engine, schema, table):
    """Devuelve (columns=[(name, type), ...], primary_key=[col1, ...])."""
    engine = normalize_engine(engine)
    cur = conn.cursor()
    try:
        if engine == "postgres":
            cur.execute(
                """SELECT column_name, data_type FROM information_schema.columns
                   WHERE table_schema=%s AND table_name=%s ORDER BY ordinal_position""",
                (schema, table),
            )
            cols = [(r[0], r[1]) for r in cur.fetchall()]
            cur.execute(
                """SELECT kcu.column_name
                   FROM information_schema.table_constraints tc
                   JOIN information_schema.key_column_usage kcu
                     ON tc.constraint_name = kcu.constraint_name
                    AND tc.table_schema = kcu.table_schema
                   WHERE tc.constraint_type = 'PRIMARY KEY'
                     AND tc.table_schema = %s AND tc.table_name = %s
                   ORDER BY kcu.ordinal_position""",
                (schema, table),
            )
            pk = [r[0] for r in cur.fetchall()]
            return cols, pk
        if engine == "sqlite":
            q_table = '"' + table.replace('"', '""') + '"'
            cur.execute(f"PRAGMA table_info({q_table})")
            rows = cur.fetchall()
            cols = [(r[1], r[2] or "text") for r in rows]
            pk_rows = sorted([(r[5], r[1]) for r in rows if r[5] > 0])
            pk = [r[1] for r in pk_rows]
            return cols, pk
        if engine == "mysql":
            cur.execute(
                """SELECT column_name, data_type FROM information_schema.columns
                   WHERE table_schema=%s AND table_name=%s ORDER BY ordinal_position""",
                (schema, table),
            )
            cols = [(r[0], r[1]) for r in cur.fetchall()]
            cur.execute(
                """SELECT column_name FROM information_schema.key_column_usage
                   WHERE constraint_name='PRIMARY' AND table_schema=%s AND table_name=%s
                   ORDER BY ordinal_position""",
                (schema, table),
            )
            pk = [r[0] for r in cur.fetchall()]
            return cols, pk
    finally:
        cur.close()


def detect_incremental_column(columns, pk, candidates=None):
    """Detecta la mejor columna incremental: (col_name, strict_gt).

    strict_gt=True si es la PK única (ej. id -> WHERE id > watermark),
    strict_gt=False si es un timestamp de actualización (WHERE updated_at >= watermark).
    """
    cand_list = list(candidates) if candidates else list(DEFAULT_INCREMENTAL_CANDIDATES)
    by_lower = {name.lower(): (name, dtype) for name, dtype in columns}
    for cand in cand_list:
        hit = by_lower.get(cand.lower())
        if hit:
            col_name = hit[0]
            strict = len(pk) == 1 and pk[0].lower() == col_name.lower()
            return col_name, strict
    if len(pk) == 1:
        pk_name = pk[0]
        dtype = (by_lower.get(pk_name.lower(), ("", ""))[1] or "").lower()
        if any(t in dtype for t in INT_TYPES + TS_TYPES):
            return pk_name, True
    return None, False


def _quote(engine, ident):
    if engine == "mysql":
        return "`" + ident.replace("`", "``") + "`"
    return '"' + ident.replace('"', '""') + '"'


def _coerce_param(val, col_type):
    if val is None:
        return None
    dt = (col_type or "").lower()
    if any(t in dt for t in INT_TYPES):
        try:
            return int(val)
        except (ValueError, TypeError):
            pass
    if any(t in dt for t in ("float", "double", "real", "numeric", "decimal")):
        try:
            return float(val)
        except (ValueError, TypeError):
            pass
    return val


def iter_table_batches(conn, engine, schema, table, inc_col=None, inc_col_type=None,
                       watermark=None, strict_gt=False, batch_size=2000):
    """Itera filas de una tabla en lotes de dict, aplicando filtro incremental si corresponde."""
    engine = normalize_engine(engine)
    target = _quote(engine, table) if engine == "sqlite" else f"{_quote(engine, schema)}.{_quote(engine, table)}"
    sql_parts = [f"SELECT * FROM {target}"]
    params = []
    ph = "?" if engine == "sqlite" else "%s"
    if inc_col and watermark is not None:
        op = ">" if strict_gt else ">="
        sql_parts.append(f"WHERE {_quote(engine, inc_col)} {op} {ph}")
        params.append(_coerce_param(watermark, inc_col_type))
    if inc_col:
        sql_parts.append(f"ORDER BY {_quote(engine, inc_col)} ASC")
    query = " ".join(sql_parts)

    cur = conn.cursor()
    try:
        cur.execute(query, params)
        col_names = [d[0] for d in cur.description]
        while True:
            rows = cur.fetchmany(batch_size)
            if not rows:
                break
            yield [dict(zip(col_names, r)) for r in rows]
    finally:
        cur.close()
