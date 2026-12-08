# Instalación y operación

> **Estado: A01 implementada en `0.1.0`, cerrada y aceptada por el usuario (commit aceptado `1b5ffab`; GitHub Actions aprobado en `main` y en `feature/a01-product-foundation`, según confirmación explícita del usuario). A02 implementada en `0.2.0`: evidencia y niveles en el [informe de A02](a02-implementation-report.md); A02 cerrada y aceptada por el usuario (commit aceptado `f4ad3e7`; GitHub Actions pasó sobre ese commit, según su confirmación explícita).** Evidencia y alcance real de las pruebas: [informe de implementación](a01-implementation-report.md). Los comandos y variables de este documento existen y se ejercitan en `tests/test_processes.py`, `tests/test_distribution.py` y `examples/`. **El paquete no está publicado** (D-05): se instala desde wheel/sdist locales.
>
> **A10 (`0.8.0rc1`, candidata preparada; no aceptada ni publicada):** los comandos de instalación usan la wheel de la entrega verificada por SHA-256 (§20); perfiles de B01, migración explícita, orden de despliegue y recuperación en §20; operación completa en la [guía del operador](operator-guide.md).

Relacionado: [API pública](public-api.md) · [persistencia y migraciones](persistence-and-migrations.md) · [seguridad y aislamiento](security-and-isolation.md) · [desarrollo](development.md).

## 1. Instalación y extras (D-08; nombres de extras adoptados)

| Extra | Aporta | Uso típico |
|---|---|---|
| *(base)* | contratos, configuración, persistencia (SQLAlchemy Core asíncrono, Pydantic) | API de CAWbase en Lambda (con un driver) |
| `postgres` | `asyncpg` | PostgreSQL |
| `sqlite` | `aiosqlite` | SQLite |
| `migrations` | `alembic` | quien ejecute migraciones |
| `http` | `fastapi`, `uvicorn`, `migrations` | adaptador HTTP y servicio independiente |
| `documents` | `lxml`, `pikepdf` (A05), `pypdf` (A08) | extracción, protección y verificación DOCX/PDF |
| `protection` | `cryptography` (A06) | proteger y restaurar texto (cifrado de correspondencias); no se importa con el paquete |

No hay extra `inference`: el adaptador `llama-server` (A09-2) es parte de la base, usa la biblioteca estándar y se importa solo al componerlo.

Instalación desde los artefactos de una entrega (no hay publicación; `scripts/build_release.py` los construye desde un `git archive` del commit, §20.1), después de `shasum -a 256 -c SHA256SUMS`:

```bash
uv pip install "cawbase-content-engine[postgres] @ ./artifacts/cawbase_content_engine-0.8.0rc1-py3-none-any.whl"            # host embebido (sin HTTP ni Alembic)
uv pip install "cawbase-content-engine[postgres,migrations] @ ./artifacts/cawbase_content_engine-0.8.0rc1-py3-none-any.whl"  # trabajo de despliegue que migra
uv pip install "cawbase-content-engine[http,postgres] @ ./artifacts/cawbase_content_engine-0.8.0rc1-py3-none-any.whl"        # servicio independiente
```

Reglas: la base no depende de FastAPI, Alembic, drivers, inferencia ni librerías de documentos; ningún extra pesado se vuelve dependencia transitiva de la base; ningún `__init__` compartido importa código opcional. Python ≥ 3.13.

<a id="configuracion"></a>
## 2. Configuración explícita

### 2.1 Reglas

- La configuración se construye de forma **explícita**; importar el paquete no lee variables de entorno ni archivos (D-11).
- Precedencia (propuesta): **argumentos explícitos > variables de entorno (solo si el código llama a `EngineConfig.from_env()` o lo hace el CLI) > valores por defecto**. No hay archivo de configuración en A01. Para secretos, la variante `*_FILE` (ruta a un archivo) tiene el mismo rango que la variable y es mutuamente excluyente con ella.
- La validación ocurre al construir `EngineConfig`/`ContentEngine` y falla con `configuration_invalid` sin tocar la red.

### 2.2 Campos

| Campo | Variable (CLI/`from_env`) | Por defecto | Notas |
|---|---|---|---|
| `database_url` | `CAWBASE_CONTENT_ENGINE_DATABASE_URL` / `_FILE` | — | `SecretStr`. Esquemas aceptados: `postgresql+asyncpg://`, `sqlite+aiosqlite://`. Drivers síncronos u otros dialectos ⇒ error |
| `async_engine` | (solo Python) | — | `AsyncEngine` del host. **Exclusivo** con `database_url` |
| `pool_size`, `max_overflow`, `pool_timeout_s` | `…_POOL_SIZE`, `…_MAX_OVERFLOW`, `…_POOL_TIMEOUT_S` | los de SQLAlchemy (5 / 10 / 30) | Solo modo URL; con engine inyectado ⇒ error (no son aplicables) |
| `connect_timeout_s` | `…_CONNECT_TIMEOUT_S` | 10 | Modo URL |
| `statement_timeout_ms` | `…_STATEMENT_TIMEOUT_MS` | 5000 | PostgreSQL: del lado servidor al abrir conexión (modo URL). SQLite: `busy_timeout` |
| `lock_timeout_s` | `…_LOCK_TIMEOUT_S` | 60 | Espera máxima de bloqueo de migración |
| `limits` | `…_LIMIT_*` | ver §7 | |
| *(servicio)* `migrate_on_start` | `…_MIGRATE_ON_START` | `true` | Solo servicio independiente |
| *(servicio)* `migration_database_url` | `…_MIGRATION_DATABASE_URL` / `_FILE` | = `database_url` | Credencial con DDL, usada solo durante la preparación previa a escuchar. Cerrarla no borra las credenciales de la memoria ni del entorno del proceso: para separación estricta, usar migración externa ([persistencia §4.4](persistence-and-migrations.md#44-permisos-ddl-y-consecuencias-del-arranque-automático)) |
| *(servicio)* `host`, `port` | `…_HOST`, `…_PORT` | `127.0.0.1`, `8080` | Escucha local por defecto |
| *(servicio)* `enable_openapi` | `…_ENABLE_OPENAPI` | `false` | |
| *(servicio)* `log_level`, `log_format` | `…_LOG_LEVEL`, `…_LOG_FORMAT` | `INFO`, `json` | Solo el servicio configura logging |

### 2.3 Combinaciones rechazadas

| Caso | Resultado |
|---|---|
| `database_url` **y** `async_engine` | `configuration_invalid` (conexión ambigua) |
| Ninguno | `configuration_invalid` |
| `async_engine` sincrónico, dialecto no soportado o driver distinto de los previstos | `configuration_invalid` |
| Opciones de pool junto a `async_engine` | `configuration_invalid` |
| `database_url` y `database_url_file` a la vez | `configuration_invalid` |
| Límites fuera de rango (≤ 0 o por encima del máximo) | `configuration_invalid` |
| Engine inyectado que incumple las [precondiciones del host](public-api.md#6-transacciones) (driver, nivel de aislamiento, control transaccional de SQLite) | `configuration_invalid` / `transaction_incompatible`; el motor **no** modifica el engine ajeno |

### 2.4 Secretos en la configuración

Todo valor secreto es `SecretStr`: no aparece en `repr`, `str`, logs, errores ni diagnóstico. La URL se muestra, si hace falta, solo con host/puerto/base y sin credenciales; los diagnósticos HTTP ni siquiera eso (ver §5). En A01 no hay opción `echo` de SQL (registraría parámetros).

## 3. Modos de uso

| Modo | Pasos | Migra |
|---|---|---|
| **Embebido (Python)**, p. ej. worker | `EngineConfig(...)` → `await engine.start()` → operaciones → `await engine.aclose()` | no |
| **Lambda/API de CAWbase** | instala base + `postgres`; inicializa fuera del cold start pesado (una consulta de verificación); el esquema ya fue migrado por el despliegue | no |
| **Router montado** | `create_router(engine)` en un host FastAPI propio | no |
| **Servicio independiente** | `cawbase-content-engine serve` | **sí, antes de escuchar** (configurable); sin HTTP durante la preparación |
| **Despliegue** | `cawbase-content-engine migrate` (o `migrations.upgrade`) antes de actualizar workers | sí, explícito |

El ejemplo de aceptación Python (sin CAWbase, sin HTTP, sin modelo) está especificado en la [matriz de aceptación](features/A01-base-del-producto-instalacion-independiente.md#17-matriz-de-aceptacion).

### CLI (implementado)

| Subcomando | Función | Extra necesario |
|---|---|---|
| `version` | versión del paquete | base |
| `check` | estado del esquema (`schema_status`), sin migrar; código de salida ≠ 0 si no es compatible | base + driver |
| `migrate` | `upgrade` con bloqueo y plazo | `migrations` + driver |
| `bootstrap-admin [--secret-file RUTA]` | bootstrap inicial ([seguridad](security-and-isolation.md#bootstrap-administrativo)) | base + driver |
| `recover-admin --confirm [--secret-file RUTA]` | recuperación administrativa (misma sección) | base + driver |
| `serve` | servicio HTTP: valida, migra (por defecto), verifica y solo entonces escucha | `http` + driver |

La URL de base solo por entorno (`CAWBASE_CONTENT_ENGINE_DATABASE_URL`) o `…_FILE`; nunca como argumento visible en la lista de procesos. Códigos de salida: `0` éxito; `2` configuración inválida o extra faltante; `3` migración (fallo o bloqueo vencido, en `serve`); `4` esquema ausente/incompatible o base inaccesible; `1` otro error. Uso real (`python -m cawbase_content_engine` equivale a `cawbase-content-engine`):

```bash
export CAWBASE_CONTENT_ENGINE_DATABASE_URL='sqlite+aiosqlite:////ruta/absoluta/engine.db'   # o postgresql+asyncpg://...
cawbase-content-engine migrate                             # explícito; una transacción y un bloqueo
cawbase-content-engine check                               # JSON; salida 0 solo si el esquema es compatible
cawbase-content-engine bootstrap-admin --secret-file ./admin.key
cawbase-content-engine serve --host 127.0.0.1 --port 8080 --workers 1
```

<a id="estados-de-arranque-y-readiness"></a>
## 4. Estados de arranque y readiness

### 4.1 Secuencia de arranque del servicio independiente (decisión D-29, antes P-14)

El lanzador (`cawbase-content-engine serve`) ejecuta, en este orden y **antes de abrir el puerto**:

1. **Validar la configuración** (ambigüedad, límites, secretos). Fallo ⇒ salida ≠ 0.
2. **Ejecutar las migraciones automáticas**, salvo `migrate_on_start=false` (migración externa). Usa `migration_database_url` si está definida, y el bloqueo único de [persistencia §4.3](persistence-and-migrations.md#43-bloqueo-y-coordinación-de-migraciones-decisión-d-24-antes-p-06).
3. **Comprobar compatibilidad y acceso con las credenciales de runtime** (se abre un `ContentEngine` con esas credenciales y `start()` lee el estado del esquema: conectividad y niveles compatibles; los permisos de escritura no se sondean y se verifican por uso).
4. **Iniciar el servicio HTTP** (y, si se pidieron varios workers, lanzarlos).

Mientras ocurren los pasos 1–3 **el servicio no escucha**: no hay `/livez` ni `/readyz`. El despliegue debe conceder tiempo de arranque suficiente (al menos `lock_timeout_s` más la duración esperada de migración) y usar una sonda/periodo de gracia de **arranque**, no una sonda de vitalidad que mate el proceso por no responder.

Ante fallo de migración, esquema incompatible, bloqueo vencido o runtime sin acceso: **no se inicia tráfico HTTP**, se registra un error saneado (código y motivo genérico, sin URL ni credenciales) y el proceso **termina con código distinto de cero**. No existe una opción para quedarse escuchando tras un fallo de arranque. Códigos de salida propuestos: `2` configuración, `3` migración (fallo o bloqueo), `4` incompatibilidad/acceso de runtime, `1` otro.

### 4.2 Varios workers e instancias

- **Un lanzador, N workers:** el lanzador completa 1–3 **una vez** y recién después inicia los workers. Los workers **nunca migran**; cada uno, antes de atender, comprueba compatibilidad con las credenciales de runtime (paso 3 en su proceso) y termina con código ≠ 0 si falla. No se supone ninguna migración de fondo.
- **Varias instancias del servicio** (réplicas, contenedores): cada lanzador ejecuta 1–3; el bloqueo de migración garantiza que solo una aplica la secuencia y las demás esperan hasta `lock_timeout_s`, releen el esquema y continúan sin escribir (o fallan por timeout).
- **Qué ocurre cuando un worker falla después de que el lanzador preparó el servicio** (comportamiento *observado* con Uvicorn ≥ 0.50, cubierto por `tests/test_processes.py::TestWorkerFailures`; la política del supervisor es de Uvicorn, no del producto):

  | Situación | Comportamiento observado | Código de salida del servicio |
  |---|---|---|
  | El worker **no logra inicializar** (p. ej. el esquema dejó de ser compatible tras la preparación): su `start()` falla | Registra `worker_startup_failed` (código estable, sin URL/credenciales/rutas); Uvicorn lo sale con su código 3 y **detiene el supervisor**: el servicio termina y deja de escuchar. Ningún worker migra ni «repara» el esquema | `4` (incompatibilidad); el lanzador lo recupera de un marcador privado porque Uvicorn solo informa «3» |
  | Un worker **muere después de empezar a servir** (p. ej. `SIGKILL`) | El supervisor lo **reinicia** (`Child process [pid] died`); el otro worker sigue sirviendo; el reemplazo comprueba compatibilidad antes de atender y **no migra**; `/readyz` vuelve a 200 cuando está listo | el servicio sigue vivo |
  | El reemplazo **no logra inicializar** | Igual que la primera fila: detiene el servicio | `4` |

  **Política decidida (D-32):** es exactamente lo observado arriba. No hay límite ni *backoff* de reinicios tras una muerte posterior al arranque; limitarlos corresponde al orquestador y queda fuera de A01.
- Uvicorn anterior a 0.50 **reinicia indefinidamente** los workers que fallan al iniciar (release notes de Uvicorn 0.50.0: «Stop the multiprocess supervisor when a worker exits with code 3 instead of restarting it forever»). Por eso la cota declarada pasó de `uvicorn>=0.32` a `uvicorn>=0.50`.
- Los registros de Uvicorn (`uvicorn`, `uvicorn.error`) pasan por el mismo manejador JSON del servicio; el formateador imprime solo el mensaje (nunca `exc_info`), de modo que un fallo de arranque de un worker no vuelca trazas en el log del servicio.
- La fábrica de aplicación para ejecutarse con un servidor externo (p. ej. `uvicorn módulo:app --workers N`) **no migra**: exige migración externa o previa y solo verifica compatibilidad al arrancar cada worker.

### 4.3 Liveness y readiness (con el servicio ya escuchando)

- `GET /livez`: el proceso responde. **No** consulta la base.
- `GET /readyz`: `200 {"status":"ready"}` solo en estado `ready`; `503 {"status":"not_ready","state":"<estado>"}` en los demás.

| Estado (post-arranque) | Significado | `/readyz` | Rutas `/v1/*` |
|---|---|---|---|
| `ready` | esquema compatible verificado y base accesible | 200 | normales |
| `degraded_database` | estaba listo y la base dejó de responder | 503 | 503 `database_unavailable` |
| `schema_incompatible` | la comprobación periódica detecta un esquema fuera del rango compatible (p. ej. otro despliegue migró hacia un nivel que este runtime no soporta) | 503 | 503 `schema_incompatible` |
| `stopping` | cierre ordenado | 503 | 503 `engine_not_ready` |

Al empezar a escuchar, el servicio ya superó los pasos 1–3 y está en `ready`; no existen estados HTTP «starting», «migrating» ni «failed» (esas fases ocurren antes de escuchar o terminan el proceso).

### 4.4 Condiciones de `ready`

Todas: (1) configuración válida; (2) migración completada o innecesaria; (3) compatibilidad de esquema verificada con credenciales de runtime ([reglas](persistence-and-migrations.md#45-compatibilidad-p-10)); (4) comprobación periódica barata de conectividad y nivel de esquema (`SELECT` con tiempo límite ≈ 1 s, cacheada ≈ 2 s) correcta. El estado de infraestructura «encendido» no equivale a readiness.

### 4.5 Modo embebido

No hay `/readyz`. `await engine.start()` falla con tipo de error (`SchemaMissingError`, `SchemaIncompatibleError`, `DatabaseUnavailableError`); `await engine.readiness()` devuelve el mismo resumen grueso para que el host lo exponga. Nada migra.

<a id="diagnostico"></a>
## 5. Diagnóstico seguro

- Públicos (`/livez`, `/readyz`): solo estados gruesos. No incluyen versión, URL, host, ruta de archivo, nombre de base, usuario ni mensajes del driver.
- Autenticado (`GET /v1/admin/diagnostics`, `admin:diagnostics:read`): versión del paquete, backend (`postgresql` | `sqlite`), `schema_level` y `min_runtime_level` actual y esperado, modo de migración (`on_start` | `external`), estado. **Nunca**: URL de conexión, credenciales, rutas internas, nombre de host/base/schema real, claves, hashes ni conteos de recursos por alcance.
- Los motivos detallados de fallo (excepción original, driver) van solo a logs del servidor con el filtrado de §7.

## 6. Observabilidad

<a id="observabilidad"></a>

Principios (aplican a logs, métricas y eventos): sin contenido de usuario, sin secretos, sin prompts, sin URLs ni encabezados `Authorization`, sin valores de `metadata`/`display_name`/`description`.

- Logging estándar (`logging`) con logger raíz `cawbase_content_engine`. La **librería no configura logging global** (ni handlers, ni niveles, ni formato); solo el servicio independiente lo configura.
- Campos permitidos por evento: `event`, `request_id`, `operation`, `outcome`, `error_code`, `duration_ms`, `key_id`, `client_id`, `scope_id`, `schema_level`. `scope_id` es opaco; el host debe elegir identificadores sin información personal.
- Eventos mínimos: arranque/cierre, transición de estado, inicio/fin/fallo de migración (con revisiones, sin SQL), bloqueo adquirido/vencido, autenticación fallida (solo código genérico y `key_id` si es sintácticamente válido; nunca el secreto), emisión y revocación de claves, errores internos.
- **Métricas: no implementadas en A01** (eran una propuesta). Solo existen los logs de arriba; la limitación de tasa se delega al despliegue (proxy inverso/ingreso): el motor no limita intentos de autenticación ni solicitudes por tiempo, y no escribe `last_used_at` ni cachea la autenticación.
- `X-Request-ID` generado por el servidor y presente en logs y en el cuerpo de error.
- Un test debe demostrar la ausencia de secretos/URLs/metadatos en logs, errores y respuestas ([matriz](features/A01-base-del-producto-instalacion-independiente.md#17-matriz-de-aceptacion)).

<a id="limites-operativos"></a>
## 7. Límites operativos y criterios de instalación liviana

### 7.1 Límites (implementados con estos valores iniciales; ajustables con `Limits`)

| Límite | Valor inicial propuesto |
|---|---|
| Cuerpo HTTP | 64 KiB (413 si se excede) |
| `scope_id` | 1–128 caracteres `[A-Za-z0-9._:-]` |
| `display_name` / `description` | 200 / 1000 caracteres |
| `metadata` | objeto JSON ≤ 4 KiB serializado |
| `name` de cliente | 1–64 `[a-z0-9-]` |
| Grants de alcance por clave | ≤ 100 |
| Claves activas por cliente | ≤ 100 |
| Página de listados | por defecto 50, máximo 200 (paginación por cursor) |
| `lock_timeout_s` | 60 |
| Plazo de conexión / sentencia | 10 s / 5 s |
| Pool (modo URL) | valores por defecto de SQLAlchemy salvo que se configuren |

Superar un límite ⇒ `limit_exceeded` o `validation_failed`, sin efecto parcial.

### 7.2 Criterios medibles de importación e instalación liviana (mediciones en el informe)

| Criterio | Verificación | Umbral inicial propuesto |
|---|---|---|
| `import cawbase_content_engine` no importa módulos prohibidos | subproceso que compara `sys.modules`; lista prohibida: `fastapi`, `starlette`, `uvicorn`, `alembic`, `asyncpg`, `aiosqlite`, `torch`, `numpy`, `transformers`, y librerías de PDF/DOCX | cero coincidencias |
| Sin efectos externos al importar | subproceso con sockets/archivos/hilos vigilados | cero conexiones, cero archivos creados, hilos adicionales = 0, loggers sin handlers añadidos |
| Tiempo de importación | `scripts/measure_import.py` desde un wheel instalado en venv limpio; gate `test_installed_import_cost_meets_the_decided_references` | **mediana en caliente ≤ 300 ms** (D-33); el frío se informa sin umbral |
| Tamaño del entorno base | tamaño instalado (base sin extras, sin `__pycache__`) | **≤ 40 MiB** (D-33) |
| Dependencias transitivas de la base | `pip list` en entorno limpio | solo las declaradas en P-01/P-03 |
| Aislamiento de extras | instalar base sola, base+`http`, base+`postgres`, base+`sqlite` en entornos separados | cada combinación importa y ejecuta su camino sin los otros extras |

Los umbrales quedaron fijados por D-33 (ya no son provisionales). Si un entorno de CI no los cumple se informa el resultado; no se relajan por cuenta propia.

## 8. Diferencias PostgreSQL / SQLite y recomendaciones operativas

Detalle en [persistencia y migraciones](persistence-and-migrations.md#6-diferencias-reales-entre-postgresql-y-sqlite). Resumen operativo:

- PostgreSQL: producción y base compartida con CAWbase; roles separados de migración y runtime; copias con las herramientas habituales.
- SQLite: un solo escritor; WAL recomendado; un solo nodo; las migraciones bloquean al resto de escritores del archivo; copia del archivo con la base quiescente o con la API de copia en línea; sin PITR.
- En ninguno de los dos se promete rollback de migraciones: restaurar desde copia.

## 9. Integración con workers y Lambda (distribución de dependencias)

- **API/Lambda de CAWbase**: base + `postgres`. Nunca `http`, `migrations`, inferencia ni documentos. El engine puede inyectarse desde el punto de composición del host. Migraciones fuera del cold start.
- **Worker de CAWbase**: la misma versión del paquete con `documents,protection` (no hay extra `inference`; ver §20.2).
- **Orden de despliegue**: migrar (credencial DDL) → actualizar API/workers. La versión del paquete que corre debe ser compatible con el esquema ([reglas](persistence-and-migrations.md#45-compatibilidad-p-10)).
- El servidor de inferencia no forma parte de A01.


## 10. Mediciones registradas (macOS, no Linux)

Metodología, versiones y plataforma de cada medición están en el [informe de implementación](a01-implementation-report.md#mediciones). Resumen: `scripts/measure_distribution.py` instala el wheel en un venv limpio y mide importación en frío/en caliente, tamaño de `site-packages` y módulos de terceros cargados. Criterio decidido (D-33): **mediana en caliente ≤ 300 ms** y **≤ 40 MiB** instalados; la importación en frío (≈ 0,9 s) se informa sin umbral. Medido en Linux (Docker) y macOS: caliente ≈ 0,2 s, tamaño 17,5–27,5 MiB. No hay mediciones en GitHub Actions ni x86_64.

## 11. A02 — Límites y observabilidad (implementado)

> **Implementado en `0.2.0` (A02); cerrado y aceptado por el usuario (commit `f4ad3e7`).** Valores iniciales (E-A02-07), configurables mediante `Limits` (nombres de campo en [API pública §10.9](public-api.md#109-notas-de-implementación-020)); no se relajó ningún umbral de A01. Los límites de A01 (§7.1) **no cambian**, en particular el cuerpo HTTP de 64 KiB: los cuerpos de A02 (un elemento por solicitud) caben en él.

### 11.1 Límites

| Límite | Valor inicial |
|---|---|
| `profile_id`, `category_id`, `type_id` | 1–64 caracteres `^[a-z0-9][a-z0-9_-]*$` |
| `display_name` / `description` de perfil | 200 / 1000 (como alcances) |
| `name` / `definition` de elemento | 100 / 1500 caracteres |
| Ejemplo | 1–300 caracteres; hasta 5 positivos y 5 negativos por elemento |
| `translations` | como máximo 1 idioma (el no primario), con `name` y `definition` bajo los mismos límites |
| Texto total por elemento (nombre, definición, ejemplos, traducción) | ≤ 8 KiB en UTF-8 |
| `priority` | entero 1–10000 |
| `eligibility_threshold`, `tie_tolerance` | número finito en [0, 1] |
| Perfiles por alcance | ≤ 50 no eliminados; ≤ 500 filas en total (incluidos eliminados) |
| Categorías / tipos por perfil | ≤ 50 / ≤ 50 no eliminados; ≤ 250 filas de cada clase en total |
| Versiones por perfil | ≤ 500 (sin purga: al alcanzarlo, publicar falla con `limit_exceeded`) |
| Instantánea | ≤ 1 MiB canónico (100 elementos de hasta 8 KiB caben con margen; un contenido con muchos caracteres que se escapan en JSON puede exceder el límite al publicar ⇒ `limit_exceeded`, sin efecto parcial) |
| Página de listados | por defecto 50, máximo 200 (como A01) |

Superar un límite ⇒ `limit_exceeded` (o `validation_failed` para forma/rango), sin efecto parcial. Los contadores se comprueban dentro de la transacción de escritura.

### 11.2 Observabilidad

Se aplican los principios de [§6](#observabilidad). Además:

- Campos permitidos nuevos por evento: `profile_id`, `category_id`, `type_id`, `version_number`, `version_id`, `draft_revision`, `revision`. **Prohibidos**: `display_name`, `description`, nombres, definiciones, ejemplos, traducciones, instantáneas, cuerpos de solicitud y valores de campos modificados.
- Los registros y los eventos de `admin_events` de A02 llevan ids, acción y revisiones, no contenido ([API pública §10.8](public-api.md#108-eventos-de-trazabilidad)). Los errores de validación nombran el campo y el límite, nunca el valor.
- Las respuestas de error `profile_invalid` incluyen solo códigos e ids de categoría.
- El diagnóstico autenticado (`GET /v1/admin/diagnostics`) **no** incorpora conteos de perfiles por alcance (se mantiene la regla de §5).
- Readiness y comprobación de esquema: el runtime de A02 exige `schema_level ≥ 2` ([persistencia §7.5](persistence-and-migrations.md#75-migración-desde-a01-0002_profiles)); con un esquema 1 el servicio no escucha (migra al arrancar) o el motor embebido falla con `schema_incompatible`.

### 11.3 Efectos al importar y dependencias

A02 no agrega extras ni dependencias, no carga modelos y no cambia los criterios de importación liviana de §7.2: el catálogo se importa de forma perezosa (`tests/test_a02_migration.py::TestLightImport`); las operaciones de perfiles forman parte del núcleo liviano (solo SQLAlchemy y Pydantic). Los umbrales D-33 (mediana en caliente ≤ 300 ms, ≤ 40 MiB) siguen siendo el gate. Medido con A02 (Linux, wheel instalado en venv limpio): mediana en caliente 207,4 ms, importación en frío 870,4 ms (sin umbral), tamaño instalado 27,6 MiB ([evidencia](evidence/a02-measure-import-linux.json)); el gate `-m dist` pasa.

## 12. A03 — Límites, observabilidad y ciclo de vida (implementado)

> **Implementado en `0.3.0` (A03); A03 cerrada y aceptada por el usuario ([informe](a03-implementation-report.md#0-estado-por-nivel-de-evidencia)).** Valores iniciales (E-A03-06), configurables mediante `Limits` y las variables del servicio. Los límites de A01 (§7.1) y A02 (§11.1) **no cambian**, en particular el cuerpo HTTP de 64 KiB.

### 12.1 Límites (campos nuevos de `Limits`)

`max_analysis_text_chars = 8192`, `max_analysis_text_bytes = 24576`, `max_analysis_context_chars = 2048`, `max_analysis_context_bytes = 6144`, `max_analysis_findings = 500`, `max_finding_chars = 2048`, `max_analysis_regions = 256`, `max_inference_output_bytes = 1048576`. Se distinguen puntos de código, bytes UTF-8 y (futuro) tokens. Exceder un límite de entrada ⇒ `limit_exceeded` (sin truncar); exceder uno de salida del adaptador ⇒ `inference_output_invalid`. No son capacidad medida de un modelo. Detalle: [contrato §2.6](inference-and-analysis.md#26-límites-iniciales-e-a03-06).

### 12.2 Configuración del adaptador y timeout

- Python: `ContentEngine(config, inference=InferenceSetup(adapter, timeout_s=30.0))` (0 < `timeout_s` ≤ 600). Sin `inference`, el motor funciona para A01/A02 y el análisis responde `inference_not_configured`.
- Servicio independiente: `CAWBASE_CONTENT_ENGINE_INFERENCE_ADAPTER` ∈ {`none` (predeterminado), `mock`} y, con `mock`, `CAWBASE_CONTENT_ENGINE_INFERENCE_MOCK_FIXTURES` (ruta a un JSON de fixtures sintéticos); más `CAWBASE_CONTENT_ENGINE_INFERENCE_TIMEOUT_S`. El mock es solo para desarrollo/pruebas, nunca un fallback; el arranque falla (configuración, salida ≠ 0) si el archivo de fixtures no es válido y emite el aviso `inference_mock_enabled` sin contenido. Los adaptadores reales llegan con A09. Las tres variables solo existen en el servicio independiente; un host Python compone el adaptador en código.
- El adaptador es del host/operador: el motor no lo inicia ni lo cierra, no enciende infraestructura, no reintenta y no espera readiness indefinidamente.

### 12.3 Readiness frente a capacidad de inferencia

`readiness()`/`/readyz` **no cambian**: «listo» significa motor y base de datos. Un motor con base disponible pero sin inferencia **no está listo para inferencia**; `ContentEngine.inference_status()` (`not_configured`, `ready`, `loading`, `stopped`, `unavailable`, `unknown`) lo distingue. Exposición HTTP: backlog (B-A03-01).

### 12.4 Observabilidad

Sin texto, contexto, fragmentos, definiciones, salidas crudas ni secretos en logs, errores, diagnósticos ni `admin_events`. Se registran `request_id`, código, estados, conteos, longitudes, duración y `adapter_kind`. Los registradores de terceros en `DEBUG` quedan fuera del control del motor. La respuesta lleva `Cache-Control: no-store`.

### 12.5 Importación liviana y dependencias

Sin efectos al importar; el módulo de inferencia, el validador y el mock se importan de forma perezosa (D-33 se mantiene). Sin dependencias pesadas ni extras vacíos por anticipación.

## 13. A04 — Sin cambios operativos (solo documentado)

> **A04 está CERRADA Y ACEPTADA por el usuario como investigación de viabilidad acotada ([informe de viabilidad](a04-feasibility-report.md)); no hay soporte documental productivo en `0.3.0`.** Sin extras, variables de entorno, límites de `Limits`, dependencias ni configuración nuevos; `0.3.0` no cambia. Los experimentos viven en `experiments/a04/` (entorno propio; **no** forman parte del paquete instalable). Los límites de [contrato §16](document-processing.md#16-límites-conservadores-para-los-experimentos-e-a04-20) son **elecciones técnicas de experimentos**, no límites productivos (los fijará A05). Los criterios de importación liviana (D-33) no se ven afectados: no se agrega nada al paquete.

## 14. A05 — Operación de trabajos, archivos y limpieza (implementado en 0.4.0; aceptado y mergeado)

> **IMPLEMENTADO en `0.4.0` (A05), aceptado por el usuario (con 22 criterios parciales) y mergeada en `main` (merge `f21baaf`, PR #4).** Evidencia por ambiente y trazabilidad de criterios en el [informe de A05](a05-implementation-report.md); **no aceptada**. La viabilidad documental se limita al subconjunto conservador de [§11.2](jobs-files-and-lifecycle.md#112-matriz-de-soporte-a05-solo-extracción-y-localización). Contrato: [trabajos, archivos y ciclo de vida](jobs-files-and-lifecycle.md). Variables de entorno del servicio y de las órdenes de operador: `CAWBASE_CONTENT_ENGINE_STORAGE_DIR`, `…_DOCUMENTS_ISOLATION` (`none` | `linux_container` | `unconfined_development`), `…_DOCUMENTS_IMAGE`, `…_DOCUMENTS_UNTRUSTED_INPUT`.

- **Extra `documents`** (`lxml`, `pikepdf`): inventario, extracción, mapeo y validación DOCX/PDF con importación perezosa; la base y la Lambda de CAWbase no lo instalan. Gate D-33 sin cambios.
- **Storage**: implementación de referencia en filesystem privado (directorio `0700` exclusivo, no servido como estático; un nodo o FS compartido con semánticas equivalentes; NFS sin garantías no soportado; sellos permanentes como directorios vacíos tras escrituras de resultado desconocido, con capacidad finita por scope e instalación; `flock` por clave como evidencia de liberación de escritores). El operador puede aportar otro `ManagedStorage` solo si cumple las capacidades del contrato (*create-only*, sello durable, evidencia de liberación, `stat` que distingue ausencia de error); si no, es incompatible (`configuration_invalid`). Las descargas usan un spool privado acotado (`max_spool_bytes` por proceso); los residuos de procesos muertos se eliminan al iniciar y en `run_cleanup` del nodo. El resumen de limpieza informa purgas pendientes por escritores vivos o errores del backend.
- **Aislamiento**: en Linux, perfil `linux_container_reference` (contenedor OCI restringido) o uno equivalente del host; `unconfined_development` solo con configuración explícita (p. ej. macOS de desarrollo).
- **Workers y ejecutor**: el host ejecuta trabajos concretos desde sus workers (`run_job`) o arranca el `ReferenceExecutor` (CLI `cawbase-content-engine worker`). Nada arranca al importar ni al iniciar el motor. Re-aviso de trabajos sin notificación: `list_runnable_jobs`.
- **Limpieza explícita** (`run_cleanup`, CLI `cawbase-content-engine cleanup`): por lotes, repetible y recuperable; debe programarse (cron, ejecutor con `cleanup_interval_s` o el orquestador del host). Sin limpieza (o con un backend que falla al borrar), los bytes siguen contando como inciertos y las cuotas bloquean nuevas cargas.
- **Purga de `admin_events`** (CLI `cawbase-content-engine purge-admin-events --older-than-days 90 --batch-size 1000 [--execute]`): previsualización por defecto, corte ≥ 90 días configurable, resumen sin contenido. La primera ejecución puede eliminar eventos históricos anteriores a A05.
- **Límites y cuotas iniciales** ([contrato §12](jobs-files-and-lifecycle.md#12-límites-operativos-e-a05-17)): 25 MiB por archivo, 100 páginas PDF, 200 MiB descomprimidos, 100 trabajos activos y 2 GiB por scope, lease 60 s, plazo total 24 h, 5 intentos. Son elecciones, no mediciones.
- **Despliegue**: migrar (`0003`) → actualizar todos los runtimes → emitir claves con permisos nuevos → habilitar workers y limpieza. `readiness()`/`/readyz` no cambian.

## 15. A06 — Operación de claves, contextos y limpieza (implementado en `0.5.0`)

> **IMPLEMENTADO en `0.5.0` (A06; migración `0004`); aceptación pendiente de la revisión del usuario.** Probado en macOS y en Linux local (Docker); **no** ejecutado en GitHub Actions. Contrato (aprobado por el usuario en su revisión 2, commit `17b545d`): [protección y restauración de texto](text-protection.md); alcance y matriz: [especificación de A06](features/A06-proteccion-y-restauracion-de-texto.md); decisiones: [A06-decisions](decisions/A06-decisions.md); evidencia y limitaciones: [informe de A06](a06-implementation-report.md).

- **Extra** `protection` (`cryptography`); **no** forma parte de la instalación base ni cambia la importación base (D-33).
- **Claves:** las suministra el host/operador (`KeyProvider`/`KeyRing`), 32 bytes aleatorios, versionadas; la activa cifra lo nuevo y las anteriores deben conservarse hasta que venzan los contextos (y backups) que las usen; `maintenance().protection_key_usage()` informa cuándo retirarlas ([§9](text-protection.md#9-criptografía-y-claves-3a)).
- **Limpieza:** `maintenance().run_protection_cleanup()` y CLI `cleanup-protection`; explícita, repetible, por lotes, sin claves ni contenido; cadencia recomendada ≤ 1 h (valor por medir).
- **Despliegue:** migrar (`0004`) → actualizar todos los runtimes → configurar `ProtectionSetup` y claves → emitir claves con los permisos nuevos. Sin `ProtectionSetup`, A06 ⇒ `protection_not_configured`.
- **Retención:** contexto 7 días fijos por defecto (configurable, máximo 30 d por defecto); metadatos 30 días tras el fin de vida; **backups fuera del alcance del motor**.

## 16. A07 — Operación de la protección DOCX (implementado en `0.6.0`)

> **IMPLEMENTADO en `0.6.0` (A07; migración `0005`); aceptación pendiente de la revisión del usuario.** Probado en macOS y en Linux local (Docker); **no** ejecutado en GitHub Actions. Contrato (aprobado por el usuario en su revisión 3, commit `044efaf`): [protección y restauración DOCX](docx-protection.md); alcance y matriz: [especificación de A07](features/A07-proteccion-y-restauracion-docx.md); decisiones: [A07-decisions](decisions/A07-decisions.md); evidencia y limitaciones: [informe de A07](a07-implementation-report.md).

- Requisitos: extras `documents` y `protection`, `StorageSetup`, `DocumentSetup` (aislamiento) y `ProtectionSetup`; sin uno de ellos ⇒ `*_not_configured`. El worker de referencia ejecuta también los trabajos de A07.
- Orden de despliegue: migrar (`0005`) → actualizar todos los runtimes → emitir claves con `docx:*`.
- Limpieza: `run_cleanup` de A05 purga artefactos (un `docx_restored` descartado es elegible de inmediato, P-A07-04, aplicado por la limpieza de `0.6.0`); `cleanup-docx` marca `ended` los vínculos de contextos terminados y purga sus lápidas.
- Evidencia de apertura y render: `bash scripts/a07_render_evidence.sh OUT` (LibreOffice + Poppler en Docker).

## 17. A08 — Operación de la protección PDF (implementado en `0.7.0`)

> **IMPLEMENTADO en `0.7.0` (A08; migración `0006`); la aceptación queda pendiente de la revisión del usuario.** Probado en macOS y en Linux local (Docker), con PostgreSQL y SQLite reales; **no** ejecutado en GitHub Actions. Contrato (alcance de la etapa 3 autorizado por el usuario): [protección y restauración PDF](pdf-protection.md); alcance y matriz: [especificación de A08](features/A08-proteccion-y-restauracion-pdf.md); decisiones: [A08-decisions](decisions/A08-decisions.md); evidencia y limitaciones: [informe de A08](a08-implementation-report.md).

- **Requisitos:** los de A07 (extras `documents` y `protection`, `StorageSetup`, `DocumentSetup` y `ProtectionSetup`). El extra `documents` incluye ahora `pypdf>=7,<8`. El worker de referencia ejecuta también los trabajos de A08 y los análisis heredados (extractor v1 congelado).
- **Orden de despliegue:** migrar (`0006`) → actualizar todos los runtimes → emitir claves con `pdf:*`. Hasta actualizar, un runtime `0.6.0` sigue ejecutando lo suyo, pero no reclama los análisis nuevos.
- **Limpieza:** `run_cleanup` de A05 purga los artefactos; un `pdf_restored` descartado es elegible de inmediato, con la limpieza de `0.7.0`. `cleanup-pdf` marca `ended` los vínculos de contextos terminados y purga sus lápidas.
- **Evidencia de render** (no se ejecuta en runtime): `uv run pytest tests/test_a08_evidence.py` con Poppler (`pdftoppm`) instalado; `CCE_A08_EVIDENCE_DIR` guarda los PDF y un resumen por caso.

## 18. A09-1 — Servidor de inferencia y controlador (implementado en `deploy/inference/`)

> **Implementado fuera del paquete del motor; validado en GPU real el 2026-12-08 en `g6e.2xlarge`; cerrado por el usuario (2026-12-08, D-A09-15).** Nada de §1–§17 cambia: el motor no inicia, espera ni apaga infraestructura (A03 §8) y su readiness sigue siendo la de A01.

El servidor de inferencia (llama.cpp `b12329` + Qwen3.6-27B: Q8_0 en AWS, Q4_K_M on-premise, fijados en `deploy/inference/manifest.json`), su despliegue en AWS (`g6e.xlarge`; validado en `g6e.2xlarge`, la misma GPU; endpoint privado, pesos en EBS, servidor al iniciar EC2) y on-premise, el controlador externo de arranque y apagado y los comandos `start`/`stop`/`status` están en [despliegue de inferencia y operación](inference-deployment.md). Permisos de AWS: [§4.1](inference-deployment.md#41-permisos); costos residuales: [§4.2](inference-deployment.md#42-costos-precios-públicos-us-east-1-consultados-el-2026-11-20-con-la-api-de-precios-de-aws).

## 19. A09-2 — Configuración del adaptador `llama-server` (implementado)

> **Implementado en el paquete (`0.7.0`, sin cambio de versión, esquema, permisos ni dependencias); probado con un endpoint simulado en macOS (SQLite y PostgreSQL); evaluado con Qwen3.6-27B Q8_0 en GPU real el 2026-12-08 (texto en español, veredicto `fail`: [informe §8](a09-2-implementation-report.md#8-evaluación-con-q8_0-en-gpu-real-2026-12-08)); cerrado por el usuario (2026-12-08, D-A09-15).** Contrato: [adaptador de inferencia](inference-adapter.md); especificación: [A09-2](features/A09-2-adaptador-de-inferencia-y-evaluacion.md); evaluación: [plan](a09-2-evaluation-plan.md); evidencia: [informe de A09-2](a09-2-implementation-report.md).

- El host compone el adaptador con la URL privada del endpoint de A09-1, el alias servido (`qwen3.6-27b-q8_0` en AWS; `qwen3.6-27b-q4km` on-premise) y la API key; valores iniciales del presupuesto y la segmentación en el [contrato §2](inference-adapter.md#2-composición-y-configuración) (P-A09-13: `timeout_s = 180` recomendado hasta medir).
- `ContentEngine.inference_status()` usa `probe()`: `/health` + alias, sin decodificar (no cuenta como actividad para el autoapagado de A09-1).
- Desde `0.8.0rc1` (A10) el servicio HTTP independiente también compone `llama_server` por entorno (`CAWBASE_CONTENT_ENGINE_INFERENCE_ADAPTER=llama_server`, `…_INFERENCE_LLAMA_URL`, `…_INFERENCE_LLAMA_MODEL_ALIAS`, `…_INFERENCE_LLAMA_API_KEY[_FILE]`; opcionales `…_MODEL_VERSION`, `…_CONTEXT_TOKENS`, `…_MAX_OUTPUT_TOKENS`, `…_MAX_CONCURRENCY`; timeout por defecto 180 s). Configuración inválida ⇒ salida 2 antes de migrar. Referencia de imagen y Compose: [`deploy/service/README.md`](../deploy/service/README.md).
- Evaluación contra el modelo real: [plan §5](a09-2-evaluation-plan.md#5-procedimiento-y-comando).

## 20. A10 — Distribución e instalación de la candidata (`0.8.0rc1`)

> **Preparada; no aceptada ni publicada.** Sin cambios de esquema (`0006`, `schema_level` 6), permisos (29) ni contratos del núcleo. Especificación: [A10](features/A10-distribucion-y-despliegue-independiente.md); decisiones: [A10-decisions](decisions/A10-decisions.md); evidencia: [informe de A10](a10-implementation-report.md); operación: [guía del operador](operator-guide.md).

### 20.1 Construcción y verificación

```bash
uv run python scripts/build_release.py            # dist/release/<versión>/: artifacts/ + release-manifest.json + SHA256SUMS
cd dist/release/0.8.0rc1 && shasum -a 256 -c SHA256SUMS
```

El builder exporta el commit con `git archive` (nunca usa el árbol de trabajo), construye wheel y sdist con `SOURCE_DATE_EPOCH` del commit, arma el paquete de despliegue determinista, audita los tres artefactos (`scripts/audit_artifacts.py`) y escribe el manifiesto **después**, fuera de `artifacts/`. Se niega a reescribir una salida existente: un candidato que cambia recibe el siguiente RC (D-A10-01).

### 20.2 Perfiles (entornos separados)

| Perfil | Extras | Qué no instala |
|---|---|---|
| API/Lambda (B01) | `postgres` | FastAPI/Uvicorn, Alembic, `lxml`/`pikepdf`/`pypdf`, `cryptography` |
| Worker (B01) | `postgres,documents,protection` | FastAPI/Uvicorn, Alembic |
| Tarea de despliegue (B01) | `postgres,migrations` | FastAPI/Uvicorn, documentos, `cryptography` |
| Nodo único | `sqlite,migrations` (+ `documents,protection`) | — |
| Servicio HTTP | `http,postgres` (o `http,sqlite`) | — |

`tests/test_distribution.py` instala cada perfil desde la wheel (y desde el sdist) en un entorno limpio fuera del árbol y comprueba lo instalado y lo importado.

### 20.3 Migración explícita y orden de despliegue

- **Host embebido:** migra explícitamente desde su tarea de despliegue (`cawbase-content-engine migrate` o `await upgrade(config)` con el extra `migrations`); el router montado, la librería y Lambda no migran nunca. DDL con una credencial propia; los runtimes con una credencial sin DDL.
- **Orden:** copia de seguridad → migrar una vez → actualizar todos los runtimes → recién entonces emitir claves con permisos nuevos (un runtime anterior falla al cargar grants desconocidos y revocar no lo corrige).
- **Recuperación:** las migraciones son solo hacia adelante; ante una actualización fallida, restaurar la copia (`pg_restore` o el archivo SQLite) y volver a la versión anterior.
- **Servicio independiente:** sigue migrando **antes de escuchar** cuando `MIGRATE_ON_START=true` (D-29).

### 20.4 Servicio HTTP con `llama-server`, imagen y Compose

Variables en §19. Imagen desde la wheel verificada y Compose mínimo con PostgreSQL y secretos por archivo: [`deploy/service/README.md`](../deploy/service/README.md). Prueba local: `bash scripts/compose_smoke.sh WHEEL OUT_DIR` (endpoint simulado).
