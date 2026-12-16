# Desarrollo

> **Estado: A01 implementada en `0.1.0`, cerrada y aceptada por el usuario (commit aceptado `1b5ffab`; GitHub Actions aprobado en `main` y en `feature/a01-product-foundation`, según confirmación explícita del usuario). A02 implementada en `0.2.0`: evidencia y niveles en el [informe de A02](a02-implementation-report.md); A02 cerrada y aceptada por el usuario (commit aceptado `f4ad3e7`; GitHub Actions pasó sobre ese commit, según su confirmación explícita).** Los comandos de este documento existen y fueron ejecutados; el resultado real está en el [informe de implementación](a01-implementation-report.md).

Relacionado: [feature A01](features/A01-base-del-producto-instalacion-independiente.md) · [instalación y operación](installation-and-operations.md) · [CLAUDE.md](../CLAUDE.md).

## 1. Proceso por feature

1. Documentación y contrato primero. El primer prompt de cada feature **no** implementa.
2. Revisión del usuario y resolución de las propuestas que bloquean ([decisiones](decisions/A01-decisions.md)).
3. Prompt de implementación autocontenido; implementación; ejecución de checks.
4. Instalación en ambiente de aceptación, pruebas con evidencia y acta de cierre (solo la emite el usuario).

Distinguir siempre: **especificado** (documentado) ≠ **implementado** (hay código) ≠ **probado** (checks ejecutados con evidencia) ≠ **aceptado** (acta del usuario). Un test omitido (*skip*) no cuenta como aprobado.

## 2. Entorno (D-02, D-03)

- Desarrollo local: macOS. Aceptación automatizada: Linux (GitHub Actions; aprobado sobre `1b5ffab` según confirmación del usuario). Python 3.13, gestionado con `uv`.
- Backends reales en las pruebas: PostgreSQL (15, 17 y 18 ejecutados localmente) y SQLite. Ningún test de persistencia usa dobles.

```bash
uv sync --python 3.13 --group dev   # entorno de desarrollo (usa uv.lock); sin --python, uv puede elegir una versión posterior
```

### PostgreSQL de pruebas (descartable y aislado)

Las pruebas **nunca** usan una base existente. `CCE_TEST_POSTGRES_URL` apunta a un servidor descartable (usuario administrador); cada test crea una base propia `cce_t_<uuid>` y la elimina al terminar, sin tocar nada más. Ejemplo con un contenedor local dedicado (nombre y puerto propios de este repo):

```bash
docker run -d --name cce-test-pg17 -e POSTGRES_USER=cce_admin -e POSTGRES_PASSWORD=cce_test_pw \
  -p 127.0.0.1:55417:5432 postgres:17-alpine
export CCE_TEST_POSTGRES_URL='postgresql+asyncpg://cce_admin:cce_test_pw@127.0.0.1:55417/postgres'
export CCE_REQUIRE_POSTGRES=1      # falta de PostgreSQL = fallo, no un skip silencioso
```

Sin `CCE_TEST_POSTGRES_URL` las pruebas de PostgreSQL se omiten y se informan como omitidas; con `CCE_REQUIRE_POSTGRES=1` fallan.

## 3. Herramientas (adoptadas)

`uv`, `ruff` (lint y formato), `mypy` en modo estricto (único verificador de tipos), `pytest` + `pytest-asyncio`, `httpx` (pruebas ASGI), `build` vía `uv build`. Configuración en [pyproject.toml](../pyproject.toml). `ruff format` se aplica a `src tests examples scripts` (no al Markdown).

## 4. Checks

```bash
uv run ruff check .
uv run ruff format --check src tests examples scripts
uv run mypy
uv run pytest -q -rs                 # SQLite siempre; PostgreSQL si CCE_TEST_POSTGRES_URL está definida
uv run pytest -m dist -q             # construye wheel+sdist y los instala en entornos limpios fuera del árbol (necesita índice de paquetes)
uv run python scripts/measure_import.py --runs 15      # importación en frío/caliente y módulos cargados (registra; el gate D-33 lo aplica el test de `-m dist`)
uv run --isolated --resolution lowest-direct --group dev pytest -q   # cotas inferiores declaradas
bash examples/standalone_service.sh  # servicio real con SQLite
uv run python examples/python_host.py
```

Suites (en `tests/`): `test_spike_sqlite.py` y `test_spike_alembic.py` (incertidumbres técnicas de base), `test_config_and_lifecycle.py`, `test_transactions.py`, `test_scopes_and_isolation.py`, `test_credentials.py`, `test_bootstrap_and_recovery.py`, `test_migrations.py`, `test_http.py`, `test_processes.py` (CLI y servicio reales), `test_import_light.py`, `test_remaining_acceptance.py`, `test_examples.py`, `test_distribution.py` (marca `dist`). **A06:** `a06_helpers.py` (arnés con criptografía y persistencia reales; solo la detección es simulada) y `test_a06_pure.py` (parser, uniones, clasificación y criptografía, sin base), `test_a06_protect.py`, `test_a06_restore.py`, `test_a06_contexts.py`, `test_a06_crypto.py`, `test_a06_concurrency.py` (sincronización controlada; los casos de bloqueo de filas son solo PostgreSQL), `test_a06_jobs.py` (resultado de A05 como fuente), `test_a06_migration.py` y `test_a06_docs.py` (documentación alineada con el código); comprobador de enlaces: `python scripts/check_doc_links.py`.

## 5. Compatibilidad de versiones

Cotas declaradas en `pyproject.toml`: `sqlalchemy>=2.0.36,<2.2`, `pydantic>=2.9,<3`, `asyncpg>=0.30,<1`, `aiosqlite>=0.20,<1`, `alembic>=1.14,<2`, `fastapi>=0.115,<1`, `uvicorn>=0.32,<1`. Se ejecutó la suite con la resolución **más baja** de esas cotas y con la **más alta** disponible (versiones exactas en el informe). PostgreSQL se probó en 15, 17 y 18; PostgreSQL 14 llega a fin de soporte el 12-nov-2026 y no se soporta. De SQLite solo se probó la versión enlazada por el Python de la plataforma de pruebas; el piso 3.38 se comprueba en tiempo de ejecución pero **no** se ejecutó en esa versión.

## 6. Convenciones de código

- API pública explícita; lo demás privado.
- Sin efectos al importar (verificado en un subproceso); ninguna configuración global de logging, lectura de entorno ni conexiones en módulos.
- Todo acceso a datos de alcance pasa por el contexto; cualquier consulta de recurso de alcance lleva `scope_id`.
- Errores tipados con código estable; nunca se propaga texto del driver; se evita `__context__` que pueda arrastrar un secreto (ver `SecretDeliveryError`).
- Sin secretos ni valores de `metadata` en logs, excepciones ni fixtures versionados; las claves de prueba se generan en tiempo de ejecución.
- Pruebas de concurrencia separadas por backend con expectativas distintas.
- Los enlaces sin romper solo acreditan la coherencia de referencias entre documentos; **no validan técnicamente el contrato**, que se valida ejecutando la matriz de aceptación.

## 7. CI y validación Linux

**GitHub Actions: aprobado en `main` y `feature/a01-product-foundation` sobre `1b5ffab`, según confirmación explícita del usuario (D-34).** [.github/workflows/ci.yml](../.github/workflows/ci.yml) define `static`, `tests` (PostgreSQL 15, 16, 17 y 18 + SQLite, `CCE_REQUIRE_POSTGRES=1`), `tests-lowest-bounds`, `distribution` (construye y audita wheel/sdist, los prueba fuera del árbol y mide la importación) y sube resultados como artefactos (`junit-*`, `distribution`) incluso si un job falla. Este repositorio no conserva URL, ID ni fecha de esa ejecución. **Sobre A02 (`0.2.0`) no se ha ejecutado Actions** (no se hizo push; lo hace el usuario): la evidencia de A02 es macOS y Linux local ([informe de A02](a02-implementation-report.md)). `tests/test_ci_contract.py` verifica que las acciones estén fijadas por SHA, que cada job de PostgreSQL exija el servicio (`CCE_REQUIRE_POSTGRES=1`) y que un PostgreSQL ausente o inalcanzable **falle** la suite.

Versiones de las acciones comprobadas el 2026-11-11 contra la última *release* de cada repositorio y el README de `setup-uv` (que recomienda fijar por SHA): `actions/checkout` v7.0.1, `astral-sh/setup-uv` v10.3.3, `actions/upload-artifact` v7.0.2.

**Linux local (Docker), no es GitHub Actions:**

```bash
bash scripts/linux_docker_validate.sh /ruta/evidencia      # Python 3.13 (Debian bookworm) + PostgreSQL 15/16/17/18 en contenedores exclusivos
SNAPSHOT=head bash scripts/linux_docker_validate.sh ...    # exactamente el estado commiteado (git archive HEAD)
bash scripts/sqlite_floor_validate.sh /ruta/evidencia      # SQLite 3.38.5 (piso declarado) y 3.37.2 (debajo del piso) enlazados al sqlite3 del intérprete
```

Los scripts crean la red `cce-linux-net` y los contenedores `cce-linux-pg*`; elimínelos con `docker rm -f cce-linux-pg15 cce-linux-pg16 cce-linux-pg17 cce-linux-pg18 && docker network rm cce-linux-net`.

Auditoría de artefactos: `uv run python scripts/audit_artifacts.py dist/*` (archivos accidentales y patrones de secretos). Mediciones de importación desde un wheel instalado en un venv limpio: `uv run python scripts/measure_distribution.py`.

## 8. Documentación

- Los documentos permanentes conservan contratos; la especificación de feature define alcance y aceptación y enlaza, no copia.
- Todo cambio de contrato actualiza en el mismo cambio: [API pública](public-api.md), [persistencia](persistence-and-migrations.md), [seguridad](security-and-isolation.md), [operación](installation-and-operations.md), [arquitectura](architecture.md), [decisiones](decisions/A01-decisions.md), la matriz de aceptación y el [informe](a01-implementation-report.md).
- Antes de cerrar una tarea: revisar enlaces relativos, nombres de permisos, códigos de error y estados entre documentos.

## 9. Commits y ramas

Rama de implementación de A01: `feature/a01-product-foundation` (cerrada). Rama de especificación de A02: `feature/a02-profiles-categories-sensitive-types` (commits locales; crear commits locales **no** autoriza push ni publicar). `.DS_Store` y `docs/STAGE_3_PLAYBOOK.md` están en `.gitignore` (commit `d091b49`, del usuario) y no se agregan a Git; la segunda es una copia local de referencia que **ningún test, enlace ni artefacto necesita**. Un checkout limpio no la contiene y construye wheel y sdist idénticos.

## 10. A02 — Proceso previsto (implementado)

- A02 está **implementada, cerrada y aceptada** (`0.2.0`; commit aceptado `f4ad3e7`; Actions según confirmación del usuario), sin mock ni inferencia. Los criterios `AC-A02-nn` de la [matriz](features/A02-perfiles-categorias-y-tipos-sensibles.md#7-matriz-de-aceptación) se trazan a pruebas en el [informe de A02](a02-implementation-report.md). Suites nuevas: `tests/test_a02_profiles.py`, `test_a02_concurrency.py` (PostgreSQL y SQLite reales; incluye interbloqueos reales), `test_a02_http.py`, `test_a02_migration.py`; ejemplo ejecutable: `examples/profiles_host.py`.
- Cada feature usa **sus propios** documentos de decisiones, especificación e informe: A02 → `docs/decisions/A02-decisions.md`, `docs/features/A02-…md` y, al implementarse, un informe `docs/a02-implementation-report.md`.
- Los checks de §4 se mantienen; las pruebas de PostgreSQL siguen usando solo bases descartables `cce_t_*`; las pruebas de concurrencia de A02 se escriben por backend; se verifica el esquema 1→2 con objetos ajenos; se cuida que ningún fixture contenga secretos ni datos personales reales (usar dominios `example.test` y valores evidentemente falsos).
- La importación liviana y el gate D-33 deben seguir cumpliéndose (el catálogo se importa de forma perezosa).

## 11. A03 — Proceso previsto (implementado)

- A03 está **implementada** (`0.3.0`), **cerrada y aceptada por el usuario** (commit de implementación `20d9211`; documentación y evidencia posterior `e3ca6da`; merge `ae19ef3` del PR #2; resultado de GitHub Actions no verificado con la evidencia disponible). Suites nuevas: `tests/test_a03_contract.py` (sin base de datos: numérica exacta, ranking/resolución, validador, localizadores, mock), `test_a03_analysis.py` (SQLite y PostgreSQL reales), `test_a03_http.py` (incluye desconexión del cliente), ejemplo `examples/analysis_host.py`; informe: [`docs/a03-implementation-report.md`](a03-implementation-report.md). Documentos propios: [`docs/decisions/A03-decisions.md`](decisions/A03-decisions.md), [`docs/features/A03-…md`](features/A03-contrato-de-inferencia-y-analisis-con-mock.md) y el contrato permanente [`docs/inference-and-analysis.md`](inference-and-analysis.md).
- La matriz de aceptación ([feature A03 §7](features/A03-contrato-de-inferencia-y-analisis-con-mock.md#7-matriz-de-aceptación-para-la-implementación-posterior)) se verificará con SQLite y PostgreSQL reales (solo bases descartables `cce_t_*`), un adaptador de pruebas que devuelve salidas crudas arbitrarias y el mock; sin modelo real ni medición de calidad (A09).
- Los checks de §4 se mantienen. La importación liviana (D-33) debe seguir cumpliéndose; no se agregan dependencias pesadas. Ningún fixture contiene secretos ni datos personales reales (dominios `example.test`, valores evidentemente falsos).

## 12. A04 — Proceso (documentada y experimentada)

- A04 se entregó en tres pasos sobre `feature/a04-document-feasibility-contract`: **documentación** (`901e228`, `f638b13`), **precisiones previas** (`7c7af7e`) y **experimentos y evidencia** (código en `experiments/a04/`, informe [`docs/a04-feasibility-report.md`](a04-feasibility-report.md)). Documentos propios: [`docs/decisions/A04-decisions.md`](decisions/A04-decisions.md), [`docs/features/A04-…md`](features/A04-viabilidad-y-contrato-de-documentos.md) y [`docs/document-processing.md`](document-processing.md). A04 está **cerrada y aceptada por el usuario** como investigación acotada (condición D-A04-04 para el inicio de A08) y mergeada en `main` mediante el merge `58001e0` del PR #3 (verificado en el historial; el merge es posterior y distinto de los commits de código experimental `b7608e7`, del informe `0342cb4` y del cierre `ec4d951`); no hay soporte documental en `0.3.0`.
- Los experimentos tienen **entorno independiente** (`experiments/a04/pyproject.toml` y `uv.lock`) y se ejecutan con `bash experiments/a04/run_macos.sh` y `bash experiments/a04/run_linux.sh` (Docker; el procesamiento corre con `--network none`). No forman parte de las suites del motor (`pytest` solo recoge `tests/`; `mypy` solo `src`); `uv run ruff check .` los incluye con su propia configuración (`experiments/a04/pyproject.toml`).
- Cambio en el empaquetado del motor: `exclude = ["experiments"]` en la sección sdist del `pyproject.toml` (los patrones sin ruta `pyproject.toml`/`uv.lock` del `include` habrían incluido los del entorno experimental). La wheel solo empaqueta `src/`. Verificado con `uv build`; no se ejecutó `-m dist`.
- La evidencia identifica commit, SO, Python, bibliotecas y licencias, hashes y comandos, y separa macOS, Linux local (Docker) y GitHub Actions (**no ejecutado**). Los checks de §4 no se repitieron para esta feature (no cambió código del motor).

## 13. A05 — Proceso (implementada en `0.4.0`; aceptado y mergeado)

- Rama `feature/a05-jobs-files-lifecycle` (desde `58001e0`): especificación (`7fb22cd`, `c523d4e`, `d7ab051`), implementación y pruebas, y documentación/informe. Documentos propios: [`docs/features/A05-…md`](features/A05-trabajos-archivos-y-ciclo-de-vida.md), [`docs/decisions/A05-decisions.md`](decisions/A05-decisions.md), el contrato permanente [`docs/jobs-files-and-lifecycle.md`](jobs-files-and-lifecycle.md) y el [informe de implementación](a05-implementation-report.md).
- Suites nuevas (PostgreSQL y SQLite reales, bases `cce_t_*`): `tests/test_a05_jobs.py`, `test_a05_files.py` (almacenamiento, sellos, evidencia de liberación, cuotas, referencias externas, spool), `test_a05_documents.py` (extracción real DOCX/PDF y matriz de rechazos), `test_a05_lifecycle.py` (posesión, *fencing*, cancelación, *fence* del scope con runtimes mixtos, `HostTransaction`), `test_a05_retention.py` (retención, limpieza, tombstones, `admin_events`), `test_a05_faults.py` (fallos de storage, commit incierto, cuotas bajo carga), `test_a05_http.py` (rutas, ejecutor de referencia, CLI) y `test_a05_isolation.py` (perfiles de aislamiento; el contenedor de referencia **requiere Docker** y se omite si no está). El helper `tests/a05_helpers.py` solo simula la inferencia; base, storage, extracción y aislamiento son reales.
- Entorno: `uv sync --group dev` instala `lxml`, `pikepdf`, `python-docx` y `pypdf` (los dos primeros son el extra `documents`; los otros dos solo generan y verifican fixtures). El contenedor de referencia de las pruebas se construye con `docker build` sobre `python:3.13-bookworm` (`sqlalchemy[asyncio]`, `pydantic`, `lxml`, `pikepdf`) y requiere red para el *build*.
- Los checks de §4 se ejecutaron sobre el código (ruff, ruff format, mypy, pytest, validación Linux en Docker); los resultados y lo que **no** se ejecutó están en el informe. La evidencia separa macOS, Linux local (Docker) y GitHub Actions (**no ejecutado**).

## 14. A06 — Proceso (implementado en `0.5.0`)

> **IMPLEMENTADO en `0.5.0` (A06; migración `0004`); aceptación pendiente de la revisión del usuario.** Probado en macOS y en Linux local (Docker); **no** ejecutado en GitHub Actions. Contrato (aprobado por el usuario en su revisión 2, commit `17b545d`): [protección y restauración de texto](text-protection.md); alcance y matriz: [especificación de A06](features/A06-proteccion-y-restauracion-de-texto.md); decisiones: [A06-decisions](decisions/A06-decisions.md); evidencia y limitaciones: [informe de A06](a06-implementation-report.md).

- Proceso seguido: Fase 1 solo documentación (revisión del usuario de `a74e148` ⇒ contrato rev. 2 en `17b545d`, aprobación explícita); Fase 2: implementación sobre ese contrato, pruebas AC-A06 con criptografía y persistencia reales (PostgreSQL y SQLite) y detección simulada, informe [`a06-implementation-report.md`](a06-implementation-report.md), comprobaciones del repo y de distribución (D-33 intacta).

## 15. A07 — Proceso (implementado en `0.6.0`)

> **IMPLEMENTADO en `0.6.0` (A07; migración `0005`); aceptación pendiente de la revisión del usuario.** Probado en macOS y en Linux local (Docker); **no** ejecutado en GitHub Actions. Contrato (aprobado por el usuario en su revisión 3, commit `044efaf`): [protección y restauración DOCX](docx-protection.md); alcance y matriz: [especificación de A07](features/A07-proteccion-y-restauracion-docx.md); decisiones: [A07-decisions](decisions/A07-decisions.md); evidencia y limitaciones: [informe de A07](a07-implementation-report.md).

- Suites: `test_a07_pure.py` (transformador, verificador y funciones puras, sin base), `test_a07_jobs.py` y `test_a07_lifecycle.py` (flujos durables con el mock de A03, PostgreSQL y SQLite), `test_a07_migration.py`, y `test_a07_evidence.py` (solo con `CCE_A07_EVIDENCE_DIR`, usado por `scripts/a07_render_evidence.sh`). Fixtures OOXML sintéticos con oráculo por construcción en `tests/a07_fixtures.py`.

## 16. A08 — Proceso (implementado en `0.7.0`)

> **IMPLEMENTADO en `0.7.0` (A08; migración `0006`); la aceptación queda pendiente de la revisión del usuario.** Probado en macOS y en Linux local (Docker), con PostgreSQL y SQLite reales; **no** ejecutado en GitHub Actions. Contrato (alcance de la etapa 3 autorizado por el usuario): [protección y restauración PDF](pdf-protection.md); alcance y matriz: [especificación de A08](features/A08-proteccion-y-restauracion-pdf.md); decisiones: [A08-decisions](decisions/A08-decisions.md); evidencia y limitaciones: [informe de A08](a08-implementation-report.md).

- **Suites:**
  - `test_a08_pure.py`: extractor, matriz, ciclo puro del corpus, controles CR/CS/CV; sin base.
  - `test_a08_jobs.py`, `test_a08_access.py` y `test_a08_lifecycle.py`: flujos durables con el mock de A03, PostgreSQL y SQLite.
  - `test_a08_migration.py`.
  - `test_a08_evidence.py`: renders con PDFium y Poppler; se omite si no hay `pdftoppm`.
- **Auxiliares:** `tests/a08_helpers.py` y `tests/a08_synth.py`, este último un constructor sintético con pikepdf que no importa `experiments/`.
- **Corpus:** PDF nativos `L1`, `C1`, `M1`, `L5`, `C5` y `M5`, con el manifiesto 2B, en `tests/fixtures/a08/`.
- **Dependencias de desarrollo nuevas:** `pypdfium2`, `numpy` y `pillow`, solo para la evidencia. La fuente candidata se regenera con `scripts/build_pdf_candidate_font.py`, que necesita fontTools del entorno de `experiments/a08`.

## 17. A09-1 — Proceso (implementado en `deploy/inference/`)

El controlador y las herramientas de despliegue viven fuera del paquete, con su propio `pyproject.toml` y `uv.lock` (`deploy/inference/controller`). Checks propios:

```bash
cd deploy/inference/controller && uv sync --group dev && uv run pytest -q -rs && uv run mypy && uv run ruff check . && uv run ruff format --check .
python3 deploy/inference/aws/build_template.py --check     # la plantilla generada coincide con sus fuentes
shellcheck -S warning deploy/inference/*/*.sh deploy/inference/bin/cce-inference deploy/inference/bin/a09-*
deploy/inference/bin/a09-aws-validation check                 # ejemplo ficticio de solicitud (sin AWS)
deploy/inference/bin/a09-capacity-search check                # ejemplo ficticio del buscador (sin AWS)
uv run pytest -q tests/test_a09_aws_validation_local.py      # (raíz) sin acceso de GitHub a AWS, IaC base sin trust federado, árbol sin datos reales
cd deploy/inference/controller && uv run mypy --strict ../validation/aws_validation.py ../validation/capacity_search.py
```

La validación AWS de A09-1 se ejecuta **localmente** (`deploy/inference/bin/a09-aws-validation`: `plan`, `setup [--apply]`, `run`, `cleanup`) con la identidad AWS del operador; la solicitud, con la cuenta, la red y el presupuesto, vive fuera del checkout. Se prueba con AWS simulado en `tests/test_aws_validation.py` del controlador (el `aws` falso, un STS falso para boto3 real y una trampa `gh`); ninguna prueba usa AWS, GitHub ni GPU. El buscador de capacidad (`deploy/inference/bin/a09-capacity-search`) se prueba igual, en `tests/test_capacity_search.py`. No hay workflow de GitHub con acceso a AWS. Contrato: [validación AWS](a09-1-aws-validation-automation.md).

La guardia de inactividad se prueba ejecutando el script real (`tests/test_idle_guard.py`, con `guard_harness.py`: shims que registran argumentos y entorno de cada proceso hijo, un servidor HTTP que verifica el header y una clave sintética que nunca se imprime) y su configuración contra un `systemctl` simulado (`tests/test_idle_guard_config.py`, `fake_systemctl.sh`). Ambas corren también en macOS (la hora se fija por un shim y `btime` y el `boot_id` son archivos del test, por `CCE_GUARD_PROC_STAT` y `CCE_GUARD_BOOT_ID`). La identidad del arranque (Q-A09-12) se prueba con tiempo controlado, sin esperar ni apagar nada: oscilación de un segundo, ejecuciones cada 5 min hasta y después del límite, actividad, reinicio, salto del reloj, estado de la versión anterior y fuentes inválidas; `LEGACY_GUARD` conserva la fórmula anterior para reproducir el defecto. La clave de `bench/parity.sh` se prueba igual (`tests/test_parity_key.py`): `parity.sh` real contra un paquete externo de reemplazo y un servidor que exige la clave, con un registro de argumentos y entorno por proceso. Necesitan Linux y no cuentan como aprobadas si se omiten: `test_idle_guard_dry_run` y `test_real_proc_gives_one_identity_over_many_runs` (`/proc` real), el muestreo de `/proc/<pid>/cmdline` y `environ` (en macOS no se ejecuta) y la prueba con `systemctl --root` real; para ellas, un contenedor `ubuntu:24.04` descartable con `python3-pytest`, `curl` y `systemd`, sin credenciales ni volúmenes del host. La secuencia de validación en GPU (`bench/gpu-validation.py`) y la evidencia de memoria (`bench/measure.py`, `bench/mem-sample.sh`) se prueban con herramientas simuladas (`tests/fake_aws.py`, `nvidia-smi` falso, host simulado): ninguna prueba usa AWS ni GPU. La evidencia en GPU real sigue la receta del [informe de A09-1](a09-1-implementation-report.md#4-receta-de-la-validación-en-gpu-real). Contrato: [despliegue de inferencia y operación](inference-deployment.md).

## 18. A09-2 — Proceso (implementado)

Las pruebas del adaptador y de la herramienta de evaluación usan un `llama-server` **simulado** en proceso (`tests/a09_2_fake_server.py`) y un benchmark sintético propio; ninguna usa GPU, red externa ni el benchmark privado:

```bash
uv run pytest -q tests/test_a09_2_adapter.py tests/test_a09_2_evaluation.py   # SQLite; PostgreSQL con CCE_TEST_POSTGRES_URL
uv run ruff check deploy/inference/eval && uv run ruff format --check deploy/inference/eval
```

La evaluación real (`deploy/inference/eval/evaluate.py inventory|run|score`) se ejecuta desde la raíz con `uv run python …` contra un endpoint en marcha; ver el [plan de evaluación](a09-2-evaluation-plan.md#5-procedimiento-y-comando).

## 19. A10 — Proceso (candidata `0.8.0rc1`)

Pruebas nuevas: `tests/test_a10_service.py` (configuración `llama_server` del servicio, rutas autenticadas, fallos del adaptador con un `llama-server` simulado, procesos reales), `tests/test_a10_examples.py` (worker de ejemplo y recorrido de la API, SQLite y PostgreSQL) y los casos A10 de `tests/test_distribution.py` (marca `dist`: perfiles en entornos separados desde wheel y sdist, archivos de licencia, recorrido y worker desde la wheel instalada).

```bash
uv run pytest -q -rs tests/test_a10_service.py tests/test_a10_examples.py   # con CCE_TEST_POSTGRES_URL y CCE_REQUIRE_POSTGRES=1
uv run pytest -m dist -q                                                     # incluye los perfiles de A10
uv run python scripts/build_release.py                                       # entrega en dist/release/<versión>/ (desde git archive)
uv run python scripts/license_inventory.py WHEEL OUT.json                    # licencias por perfil
bash scripts/compose_smoke.sh WHEEL OUT_DIR                                  # imagen + Compose + endpoint simulado (Docker)
shellcheck -S warning scripts/compose_smoke.sh
```

Recorrido manual de la API (fixtures sintéticos; inferencia simulada):

```bash
uv run python scripts/make_walkthrough_fixtures.py /tmp/fx
uv run python scripts/release_walkthrough.py /tmp/walk.db /tmp/fx /tmp/work
```

Ninguno de estos checks usa GPU, pesos ni AWS. GitHub Actions no se ejecutó para A10.
