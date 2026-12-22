import logging
import time

from . import config, db_source, fetcher, storage
from .utils import (
    as_list, build_context, cmp_watermark, flatten, format_watermark,
    get_path, max_watermark, normalize_name, normalize_path_key, render_placeholders,
)

log = logging.getLogger("apisync.runner")


def endpoint_settings(system_name, sys_cfg, ep_name):
    eps = sys_cfg.get("endpoints") or {}
    if ep_name not in eps:
        raise KeyError(f"Endpoint '{ep_name}' no existe en '{system_name}'. Disponibles: {', '.join(eps) or '(ninguno)'}")
    ep = eps[ep_name]
    db = sys_cfg.get("database") or {}
    if not db.get("dbname"):
        raise ValueError(f"El sistema '{system_name}' no tiene base de datos destino configurada")
    pk = [normalize_path_key(k) for k in as_list(ep.get("primary_key"))]
    mode = ep.get("mode") or ("upsert" if pk else "append")
    if mode not in ("append", "upsert", "replace"):
        raise ValueError(f"mode inválido: {mode} (append|upsert|replace)")
    if mode == "upsert" and not pk:
        raise ValueError("mode=upsert requiere primary_key")
    return dict(
        ep=ep, db=db,
        schema=normalize_name(ep.get("schema") or db.get("schema", "public")),
        table=normalize_name(ep.get("table") or f"{system_name}_{ep_name}"),
        pk=pk, mode=mode,
        store_raw=ep.get("store_raw", True),
        depth=int(ep.get("flatten_depth", 5)),
    )


def render_endpoint(ep, last, last_watermark=None):
    inc = ep.get("incremental") or {}
    initial = inc.get("initial", ep.get("initial_last_success", "1970-01-01T00:00:00+00:00"))
    wm_val = last_watermark if last_watermark is not None else inc.get("initial")
    ctx = build_context(last, ep.get("initial_last_success", "1970-01-01T00:00:00+00:00"), last_watermark=wm_val)
    out = dict(ep)
    for k in ("path", "params", "body", "headers"):
        if k in out:
            out[k] = render_placeholders(out[k], ctx)
    inc_param = inc.get("param")
    if inc_param and wm_val not in (None, ""):
        where = inc.get("in", "query")
        if where == "body":
            body = dict(out.get("body") or {}) if isinstance(out.get("body"), dict) else {}
            body.setdefault(inc_param, wm_val)
            out["body"] = body
        else:
            params = dict(out.get("params") or {})
            params.setdefault(inc_param, wm_val)
            out["params"] = params
    return out


def run_endpoint(cfg, system_name, ep_name):
    sys_cfg = config.resolve(config.get_system(cfg, system_name))
    s = endpoint_settings(system_name, sys_cfg, ep_name)
    target = f"{s['schema']}.{s['table']}"
    t0 = time.time()
    conn = storage.connect(s["db"])
    total = pages = 0
    changes = []
    inc = s["ep"].get("incremental") or {}
    inc_col = inc.get("column")
    stop_on_old = bool(inc.get("stop_on_old", False))
    try:
        storage.ensure_meta(conn)
        last = storage.last_success(conn, system_name, ep_name)
        wm_row = storage.get_watermark(conn, system_name, ep_name)
        last_wm = wm_row[1] if wm_row else None
        new_wm = None
        run_id = storage.start_run(conn, system_name, ep_name, target)
        try:
            ep = render_endpoint(s["ep"], last, last_watermark=last_wm)
            for recs in fetcher.iter_pages(system_name, sys_cfg, ep):
                pages += 1
                hit_old = False
                if inc_col:
                    filtered = []
                    for r in recs:
                        val = get_path(r, inc_col)
                        if val is not None:
                            new_wm = max_watermark(new_wm, val)
                            if stop_on_old and last_wm is not None and cmp_watermark(val, last_wm) < 0:
                                hit_old = True
                                continue
                        filtered.append(r)
                    recs = filtered
                if recs:
                    rows = [flatten(r, s["depth"]) for r in recs]
                    changes += storage.write(
                        conn, s["schema"], s["table"], rows,
                        raws=recs if s["store_raw"] else None, pk=s["pk"], mode=s["mode"],
                        system=system_name, endpoint=ep_name,
                        truncate=(s["mode"] == "replace" and pages == 1))
                    total += len(rows)
                    if s["mode"] != "replace":
                        conn.commit()
                if hit_old:
                    break
            if inc_col and new_wm is not None:
                storage.set_watermark(conn, system_name, ep_name, inc_col, format_watermark(new_wm))
            conn.commit()
            new_cols = [f"{c} ({t})" for c, _, t, _ in changes]
            storage.finish_run(conn, run_id, "ok", total, pages, new_cols, None)
        except Exception as e:
            conn.rollback()
            storage.finish_run(conn, run_id, "error", total, pages,
                               [f"{c} ({t})" for c, _, t, _ in changes], f"{type(e).__name__}: {e}"[:4000])
            raise
    finally:
        conn.close()
    res = dict(system=system_name, endpoint=ep_name, table=target, records=total, pages=pages,
               schema_changes=[{"column": c, "change": ch, "type": t} for c, ch, t, _ in changes],
               seconds=round(time.time() - t0, 2))
    log.info("[%s.%s] OK %s registros (%s páginas) -> %s en %.2fs%s", system_name, ep_name, total, pages,
             target, res["seconds"], f" | cambios de esquema: {len(changes)}" if changes else "")
    return res


def run_database(cfg, system_name, table_filter=None):
    """Extrae todas las tablas (o una tabla) de un sistema tipo 'database' de forma incremental."""
    sys_cfg = config.resolve(config.get_system(cfg, system_name))
    src_cfg = sys_cfg.get("source_database") or {}
    dst_db = sys_cfg.get("database") or {}
    if not dst_db.get("dbname"):
        raise ValueError(f"El sistema '{system_name}' no tiene base de datos destino configurada")
    sync_cfg = sys_cfg.get("sync") or {}
    engine = db_source.normalize_engine(src_cfg.get("engine"))
    batch_size = int(sync_cfg.get("batch_size", 2000))
    store_raw = sync_cfg.get("store_raw", False)
    overrides = sync_cfg.get("table_overrides") or {}
    cand_cols = sync_cfg.get("incremental_columns")

    src_conn = db_source.connect_source(src_cfg)
    dst_conn = storage.connect(dst_db)
    results = []
    try:
        storage.ensure_meta(dst_conn)
        tables = db_source.list_tables(
            src_conn, src_cfg,
            include=as_list(sync_cfg.get("include_tables")),
            exclude=as_list(sync_cfg.get("exclude_tables")),
        )
        if table_filter:
            tables = [(sc, tb) for sc, tb in tables if tb == table_filter or f"{sc}.{tb}" == table_filter]
            if not tables:
                raise KeyError(f"Tabla '{table_filter}' no encontrada en '{system_name}'")

        for src_schema, src_table in tables:
            ov = overrides.get(f"{src_schema}.{src_table}") or overrides.get(src_table) or {}
            if ov.get("enabled") is False:
                continue
            table_key = f"{src_schema}.{src_table}"
            cols, detected_pk = db_source.get_table_metadata(src_conn, engine, src_schema, src_table)
            col_types = {c: t for c, t in cols}

            raw_pk = as_list(ov.get("primary_key")) or detected_pk
            pk = [normalize_name(k) for k in raw_pk]
            mode = ov.get("mode") or ("upsert" if pk else "append")
            if mode == "upsert" and not pk:
                raise ValueError(f"Tabla '{table_key}': mode=upsert requiere primary_key")

            if "incremental_column" in ov:
                inc_col = ov["incremental_column"] or None
                strict_gt = bool(inc_col and len(raw_pk) == 1 and raw_pk[0].lower() == inc_col.lower())
            else:
                inc_col, strict_gt = db_source.detect_incremental_column(cols, detected_pk, cand_cols)

            dst_schema = normalize_name(ov.get("schema") or dst_db.get("schema") or src_schema or "public")
            dst_table = normalize_name(ov.get("table") or src_table)
            target = f"{dst_schema}.{dst_table}"

            wm_row = storage.get_watermark(dst_conn, system_name, table_key)
            last_wm = wm_row[1] if wm_row and wm_row[0] == inc_col else None
            new_wm = None
            t0 = time.time()
            total = batches = 0
            changes = []
            run_id = storage.start_run(dst_conn, system_name, table_key, target)
            try:
                for batch in db_source.iter_table_batches(
                    src_conn, engine, src_schema, src_table,
                    inc_col=inc_col, inc_col_type=col_types.get(inc_col),
                    watermark=last_wm, strict_gt=strict_gt, batch_size=batch_size,
                ):
                    batches += 1
                    rows = [{normalize_name(k): v for k, v in r.items()} for r in batch]
                    if inc_col:
                        for r in batch:
                            val = r.get(inc_col)
                            if val is not None:
                                new_wm = max_watermark(new_wm, val)
                    changes += storage.write(
                        dst_conn, dst_schema, dst_table, rows,
                        raws=batch if store_raw else None, pk=pk, mode=mode,
                        system=system_name, endpoint=table_key,
                        truncate=(mode == "replace" and batches == 1),
                    )
                    total += len(rows)
                    if mode != "replace":
                        dst_conn.commit()
                if inc_col and new_wm is not None:
                    storage.set_watermark(dst_conn, system_name, table_key, inc_col, format_watermark(new_wm))
                dst_conn.commit()
                new_cols = [f"{c} ({t})" for c, _, t, _ in changes]
                storage.finish_run(dst_conn, run_id, "ok", total, batches, new_cols, None)
            except Exception as e:
                dst_conn.rollback()
                storage.finish_run(dst_conn, run_id, "error", total, batches,
                                   [f"{c} ({t})" for c, _, t, _ in changes], f"{type(e).__name__}: {e}"[:4000])
                raise

            res = dict(system=system_name, endpoint=table_key, table=target, records=total, pages=batches,
                       incremental_column=inc_col,
                       schema_changes=[{"column": c, "change": ch, "type": t} for c, ch, t, _ in changes],
                       seconds=round(time.time() - t0, 2))
            log.info("[%s.%s] OK %s registros (%s lotes, inc=%s) -> %s en %.2fs",
                     system_name, table_key, total, batches, inc_col or "-", target, res["seconds"])
            results.append(res)
    finally:
        src_conn.close()
        dst_conn.close()
    return results
