import datetime as dt
import decimal
import hashlib
import re

SEP = "__"
PG_MAX_IDENT = 63
_invalid = re.compile(r"[^a-z0-9_]+")


def get_path(obj, path):
    """Obtiene un valor con notación de puntos: 'data.items', 'result.0.rows'."""
    if path in (None, "", "."):
        return obj
    cur = obj
    for part in str(path).split("."):
        if cur is None:
            return None
        if isinstance(cur, list):
            try:
                cur = cur[int(part)]
            except (ValueError, IndexError):
                return None
        elif isinstance(cur, dict):
            cur = cur.get(part)
        else:
            return None
    return cur


def normalize_segment(name):
    n = _invalid.sub("_", str(name).strip().lower()).rstrip("_")
    if not n.strip("_"):
        n = "col"
    if n[0].isdigit():
        n = "c_" + n
    return n


def limit_ident(name):
    if len(name) <= PG_MAX_IDENT:
        return name
    h = hashlib.md5(name.encode()).hexdigest()[:8]
    return name[: PG_MAX_IDENT - 9] + "_" + h


def normalize_name(name):
    return limit_ident(normalize_segment(name))


def normalize_path_key(dotted):
    """'cliente.id' -> 'cliente__id' (igual que flatten)."""
    return limit_ident(SEP.join(normalize_segment(p) for p in str(dotted).split(".")))


def flatten(obj, max_depth=5, _parent="", _out=None, _depth=0):
    """Aplana diccionarios anidados: {'a': {'b': 1}} -> {'a__b': 1}. Las listas se mantienen (JSONB)."""
    out = {} if _out is None else _out
    for k, v in obj.items():
        key = f"{_parent}{SEP}{normalize_segment(k)}" if _parent else normalize_segment(k)
        if isinstance(v, dict) and v and _depth < max_depth:
            flatten(v, max_depth, key, out, _depth + 1)
        else:
            out[limit_ident(key)] = v
    return out


def parse_interval(value):
    """'30s', '15m', '2h', '1d' o número de segundos."""
    if isinstance(value, (int, float)):
        return int(value)
    m = re.fullmatch(r"\s*(\d+)\s*([smhd]?)\s*", str(value).lower())
    if not m:
        raise ValueError(f"Intervalo inválido: {value!r} (usa 30s, 15m, 2h, 1d)")
    return int(m.group(1)) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2) or "s"]


def as_list(v):
    if v is None or v == "":
        return []
    if isinstance(v, (list, tuple)):
        return [str(x).strip() for x in v if str(x).strip()]
    return [x.strip() for x in str(v).split(",") if x.strip()]


def render_placeholders(obj, ctx):
    """Reemplaza {now}, {today}, {last_success}... en strings de params/body/path."""
    if isinstance(obj, str):
        for k, v in ctx.items():
            obj = obj.replace("{" + k + "}", v)
        return obj
    if isinstance(obj, dict):
        return {k: render_placeholders(v, ctx) for k, v in obj.items()}
    if isinstance(obj, list):
        return [render_placeholders(v, ctx) for v in obj]
    return obj


def build_context(last_success, initial="1970-01-01T00:00:00+00:00", last_watermark=None):
    now = dt.datetime.now(dt.timezone.utc)
    ls = last_success or dt.datetime.fromisoformat(initial)
    if ls.tzinfo is None:
        ls = ls.replace(tzinfo=dt.timezone.utc)
    wm = str(last_watermark) if last_watermark is not None else ls.isoformat(timespec="seconds")
    return {
        "now": now.isoformat(timespec="seconds"),
        "today": now.date().isoformat(),
        "yesterday": (now.date() - dt.timedelta(days=1)).isoformat(),
        "last_success": ls.isoformat(timespec="seconds"),
        "last_success_date": ls.date().isoformat(),
        "last_success_epoch": str(int(ls.timestamp())),
        "now_epoch": str(int(now.timestamp())),
        "last_watermark": wm,
        "last_cursor": wm,
    }


def format_watermark(val):
    if val is None:
        return None
    if isinstance(val, (dt.datetime, dt.date, dt.time)):
        return val.isoformat()
    return str(val)


def _to_number(val):
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float, decimal.Decimal)):
        return decimal.Decimal(str(val))
    if isinstance(val, str):
        s = val.strip()
        if s and re.fullmatch(r"-?\d+(?:\.\d+)?", s):
            return decimal.Decimal(s)
    return None


def cmp_watermark(a, b):
    """Compara dos watermarks (-1, 0, 1). Usa comparación numérica si ambos son números."""
    na, nb = _to_number(a), _to_number(b)
    if na is not None and nb is not None:
        return -1 if na < nb else (1 if na > nb else 0)
    sa, sb = format_watermark(a), format_watermark(b)
    return -1 if sa < sb else (1 if sa > sb else 0)


def max_watermark(cur_max, val):
    if val is None:
        return cur_max
    if cur_max is None:
        return val
    return val if cmp_watermark(val, cur_max) > 0 else cur_max


SECRET_EXACT = {"token", "value", "api_key", "apikey", "pass", "passwd"}


def _is_secret(key):
    k = key.lower()
    return k in SECRET_EXACT or "password" in k or "secret" in k


def mask_secrets(obj):
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if isinstance(v, str) and v and _is_secret(k) and not v.startswith("${"):
                out[k] = "****"
            else:
                out[k] = mask_secrets(v)
        return out
    if isinstance(obj, list):
        return [mask_secrets(x) for x in obj]
    return obj
