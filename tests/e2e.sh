#!/usr/bin/env bash
# Prueba end-to-end: configura sistema y endpoint vía CLI, ejecuta, cambia el esquema del JSON y verifica.
set -e
cd "$(dirname "$0")/.."
PY=/tmp/asv/bin/python
PSQL="/tmp/pgv/lib/python3.12/site-packages/pgserver/pginstall/bin/psql -h 127.0.0.1 -p 55432 -U postgres"
export APISYNC_CONFIG=/tmp/apisync_test/config.yaml
rm -rf /tmp/apisync_test; mkdir -p /tmp/apisync_test
echo "MOCK_PASS=secreto" > /tmp/apisync_test/.env
$PSQL -qc "DROP DATABASE IF EXISTS prueba_api" postgres
A="$PY -m apisync"

$PY tests/mock_api.py 58080 & MOCK=$!
trap "kill $MOCK" EXIT
sleep 1
curl -s -XPOST localhost:58080/_version -d '{"v":1}' >/dev/null

echo "=== system add"
$A system add mock --base-url http://127.0.0.1:58080 --auth-type token_login \
  --auth url=/auth/login --auth 'body={"user":"admin","pass":"${MOCK_PASS}"}' --auth token_path=data.token \
  --db-host 127.0.0.1 --db-port 55432 --db-name prueba_api --db-user postgres --db-password "" --db-schema ventas </dev/null
$A system db-test mock
echo "=== endpoint add"
$A endpoint add mock clientes --path /v1/clientes --data-path data.items --pk id --interval 10s --table clientes \
  --pagination page --page-param page --size-param per_page --page-size 2 --param 'desde={last_success_date}' </dev/null
$A endpoint list
$A system show mock
echo "=== test"
$A test mock clientes
echo "=== run v1"
$A run mock clientes
$PSQL -d prueba_api -c "select id,nombre,activo,saldo,direccion__ciudad,tags,_api_updated_at is not null upd from ventas.clientes order by id"
echo "=== run v2 (claves nuevas + int->float)"
curl -s -XPOST localhost:58080/_version -d '{"v":2}' >/dev/null
$A run mock
echo "=== run v3 (bool->text)"
curl -s -XPOST localhost:58080/_version -d '{"v":3}' >/dev/null
$A run mock clientes
$PSQL -d prueba_api -c "select id,nombre,activo,saldo,email,direccion__pais__codigo,_api_updated_at is not null upd from ventas.clientes order by id"
$PSQL -d prueba_api -c "\d ventas.clientes"
$A changes mock
$A runs mock
echo "=== modo append + replace"
$A endpoint add mock hist --path /v1/clientes --data-path data.items --table clientes_hist --interval 1h --pagination page --size-param per_page --page-size 2 </dev/null
$A run mock hist; $A run mock hist
$A endpoint set mock hist mode=replace
$A run mock hist
$PSQL -d prueba_api -Atc "select 'hist rows (esperado 5): '||count(*) from ventas.clientes_hist"
echo "=== error controlado"
$A endpoint add mock malo --path /no/existe --interval 1h </dev/null --table malo
$A run mock malo || echo "(falló como se esperaba)"
$A runs mock -n 3
echo "=== daemon 15s"
timeout -s TERM 15 $A daemon || true
$A runs mock -n 5
echo "TODO OK"
