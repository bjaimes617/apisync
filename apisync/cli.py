import argparse
import getpass
import json
import logging
import logging.handlers
import sys

import yaml

from . import __version__, config, db_source, fetcher, runner, storage
from .auth import AUTH_TYPES
from .utils import as_list, flatten, mask_secrets, parse_interval

AUTH_FIELDS = {
    "none": [],
    "basic": [("username", False), ("password", True)],
    "bearer": [("token", True)],
    "api_key": [("name", False), ("value", True), ("in", False)],
    "headers": [],
    "oauth2_client_credentials": [("token_url", False), ("client_id", False), ("client_secret", True), ("scope", False)],
    "token_login": [("url", False), ("body", False), ("token_path", False)],
}
AUTH_DEFAULTS = {"in": "header", "token_path": "access_token", "scope": ""}


# ---------------------------------------------------------------- helpers
def die(msg, code=1):
    print(f"ERROR: {msg}", file=sys.stderr)
    sys.exit(code)


def interactive():
    return sys.stdin.isatty()


def ask(label, default=None, secret=False, required=True):
    if not interactive():
        if required and default is None:
            die(f"Falta el valor: {label}")
        return default
    sfx = f" [{'****' if secret else default}]" if default not in (None, "") else ""
    while True:
        v = (getpass.getpass(f"  {label}{sfx}: ") if secret else input(f"  {label}{sfx}: ")).strip()
        if not v and default is not None:
            return default
        if v or not required:
            return v or None
        print("    (obligatorio)")


def parse_value(v):
    try:
        return json.loads(v)
    except (ValueError, TypeError):
        return v


def parse_kv(items, raw=False):
    out = {}
    for it in items or []:
        if "=" not in it:
            die(f"Formato inválido '{it}', usa clave=valor")
        k, v = it.split("=", 1)
        out[k.strip()] = v if raw else parse_value(v)
    return out


def setup_logging(cfg, verbose):
    settings = cfg.get("settings") or {}
    level = logging.DEBUG if verbose else getattr(logging, str(settings.get("log_level", "INFO")).upper(), logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(level)
    h = logging.StreamHandler()
    h.setFormatter(fmt)
    root.addHandler(h)
    if settings.get("log_file"):
        try:
            fh = logging.handlers.RotatingFileHandler(settings["log_file"], maxBytes=10 * 1024 * 1024, backupCount=5)
            fh.setFormatter(fmt)
            root.addHandler(fh)
        except OSError as e:
            print(f"Aviso: no se puede escribir log en {settings['log_file']}: {e}", file=sys.stderr)
    logging.getLogger("apscheduler").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)


def print_table(rows, headers):
    rows = [["" if v is None else str(v) for v in r] for r in rows]
    w = [max(len(h), *(len(r[i]) for r in rows)) if rows else len(h) for i, h in enumerate(headers)]
    print("  ".join(h.ljust(w[i]) for i, h in enumerate(headers)))
    print("  ".join("-" * x for x in w))
    for r in rows:
        print("  ".join(r[i].ljust(w[i]) for i in range(len(headers))))


# ---------------------------------------------------------------- sistemas
def _ask_db_section(a, prev_db):
    pdb = prev_db or {}
    return {
        "host": a.db_host or ask("Host", pdb.get("host", "localhost")),
        "port": int(a.db_port or ask("Puerto", str(pdb.get("port", 5432)))),
        "dbname": a.db_name or ask("Nombre de la base de datos", pdb.get("dbname")),
        "user": a.db_user or ask("Usuario", pdb.get("user", "postgres")),
        "password": a.db_password if a.db_password is not None else
        ask("Contraseña (o ${VARIABLE} definida en .env)", pdb.get("password", ""), secret=True, required=False),
        "schema": a.db_schema or ask("Esquema", pdb.get("schema", "public")),
    }


def cmd_system_add(a, cfg):
    systems = cfg["systems"]
    if a.name in systems and not a.force:
        die(f"El sistema '{a.name}' ya existe (usa --force para reemplazarlo, o 'system set')")
    prev = systems.get(a.name, {})
    sys_type = a.type
    if not sys_type:
        if any((a.source_engine, a.source_db, a.source_path)):
            sys_type = "database"
        elif a.base_url:
            sys_type = "api"
        else:
            sys_type = ask("Tipo de origen (api|database)", prev.get("type", "api"))
    if sys_type not in ("api", "database"):
        die(f"Tipo inválido: {sys_type} (api|database)")

    print(f"Configurando sistema '{a.name}' ({sys_type})")
    if sys_type == "database":
        psrc = prev.get("source_database") or {}
        engine = db_source.normalize_engine(a.source_engine or ask("Motor origen (postgres|sqlite|mysql)", psrc.get("engine", "postgres")))
        src_db = {"engine": engine}
        if engine == "sqlite":
            src_db["path"] = a.source_path or a.source_db or ask("Ruta del archivo SQLite", psrc.get("path"))
        else:
            def_port = "3306" if engine == "mysql" else "5432"
            def_user = "root" if engine == "mysql" else "postgres"
            src_db["host"] = a.source_host or ask("Host origen", psrc.get("host", "localhost"))
            src_db["port"] = int(a.source_port or ask("Puerto origen", str(psrc.get("port", def_port))))
            src_db["dbname"] = a.source_db or ask("Base de datos origen", psrc.get("dbname"))
            src_db["user"] = a.source_user or ask("Usuario origen", psrc.get("user", def_user))
            src_db["password"] = (a.source_password if a.source_password is not None else
                                  ask("Contraseña origen (o ${VARIABLE})", psrc.get("password", ""), secret=True, required=False))
            if engine == "postgres":
                sc = a.source_schema if a.source_schema is not None else ask("Esquema origen (* = todos)", psrc.get("schema", "public"), required=False)
                if sc:
                    src_db["schema"] = sc

        print("  -- Base de datos PostgreSQL destino --")
        db = _ask_db_section(a, prev.get("database"))
        psync = prev.get("sync") or {}
        sync_cfg = {"batch_size": int(a.batch_size or psync.get("batch_size", 2000))}
        if a.cron:
            sync_cfg["cron"] = a.cron
        else:
            sync_cfg["interval"] = a.interval or ask("Frecuencia (30s, 15m, 1h, 1d)", psync.get("interval", "15m"))
            parse_interval(sync_cfg["interval"])
        if a.include_tables:
            sync_cfg["include_tables"] = as_list(a.include_tables)
        if a.exclude_tables:
            sync_cfg["exclude_tables"] = as_list(a.exclude_tables)
        sysdef = {"type": "database", "enabled": True, "source_database": src_db, "database": db, "sync": sync_cfg}
        systems[a.name] = sysdef
        config.save(cfg)
        print(f"Sistema '{a.name}' guardado en {config.config_path()}")
        print(f"Siguiente paso: apisync test {a.name}  |  apisync run {a.name}")
        return

    base_url = a.base_url or ask("URL base de la API (ej. https://api.miempresa.com)", prev.get("base_url"))

    auth_type = a.auth_type or ask(f"Autenticación ({'|'.join(AUTH_TYPES)})", (prev.get("auth") or {}).get("type", "none"))
    if auth_type not in AUTH_TYPES:
        die(f"Autenticación inválida: {auth_type}")
    given = parse_kv(a.auth, raw=True)
    auth = {"type": auth_type}
    if auth_type == "headers":
        auth["headers"] = given or parse_kv([ask("Cabecera (Nombre=Valor)")], raw=True)
    else:
        for field, secret in AUTH_FIELDS[auth_type]:
            val = given.pop(field, None)
            if val is None:
                val = ask(field, AUTH_DEFAULTS.get(field), secret=secret, required=field not in AUTH_DEFAULTS)
            if val not in (None, ""):
                auth[field] = parse_value(val) if field == "body" else val
        auth.update({k: parse_value(v) for k, v in given.items()})

    print("  -- Base de datos PostgreSQL destino --")
    db = _ask_db_section(a, prev.get("database"))
    sysdef = {"base_url": base_url, "auth": auth, "headers": parse_kv(a.header, raw=True) or prev.get("headers", {}),
              "timeout": a.timeout or prev.get("timeout", 60), "verify_ssl": not a.no_verify_ssl,
              "enabled": True, "database": db, "endpoints": prev.get("endpoints", {})}
    systems[a.name] = sysdef
    config.save(cfg)
    print(f"Sistema '{a.name}' guardado en {config.config_path()}")
    print(f"Siguiente paso: apisync endpoint add {a.name} <nombre> --path /ruta --interval 15m")


def cmd_system_list(a, cfg):
    rows = []
    for n, s in cfg["systems"].items():
        db = s.get("database") or {}
        if s.get("type") == "database" or s.get("source_database"):
            src = s.get("source_database") or {}
            eng = src.get("engine", "postgres")
            origin = f"db:{eng} ({src.get('path') or src.get('dbname')})"
            auth_t = "-"
            eps = "auto"
        else:
            origin = s.get("base_url")
            auth_t = (s.get("auth") or {}).get("type")
            eps = len(s.get("endpoints") or {})
        rows.append([n, "sí" if s.get("enabled", True) else "no", origin, auth_t,
                     f"{db.get('host')}:{db.get('port')}/{db.get('dbname')}", eps])
    print_table(rows, ["SISTEMA", "ACTIVO", "ORIGEN", "AUTH", "POSTGRES DESTINO", "ENDPOINTS"])


def cmd_system_show(a, cfg):
    s = config.get_system(cfg, a.name)
    print(yaml.safe_dump({a.name: mask_secrets(s)}, sort_keys=False, allow_unicode=True))


def cmd_system_remove(a, cfg):
    config.get_system(cfg, a.name)
    if interactive() and not a.yes and input(f"¿Eliminar sistema '{a.name}'? (s/N): ").lower() != "s":
        return
    del cfg["systems"][a.name]
    config.save(cfg)
    print("Eliminado (las tablas en PostgreSQL no se borran).")


def cmd_system_set(a, cfg):
    config.get_system(cfg, a.name)
    for k, v in parse_kv(a.values, raw=True).items():
        config.set_dotted(cfg["systems"][a.name], k, None if v == "" else parse_value(v))
    config.save(cfg)
    print("Actualizado.")


def cmd_system_enable(a, cfg, value):
    config.get_system(cfg, a.name)
    cfg["systems"][a.name]["enabled"] = value
    config.save(cfg)
    print("Activado." if value else "Desactivado.")


def cmd_db_test(a, cfg):
    s = config.resolve(config.get_system(cfg, a.name))
    conn = storage.connect(s["database"])
    with conn.cursor() as cur:
        cur.execute("SELECT version(), current_database(), current_user")
        v, d, u = cur.fetchone()
    storage.ensure_meta(conn)
    conn.close()
    print(f"Destino OK -> base '{d}' usuario '{u}'\n{v}")
    if s.get("type") == "database" or s.get("source_database"):
        src_cfg = s.get("source_database") or {}
        sync_cfg = s.get("sync") or {}
        sc = db_source.connect_source(src_cfg)
        try:
            tables = db_source.list_tables(
                sc, src_cfg,
                include=as_list(sync_cfg.get("include_tables")),
                exclude=as_list(sync_cfg.get("exclude_tables")),
            )
            print(f"Origen OK ({db_source.normalize_engine(src_cfg.get('engine'))}) -> {len(tables)} tablas detectadas")
        finally:
            sc.close()


# ---------------------------------------------------------------- endpoints
def cmd_endpoint_add(a, cfg):
    config.get_system(cfg, a.system)
    eps = cfg["systems"][a.system].setdefault("endpoints", {}) or {}
    cfg["systems"][a.system]["endpoints"] = eps
    if a.name in eps and not a.force:
        die(f"El endpoint '{a.name}' ya existe en '{a.system}' (usa --force o 'endpoint set')")
    print(f"Configurando endpoint '{a.system}.{a.name}'")
    ep = {"path": a.path or ask("Ruta del endpoint (ej. /v1/clientes)"), "method": a.method.upper()}
    if a.param:
        ep["params"] = parse_kv(a.param)
    if a.body:
        ep["body"] = parse_value(a.body)
    if a.data_path is None and interactive():
        a.data_path = ask("data_path: ruta en el JSON donde está la lista (vacío = raíz)", "", required=False)
    if a.data_path:
        ep["data_path"] = a.data_path
    ep["table"] = a.table or ask("Tabla destino", f"{a.system}_{a.name}")
    if a.pk is None and interactive():
        a.pk = ask("Clave primaria para actualizar registros (ej. id; vacío = solo insertar)", "", required=False)
    if a.pk:
        ep["primary_key"] = [x.strip() for x in a.pk.split(",")]
    if a.mode:
        ep["mode"] = a.mode
    if a.cron:
        ep["cron"] = a.cron
    else:
        ep["interval"] = a.interval or ask("Frecuencia (30s, 15m, 1h, 1d)", "15m")
        parse_interval(ep["interval"])
    if a.pagination != "none":
        pg = {"type": a.pagination}
        for k, v in (("param", a.page_param), ("size_param", a.size_param), ("size", a.page_size),
                     ("next_path", a.next_path), ("cursor_path", a.cursor_path), ("max_pages", a.max_pages)):
            if v is not None:
                pg[k] = v
        ep["pagination"] = pg
    if a.incremental_col or a.incremental_param:
        inc = {}
        if a.incremental_col:
            inc["column"] = a.incremental_col
        if a.incremental_param:
            inc["param"] = a.incremental_param
        if a.stop_on_old:
            inc["stop_on_old"] = True
        ep["incremental"] = inc
    ep["enabled"] = not a.disabled
    eps[a.name] = ep
    config.save(cfg)
    print(f"Endpoint guardado. Pruébalo con: apisync test {a.system} {a.name}")


def cmd_endpoint_list(a, cfg):
    rows = []
    for sn, s in cfg["systems"].items():
        if a.system and sn != a.system:
            continue
        db = s.get("database") or {}
        for en, e in (s.get("endpoints") or {}).items():
            rows.append([sn, en, "sí" if e.get("enabled", True) else "no", e.get("method", "GET"), e.get("path"),
                         f"{db.get('dbname')}.{e.get('schema') or db.get('schema', 'public')}.{e.get('table') or f'{sn}_{en}'}",
                         e.get("cron") or e.get("interval") or "-", e.get("mode") or ("upsert" if e.get("primary_key") else "append")])
    print_table(rows, ["SISTEMA", "ENDPOINT", "ACTIVO", "MÉTODO", "RUTA", "DESTINO", "FRECUENCIA", "MODO"])


def _ep(cfg, system, name):
    config.get_system(cfg, system)
    eps = cfg["systems"][system].get("endpoints") or {}
    if name not in eps:
        die(f"Endpoint '{name}' no existe en '{system}'")
    return eps


def cmd_endpoint_remove(a, cfg):
    eps = _ep(cfg, a.system, a.name)
    del eps[a.name]
    config.save(cfg)
    print("Eliminado (la tabla en PostgreSQL no se borra).")


def cmd_endpoint_set(a, cfg):
    eps = _ep(cfg, a.system, a.name)
    for k, v in parse_kv(a.values, raw=True).items():
        config.set_dotted(eps[a.name], k, None if v == "" else parse_value(v))
    config.save(cfg)
    print("Actualizado.")


def cmd_endpoint_enable(a, cfg, value):
    eps = _ep(cfg, a.system, a.name)
    eps[a.name]["enabled"] = value
    config.save(cfg)
    print("Activado." if value else "Desactivado.")


# ---------------------------------------------------------------- ejecución
def cmd_test(a, cfg):
    sys_cfg = config.resolve(config.get_system(cfg, a.system))
    if sys_cfg.get("type") == "database" or sys_cfg.get("source_database"):
        src_cfg = sys_cfg.get("source_database") or {}
        sync_cfg = sys_cfg.get("sync") or {}
        engine = db_source.normalize_engine(src_cfg.get("engine"))
        sc = db_source.connect_source(src_cfg)
        try:
            tables = db_source.list_tables(
                sc, src_cfg,
                include=as_list(sync_cfg.get("include_tables")),
                exclude=as_list(sync_cfg.get("exclude_tables")),
            )
            if a.endpoint:
                tables = [(s, t) for s, t in tables if t == a.endpoint or f"{s}.{t}" == a.endpoint]
            rows = []
            for sc_name, tb_name in tables:
                cols, pk = db_source.get_table_metadata(sc, engine, sc_name, tb_name)
                inc_col, strict = db_source.detect_incremental_column(cols, pk, sync_cfg.get("incremental_columns"))
                mode = "upsert" if pk else "append"
                rows.append([f"{sc_name}.{tb_name}", len(cols), ",".join(pk) or "-", inc_col or "-", mode])
            print_table(rows, ["TABLA ORIGEN", "COLUMNAS", "PK", "INCREMENTAL", "MODO"])
            print(f"\nTotal: {len(rows)} tablas (prueba sin escribir en la base de datos)")
        finally:
            sc.close()
        return

    if not a.endpoint:
        die("Especifica el nombre del endpoint: apisync test <sistema> <endpoint>")
    s = runner.endpoint_settings(a.system, sys_cfg, a.endpoint)
    ep = runner.render_endpoint(s["ep"], None)
    session = fetcher.make_session(sys_cfg)
    url = fetcher.build_url(sys_cfg["base_url"], ep["path"])
    print(f"{ep.get('method', 'GET')} {url}")
    data = fetcher.request_json(session, a.system, sys_cfg, ep.get("method", "GET").upper(), url,
                                ep.get("params"), ep.get("body"), ep.get("headers"))
    recs = fetcher.extract_records(data, ep.get("data_path"))
    print(f"Registros en la primera página: {len(recs)} (data_path='{ep.get('data_path') or ''}')")
    if not ep.get("data_path"):
        sug = fetcher.suggest_data_paths(data)
        if sug:
            print("Sugerencia: la respuesta contiene listas en: " +
                  ", ".join(f"'{p}' ({n} elem.)" for p, n in sug) +
                  f"\n  -> apisync endpoint set {a.system} {a.endpoint} data_path={sug[0][0]}")
    if recs:
        print("\nEjemplo del primer registro:")
        print(json.dumps(recs[0], indent=2, ensure_ascii=False, default=str)[:3000])
        kinds = {}
        for r in recs:
            for k, v in flatten(r, s["depth"]).items():
                if v is not None:
                    kinds[k] = storage.merge_kind(kinds.get(k), storage.py_kind(v))
                else:
                    kinds.setdefault(k, None)
        print(f"\nColumnas que se crearán en {s['schema']}.{s['table']}:")
        print_table([[k, storage.KIND_PG.get(v, "(null, se crea al llegar valor)")] for k, v in kinds.items()],
                    ["COLUMNA", "TIPO"])
        if s["pk"]:
            miss = [p for p in s["pk"] if p not in kinds]
            print(f"\nClave primaria: {s['pk']}" + (f"  ¡ATENCIÓN: no encontrada {miss}!" if miss else " OK"))
    print("\n(Prueba sin escribir en la base de datos)")


def cmd_run(a, cfg):
    targets = []
    for sn, s in cfg["systems"].items():
        if a.system and sn != a.system:
            continue
        if not a.system and s.get("enabled", True) is False:
            continue
        if s.get("type") == "database" or s.get("source_database"):
            targets.append(("db", sn, a.endpoint))
            continue
        for en, e in (s.get("endpoints") or {}).items():
            if a.endpoint and en != a.endpoint:
                continue
            if not a.endpoint and e.get("enabled", True) is False:
                continue
            targets.append(("api", sn, en))
    if not targets:
        die("No hay endpoints que ejecutar con ese filtro")
    errors = 0
    for kind, sn, en in targets:
        try:
            if kind == "db":
                for r in runner.run_database(cfg, sn, table_filter=en):
                    inc = f" [inc={r['incremental_column']}]" if r.get("incremental_column") else ""
                    print(f"OK   {sn}.{r['endpoint']}: {r['records']} registros -> {r['table']}{inc} ({r['seconds']}s)")
                    for c in r["schema_changes"]:
                        print(f"     + {c['change']}: {c['column']} {c['type']}")
            else:
                r = runner.run_endpoint(cfg, sn, en)
                print(f"OK   {sn}.{en}: {r['records']} registros -> {r['table']} ({r['seconds']}s)")
                for c in r["schema_changes"]:
                    print(f"     + {c['change']}: {c['column']} {c['type']}")
        except Exception as e:
            errors += 1
            print(f"FAIL {sn}{'.' + en if en else ''}: {e}", file=sys.stderr)
    sys.exit(1 if errors else 0)


def cmd_daemon(a, cfg):
    from . import scheduler
    scheduler.run()


def _query_meta(cfg, system, q, params):
    s = config.resolve(config.get_system(cfg, system))
    conn = storage.connect(s["database"])
    try:
        storage.ensure_meta(conn)
        with conn.cursor() as cur:
            cur.execute(q, params)
            return cur.fetchall()
    finally:
        conn.close()


def cmd_runs(a, cfg):
    q = f"""SELECT id, endpoint, to_char(started_at,'YYYY-MM-DD HH24:MI:SS'), status, records, pages,
                   round(extract(epoch FROM finished_at-started_at)::numeric,1), array_to_string(new_columns, ', '), left(error, 120)
            FROM {storage.META}.runs WHERE system=%s AND (%s IS NULL OR endpoint=%s)
            ORDER BY id DESC LIMIT %s"""
    rows = _query_meta(cfg, a.system, q, (a.system, a.endpoint, a.endpoint, a.limit))
    print_table(rows, ["ID", "ENDPOINT", "INICIO", "ESTADO", "REG", "PÁG", "SEG", "COLUMNAS NUEVAS", "ERROR"])


def cmd_changes(a, cfg):
    q = f"""SELECT to_char(detected_at,'YYYY-MM-DD HH24:MI:SS'), endpoint, table_schema||'.'||table_name, column_name,
                   change, data_type, left(sample, 60)
            FROM {storage.META}.schema_changes WHERE system=%s ORDER BY id DESC LIMIT %s"""
    rows = _query_meta(cfg, a.system, q, (a.system, a.limit))
    print_table(rows, ["FECHA", "ENDPOINT", "TABLA", "COLUMNA", "CAMBIO", "TIPO", "EJEMPLO"])


# ---------------------------------------------------------------- parser
def build_parser():
    p = argparse.ArgumentParser(prog="apisync", description="Consume endpoints JSON y guarda en PostgreSQL")
    p.add_argument("-c", "--config", help="Ruta del config.yaml (por defecto $APISYNC_CONFIG o /opt/apisync/config.yaml)")
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("--version", action="version", version=f"apisync {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    # system
    sp = sub.add_parser("system", help="Gestionar sistemas (API + autenticación + BD destino)")
    ss = sp.add_subparsers(dest="sub", required=True)
    x = ss.add_parser("add", help="Agregar sistema (interactivo si faltan datos)")
    x.add_argument("name")
    x.add_argument("--type", choices=("api", "database"), help="Tipo de origen: api (defecto) o database")
    x.add_argument("--base-url")
    x.add_argument("--auth-type", choices=AUTH_TYPES)
    x.add_argument("--auth", action="append", metavar="CLAVE=VALOR", help="Campos de auth (repetible)")
    x.add_argument("--header", action="append", metavar="NOMBRE=VALOR", help="Cabeceras fijas (repetible)")
    x.add_argument("--source-engine", choices=("postgres", "sqlite", "mysql"), help="Motor de BD origen")
    x.add_argument("--source-host"); x.add_argument("--source-port"); x.add_argument("--source-db")
    x.add_argument("--source-user"); x.add_argument("--source-password"); x.add_argument("--source-schema")
    x.add_argument("--source-path", help="Ruta archivo SQLite")
    x.add_argument("--interval", help="Frecuencia para BD origen (30s, 15m, 1h, 1d)")
    x.add_argument("--cron", help="Expresión cron para BD origen")
    x.add_argument("--batch-size", type=int, help="Tamaño de lote para BD origen")
    x.add_argument("--include-tables", help="Tablas a incluir (separadas por coma, admite *)")
    x.add_argument("--exclude-tables", help="Tablas a excluir (separadas por coma, admite *)")
    x.add_argument("--db-host"); x.add_argument("--db-port"); x.add_argument("--db-name")
    x.add_argument("--db-user"); x.add_argument("--db-password"); x.add_argument("--db-schema")
    x.add_argument("--timeout", type=int)
    x.add_argument("--no-verify-ssl", action="store_true")
    x.add_argument("--force", action="store_true")
    x.set_defaults(fn=cmd_system_add)
    ss.add_parser("list", help="Listar sistemas").set_defaults(fn=cmd_system_list)
    for name, fn, h in (("show", cmd_system_show, "Ver configuración"), ("db-test", cmd_db_test, "Probar conexión a PostgreSQL"),
                        ("enable", lambda a, c: cmd_system_enable(a, c, True), "Activar"),
                        ("disable", lambda a, c: cmd_system_enable(a, c, False), "Desactivar")):
        x = ss.add_parser(name, help=h); x.add_argument("name"); x.set_defaults(fn=fn)
    x = ss.add_parser("remove", help="Eliminar sistema"); x.add_argument("name"); x.add_argument("-y", "--yes", action="store_true")
    x.set_defaults(fn=cmd_system_remove)
    x = ss.add_parser("set", help="Modificar valores: apisync system set erp database.host=10.0.0.5 auth.token=xxx")
    x.add_argument("name"); x.add_argument("values", nargs="+", metavar="clave.ruta=valor"); x.set_defaults(fn=cmd_system_set)

    # endpoint
    ep = sub.add_parser("endpoint", help="Gestionar endpoints de un sistema")
    es = ep.add_subparsers(dest="sub", required=True)
    x = es.add_parser("add", help="Agregar endpoint")
    x.add_argument("system"); x.add_argument("name")
    x.add_argument("--path"); x.add_argument("--method", default="GET")
    x.add_argument("--param", action="append", metavar="CLAVE=VALOR", help="Parámetros query (admite {last_success}, {today}...)")
    x.add_argument("--body", help="Body JSON (para POST)")
    x.add_argument("--data-path", help="Ruta a la lista de registros en el JSON, ej. data.items")
    x.add_argument("--table"); x.add_argument("--pk", help="Clave(s) primaria(s) separadas por coma, ej. id")
    x.add_argument("--mode", choices=("append", "upsert", "replace"))
    x.add_argument("--interval", help="30s, 15m, 1h, 1d"); x.add_argument("--cron", help="'*/15 * * * *'")
    x.add_argument("--pagination", default="none", choices=("none", "page", "offset", "next_url", "cursor"))
    x.add_argument("--page-param"); x.add_argument("--size-param"); x.add_argument("--page-size", type=int)
    x.add_argument("--next-path"); x.add_argument("--cursor-path"); x.add_argument("--max-pages", type=int)
    x.add_argument("--incremental-col", help="Campo del JSON para watermark incremental (ej. updated_at o id)")
    x.add_argument("--incremental-param", help="Parámetro query/body donde enviar el último watermark")
    x.add_argument("--stop-on-old", action="store_true", help="Detener paginación al encontrar registros anteriores al watermark")
    x.add_argument("--disabled", action="store_true"); x.add_argument("--force", action="store_true")
    x.set_defaults(fn=cmd_endpoint_add)
    x = es.add_parser("list", help="Listar endpoints"); x.add_argument("system", nargs="?"); x.set_defaults(fn=cmd_endpoint_list)
    for name, fn in (("remove", cmd_endpoint_remove), ("enable", lambda a, c: cmd_endpoint_enable(a, c, True)),
                     ("disable", lambda a, c: cmd_endpoint_enable(a, c, False))):
        x = es.add_parser(name); x.add_argument("system"); x.add_argument("name"); x.set_defaults(fn=fn)
    x = es.add_parser("set", help="Modificar: apisync endpoint set erp clientes interval=5m pagination.size=200")
    x.add_argument("system"); x.add_argument("name"); x.add_argument("values", nargs="+"); x.set_defaults(fn=cmd_endpoint_set)

    # ejecución
    x = sub.add_parser("test", help="Probar un endpoint o BD origen sin escribir en destino")
    x.add_argument("system"); x.add_argument("endpoint", nargs="?")
    x.set_defaults(fn=cmd_test)
    x = sub.add_parser("run", help="Ejecutar ahora (todos, un sistema o un endpoint)")
    x.add_argument("system", nargs="?"); x.add_argument("endpoint", nargs="?"); x.set_defaults(fn=cmd_run)
    sub.add_parser("daemon", help="Planificador continuo (lo usa systemd)").set_defaults(fn=cmd_daemon)
    x = sub.add_parser("runs", help="Historial de ejecuciones"); x.add_argument("system"); x.add_argument("endpoint", nargs="?")
    x.add_argument("-n", "--limit", type=int, default=20); x.set_defaults(fn=cmd_runs)
    x = sub.add_parser("changes", help="Columnas agregadas / tipos cambiados automáticamente")
    x.add_argument("system"); x.add_argument("-n", "--limit", type=int, default=50); x.set_defaults(fn=cmd_changes)
    return p


def main(argv=None):
    a = build_parser().parse_args(argv)
    if a.config:
        import os
        os.environ["APISYNC_CONFIG"] = a.config
    cfg = config.load()
    setup_logging(cfg, a.verbose)
    try:
        a.fn(a, cfg)
    except KeyboardInterrupt:
        sys.exit(130)
    except (KeyError, ValueError) as e:
        die(str(e).strip("'\""))
    except Exception as e:
        if a.verbose:
            raise
        die(f"{type(e).__name__}: {e}")
