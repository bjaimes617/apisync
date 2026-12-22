import logging
from urllib.parse import urljoin

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from . import __version__
from .auth import TOKEN_TYPES, get_auth, invalidate
from .utils import get_path

log = logging.getLogger("apisync.fetcher")


def make_session(sys_cfg):
    s = requests.Session()
    retry = Retry(total=int(sys_cfg.get("retries", 3)), backoff_factor=2,
                  status_forcelist=(429, 500, 502, 503, 504), allowed_methods=None, raise_on_status=False)
    adapter = HTTPAdapter(max_retries=retry)
    s.mount("http://", adapter)
    s.mount("https://", adapter)
    s.headers.update({"Accept": "application/json", "User-Agent": f"apisync/{__version__}"})
    s.headers.update({k: str(v) for k, v in (sys_cfg.get("headers") or {}).items()})
    s.verify = sys_cfg.get("verify_ssl", True)
    return s


def build_url(base, path):
    if str(path).startswith(("http://", "https://")):
        return path
    return base.rstrip("/") + "/" + str(path).lstrip("/")


def request_json(session, system_name, sys_cfg, method, url, params=None, body=None, headers=None):
    timeout = float(sys_cfg.get("timeout", 60))
    auth_type = (sys_cfg.get("auth") or {}).get("type", "none")
    for attempt in (1, 2):
        h, p, a = get_auth(system_name, sys_cfg, session)
        h.update(headers or {})
        allp = {**(params or {}), **p} or None
        log.debug("%s %s params=%s", method, url, params)
        resp = session.request(method, url, params=allp, json=body, headers=h, auth=a, timeout=timeout)
        if resp.status_code in (401, 403) and attempt == 1 and auth_type in TOKEN_TYPES:
            log.info("[%s] token rechazado (%s), renovando...", system_name, resp.status_code)
            invalidate(system_name)
            continue
        if resp.status_code >= 400:
            raise RuntimeError(f"HTTP {resp.status_code} en {method} {resp.url}: {resp.text[:500]}")
        if not resp.content:
            return None
        try:
            return resp.json()
        except ValueError:
            raise RuntimeError(f"La respuesta no es JSON ({resp.headers.get('Content-Type')}): {resp.text[:300]}")


def extract_records(data, data_path=None):
    d = get_path(data, data_path) if data_path else data
    if d is None:
        return []
    if isinstance(d, dict):
        return [d]
    if isinstance(d, list):
        return [x if isinstance(x, dict) else {"value": x} for x in d]
    return [{"value": d}]


def suggest_data_paths(data, prefix="", depth=0):
    """Busca claves que contengan listas de objetos (ayuda para configurar data_path)."""
    found = []
    if isinstance(data, dict) and depth < 4:
        for k, v in data.items():
            path = f"{prefix}.{k}" if prefix else k
            if isinstance(v, list) and v and isinstance(v[0], dict):
                found.append((path, len(v)))
            elif isinstance(v, dict):
                found += suggest_data_paths(v, path, depth + 1)
    return found


def _set(params, body, key, value, where):
    if where == "body" and isinstance(body, dict):
        body[key] = value
    else:
        params[key] = value


def iter_pages(system_name, sys_cfg, ep):
    """Genera listas de registros (una por página)."""
    session = make_session(sys_cfg)
    method = ep.get("method", "GET").upper()
    url = build_url(sys_cfg["base_url"], ep["path"])
    base_params = dict(ep.get("params") or {})
    base_body = ep.get("body")
    headers = ep.get("headers")
    data_path = ep.get("data_path")
    pg = ep.get("pagination") or {}
    ptype = pg.get("type", "none")
    max_pages = int(pg.get("max_pages", 1000))
    where = pg.get("in", "query")

    def call(u, params, body):
        return request_json(session, system_name, sys_cfg, method, u, params, body, headers)

    if ptype == "none":
        yield extract_records(call(url, base_params, base_body), data_path)
        return

    if ptype in ("page", "offset"):
        size = int(pg["size"]) if pg.get("size") else None
        cur = int(pg.get("start", 1 if ptype == "page" else 0))
        for _ in range(max_pages):
            params = dict(base_params)
            body = dict(base_body) if isinstance(base_body, dict) else base_body
            _set(params, body, pg.get("param", "page" if ptype == "page" else "offset"), cur, where)
            if size and pg.get("size_param"):
                _set(params, body, pg["size_param"], size, where)
            data = call(url, params, body)
            recs = extract_records(data, data_path)
            if not recs:
                break
            yield recs
            if size and len(recs) < size:
                break
            if pg.get("total_pages_path") and ptype == "page":
                total = get_path(data, pg["total_pages_path"])
                if total is not None and cur >= int(total):
                    break
            cur += 1 if ptype == "page" else len(recs)
        return

    if ptype == "next_url":
        u, params = url, base_params
        for _ in range(max_pages):
            data = call(u, params, base_body)
            recs = extract_records(data, data_path)
            if recs:
                yield recs
            nxt = get_path(data, pg.get("next_path", "next"))
            if not nxt or not recs:
                break
            u, params = urljoin(u, str(nxt)), None
        return

    if ptype == "cursor":
        cursor = None
        for _ in range(max_pages):
            params = dict(base_params)
            body = dict(base_body) if isinstance(base_body, dict) else base_body
            if cursor:
                _set(params, body, pg.get("param", "cursor"), cursor, where)
            data = call(url, params, body)
            recs = extract_records(data, data_path)
            if recs:
                yield recs
            cursor = get_path(data, pg.get("cursor_path", "next_cursor"))
            if not cursor or not recs:
                break
        return

    raise ValueError(f"Paginación desconocida: {ptype} (none|page|offset|next_url|cursor)")
