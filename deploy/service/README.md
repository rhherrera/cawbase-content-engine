# Referencia del servicio HTTP independiente (A10)

Imagen y Compose **de referencia** para operar `cawbase-content-engine` como servicio HTTP independiente, sin
CAWbase (D-A10-04). No es una plataforma de producción: no hay TLS, ni réplicas, ni copias de seguridad
automáticas, ni registro de imágenes. La protección y la restauración (A06–A08) siguen siendo **solo Python**:
este servicio no las expone por HTTP.

| Archivo | Para qué |
|---|---|
| `Dockerfile` | Imagen construida **desde la wheel candidata**, verificada por SHA-256 (falla si no coincide). Usuario sin privilegios (uid 10001). |
| `compose.yaml` | PostgreSQL + motor con `llama_server` (endpoint privado, alias y clave explícitos). Puerto solo en loopback. |
| `compose.env.example` | Variables de ejemplo (valores ficticios, sin secretos). Copiar a `.env`. |
| `.gitignore` | `secrets/` y `.env` nunca entran en Git. |

## 1. Verificar y construir la imagen

La wheel y su hash vienen del manifiesto de la entrega (`release-manifest.json` / `SHA256SUMS`, canal privado
D-A10-03). Verificá antes de usarla:

```bash
cd RELEASE_DIR && shasum -a 256 -c SHA256SUMS
```

```bash
docker build -f deploy/service/Dockerfile \
  --build-arg WHEEL=cawbase_content_engine-0.8.0rc1-py3-none-any.whl \
  --build-arg WHEEL_SHA256=SHA256_DEL_MANIFIESTO \
  -t cawbase-content-engine:0.8.0rc1 RELEASE_DIR/artifacts
```

`EXTRAS` (por defecto `http,postgres`) admite otro perfil, p. ej. `http,sqlite` para un nodo único. La imagen base
es la oficial de Python (Debian); sus licencias son las del proveedor de la imagen.

## 2. Secretos

Tres archivos bajo `./secrets/` (o `CCE_SECRETS_DIR`), legibles por el uid 10001 dentro del contenedor y **nunca**
en Git:

| Archivo | Contenido |
|---|---|
| `postgres_password` | contraseña de PostgreSQL |
| `engine_database_url` | `postgresql+asyncpg://cce:***@postgres:5432/cce` (con la contraseña de `postgres_password` en lugar de `***`) |
| `inference_api_key` | clave del `llama-server` (la de `server.env` en A09-1, o la que entregue el stack) |

El servicio lee la URL y la clave con las variables `…_FILE` (exclusivas con la variable directa). Ningún secreto
aparece en logs, errores ni `/readyz`.

## 3. Arranque

```bash
cp deploy/service/compose.env.example deploy/service/.env
```

Editá `.env`: `CCE_IMAGE`, `CCE_INFERENCE_URL` (salida `EndpointUrl` del stack AWS o la dirección `--bind` on-premise)
y `CCE_INFERENCE_MODEL_ALIAS` (`qwen3.6-27b-q8_0` en AWS, `qwen3.6-27b-q4km` on-premise).

```bash
docker compose -f deploy/service/compose.yaml --env-file deploy/service/.env up -d --wait
```

El motor **migra antes de escuchar** (`MIGRATE_ON_START=true`; fallo ⇒ salida ≠ 0, sin HTTP). Con varias réplicas,
migrá una vez desde una tarea de despliegue (`cawbase-content-engine migrate`) y arrancá las réplicas con
`MIGRATE_ON_START=false`.

- `GET /livez`: proceso vivo (sin base).
- `GET /readyz`: base y esquema compatibles. **No** depende del endpoint de inferencia: con el endpoint caído el
  servicio sigue listo y `analyze-text` responde `503 inference_unavailable`.

## 4. Primer administrador y claves

```bash
docker compose -f deploy/service/compose.yaml --env-file deploy/service/.env exec -T engine \
  cawbase-content-engine bootstrap-admin
```

El secreto se muestra una sola vez. Con él: `POST /v1/admin/scopes`, `POST /v1/admin/clients` y
`POST /v1/admin/clients/{id}/api-keys` (con `Idempotency-Key`). **Restricción de despliegue:** no emitas claves con
permisos de A02–A08 hasta que **todos** los runtimes que acceden a la base estén en esta versión.

## 5. Parada, copia de seguridad y recuperación

```bash
docker compose -f deploy/service/compose.yaml --env-file deploy/service/.env stop -t 30 engine
```

`stop` envía SIGTERM; el servicio termina las peticiones en curso y sale con 0. Antes de actualizar de versión, hacé
una copia de PostgreSQL (`pg_dump -Fc`): las migraciones son solo hacia adelante y la recuperación de una
actualización fallida es **restaurar la copia** y volver a la imagen anterior (`docs/installation-and-operations.md`).
`docker compose … down -v` borra el volumen `pgdata`: solo para entornos descartables.

## 6. Prueba de humo local

`scripts/compose_smoke.sh WHEEL OUT_DIR` construye la imagen desde la wheel, rechaza un hash incorrecto, levanta este
Compose con un endpoint **simulado** y comprueba arranque, autenticación, un análisis autenticado por el adaptador
real, el endpoint caído y la parada. Es evidencia de ingeniería, no de calidad del modelo (A09-2).
