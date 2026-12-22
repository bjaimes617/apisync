# APISync

Consume endpoints JSON de distintos sistemas o extrae bases de datos completas hacia PostgreSQL, de forma periódica, incremental y con **creación automática de columnas** cuando aparecen claves nuevas.

## Instalación (como root)

```bash
cd /var/www/html/apisync && bash install.sh
```

Queda instalado en `/opt/apisync` (entorno virtual, `config.yaml`, `.env`), comando global `/usr/local/bin/apisync` y servicio `apisync.service`.

Opciones globales del CLI:
- `-c <ruta>`, `--config <ruta>`: usar un `config.yaml` específico (por defecto `$APISYNC_CONFIG` o `/opt/apisync/config.yaml`).
- `-v`, `--verbose`: salida detallada (`DEBUG`).
- `--version`: muestra la versión instalada.

---

## Gestión de sistemas (`apisync system`)

Un **sistema** puede ser de tipo `api` (endpoints REST/JSON) o `database` (extracción completa de una base de datos PostgreSQL, SQLite o MySQL hacia PostgreSQL).

### 1. Agregar un sistema nuevo: `apisync system add <nombre>`

Si omites opciones, el comando las pregunta de forma interactiva. Si el sistema ya existe, debes pasar `--force` para reemplazarlo (o usar `system set` para editarlo).

#### Opciones de destino (PostgreSQL, comunes a `api` y `database`)
| Flag | Descripción | Defecto |
|---|---|---|
| `--db-host` | Host de PostgreSQL destino | `localhost` |
| `--db-port` | Puerto de PostgreSQL destino | `5432` |
| `--db-name` | Base de datos destino (se crea si no existe) | *(obligatorio)* |
| `--db-user` | Usuario de PostgreSQL destino | `postgres` |
| `--db-password` | Contraseña o `${VAR}` definida en `.env` | `""` |
| `--db-schema` | Esquema destino por defecto | `public` |
| `--force` | Sobrescribe el sistema si ya existe | `false` |

#### Opción A: Sistema tipo API (`--type api`, por defecto si pasas `--base-url`)
| Flag | Descripción | Defecto |
|---|---|---|
| `--type api` | Define el sistema como API JSON | `api` |
| `--base-url` | URL base de la API (ej. `https://erp.miempresa.com/api`) | *(obligatorio)* |
| `--auth-type` | `none`, `basic`, `bearer`, `api_key`, `headers`, `oauth2_client_credentials`, `token_login` | `none` |
| `--auth CLAVE=VALOR` | Campo de autenticación (repetible, ej. `--auth token='${ERP_TOKEN}'`) | – |
| `--header NOMBRE=VALOR` | Cabecera HTTP fija (repetible, ej. `--header X-Empresa=01`) | – |
| `--timeout` | Timeout HTTP en segundos | `60` |
| `--no-verify-ssl` | Desactiva verificación de certificados SSL | `false` |

Ejemplo completo (API):
```bash
apisync system add erp --type api --base-url https://erp.miempresa.com/api \
  --auth-type bearer --auth token='${ERP_TOKEN}' \
  --header X-Empresa=01 --timeout 60 \
  --db-host localhost --db-name erp_datos --db-user postgres --db-password '${PG_PASSWORD}' --db-schema erp
```

#### Opción B: Sistema tipo Base de Datos (`--type database`)
Extrae todas las tablas de una base de datos origen (o las filtradas) detectando automáticamente claves primarias y columnas incrementales (`updated_at`, `modified_at`, `id`, etc.).

| Flag | Descripción | Defecto |
|---|---|---|
| `--type database` | Define el sistema como base de datos origen | – |
| `--source-engine` | Motor origen: `postgres`, `sqlite`, `mysql` | `postgres` |
| `--source-host` | Host de la BD origen (`postgres`/`mysql`) | `localhost` |
| `--source-port` | Puerto de la BD origen | `5432` / `3306` |
| `--source-db` | Nombre de la BD origen | *(obligatorio)* |
| `--source-user` | Usuario de la BD origen | `postgres` / `root` |
| `--source-password` | Contraseña origen o `${VAR}` | `""` |
| `--source-schema` | Esquema origen en PostgreSQL (`*` = todos los esquemas de usuario) | `public` |
| `--source-path` | Ruta al archivo `.sqlite` (solo `--source-engine sqlite`) | – |
| `--interval` | Frecuencia de sincronización (`30s`, `15m`, `1h`, `1d`) | `15m` |
| `--cron` | Expresión cron (ej. `'*/15 * * * *'`), alternativa a `--interval` | – |
| `--batch-size` | Filas leídas/escritas por lote | `2000` |
| `--include-tables` | Lista separada por comas o patrones glob (ej. `clientes,facturas*`) | *(todas)* |
| `--exclude-tables` | Tablas a omitir separadas por comas (ej. `tmp_*,logs`) | *(ninguna)* |

Ejemplo completo (Base de datos PostgreSQL → PostgreSQL):
```bash
apisync system add erp_db --type database --source-engine postgres \
  --source-host 10.0.0.5 --source-db erp_prod --source-user readonly --source-password '${ERP_DB_PASS}' \
  --source-schema public --exclude-tables 'tmp_*,audit_*' \
  --db-host localhost --db-name erp_datos --db-user postgres --db-password '${PG_PASSWORD}' --db-schema erp_replica \
  --interval 15m --batch-size 2000
```

> Nota: para `--source-engine mysql` es necesario tener `pymysql` instalado en el entorno (`pip install pymysql`).

### 2. Editar, consultar y administrar sistemas existentes

| Comando | Descripción |
|---|---|
| `apisync system list` | Lista todos los sistemas, estado, origen, destino y endpoints |
| `apisync system show <nombre>` | Muestra el YAML del sistema (ocultando secretos literales) |
| `apisync system db-test <nombre>` | Prueba la conexión al destino (crea la BD si no existe) y, si es `database`, también al origen |
| `apisync system set <nombre> clave.ruta=valor ...` | Modifica cualquier campo usando notación de puntos. Si pasas `clave=` (vacío), elimina la clave |
| `apisync system enable <nombre>` / `disable <nombre>` | Activa o desactiva el sistema sin borrar su configuración |
| `apisync system remove <nombre> [-y]` | Elimina el sistema de `config.yaml` (no borra tablas en PostgreSQL) |

Ejemplos de edición con `system set`:
```bash
# Cambiar token o contraseña de un sistema API
apisync system set erp auth.token='${NUEVO_TOKEN}' timeout=90

# Cambiar host de BD destino o esquema
apisync system set erp database.host=10.0.0.20 database.schema=erp_v2

# Ajustar frecuencia, tamaño de lote o filtros en un sistema database
apisync system set erp_db sync.interval=5m sync.batch_size=5000
apisync system set erp_db sync.exclude_tables='["tmp_*","sessions"]'

# Eliminar una clave opcional (valor vacío)
apisync system set erp_db sync.cron=
```

---

## Gestión de endpoints (`apisync endpoint`, para sistemas `api`)

### Agregar un endpoint: `apisync endpoint add <sistema> <nombre>`

| Flag | Descripción | Defecto |
|---|---|---|
| `--path` | Ruta relativa o URL completa (ej. `/v1/clientes`) | *(obligatorio)* |
| `--method` | Método HTTP (`GET`, `POST`, etc.) | `GET` |
| `--param CLAVE=VALOR` | Parámetro query (repetible; admite placeholders como `{last_success_date}`) | – |
| `--body` | Cuerpo JSON para `POST` (ej. `'{"fecha":"{today}"}'`) | – |
| `--data-path` | Ruta dentro del JSON donde está la lista (ej. `data.items`) | *(raíz)* |
| `--table` | Tabla destino en PostgreSQL | `<sistema>_<nombre>` |
| `--pk` | Clave(s) primaria(s) separadas por coma (ej. `id` o `serie,numero`) | – |
| `--mode` | `append`, `upsert` o `replace` | `upsert` si hay `--pk`, si no `append` |
| `--interval` | Frecuencia (`30s`, `15m`, `1h`, `1d`) | `15m` |
| `--cron` | Expresión cron (`'*/30 * * * *'`) | – |
| `--pagination` | `none`, `page`, `offset`, `next_url`, `cursor` | `none` |
| `--page-param` | Nombre del parámetro de página/offset/cursor | – |
| `--size-param` | Nombre del parámetro de tamaño de página | – |
| `--page-size` | Cantidad de registros por página | – |
| `--next-path` | Ruta al enlace siguiente (para `next_url`) | `next` |
| `--cursor-path` | Ruta al cursor siguiente (para `cursor`) | `next_cursor` |
| `--max-pages` | Límite máximo de páginas por ejecución | `1000` |
| `--incremental-col` | Campo del JSON usado como watermark (ej. `updated_at` o `id`) | – |
| `--incremental-param` | Parámetro query/body donde enviar el último watermark | – |
| `--stop-on-old` | Detiene paginación al encontrar registros anteriores al watermark | `false` |
| `--disabled` | Crea el endpoint desactivado | `false` |
| `--force` | Sobrescribe si el endpoint ya existe | `false` |

### Editar y administrar endpoints existentes

| Comando | Descripción |
|---|---|
| `apisync endpoint list [sistema]` | Lista los endpoints configurados |
| `apisync endpoint set <sistema> <ep> clave.ruta=valor ...` | Modifica cualquier valor del endpoint |
| `apisync endpoint enable <sistema> <ep>` / `disable <sistema> <ep>` | Activa o desactiva el endpoint |
| `apisync endpoint remove <sistema> <ep>` | Elimina el endpoint de `config.yaml` |

Ejemplos:
```bash
apisync endpoint add erp clientes --path /v1/clientes --data-path data --pk id --interval 15m \
  --incremental-col updated_at --incremental-param since

apisync endpoint add erp facturas --path /v1/facturas --param desde='{last_success_date}' \
  --pk numero --cron '*/30 * * * *' --pagination page --page-param page --size-param per_page --page-size 200

apisync endpoint set erp clientes interval=5m pagination.size=200
apisync endpoint disable erp facturas
```

---

## Pruebas, ejecución y monitoreo

```bash
apisync test erp clientes     # prueba endpoint sin escribir en BD (sugiere data_path y columnas)
apisync test erp_db           # lista tablas detectadas, PK y columna incremental sin escribir
apisync run erp clientes      # ejecuta un endpoint
apisync run erp_db            # ejecuta toda la BD origen (o 'apisync run erp_db tabla')
apisync run                   # ejecuta todos los sistemas activos

apisync runs erp [-n 20]      # historial de ejecuciones
apisync changes erp [-n 50]   # columnas agregadas o ampliadas automáticamente
```

### Automatización con systemd
```bash
systemctl enable --now apisync
journalctl -u apisync -f
```
Los secretos se recomiendan en `/opt/apisync/.env` (`PG_PASSWORD=...`) y referenciarlos como `${PG_PASSWORD}`.
El daemon recarga `config.yaml` automáticamente al detectar cambios (cada 30s por defecto, no hace falta reiniciar).

---

## Autenticación soportada (sistemas `api`)

| `type` | Campos |
|---|---|
| `none` | – |
| `basic` | `username`, `password` |
| `bearer` | `token` |
| `api_key` | `name`, `value`, `in` (`header` / `query`) |
| `headers` | `headers: {X-Token: ...}` |
| `oauth2_client_credentials` | `token_url`, `client_id`, `client_secret`, `scope` |
| `token_login` | `url`, `body` (JSON), `token_path` (ej. `data.token`), opc. `expires_in_path`, `header`, `prefix` |

Los tokens se cachean y se renuevan solos ante un `401`/`403`.

## Cómo se guardan los datos

- Una tabla por endpoint o tabla origen (`esquema.tabla`). Objetos anidados se aplanan: `{"cliente":{"id":5}}` → `cliente__id`. Las listas se guardan como `JSONB`.
- **Clave nueva en el JSON o columna nueva → `ALTER TABLE ADD COLUMN` automático** con el tipo inferido (`BOOLEAN`, `BIGINT`, `DOUBLE PRECISION`, `NUMERIC`, `TEXT`, `JSONB`).
- Si un campo cambia de tipo se amplía de forma segura (`BIGINT → DOUBLE → TEXT`), nunca se pierden datos.
- Columnas de control: `_api_ingested_at`, `_api_updated_at`, `_api_raw` (JSON original).
- Modos: `append` (inserta siempre), `upsert` (con `primary_key`, inserta o actualiza solo cuando hay cambios), `replace` (vacía y recarga).
- Extracción incremental por **watermark** (`apisync_meta.watermarks`): en endpoints API (`incremental.column` / `incremental.param` / `{last_watermark}`) y en bases de datos completas (detecta `updated_at`, `modified_at`, `id`, etc. y extrae únicamente registros nuevos o modificados).
- Auditoría en el esquema `apisync_meta`: tablas `runs`, `schema_changes` y `watermarks`.

## Placeholders en `path`, `params` y `body`

`{now}`, `{today}`, `{yesterday}`, `{last_success}`, `{last_success_date}`, `{last_success_epoch}`, `{now_epoch}`, `{last_watermark}`, `{last_cursor}`
— `last_success` es el inicio de la última ejecución exitosa; `last_watermark` es el último valor procesado de `incremental.column`.

## Paginación

`none`, `page` (`param`, `size_param`, `size`, `total_pages_path`), `offset`, `next_url` (`next_path`),
`cursor` (`param`, `cursor_path`). Todas aceptan `max_pages` e `in: body` para paginar en el body de un `POST`.

Ver `config.example.yaml` para un ejemplo completo.
