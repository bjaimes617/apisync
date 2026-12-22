#!/usr/bin/env bash
# Instalador de APISync. Ejecutar como root:  bash install.sh
set -euo pipefail
APP_DIR="${APP_DIR:-/opt/apisync}"
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

[ "$(id -u)" -eq 0 ] || { echo "Ejecuta este script como root"; exit 1; }

echo ">> Instalando dependencias del sistema..."
if command -v apt-get >/dev/null; then
  apt-get update -y -qq && apt-get install -y -qq python3 python3-venv python3-pip >/dev/null
elif command -v dnf >/dev/null; then
  dnf install -y -q python3 python3-pip
elif command -v yum >/dev/null; then
  yum install -y -q python3 python3-pip
fi

echo ">> Copiando aplicación a $APP_DIR"
mkdir -p "$APP_DIR"
if [ "$SRC_DIR" != "$APP_DIR" ]; then
  rm -rf "$APP_DIR/apisync"
  cp -r "$SRC_DIR/apisync" "$SRC_DIR/requirements.txt" "$SRC_DIR/config.example.yaml" "$SRC_DIR/README.md" "$APP_DIR/"
  cp "$SRC_DIR/.env.example" "$APP_DIR/" 2>/dev/null || true
fi
find "$APP_DIR/apisync" -name '__pycache__' -prune -exec rm -rf {} + 2>/dev/null || true

echo ">> Creando entorno virtual"
[ -x "$APP_DIR/venv/bin/python" ] || python3 -m venv "$APP_DIR/venv"
"$APP_DIR/venv/bin/pip" install -q --upgrade pip
"$APP_DIR/venv/bin/pip" install -q -r "$APP_DIR/requirements.txt"

if [ ! -f "$APP_DIR/config.yaml" ]; then
  cat > "$APP_DIR/config.yaml" <<'EOF'
settings:
  timezone: America/Caracas
  workers: 8
  run_on_start: true
  log_level: INFO
  log_file: /var/log/apisync.log
systems: {}
EOF
fi
[ -f "$APP_DIR/.env" ] || cp "$APP_DIR/.env.example" "$APP_DIR/.env" 2>/dev/null || touch "$APP_DIR/.env"
chmod 600 "$APP_DIR/config.yaml" "$APP_DIR/.env"

echo ">> Instalando comando /usr/local/bin/apisync"
cat > /usr/local/bin/apisync <<EOF
#!/usr/bin/env bash
export APISYNC_CONFIG="\${APISYNC_CONFIG:-$APP_DIR/config.yaml}"
export PYTHONPATH="$APP_DIR\${PYTHONPATH:+:\$PYTHONPATH}"
exec "$APP_DIR/venv/bin/python" -m apisync "\$@"
EOF
chmod +x /usr/local/bin/apisync

if command -v systemctl >/dev/null && [ -d /etc/systemd/system ]; then
  echo ">> Instalando servicio systemd apisync.service"
  sed "s#/opt/apisync#$APP_DIR#g" "$SRC_DIR/apisync.service" > /etc/systemd/system/apisync.service
  systemctl daemon-reload
fi

echo
echo "Instalación completa."
echo "  1) apisync system add <nombre>          # API, autenticación y BD destino"
echo "  2) apisync endpoint add <sistema> <ep>  # ruta, frecuencia, tabla"
echo "  3) apisync test <sistema> <ep>          # prueba sin escribir"
echo "  4) systemctl enable --now apisync       # automatizar"
