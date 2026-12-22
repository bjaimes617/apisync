#!/usr/bin/env bash
# Entorno de pruebas local: Postgres temporal + mock API
set -e
B=/tmp/pgv/lib/python3.12/site-packages/pgserver/pginstall/bin
if ! $B/pg_ctl -D /tmp/pgdata status >/dev/null 2>&1; then
  rm -rf /tmp/pgdata
  $B/initdb -D /tmp/pgdata -U postgres --auth=trust -E UTF8 >/dev/null
  $B/pg_ctl -D /tmp/pgdata -o "-p 55432 -k /tmp -c listen_addresses=127.0.0.1" -l /tmp/pg.log start >/dev/null
  sleep 2
fi
$B/psql -h 127.0.0.1 -p 55432 -U postgres -Atc "select version()"
