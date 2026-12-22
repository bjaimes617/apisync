import copy
import os
import re
import tempfile
from pathlib import Path

import yaml

_ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def config_path(path=None):
    return Path(path or os.environ.get("APISYNC_CONFIG", "/opt/apisync/config.yaml"))


def _load_dotenv(path):
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip().removeprefix("export ").strip()
        v = v.strip().strip('"').strip("'")
        os.environ.setdefault(k, v)


def load(path=None):
    p = config_path(path)
    _load_dotenv(p.parent / ".env")
    if not p.exists():
        return {"settings": {}, "systems": {}}
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    data.setdefault("settings", {})
    data.setdefault("systems", {})
    if data["systems"] is None:
        data["systems"] = {}
    return data


def save(cfg, path=None):
    p = config_path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=".config.", suffix=".yaml")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        yaml.safe_dump(cfg, f, sort_keys=False, allow_unicode=True, default_flow_style=False)
    os.chmod(tmp, 0o600)
    os.replace(tmp, p)


def resolve(value):
    """Sustituye ${VAR} o ${VAR:-defecto} por variables de entorno (o .env)."""
    if isinstance(value, str):
        def rep(m):
            v = os.environ.get(m.group(1))
            if v is None:
                if m.group(2) is not None:
                    return m.group(2)
                raise KeyError(f"Variable de entorno no definida: {m.group(1)}")
            return v
        return _ENV_RE.sub(rep, value)
    if isinstance(value, dict):
        return {k: resolve(v) for k, v in value.items()}
    if isinstance(value, list):
        return [resolve(v) for v in value]
    return value


def get_system(cfg, name):
    systems = cfg.get("systems") or {}
    if name not in systems:
        raise KeyError(f"Sistema '{name}' no existe. Disponibles: {', '.join(systems) or '(ninguno)'}")
    return copy.deepcopy(systems[name])


def set_dotted(d, dotted, value):
    keys = dotted.split(".")
    cur = d
    for k in keys[:-1]:
        if not isinstance(cur.get(k), dict):
            cur[k] = {}
        cur = cur[k]
    if value is None:
        cur.pop(keys[-1], None)
    else:
        cur[keys[-1]] = value
