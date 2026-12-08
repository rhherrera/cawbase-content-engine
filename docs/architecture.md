# Arquitectura

> **Estado: A01 implementada en `0.1.0`, cerrada y aceptada por el usuario (commit aceptado `1b5ffab`; GitHub Actions aprobado en `main` y en `feature/a01-product-foundation`, según confirmación explícita del usuario). A02 implementada en `0.2.0`: evidencia y niveles en el [informe de A02](a02-implementation-report.md); A02 cerrada y aceptada por el usuario (commit aceptado `f4ad3e7`; GitHub Actions pasó sobre ese commit, según su confirmación explícita).** Evidencia y alcance real de las pruebas: [informe de implementación](a01-implementation-report.md). La estructura de paquetes descrita es la real.

Relacionado: [API pública](public-api.md) · [persistencia y migraciones](persistence-and-migrations.md) · [seguridad y aislamiento](security-and-isolation.md) · [instalación y operación](installation-and-operations.md).

## 1. Principios

1. **Producto independiente** (D-01): el motor no conoce CAWbase, sus organizaciones, proyectos ni permisos. CAWbase es un consumidor más; no se copia lógica de CAWbase ni se mantiene una variante privada del motor.
2. **Un núcleo, dos fachadas** (D-07): Python y HTTP invocan las mismas operaciones; el adaptador HTTP no contiene lógica de negocio propia, solo autenticación, traducción y errores.
3. **Núcleo liviano, extras opcionales** (D-08): lo pesado (HTTP, migraciones, inferencia, documentos) no es dependencia de la base.
4. **Sin efectos al importar** (D-11) y **ciclo de vida explícito**.
5. **Ownership explícito** de engine, conexiones y transacciones (D-12, D-13).
6. **Aislamiento desde la base** (D-17): todo acceso a datos pasa por un contexto autorizado.
7. **Asíncrono en lo que hace E/S** (D-06).

## 2. Componentes y dirección de dependencias

```text
          ┌────────────────────────┐   ┌───────────────┐
 extra    │ http (FastAPI)         │   │ cli           │  extra: según subcomando
 http     │ routers, auth, errores │   │ serve/migrate │
          └──────────┬─────────────┘   └───────┬───────┘
                     │ usa                     │ usa
 ┌───────────────────▼─────────────────────────▼────────────────┐
 │ API pública del núcleo: ContentEngine, contextos, operaciones │   base
 │ (scopes, clients, api_keys, bootstrap, auth, health)          │
 └───────────────┬───────────────────────────────┬──────────────┘
                 │                               │
        ┌────────▼────────┐             ┌────────▼─────────┐
        │ persistence     │◄────────────│ migrations       │  extra: migrations
        │ tablas, repos,  │  metadata   │ (Alembic, locks) │
        │ dialectos       │             └──────────────────┘
        └────────┬────────┘
                 ▼
          SQLAlchemy Core async → asyncpg | aiosqlite   (extras postgres | sqlite)
```

Reglas de dependencia (verificables con una prueba del grafo de imports):

- El núcleo **no importa** `http`, `cli`, `migrations`, FastAPI, Alembic ni drivers (los drivers los carga SQLAlchemy por URL, solo al crear el engine en `start()`).
- `http` y `cli` dependen del núcleo, nunca al revés.
- `migrations` depende de la metadata de `persistence`; `persistence` no depende de `migrations`.
- Los futuros módulos (clasificación, documentos, inferencia) dependerán del núcleo y vivirán en extras; **no** se importan desde `__init__` compartidos.

## 3. Estructura de paquete (implementada)

```text
src/cawbase_content_engine/
  __init__.py            # exporta la API pública; sin efectos
  __main__.py, cli.py    # `python -m cawbase_content_engine` / `cawbase-content-engine` (importaciones perezosas)
  _version.py, py.typed
  constants.py           # namespace fijo, niveles de esquema/runtime, clave del advisory lock
  config.py              # EngineConfig, Limits, from_env (explícito), lectura de secretos (*_FILE)
  errors.py              # jerarquía estable de errores
  permissions.py         # catálogo de 10 permisos (8 de A01 + profiles:read|write de A02)
  contexts.py            # ScopeContext, AdminContext, AuthenticatedPrincipal
  validation.py          # validación compartida por Python y HTTP
  auth.py                # formato de claves, codificación canónica, hash, comparación
  models.py              # tipos de resultado (inmutables)
  engine.py              # ContentEngine, ScopedOperations, AdminOperations
  transactions.py        # HostTransaction, transacción propia y savepoint del host
  schema.py              # estado y compatibilidad del esquema, check_schema
  bootstrap.py           # create_initial_admin_key, recover_admin_access, SecretFileSink
  catalog.py             # catálogo inicial de tipos sensibles (A02); datos, sin E/S, importación perezosa
  operations/            # scopes, clients, api_keys + profiles, elements, versions, profile_common, profile_facade (A02)
  persistence/           # dialect, tables (Core), types, engines, sqlite_support (privado)
  migrations/            # upgrade(), runner (un bloqueo, una transacción), ns, versions/0001_initial.py, 0002_profiles.py  [extra migrations]
  http/                  # router (create_router, create_health_router), service (lanzador, fábrica)    [extra http]
tests/  examples/  scripts/  .github/workflows/ci.yml
```

Subpaquetes opcionales (`http`, `migrations`) solo se importan cuando el código los pide explícitamente; una prueba de grafo lo verifica (`tests/test_import_light.py`).

## 4. Responsabilidades y ownership

| Pieza | Responsable | Notas |
|---|---|---|
| Autenticación y autorización de usuarios finales | **Host** | El motor no tiene usuarios (D-20) |
| Construcción de `ScopeContext`/`AdminContext` en Python | **Host** | [Límite](security-and-isolation.md#limite-del-contexto-python) |
| Autenticación de API keys y autorización de rutas HTTP | **Adaptador HTTP** (con lógica de `auth` del núcleo) | |
| Validación de pertenencia de recursos | **Núcleo** | Siempre con `scope_id` del contexto |
| Engine y pool | motor (URL) o host (inyectado) | [Ownership](public-api.md#2-ciclo-de-vida) |
| Transacción de operación | motor (propia) o host (provista) | [Contrato](public-api.md#6-transacciones) |
| Esquema y migraciones | motor | Ejecutadas por operación explícita o por el servicio independiente al arrancar |
| Estado de readiness | núcleo (cálculo) y adaptador (exposición) | |

## 5. Flujos principales

**Python embebido (acceso a un alcance):** host autoriza → `engine.trusted_scope_context(...)` → `engine.scoped(ctx).get_scope(id)` → operación valida pertenencia → consulta con `scope_id` → resultado o error tipado.

**HTTP (acceso a un alcance):** solicitud → límite de cuerpo → autenticar clave → determinar grants sobre `{scope_id}` → (sin grant ⇒ 404; grant insuficiente ⇒ 403) → misma operación del núcleo con un `ScopeContext` derivado de la clave → respuesta.

**Arranque del servicio independiente:** `serve` → validar configuración → migrar (salvo `migrate_on_start=false`, con bloqueo y una transacción) → verificar compatibilidad y acceso con credenciales de runtime → **recién entonces** escuchar y lanzar workers (los workers no migran y verifican compatibilidad). Fallo ⇒ sin tráfico HTTP y salida ≠ 0.

## 6. Qué no es parte de A01

Clasificación, detección, ranking, inferencia y mock (A03); PDF/DOCX; protección, correspondencias y restauración; trabajos y almacenamiento documental; políticas y dominio de CAWbase; elección del modelo, despliegue AWS y encendido/apagado de inferencia; publicación pública. A02 (perfiles, categorías, tipos sensibles) se apoyará en los alcances y el aislamiento de A01.

## 7. Extensión prevista

Cada feature futura añade recursos de alcance siguiendo las mismas reglas: tabla con `scope_id`, repositorio que lo exige, operaciones por contexto, permisos en el catálogo y pruebas de acceso cruzado. Los extras nuevos (`documents`, `protection`) deben pasar las mismas comprobaciones de importación liviana. No se creó un extra `inference`: el adaptador `llama-server` (A09-2) usa la biblioteca estándar y se carga solo al componerlo (A10).

## 8. A02 — Perfiles, categorías y tipos sensibles (implementado)

> **Implementado en `0.2.0` (A02); cerrado y aceptado por el usuario (commit `f4ad3e7`).** Estructura real. Modelo: [perfiles y catálogo](profiles-and-catalog.md).

- A02 **no cambia los principios** (§1) ni la dirección de dependencias (§2): nuevos recursos de alcance siguiendo §7 (tabla con `scope_id`, operaciones por contexto, permisos en el catálogo, pruebas de acceso cruzado).
- Módulos, todos en el **núcleo liviano** (sin FastAPI ni Alembic): `operations/profiles.py` (perfiles, ranking, predeterminado y resolución), `operations/elements.py` (categorías y tipos, una implementación parametrizada por clase), `operations/versions.py` (instantánea, proyección efectiva, publicación, consulta de versiones), `operations/profile_common.py` (bloqueos, mapeo de filas, eventos), `operations/profile_facade.py` (validación, permisos y despacho: mixin de `ScopedOperations`); `catalog.py` (datos del catálogo inicial, sin E/S, importado de forma perezosa); validación compartida en `validation.py`; tablas en `persistence/tables.py`; `http/router.py` agrega las rutas de [API pública §10.4](public-api.md#104-rutas-http-v1-extra-http) sin lógica propia (D-07); `migrations/versions/0002_profiles.py`.
- No se agregan dependencias ni extras. No se cargan modelos. `import cawbase_content_engine` no importa el catálogo ni las operaciones de perfiles hasta que se usan (sin efectos al importar, D-11).
- Flujo de **publicación**: host autoriza → `engine.scoped(ctx).publish_profile(…)` → una transacción: bloqueo de la fila del perfil (`SELECT … FOR UPDATE` en PostgreSQL; la transacción de escritura de A01 en SQLite) → comprobación de estado y `draft_revision` → lectura de elementos `enabled` → comparación de la proyección de configuración efectiva con la versión vigente (si es igual, se devuelve la vigente y termina sin escribir) → validación → serialización canónica y `content_hash` de integridad → `INSERT` de la versión → actualización de `current_version_number` → evento → commit. Sin llamadas remotas.
- Flujo de **resolución**: `resolve_profile` es una lectura; devuelve la versión concreta que A03/A05 fijarán. A02 no ejecuta análisis, no incluye mock y no define el contrato de inferencia (A03).
- Responsabilidad: el motor guarda y versiona configuración de análisis; la **asociación con organizaciones/proyectos, la herencia y la configuración efectiva por destino son de CAWbase** (que crea perfiles por scope según su dominio y fija la versión vía `resolve_profile`).

## 9. A03 — Inferencia y análisis (implementado)

> **Implementado en `0.3.0` (A03); A03 cerrada y aceptada por el usuario ([informe](a03-implementation-report.md#0-estado-por-nivel-de-evidencia)).** Estructura real. Contrato: [inferencia y análisis](inference-and-analysis.md).

- **Dos fronteras:** la API pública de análisis (autorizada, asociada a scope y perfil persistido) y la interfaz del **adaptador de inferencia** (recibe una solicitud ya preparada; devuelve una salida cruda sujeta a validación). El adaptador no consulta tablas, no resuelve perfiles, no aplica permisos y no decide ganadoras; el núcleo valida, calcula ranking/resolución/cobertura y fija la procedencia.
- **Módulos** (carga perezosa; `import cawbase_content_engine` no los importa): `inference/` (tipos y protocolo, validación de salida, mock), `operations/selection.py` (selección de versión publicada **compartida** con `resolve_profile`, sin permisos y no pública), `operations/analysis.py` (fachada de `analyze_text`, mixin de `ScopedOperations`). La ruta HTTP vive en el adaptador HTTP; el núcleo sigue sin depender de FastAPI ni de Alembic.
- **Flujo:** autoriza → valida entrada → prepara (lectura corta propia, fija la versión, copia defensiva) → **libera la conexión** → invoca al adaptador (timeout, cancelable) → valida → construye el resultado. Ninguna conexión ni transacción del motor se retiene durante la inferencia; `HostTransaction` se rechaza.
- **Ownership:** el adaptador (y sus recursos) es del host y se compone explícitamente en `ContentEngine(config, inference=InferenceSetup(adapter))`; el motor no lo inicia ni lo cierra. Sin estado mutable compartido entre solicitudes. El motor funciona para A01/A02 sin inferencia.
- **Sin persistencia:** A03 no añade tablas ni migración ([persistencia §8](persistence-and-migrations.md#8-a03--sin-modelo-persistente-implementado)).

## 10. A04 — Documentos (solo documentado; no implementado)

> **A04 está CERRADA Y ACEPTADA por el usuario como investigación de viabilidad acotada ([informe de viabilidad](a04-feasibility-report.md)); no hay soporte documental productivo en `0.3.0`.** Contrato: [procesamiento de documentos](document-processing.md); especificación: [A04](features/A04-viabilidad-y-contrato-de-documentos.md).

- La estructura de §3 **no cambia**: no hay módulo, extra ni dependencia documental. Los futuros módulos de documentos (extracción, mapeo, transformación) seguirán la regla de §2: viven en extras, dependen del núcleo y **no** se importan desde `__init__` compartidos; el núcleo no depende de bibliotecas PDF/DOCX.
- El mapa documental es una estructura **separada** de `AnalysisResult` (A03 no cambia). Los scripts y artefactos experimentales (`experiments/a04/`, con entorno y lock propios) están fuera de `src/` y de los distribuibles ([contrato §17](document-processing.md#17-artefactos-experimentales-implementados)); `exclude = ["experiments"]` en la sección sdist del `pyproject.toml` impide que el sdist los incluya. Los experimentos importan el motor solo como consumidor (contrato A03 y mock), sin modificarlo.

## 11. A05 — Trabajos, archivos y ciclo de vida (implementado en 0.4.0; aceptado y mergeado)

> **IMPLEMENTADO en `0.4.0` (A05), aceptado por el usuario (con 22 criterios parciales) y mergeada en `main` (merge `f21baaf`, PR #4).** Evidencia por ambiente y trazabilidad de criterios en el [informe de A05](a05-implementation-report.md); **no aceptada**. La viabilidad documental se limita al subconjunto conservador de [§11.2](jobs-files-and-lifecycle.md#112-matriz-de-soporte-a05-solo-extracción-y-localización). Contrato: [trabajos, archivos y ciclo de vida](jobs-files-and-lifecycle.md).

- **Autoridad**: la base del motor decide estado, intentos, posesión (lease + *fencing*) y publicación; no se impone una cola. El host avisa a su orquestador después del commit; el ejecutor de referencia es opcional.
- **Módulos** (`jobs/`, `documents/`, `operations/jobs_facade.py`, `http/jobs_routes.py`, `persistence/a05_schema.py`): en el núcleo liviano, operaciones de archivos/trabajos/idempotencia/cuotas y el protocolo de storage (sin dependencias pesadas); en el extra `documents` (importación perezosa), validación, inventario, extracción y mapeo DOCX/PDF y el lanzador del proceso aislado; la orquestación del análisis reutiliza funciones internas de A03 (preparación desde la versión fijada, invocación, validación, construcción) sin duplicarlas. `experiments/a04` no se importa.
- **Flujo `document_analysis`**: aceptación (transacción corta: idempotencia, fijación, cuotas, fence) → reclamación → validación y extracción en proceso aislado → análisis por unidad con A03 (sin conexión retenida) → escritura de artefactos (5 pasos) → publicación condicional. Ninguna transacción abarca E/S de storage, extracción ni inferencia.
- **Ownership**: storage administrado y resolvers externos los compone el host/operador; el motor no los inicia ni cierra; el motor nunca borra originales externos. Workers, ejecutor y limpieza tienen inicio y cierre explícitos.
- **Dirección de dependencias** sin cambios: `http` y `cli` dependen del núcleo; `documents` depende del núcleo; el núcleo no importa `documents`, FastAPI ni Alembic.

## 12. A06 — Protección y restauración de texto (implementado en `0.5.0`)

> **IMPLEMENTADO en `0.5.0` (A06; migración `0004`); aceptación pendiente de la revisión del usuario.** Probado en macOS y en Linux local (Docker); **no** ejecutado en GitHub Actions. Contrato (aprobado por el usuario en su revisión 2, commit `17b545d`): [protección y restauración de texto](text-protection.md); alcance y matriz: [especificación de A06](features/A06-proteccion-y-restauracion-de-texto.md); decisiones: [A06-decisions](decisions/A06-decisions.md); evidencia y limitaciones: [informe de A06](a06-implementation-report.md).

- Componente: `protection/` (importación perezosa; `cryptography` solo en el extra), capa Python del mismo núcleo, **sin** adaptador HTTP ni operaciones en la cola. Flujo: autorización → fuente de análisis vinculada al texto exacto (sin transacción abierta) → **una transacción de decisión** (scope → [trabajo] → contexto → correspondencias, hora de la base tras las esperas) → cifrado/descifrado con claves del host → `COMMIT` → entrega del texto ([contrato §0](text-protection.md#0-resumen)).
- **Ownership:** el host posee el `KeyProvider` y el `AsyncEngine` inyectado; el motor no los cierra. Dirección de dependencias sin cambios: el núcleo no importa `protection`.

## 13. A07 — Protección y restauración DOCX (implementado en `0.6.0`)

> **IMPLEMENTADO en `0.6.0` (A07; migración `0005`); aceptación pendiente de la revisión del usuario.** Probado en macOS y en Linux local (Docker); **no** ejecutado en GitHub Actions. Contrato (aprobado por el usuario en su revisión 3, commit `044efaf`): [protección y restauración DOCX](docx-protection.md); alcance y matriz: [especificación de A07](features/A07-proteccion-y-restauracion-docx.md); decisiones: [A07-decisions](decisions/A07-decisions.md); evidencia y limitaciones: [informe de A07](a07-implementation-report.md).

- Subpaquete `docx_protection/` (importación perezosa) sobre el sistema de trabajos de A05 y las funciones de A06 (`obtain_tokens`, `decrypt_tokens`, `insert_context`, `context_index_key`); modos nuevos del proceso aislado: `documents/docx_transform.py` (lxml) y `documents/docx_verify.py` (biblioteca estándar).
- La publicación de A05 admite un *hook* (`PublishHook`) para bloquear rangos posteriores, decidir con la misma hora y escribir el vínculo en la misma transacción que T3.

## 14. A08 — Protección y restauración PDF (implementado en `0.7.0`)

> **IMPLEMENTADO en `0.7.0` (A08; migración `0006`); la aceptación queda pendiente de la revisión del usuario.** Probado en macOS y en Linux local (Docker), con PostgreSQL y SQLite reales; **no** ejecutado en GitHub Actions. Contrato (alcance de la etapa 3 autorizado por el usuario): [protección y restauración PDF](pdf-protection.md); alcance y matriz: [especificación de A08](features/A08-proteccion-y-restauracion-pdf.md); decisiones: [A08-decisions](decisions/A08-decisions.md); evidencia y limitaciones: [informe de A08](a08-implementation-report.md).

- **Subpaquete `pdf_protection/`** (importación perezosa): reutiliza las piezas de A07 (*hooks* de publicación parametrizados por tabla, auxiliares de envío y limpieza de vínculos) y las funciones de A06.
- **Modos nuevos del proceso aislado:**
  - `documents/pdf_extract.py`: extractor v2 sobre `pikepdf`;
  - `documents/pdf_transform.py`: plan, transformación y restauración;
  - `documents/pdf_verify.py`: verificador con `pypdf` y analizador léxico propio;
  - `documents/ttf_ink.py`: cajas de tinta TrueType sobre bytes.
- **Fuente candidata:** dato del paquete en `documents/data/`.

## 15. A09-1 — Servidor de inferencia y controlador (fuera del núcleo)

> **Implementado en `deploy/inference/`; validado en GPU real el 2026-12-08 en `g6e.2xlarge`; cerrado por el usuario (2026-12-08, D-A09-15).** No cambia la arquitectura del motor.

- El servidor de inferencia (llama.cpp, endpoint OpenAI-compatible privado) corre en un host GPU propio (EC2 `g6e.xlarge` con Q8_0, validado en `g6e.2xlarge`, u on-premise con Q4_K_M). El motor lo usa mediante el adaptador real de A09-2 (§16), que habla con ese endpoint.
- El **controlador** (`cce-inference-controller`) corre **fuera del host GPU y fuera del núcleo Python**: decide arrancar ante trabajo durable, espera la readiness real del modelo, permite el despacho solo en `ready` con readiness verificada (lo cierra el primer sondeo fallido) y detiene el host tras 60 min continuos sin trabajo. Su estado es durable (SQLite con lease de líder) y sus reglas son puras. La cola y los workers reales de CAWbase se conectan en B01.
- El núcleo conserva sus reglas: no inicia ni apaga infraestructura, no espera readiness de un modelo y no depende de `boto3`. Contrato: [despliegue de inferencia y operación](inference-deployment.md).

## 16. A09-2 — Adaptador de inferencia real (implementado)

> **Implementado en el paquete (`0.7.0`, sin cambio de versión, esquema, permisos ni dependencias); probado con un endpoint simulado en macOS (SQLite y PostgreSQL); evaluado con Qwen3.6-27B Q8_0 en GPU real el 2026-12-08 (texto en español, veredicto `fail`: [informe §8](a09-2-implementation-report.md#8-evaluación-con-q8_0-en-gpu-real-2026-12-08)); cerrado por el usuario (2026-12-08, D-A09-15).** Contrato: [adaptador de inferencia](inference-adapter.md); especificación: [A09-2](features/A09-2-adaptador-de-inferencia-y-evaluacion.md); evaluación: [plan](a09-2-evaluation-plan.md); evidencia: [informe de A09-2](a09-2-implementation-report.md).

- Módulos nuevos en `inference/`: `llama_server.py` (adaptador y configuración), `prompting.py` (prompt y esquema versionados), `segmentation.py` (segmentos, localización literal, reconciliación; funciones puras) y `_http.py` (cliente HTTP/1.1 mínimo sobre `asyncio`, sin dependencias nuevas).
- El adaptador habla con un **endpoint** (el de A09-1), nunca con AWS; no hay fallback ni reintentos. El núcleo no cambia: valida la salida (A03 §5) y construye el resultado igual que con el mock.
- La herramienta de evaluación vive en `deploy/inference/eval/` (fuera de la wheel y del sdist).
