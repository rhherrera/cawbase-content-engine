# Informe de implementación de A10

> **Estado: IMPLEMENTADA; candidata `0.8.0rc1` PREPARADA y LISTA PARA REVISIÓN. No aceptada. No publicada.** La aceptación requiere el cierre de A09 (§7) y el acta del usuario. Toda la evidencia es local (macOS, Linux en Docker, Compose en Docker); **GitHub Actions no se ejecutó**. La inferencia de las pruebas es **simulada** (mock de A03 o un `llama-server` falso): nada de este informe mide el modelo.

Especificación y matriz: [A10](features/A10-distribucion-y-despliegue-independiente.md) · decisiones: [A10-decisions](decisions/A10-decisions.md) · operación: [guía del operador](operator-guide.md).

## 1. Rama, commits y candidata

Rama `feature/a10-independent-release`, desde `main` en `2c531fd` (merge del PR #15; `git fetch origin` sin cambios posteriores el 2026-12-02). Solo commits locales: el usuario hace el push, abre la PR y mergea.

| Commit | Contenido |
|---|---|
| `64aae67` | Especificación, matriz AC-A10 y decisiones D-A10-01 a 05 (antes de implementar) |
| `110c247` | `0.8.0rc1`, metadatos Apache-2.0, `llama_server` en el servicio HTTP, worker de ejemplo, recorrido de la API y sus pruebas |
| `d2c800c` | Imagen y Compose de referencia, smoke con endpoint simulado |
| `9ad02e1` | Builder de la entrega, inventario de licencias, avisos de terceros y políticas del proyecto |
| `47af22f` | Comandos de instalación con la wheel candidata; `llama_server` en el servicio documentado |
| `d053c3a` | Documentación de A10 (guía del operador, documentos permanentes, README, `CLAUDE.md`, esqueleto de este informe) y pruebas de distribución de A10 |
| `543aa35` | Corrección hallada por la auditoría del primer build: el sdist solo toma `README.md` y `CLAUDE.md` de la raíz (el patrón sin ancla incluía `deploy/service/README.md`) y esa guía usa `***` como contraseña de ejemplo |
| `ada41ca` | El builder audita y lista solo wheel, sdist y paquete de despliegue (`uv build` deja un `.gitignore` en la salida). **Commit fuente de la candidata** |
| (este commit) | Este informe con los resultados medidos sobre la candidata (solo documentación; no cambia lo construido) |

**Candidata identificada:** `0.8.0rc1` construida desde `ada41ca25a19a4d8037940876fad066a090e388f` (ver §3). Los dos commits de corrección (`543aa35`, `ada41ca`) se hicieron **antes** de identificar la candidata: el primer build se detuvo en la auditoría y no produjo artefactos. Un cambio de código posterior la convierte en `0.8.0rc2` (D-A10-01).

Sin cambios de esquema (cabeza `0006`, `schema_level` 6, `min_runtime_level` 1), permisos (29), rutas HTTP, códigos de error ni contratos del núcleo. Archivos del paquete modificados: `_version.py` y `http/service.py` (composición de `llama_server`).

## 2. Hitos

| Hito | Estado |
|---|---|
| Preparado (artefactos construidos y verificados localmente, con manifiesto) | **sí** (§3) |
| Listo para revisión (instalación limpia, migraciones, recorrido Python, HTTP y auditoría) | **sí** (§4–§6) |
| Aceptado (cierre de A09 + revisión de A10 + acta del usuario) | **no** |
| Publicado (canal privado de B01 u otro) | **no**; requiere autorización aparte |

## 3. Artefactos

Construidos con `uv run python scripts/build_release.py` desde `git archive` de `ada41ca` (árbol limpio al construir: `source_tree_dirty_at_build = false`), `SOURCE_DATE_EPOCH` = fecha del commit, uv 0.13.1, Python 3.13.16, macOS 27.0.1 arm64. Salida local **fuera de Git**: `dist/release/0.8.0rc1/` (los `0.7.0` históricos de `dist/` no se tocaron).

| Artefacto (`dist/release/0.8.0rc1/artifacts/`) | Bytes | SHA-256 |
|---|---|---|
| `cawbase_content_engine-0.8.0rc1-py3-none-any.whl` | 355 064 | `73ea04f21a3e280ed870eebfdad474015c5729d81f694dba05637ff007d83b78` |
| `cawbase_content_engine-0.8.0rc1.tar.gz` | 1 552 878 | `4304acca58c7ece8baa0afe284c9eeddd910fd5e4eca09ff6751dd6ded9b507e` |
| `cawbase-content-engine-deploy-0.8.0rc1.tar.gz` | 209 010 | `e61a30a91261b24d9461baa4e9073f0aa3e53ab3783b82e41cef6810c4572d76` |

- Manifiesto `dist/release/0.8.0rc1/release-manifest.json` y `SHA256SUMS`, escritos después del build y fuera de `artifacts/`; `shasum -a 256 -c SHA256SUMS`: los tres `OK`. Hitos en el manifiesto: `prepared: true`, `accepted: false`, `published: false`.
- **Reproducibilidad:** un segundo build del mismo commit en otra salida dio los **tres** SHA-256 idénticos (wheel, sdist y paquete de despliegue), en la misma máquina.
- **Wheel:** 128 archivos; `Metadata-Version: 2.5`, `Version: 0.8.0rc1`, `License-Expression: Apache-2.0 AND OFL-1.1`; migraciones `0001`–`0006`; `py.typed`; `documents/data/` con `OFL.txt`; entry point `cawbase-content-engine = cawbase_content_engine.cli:main`; licencias en `.dist-info/licenses/` (`LICENSE`, `NOTICE`, `OFL.txt`); sin `tests/`, `deploy/`, `experiments/` ni `scripts/`.
- **Sdist:** 319 archivos; `LICENSE`, `NOTICE`, `THIRD_PARTY_NOTICES.md`, `CHANGELOG.md`, `CONTRIBUTING.md`, `SECURITY.md`; sin `deploy/`, `experiments/` ni el playbook local.
- **Paquete de despliegue:** 60 archivos + `BUNDLE-FILES.sha256`: `deploy/inference/` (sin `controller/tests/` ni `eval/`), `deploy/service/`, `examples/worker_host.py`, la guía del operador, `inference-deployment.md`, `a09-1-aws-validation-automation.md`, `installation-and-operations.md`, `LICENSE`, `NOTICE`, `THIRD_PARTY_NOTICES.md`, `CHANGELOG.md`, `SECURITY.md`. Sin pesos, ZIP, binarios ni secretos; los `.env` que contiene son perfiles de `llama-server` sin secretos. Comando de reconstrucción: `git checkout ada41ca && uv run python scripts/build_release.py --out DIR`.
- `scripts/audit_artifacts.py` sobre los tres: **0 hallazgos**.

## 4. Checks y resultados por ambiente

Niveles: **M** macOS 27 (arm64) local · **LX** Linux en Docker (no es GitHub Actions) · **C** Compose en Docker · **S** inferencia simulada · **A** auditoría local · **R** lectura remota pública.

| Nivel | Qué | Sobre | Resultado |
|---|---|---|---|
| M | `uv run ruff check .` · `uv run ruff format --check src tests examples scripts` · `uv run mypy` | `d053c3a` (y los scripts cambiados en `543aa35`/`ada41ca`) | pasan (203 archivos formateados; mypy estricto sin errores en 117 archivos) |
| M | `uv run pytest -q -rs` con SQLite y PostgreSQL 17 descartable (`CCE_TEST_POSTGRES_URL`, `CCE_REQUIRE_POSTGRES=1`, bases `cce_t_*`) | árbol de `d053c3a` antes del commit | **1843 pasan**, 16 omitidas, **1 falla**: el comprobador de enlaces, porque este informe todavía no existía; con el informe creado, `tests/test_a06_docs.py` y `tests/test_a09_aws_validation_local.py`: 15 pasan. Omitidas: 14 casos de la parametrización SQLite de pruebas solo PostgreSQL (bloqueos de filas, deadlocks, `pg_stat_activity`), 1 sin `CCE_EXPECT_SQLITE_VERSION` y 1 de generación de evidencia de A07 |
| M | `uv run pytest -m dist -q -rs` (mismo PostgreSQL) | árbol de `d053c3a` | **16 pasan**: perfiles B01 en entornos separados (API/Lambda sin HTTP, Alembic, documentos ni criptografía; worker sin HTTP ni Alembic; tarea de despliegue migra PostgreSQL y `check` responde 0; los runtimes no pueden migrar), worker desde el sdist, metadatos y archivos de licencia, recorrido y worker de ejemplo desde la wheel instalada (SQLite y PostgreSQL), gate D-33 |
| M | Gate D-33 sobre la **wheel candidata** (`scripts/measure_import.py`, 15 muestras en caliente, 3 en frío) | `ada41ca` | mediana en caliente **231,2 ms** (≤ 300), en frío 862,6 ms (sin umbral), instalado **18 999 KiB** (≤ 40 MiB); módulos de terceros al importar: solo SQLAlchemy, Pydantic y sus dependencias (ni drivers, ni HTTP, ni Alembic, ni documentos) |
| M, S | Recorrido de la API (`scripts/release_walkthrough.py`), fuente y wheel instalada | `d053c3a` | pasa en SQLite y PostgreSQL: catálogo (categorías y tipos), análisis, protección y restauración de texto, DOCX y PDF con fixtures sintéticos y el mock |
| M, S | Servicio HTTP con `llama_server` (`tests/test_a10_service.py`) | `d053c3a` | pasa (dentro de la suite): configuración, `_FILE`, salida 2 sin crear la base, rutas autenticadas, `/livez`, `/readyz` independiente de la inferencia, 503/502/504/500 según el contrato, el log no contiene clave ni URL |
| LX | `scripts/sqlite_floor_validate.sh` (Linux en Docker, SQLite compilado desde sqlite.org) | árbol de trabajo previo a `d053c3a` | 3.38.5: **1829 pasan**, 29 omitidas, **2 fallan**: el comprobador de enlaces (informe inexistente en ese momento) y `test_the_versioned_tree_has_no_real_account_or_network_identifier`, que necesita `git ls-files` y la instantánea del contenedor no trae `.git` (limitación del entorno; la prueba pasa en macOS). 3.37.2: el arranque se **rechaza** (`SQLite 3.38 or newer is required`) |
| LX | `SNAPSHOT=head scripts/linux_docker_validate.sh` (Python 3.13 + PostgreSQL 15, 16, 17, 18) | `d053c3a` (código del paquete idéntico a `ada41ca`) | Debian 12 aarch64, Python 3.13.18, SQLite 3.40.1, uv 0.13.12, Poppler 22.12.0. ruff, formato y mypy pasan. Suite completa con `CCE_REQUIRE_POSTGRES=1` contra PostgreSQL **15.19, 16.15, 17.11 y 18.6** y con las **cotas inferiores declaradas** (SQLAlchemy 2.0.36, Pydantic 2.9.0, asyncpg 0.30.0, aiosqlite 0.20.0, Alembic 1.14.0, FastAPI 0.115.0, Uvicorn 0.50.0): en las cinco, **1834 pasan**, 25 omitidas y **1 falla**, siempre `test_the_versioned_tree_has_no_real_account_or_network_identifier` (A09-1), que ejecuta `git ls-files` y la instantánea del contenedor no trae `.git` (limitación del entorno, preexistente; pasa en macOS). Las pruebas de A10 pasan en las cinco. Omitidas: 13 casos de la parametrización SQLite de pruebas solo PostgreSQL, 8 de aislamiento de A05 que requieren Docker dentro del contenedor, 2 de generación de evidencia de A07, 1 que no aplica como root y 1 sin `CCE_EXPECT_SQLITE_VERSION`. `-m dist` contra PostgreSQL 17: **16 pasan**. Medición de la wheel en Linux: mediana en caliente 198,0 ms, en frío 838,5 ms, instalado 29 185 KiB. Auditoría del build de `d053c3a`: 1 hallazgo, la URL de ejemplo de `deploy/service/README.md` en el sdist, **corregida en `543aa35` antes de construir la candidata** (la auditoría de la candidata da 0 hallazgos) |
| C, S | `scripts/compose_smoke.sh` sobre la **wheel candidata** | `ada41ca` | **pasa**: build desde la wheel verificada (14 s; un `WHEEL_SHA256` incorrecto se rechaza), `up --wait` (12 s), migración antes de escuchar, `/livez` y `/readyz` 200, `bootstrap-admin`, 401 sin clave, análisis autenticado 200 con `provenance.kind = model` y 2 hallazgos contra el `llama-server` simulado, endpoint caído ⇒ `503 inference_unavailable` con `/readyz` 200, sin secretos ni texto en los logs, parada con salida 0. Imagen base `python@sha256:f0fa218d…24a3`; Docker 29.8.2, Compose 5.6.0. Contenedores, volumen e imagen eliminados al terminar |
| M | `python3 deploy/inference/aws/build_template.py --check` | `ada41ca` | al día |
| M | `shellcheck -S warning` de los 13 scripts de `deploy/`, `bin/cce-inference`, `bin/a09-aws-validation` y `scripts/compose_smoke.sh` | `ada41ca` | sin advertencias |
| M | `deploy/inference/bin/a09-aws-validation check` | `ada41ca` | 1 solicitud de ejemplo, 0 errores (sin AWS) |
| — | Checks del controlador (`deploy/inference/controller`) | — | **no ejecutados**: `deploy/inference/` no cambió desde `2c531fd` |
| A | `scripts/audit_artifacts.py` y auditoría de secretos (§6) | `ada41ca` | 0 hallazgos en los artefactos |
| A | `scripts/license_inventory.py` sobre la wheel candidata (7 perfiles) | `ada41ca` | 30 distribuciones, ninguna sin licencia declarada (§5) |
| R | API de Hugging Face y de GitHub (lecturas públicas) | — | licencias de Qwen y llama.cpp en la revisión y el commit fijados (§5) |
| — | GitHub Actions | — | **no ejecutado** |
| G | GPU, pesos reales, AWS, on-premise real | — | **no ejecutado** en A10; ninguna GPU lanzada en la campaña de A09-1 hasta el 2026-12-03 (estado en §7) |

## 5. Licencias

- `LICENSE` (Apache-2.0 canónica) y `NOTICE` con `Copyright 2026 Rodrigo Herrera Fernandez`. `License-Expression: Apache-2.0 AND OFL-1.1` en la wheel y el sdist (Metadata 2.4+); `LICENSE`, `NOTICE` y `OFL.txt` en `.dist-info/licenses/`; el sdist y el paquete de despliegue llevan además `THIRD_PARTY_NOTICES.md`.
- **Inventario por perfil** (`scripts/license_inventory.py`, macOS arm64, 2026-12-02): 30 distribuciones en la unión de los 7 perfiles; todas declaran licencia (MIT, BSD-3-Clause, Apache-2.0, PSF-2.0, MIT-0, MIT-CMU, MPL-2.0, `Apache-2.0 OR BSD-3-Clause`). Bibliotecas nativas incluidas en wheels de terceros: `pikepdf` (qpdf, libjpeg) y `pillow` (bibliotecas de imagen); `lxml` y `cryptography` enlazan libxml2/libxslt y OpenSSL estáticamente. Nada de eso lo redistribuye este proyecto: lo instala el gestor de paquetes. Perfil API/Lambda: 9 distribuciones, sin `fastapi`, `uvicorn`, `alembic`, `lxml`, `pikepdf`, `pypdf` ni `cryptography`.
- **Descargado por el operador** (lecturas públicas del 2026-12-02): llama.cpp `b12329` = commit `0d69255c…` (la etiqueta apunta a ese commit), `LICENSE` MIT (API de licencias de GitHub en ese commit: `MIT`; SHA-256 del archivo `94f29bbe…010d`); Qwen3.6-27B GGUF `ggml-org/Qwen3.6-27B-GGUF` en la revisión `fec6ff7c…` (`sha` de la API = revisión fijada): `cardData.license = apache-2.0`, `base_model = Qwen/Qwen3.6-27B`, cuya ficha declara `apache-2.0` con `LICENSE` Apache 2.0. Archivos, tamaños y SHA-256 de pesos y runtime: `deploy/inference/manifest.json` (sin cambios). Runtime CUDA bajo términos de NVIDIA; imágenes base con sus licencias. Detalle en [`THIRD_PARTY_NOTICES.md`](../THIRD_PARTY_NOTICES.md).
- Pesos, benchmark (sin licencia declarada, Q-A09-09), gold y salidas crudas: fuera de Git y de los artefactos (verificado en §6).

## 6. Auditoría de secretos y datos privados

Patrones (E-A10-07): claves `cce1`, bloques de clave privada, credenciales AWS (`AKIA`/`ASIA`, secretos), tokens de GitHub/Slack/Hugging Face, ARN con cuenta, ids de VPC/subred/instancia, nombre del perfil AWS local, correo del titular, URLs de conexión con contraseña. Solo se registraron conteos y ubicaciones; ningún valor se imprimió.

| Objeto | Resultado |
|---|---|
| Árbol versionado (1445 archivos) | sin credenciales; 5 ARN y 11 ids de recursos, **todos ficticios** (cuenta `123456789012` y patrones de ejemplo) en pruebas y ejemplos; sin perfil local ni correo |
| Artefactos de la candidata | wheel: nada; sdist y paquete de despliegue: solo ids de recursos **ficticios** (patrón `0123…`) de ejemplos, pruebas y documentación; ninguna credencial, perfil local ni correo; `audit_artifacts.py`: 0 hallazgos |
| Historial (líneas añadidas, todas las ramas locales y remotas) | 3 cadenas con forma de `AKIA`/`ASIA` en `deploy/inference/controller/tests/test_aws_validation.py` (`9a28cab`): constantes sintéticas de una prueba de selección de identidad (`PROFILE_KEY`, `ENV_KEY`, `OTHER_KEY`); 19 ARN, todos ficticios. **Hallazgo Q-A10-06:** un id de VPC y uno de subred reales de la cuenta del usuario, en `503c97c` (en `main`, 2026-11-24; ya retirados del árbol) y en `46b74d7` (rama local `validation/a09-1-g6e-q8-001`, sin rama remota); el nombre del perfil AWS local en cuatro commits de documentación en `main` (`889e2fe`, `de3e8e2`, `8c6828b`, `09c9429`). No son credenciales. El historial **no** se reescribió; el usuario decidió dejarlo como está (D-A10-06) |

## 7. Pendientes de aceptación

**A10:**

1. Revisión de esta evidencia por el usuario y acta (AC-A10-23).
2. Q-A10-01: habilitar el informe privado de vulnerabilidades de GitHub (hoy deshabilitado) o definir otro canal privado.
3. Q-A10-03/04/05: canal privado de B01, publicación y registro de imágenes (requieren autorización aparte).
4. ~~GitHub Actions sobre la rama o el merge~~: pasó después de la entrega (§10).

**A09 (bloquean la aceptación de A10; [plan de A09](a09-plan.md#criterios-de-cierre-de-a09-registrados-en-a10-2026-12-02)):**

1. A09-1: campaña real (aprovisionamiento y limpieza verificados por separado, offload completo, arranque y carga, readiness, latencia, RAM/VRAM, concurrencia, saturación, drenaje y apagado) con Q8_0 en L40S; `g6e.xlarge` o, ante falta de capacidad confirmada, `g6e.2xlarge` (se nombra el tamaño validado). Requiere una corrida con capacidad disponible; los requisitos previos de Oregon ya están cumplidos (estado abajo).
2. A09-1: corrección separada del defecto del validador que informa `CLEANUP FAILED` mientras CloudFormation sigue en `DELETE_IN_PROGRESS` (estado abajo).
3. A09-2: aprobación de P-A09-08 a 13; corpus inglés con gold; largos por idioma; DOCX reales; PDF del benchmark dentro de A05/A08; cobertura ES/EN; criterios no automatizados; calibración, configuración congelada y tres repeticiones con Q8_0 real en una ventana de GPU planificada.
4. Q-A10-02 (S10b), abierta para A09-2: decidir si la protección DOCX/PDF acepta análisis con procedencia `model`.

**Estado de AWS para A09-1 (Oregon, `us-west-2`; hechos verificados por el usuario en su cuenta, informados el 2026-12-03; A10 no ejecutó cambios en AWS):**

- Cuota G/VT: **8 vCPU** (alcanza para `g6e.2xlarge`).
- Stack base `cce-a09-validation-base` **desplegado**; volvió a `g6e.xlarge` en `UPDATE_COMPLETE`.
- Corrida `a09-1-g6e-q8-usw2-003` en `us-west-2c`: **falló por falta de capacidad** de EC2 para `g6e.xlarge` y para `g6e.2xlarge`. No se lanzó ninguna GPU; Qwen3.6-27B Q8_0 **sigue sin validación real**.
- Limpieza: el validador informó `CLEANUP FAILED` mientras el stack de la corrida seguía en `DELETE_IN_PROGRESS`. Después se verificó `DELETE_COMPLETE`, que no quedaron instancias ni volúmenes de la corrida y que su clave en SSM se borró. El defecto del validador queda para una corrección separada de A09-1.
- Los identificadores reales de cuenta y red siguen fuera de Git y de los artefactos.

Un merge, el smoke simulado de este informe o el 43/50 histórico de Q4_K_M no acreditan Q8_0.

## 8. Matriz AC-A10

| AC | Resultado | Evidencia |
|---|---|---|
| AC-A10-01 | cumple | M, LX: versión en metadatos de wheel y sdist, `__version__`, `cawbase-content-engine version`; cabeza `0006`, permisos 29 sin cambios (§3, §4) |
| AC-A10-02 | cumple | M: `git archive`, salida nueva, contenido de la wheel (§3) |
| AC-A10-03 | cumple | M, A: paquete de despliegue reproducible (dos builds idénticos), contenido y exclusiones (§3, §6) |
| AC-A10-04 | cumple | M: manifiesto y `SHA256SUMS` después del build, fuera de lo hasheado (§3) |
| AC-A10-05 | cumple | M, A: `LICENSE`, `NOTICE`, SPDX y archivos de licencia (§3, §5) |
| AC-A10-06 | cumple | A, D: inventario por perfil y [`THIRD_PARTY_NOTICES.md`](../THIRD_PARTY_NOTICES.md) (§5) |
| AC-A10-07 | cumple | R, A: Qwen y llama.cpp en la revisión y el commit fijados; pesos y benchmark fuera (§5, §6) |
| AC-A10-08 | cumple, con hallazgo | A: árbol y artefactos limpios; historial con datos de red y perfil local (Q-A10-06), sin reescribir por decisión del usuario (D-A10-06, §6) |
| AC-A10-09 | cumple, con pendiente | D, R: `CHANGELOG.md`, `CONTRIBUTING.md`, `SECURITY.md`; canal privado de GitHub deshabilitado (Q-A10-01) |
| AC-A10-10 | cumple | D, M: README, guías y ejemplos para la candidata; sin wheels `0.1.0` ni extra `inference` en los comandos; estados alineados |
| AC-A10-11 | cumple (simulado) | M, LX, S: recorrido desde la wheel instalada fuera del árbol, SQLite y PostgreSQL (`-m dist` en macOS y Linux), y desde la fuente con PostgreSQL 15–18 |
| AC-A10-12 | cumple (simulado) | M, S: worker de ejemplo desde la wheel instalada (`--once`, `--job-id`, drenaje con SIGTERM) |
| AC-A10-13 | cumple | M, LX: perfiles B01 en entornos separados desde la wheel; worker desde el sdist (`-m dist` en macOS y Linux) |
| AC-A10-14 | cumple | M: PostgreSQL 17 y SQLite del sistema; LX: PostgreSQL 15–18 y SQLite 3.38.5 / 3.37.2 rechazado (§4) |
| AC-A10-15 | cumple | D, M: [instalación §20.3](installation-and-operations.md#203-migración-explícita-y-orden-de-despliegue), [guía §3](operator-guide.md#3-base-de-datos-y-migraciones); migración antes de escuchar (Compose y pruebas de procesos) |
| AC-A10-16 | cumple | M: gate D-33 sobre la wheel candidata (§4); importar no carga drivers, HTTP, inferencia ni documentos |
| AC-A10-17 | cumple (simulado) | M, S: `tests/test_a10_service.py` |
| AC-A10-18 | cumple (simulado) | M, S: `tests/test_a10_service.py`; disponibilidad de inferencia por `inference_status()` (A03), sin ruta nueva |
| AC-A10-19 | cumple (simulado) | C, S: Compose smoke sobre la wheel candidata (§4) |
| AC-A10-20 | cumple en lo local; hardware pendiente | D, M: [guía del operador](operator-guide.md); plantilla `--check`, ShellCheck; GPU y pesos reales: pendientes (A09) |
| AC-A10-21 | cumple, con una falla de entorno conocida | M, LX, A: todas las suites pasan salvo la prueba de A09-1 que requiere `.git` en las instantáneas de Docker (§4) |
| AC-A10-22 | cumple | D: este informe |
| AC-A10-23 | **pendiente** | U: requiere el cierre de A09 y el acta del usuario |

## 9. Limitaciones

- El inventario de licencias se resolvió en macOS arm64; las wheels de Linux de las mismas distribuciones pueden incluir otras bibliotecas nativas (misma licencia de la distribución).
- La reproducibilidad byte a byte de los tres artefactos se verificó en una sola máquina; entre máquinas o versiones de uv no se comprobó.
- La imagen de referencia depende de la etiqueta `python:3.13-slim-bookworm`; el digest usado en el smoke se registra en §4, no se fija en el Dockerfile.
- El CLI `worker` no compone protección (Q-A10-07).
- El paquete de despliegue de la candidata lleva la guía del operador de `ada41ca`. Las correcciones documentales posteriores (estado de AWS de §7 y nota sobre la limpieza del validador) están solo en el repositorio; no se reconstruyeron los artefactos.
- La prueba de A09-1 que vigila identificadores reales necesita `git ls-files`: falla en las instantáneas de Docker sin `.git` (matriz Linux y piso de SQLite). Corregirla cambiaría el sdist y llevaría a `0.8.0rc2`; queda registrada.
- La matriz Linux corrió sobre `d053c3a`; `543aa35` y `ada41ca` solo cambian la guía de `deploy/service/`, el patrón del sdist y el builder (sin código del paquete), y la candidata se verificó además en macOS (§3, §4).
- ShellCheck informa advertencias preexistentes (SC2164) en `scripts/linux_inner.sh` y `scripts/sqlite_floor_inner.sh`, no modificados en A10; los scripts de `deploy/` y `scripts/compose_smoke.sh` están limpios.

## 10. Revisión para open source (2026-12-07)

Rama `docs/open-source`, desde `main` en `88233ae`. Documentación, metadatos del build (`pyproject.toml`) y pruebas (`tests/test_a06_docs.py` ahora exige en el README la versión vigente, no la de A06; `tests/test_distribution.py` comprueba la descripción del paquete). Sin cambios en el código del paquete. §1 a §9 describen la entrega original y no se reescribieron, salvo el punto 4 de §7.

- **README** en inglés. Sus comandos se ejecutaron en macOS con Python 3.13: inicio rápido y recorrido de texto, DOCX y PDF en un clon limpio; ejemplo de librería instalado con uv y con pip, desde la wheel y desde Git fijado a `88233ae`; servicio HTTP en loopback con una petición autenticada. Detección simulada.
- **GitHub Actions** (leído con la API): pasó en `main` sobre `52af50e` (merge de A10) y sobre `88233ae`. No mide el modelo.
- **Candidata.** El README forma parte de los metadatos de la wheel y del sdist. Lo construido desde esta rama dice `0.8.0rc1`, pero no es la candidata de §3 ni tiene sus hashes: publicar desde aquí requiere el siguiente RC (D-A10-01).
- **Licencias.** `LICENSE` es idéntica al texto publicado por Apache; `NOTICE`, `OFL.txt` y los metadatos coinciden; las dependencias resueltas ese día ya figuran en `THIRD_PARTY_NOTICES.md`.
- **Metadatos para PyPI (E-A10-09).** El build fija `Metadata-Version: 2.4`; antes seguía el valor por defecto de `hatchling` (2.5), que twine 6.2 rechaza y twine 7.0 acepta. La descripción del paquete es el README con enlaces absolutos a GitHub, porque PyPI no resuelve los relativos ni las anclas de sección. `twine check --strict` pasa en la wheel y el sdist con ambas versiones de twine; una prueba `-m dist` vigila el formato y los enlaces. No se subió nada a PyPI ni a TestPyPI.
- **Estado del repositorio en GitHub** (API): ya es **público**; sin tags ni releases; el informe privado de vulnerabilidades sigue deshabilitado (Q-A10-01).

Auditoría (patrones de E-A10-07, más rutas locales, otros tokens y direcciones IP privadas), sin registrar valores:

| Objeto | Hallazgos nuevos respecto de §6 |
|---|---|
| Árbol versionado | Ruta del directorio personal del equipo de desarrollo (incluye el nombre de usuario local) en `experiments/a08/outputs/macos-run.log`, `experiments/a08/outputs/stage2b-macos-run.log` y `experiments/a08/outputs/stage2b-macos-run1/run.log`. No es una credencial; no entra en los artefactos |
| Wheel, sdist y paquete de despliegue | Ninguno; `audit_artifacts.py`: 0 hallazgos |
| Historial publicado (ramas remotas) | Las mismas rutas; correos de autoría en los metadatos de los commits (uno personal y otro con el nombre del equipo). Ninguna credencial. El resto coincide con §6 y D-A10-06; no se reescribió nada |
