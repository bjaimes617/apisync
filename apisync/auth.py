"""Tipos de autenticación soportados:

none | basic | bearer | api_key | headers | oauth2_client_credentials | token_login
"""
import logging
import threading
import time
from urllib.parse import urljoin

from .utils import get_path

log = logging.getLogger("apisync.auth")
_cache = {}
_lock = threading.Lock()
TOKEN_TYPES = ("oauth2_client_credentials", "token_login")
AUTH_TYPES = ("none", "basic", "bearer", "api_key", "headers") + TOKEN_TYPES


def invalidate(key):
    with _lock:
        _cache.pop(key, None)


def _cached_token(key, fetch):
    with _lock:
        t = _cache.get(key)
        if t and t[1] > time.time() + 30:
            return t[0]
    tok, ttl = fetch()
    with _lock:
        _cache[key] = (tok, time.time() + max(int(ttl), 60))
    return tok


def _oauth2(auth, base_url, session):
    url = urljoin(base_url.rstrip("/") + "/", auth["token_url"])
    data = {"grant_type": "client_credentials"}
    for k in ("scope", "audience", "resource"):
        if auth.get(k):
            data[k] = auth[k]
    if auth.get("client_auth", "body") == "basic":
        r = session.post(url, data=data, auth=(auth["client_id"], auth["client_secret"]), timeout=30)
    else:
        data.update(client_id=auth["client_id"], client_secret=auth["client_secret"])
        r = session.post(url, data=data, timeout=30)
    r.raise_for_status()
    j = r.json()
    return j["access_token"], int(j.get("expires_in", 3600))


def _login(auth, base_url, session):
    url = urljoin(base_url.rstrip("/") + "/", auth["url"])
    kw = {"data": auth["form"]} if auth.get("form") else {"json": auth.get("body") or {}}
    r = session.request(auth.get("method", "POST").upper(), url, headers=auth.get("headers"), timeout=30, **kw)
    r.raise_for_status()
    j = r.json()
    tok = get_path(j, auth.get("token_path", "access_token"))
    if not tok:
        raise RuntimeError(f"No se encontró el token en '{auth.get('token_path', 'access_token')}' de la respuesta de login")
    ttl = get_path(j, auth["expires_in_path"]) if auth.get("expires_in_path") else None
    return str(tok), int(ttl or auth.get("ttl", 3000))


def get_auth(system_name, sys_cfg, session):
    """Devuelve (headers, params, requests_auth)."""
    auth = sys_cfg.get("auth") or {}
    t = auth.get("type", "none")
    base = sys_cfg.get("base_url", "")
    headers, params, req_auth = {}, {}, None
    if t == "none":
        pass
    elif t == "basic":
        req_auth = (auth["username"], auth["password"])
    elif t == "bearer":
        headers["Authorization"] = f"{auth.get('prefix', 'Bearer')} {auth['token']}".strip()
    elif t == "api_key":
        target = params if auth.get("in", "header") == "query" else headers
        target[auth["name"]] = auth["value"]
    elif t == "headers":
        headers.update({k: str(v) for k, v in (auth.get("headers") or {}).items()})
    elif t == "oauth2_client_credentials":
        tok = _cached_token(system_name, lambda: _oauth2(auth, base, session))
        headers["Authorization"] = f"Bearer {tok}"
    elif t == "token_login":
        tok = _cached_token(system_name, lambda: _login(auth, base, session))
        prefix = auth.get("prefix", "Bearer ")
        headers[auth.get("header", "Authorization")] = f"{prefix}{tok}"
    else:
        raise ValueError(f"Tipo de autenticación desconocido: {t}. Válidos: {', '.join(AUTH_TYPES)}")
    return headers, params, req_auth
