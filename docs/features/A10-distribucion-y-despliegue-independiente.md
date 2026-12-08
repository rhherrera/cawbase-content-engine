# A10 — Distribución y despliegue independiente

> **Estado: IMPLEMENTADA; candidata `0.8.0rc1` preparada y lista para revisión, no aceptada ni publicada** (rama `feature/a10-independent-release`, desde `main` en `2c531fd`, merge del PR #15; especificación `64aae67`, implementación en los commits posteriores de la rama). Evidencia por criterio y por ambiente en el [informe de A10](../a10-implementation-report.md). **No aceptada**: la aceptación requiere el cierre de A09 (A09-1 y A09-2), la revisión de la evidencia de A10 y la confirmación expresa del usuario. Preparar artefactos, aceptarlos y publicarlos son hitos distintos. GitHub Actions no se ejecutó.
>
> - **Mandato.** El usuario pidió en una sola sesión (2026-12-02) escribir primero la especificación, la matriz y el registro de decisiones de A10 en un commit local y después implementarla. Decisiones del encargo: [A10-decisions](../decisions/A10-decisions.md) (D-A10-01 a 05).
> - **Documentos.** Decisiones: [A10-decisions](../decisions/A10-decisions.md); evidencia: [informe de A10](../a10-implementation-report.md); operación: [guía del operador](../operator-guide.md); contratos permanentes que se actualizan: [instalación y operación](../installation-and-operations.md), [API pública](../public-api.md), [persistencia y migraciones](../persistence-and-migrations.md), [adaptador de inferencia](../inference-adapter.md), [despliegue de inferencia](../inference-deployment.md), [desarrollo](../development.md).
> - **Punto de partida.** Paquete `0.7.0`, migración `0006`, `schema_level` 6, 29 permisos. A10 **no** cambia el esquema, los permisos ni los contratos del núcleo.

## 1. Objetivo, alcance y exclusiones

**Objetivo.** Dejar preparado y verificado, hasta donde permita el entorno local, un candidato `0.8.0rc1` que un tercero pueda instalar y operar sin CAWbase: paquete Python (wheel y sdist), servicio HTTP opcional de referencia con imagen y Compose, y una distribución de despliegue de inferencia auditable (AWS y on-premise), con licencias, avisos, guía de operación y política de seguridad.

**Incluye:**

1. **Distribución.** Versión `0.8.0rc1` desde la fuente existente (`src/cawbase_content_engine/_version.py`). Wheel y sdist construidos desde un checkout limpio del commit verificado (exportación `git archive`, sin el árbol de trabajo), en una salida nueva separada de los `0.7.0` históricos de `dist/`. Artefacto separado de despliegue (scripts, plantillas, manifiesto, ejemplos de configuración y guía), vinculado al mismo commit y reconstruible con un comando documentado. Manifiesto local de la release (versión, commit, nombres, tamaños, SHA-256) generado después del build y fuera de los archivos que hashea. Binarios fuera de Git.
2. **Licencias y mantenimiento.** `LICENSE` (Apache-2.0), `NOTICE` (`Copyright 2026 Rodrigo Herrera Fernandez`), metadatos SPDX y archivos de licencia en wheel, sdist y distribución de despliegue; avisos de terceros conservados (fuente derivada de Noto Sans bajo OFL-1.1). Revisión de las licencias de las dependencias resueltas y de lo redistribuido, distinguiendo lo **empaquetado**, lo **instalado por el gestor de dependencias** y lo **descargado por el operador** (llama.cpp, Qwen, runtime CUDA, imágenes base). Comprobación de las licencias de Qwen y llama.cpp contra la revisión y el artefacto fijados. Auditoría de secretos y datos privados del árbol, los artefactos y el historial distribuible, sin imprimirlos ni reescribir el historial. `CHANGELOG.md`, `CONTRIBUTING.md` y `SECURITY.md` con una vía privada verificada o el pendiente identificado.
3. **API Python, host y worker.** README, guías y ejemplos con comandos ejecutables para el candidato; corrección de las referencias a wheels `0.1.0` y al extra `inference` (no existe); ejemplo ejecutable de worker genérico; recorrido determinista por la API pública desde una instalación limpia fuera del árbol: configurar categorías y tipos, analizar, proteger, obtener archivos y restaurar texto, DOCX y PDF (subconjunto soportado), con fixtures sintéticos y el simulador existente.
4. **Instalación y migraciones.** Perfiles de B01 en entornos separados: API/Lambda `[postgres]`, worker `[postgres,documents,protection]`, tarea de despliegue `[postgres,migrations]`; SQLite para uso independiente; instalación desde wheel y desde sdist. Esquema nuevo y actualización con bases descartables (PostgreSQL 15–18; SQLite desde 3.38.5), con objetos ajenos intactos. Documentación de migración explícita para host embebido, DDL separado del runtime, orden de despliegue, permisos que esperan a que todos los procesos estén actualizados y recuperación desde copia. D-33 conservada.
5. **HTTP y Compose.** Composición del adaptador `llama-server` en el servicio independiente por configuración explícita (endpoint privado, alias y secreto), reutilizando `InferenceSetup` y `LlamaServerAdapter`; el mock conserva su configuración y su comportamiento. Imagen construida desde el wheel del candidato y Compose mínimo con PostgreSQL, configuración de ejemplo y secretos aportados por el operador.
6. **AWS y on-premise.** Guía de operación reproducible a partir de los artefactos entregados: instalación, endpoint privado, readiness, permisos, arranque, drenaje, apagado, recuperación y costos residuales. Reutiliza la plantilla CloudFormation y el instalador on-premise de A09-1. Se verifican los pasos locales posibles y se indica qué falta con hardware y pesos reales.

**Excluye:** cambios de esquema, migraciones, permisos o contratos del núcleo; rutas HTTP nuevas (protección y restauración siguen siendo **solo Python**); la cola, los workers y las entidades de CAWbase (B01); rediseñar el evaluador de A09-2; la campaña GPU de A09-1 y la evaluación formal de A09-2 (ver §4); publicar en registros (PyPI, registros de imágenes, canal privado de B01), tags remotos, cambios de configuración de GitHub y lanzamientos o cambios de infraestructura en AWS (requieren autorización aparte); Terraform; imágenes de producción.

## 2. Perfiles de instalación (B01 y uso independiente)

| Perfil | Extras | Uso | Qué no debe instalar ni importar |
|---|---|---|---|
| Base | — | contratos y núcleo liviano | drivers, FastAPI/Uvicorn, Alembic, librerías de documentos, `cryptography` |
| API/Lambda (B01) | `postgres` | llamadas Python cortas desde la API | HTTP, Alembic, documentos, criptografía |
| Worker (B01) | `postgres,documents,protection` | trabajos A05–A08 y protección | HTTP, Alembic |
| Tarea de despliegue (B01) | `postgres,migrations` | `cawbase-content-engine migrate` con credencial DDL | HTTP, documentos |
| Independiente con SQLite | `sqlite,migrations` (+ `documents,protection` si procesa archivos) | un nodo, un escritor | — |
| Servicio HTTP de referencia | `http,postgres` (o `http,sqlite`) | imagen y Compose | — |

El adaptador `llama-server` forma parte de la base (biblioteca estándar, carga perezosa): no hay extra `inference`.

## 3. Matriz de aceptación AC-A10

Niveles de evidencia: **M** = macOS local; **LX** = Linux local (Docker), no es GitHub Actions; **C** = imagen y Compose locales (Docker); **S** = endpoint de inferencia simulado; **A** = auditoría local (scripts y lectura); **D** = documental; **R** = lectura de un origen remoto público (APIs de GitHub y Hugging Face); **G** = hardware y pesos reales (pendiente, A09); **U** = acta del usuario. GitHub Actions **no** se ejecuta en esta sesión. El resultado de cada criterio va en el informe de A10.

| AC | Garantía | Evidencia esperada |
|---|---|---|
| AC-A10-01 | Versión `0.8.0rc1` desde `_version.py`; coinciden metadatos del wheel y del sdist, `__version__` en runtime y `cawbase-content-engine version`; migración cabeza `0006`, `schema_level` 6 y 29 permisos sin cambios | M, LX |
| AC-A10-02 | Wheel y sdist construidos desde una exportación limpia del commit verificado, en una salida nueva; el wheel contiene las migraciones `0001`–`0006`, `py.typed`, los datos de `documents/data` (incluido `OFL.txt`) y el entry point `cawbase-content-engine`; no contiene tests, `experiments/` ni `deploy/` | M |
| AC-A10-03 | Distribución de despliegue separada, construida desde el mismo commit con un comando documentado y reproducible (dos construcciones dan el mismo SHA-256); contiene scripts, plantillas, manifiesto, ejemplos de configuración, guía, `LICENSE`, `NOTICE` y avisos de terceros; no contiene pesos, ZIP del benchmark, secretos ni datos de cuenta o red | M, A |
| AC-A10-04 | Manifiesto local de la release (versión, commit fuente, nombres, tamaños, SHA-256) generado después del build, fuera de los archivos que hashea, con `SHA256SUMS` verificable con `shasum -a 256 -c` | M |
| AC-A10-05 | `LICENSE` Apache-2.0 y `NOTICE` con el aviso exacto; metadatos SPDX (`License-Expression`) y archivos de licencia en el wheel (`.dist-info/licenses`) y en el sdist; aviso OFL de la fuente conservado | M, A |
| AC-A10-06 | Licencias de las dependencias resueltas por perfil revisadas y registradas, separando empaquetado, instalado por el gestor y descargado por el operador (incluidos runtime CUDA e imágenes base); sin componentes con licencia incompatible empaquetados | A, D |
| AC-A10-07 | Licencias de Qwen3.6-27B (GGUF fijado) y llama.cpp `b12329` comprobadas contra la revisión y el artefacto fijados, con versión, origen y hash; pesos y benchmark sin licencia declarada fuera de Git y de los artefactos | R, A |
| AC-A10-08 | Auditoría de secretos y datos privados del árbol, de los artefactos generados y del historial distribuible, sin imprimir valores ni reescribir el historial; hallazgos registrados | A |
| AC-A10-09 | `CHANGELOG.md`, `CONTRIBUTING.md` y `SECURITY.md`; la vía privada de reporte está verificada o queda identificada como pendiente | D, R |
| AC-A10-10 | README, guías y ejemplos con comandos ejecutables para el candidato; sin referencias operativas a wheels `0.1.0` ni al extra `inference`; resúmenes de estado de README y `CLAUDE.md` alineados (A01–A08 cerradas; A09-1 y A09-2 mergeadas, pendientes de validación real y aceptación) | D, M |
| AC-A10-11 | Recorrido Python desde una instalación limpia fuera del árbol, por la API pública: categorías y tipos, análisis, protección, obtención de archivos y restauración de texto, DOCX y PDF (subconjunto soportado) con fixtures sintéticos y el simulador; SQLite y PostgreSQL | M, LX, S |
| AC-A10-12 | Ejemplo de worker genérico ejecutable desde el wheel instalado (compone almacenamiento, documentos, trabajos e inferencia; procesa trabajos y termina ordenadamente) | M, S |
| AC-A10-13 | Perfiles de §2 en entornos separados desde el wheel y desde el sdist: cada uno instala solo lo suyo, importa y ejecuta su camino; la API/Lambda no instala ni importa HTTP, Alembic, documentos ni criptografía | M, LX |
| AC-A10-14 | Esquema nuevo y actualización con bases descartables en PostgreSQL 15–18 y SQLite ≥ 3.38.5 (3.37.2 rechazado), con objetos ajenos intactos | M, LX |
| AC-A10-15 | Documentación de migración explícita para host embebido, DDL separado del runtime, orden de despliegue, permisos que esperan a todos los runtimes y recuperación desde copia; el servicio independiente sigue migrando antes de escuchar | D, M |
| AC-A10-16 | D-33 desde el wheel: mediana de importación en caliente ≤ 300 ms y entorno base ≤ 40 MiB; importar el núcleo no abre conexiones ni carga HTTP, inferencia ni procesamiento documental | M, LX |
| AC-A10-17 | Servicio HTTP: adaptador `llama_server` por configuración explícita (URL, alias y secreto obligatorios), con `InferenceSetup` y `LlamaServerAdapter`; configuración inválida ⇒ salida 2 antes de escuchar; el secreto no aparece en logs ni errores; el mock y `none` conservan configuración y comportamiento | M, S |
| AC-A10-18 | Servicio HTTP con el adaptador: rutas `/v1/*` autenticadas; `/livez`; `/readyz` del motor independiente de la inferencia; fallos del adaptador según el contrato vigente (`inference_unavailable` 503, `inference_output_invalid` 502, `inference_timeout` 504, credencial rechazada ⇒ `internal_error` 500); la disponibilidad de inferencia se informa como establece A03 (sin ruta HTTP nueva) | M, S |
| AC-A10-19 | Imagen construida desde el wheel del candidato y Compose mínimo con PostgreSQL, configuración de ejemplo y secretos del operador: build, arranque, análisis autenticado con endpoint simulado y parada verificados | C, S |
| AC-A10-20 | Guía de operación AWS y on-premise reproducible desde los artefactos entregados (instalación, endpoint privado, readiness, permisos, arranque, drenaje, apagado, recuperación, costos residuales); pasos locales verificados (plantilla `--check`, ShellCheck, checks del controlador si cambia); lo que requiere hardware o pesos reales queda marcado como pendiente | D, M, LX |
| AC-A10-21 | Checks del repositorio: Ruff, formato, mypy, pytest (SQLite y PostgreSQL con `CCE_REQUIRE_POSTGRES=1`), `-m dist`, enlaces, matriz Linux, piso de SQLite y `audit_artifacts.py` sobre los artefactos finales | M, LX, A |
| AC-A10-22 | Informe de A10 con artefactos preparados, aceptación y publicación como hitos independientes; evidencia local separada de GitHub Actions y de la simulación; pendientes de A09 enumerados | D |
| AC-A10-23 | Aceptación del candidato: cierre de A09 (§4) y confirmación expresa del usuario | **U (pendiente)** |

## 4. Dependencia de A09 (criterios de cierre)

A10 queda **lista para revisión** con el candidato identificado y los resultados de instalación limpia, migraciones, recorrido Python, servicio HTTP y auditoría. Su **aceptación** requiere además el cierre de A09:

- **A09-1:** evidencia real del aprovisionamiento y de la limpieza (verificadas por separado), artefacto y runtime identificados, offload completo a GPU, arranque y carga, readiness, latencia, RAM/VRAM, concurrencia, saturación, drenaje y apagado. AWS: Qwen3.6-27B Q8_0 íntegro en GPU sobre L40S; `g6e.xlarge` como referencia inicial y `g6e.2xlarge` como alternativa ante falta de capacidad confirmada (D-A09-08, D-A09-11). Si solo se valida un tamaño, ese es el validado.
- **A09-2:** corpus inglés con gold; largos separados por idioma; evaluación con DOCX reales; comprobación de qué PDF del benchmark entran en el contrato A05/A08; cobertura explícita ES/EN, largos y texto/DOCX/PDF; los criterios del plan no automatizados (residuos documentales, margen de VRAM). Aprobación previa del corpus, la separación y los umbrales P-A09-08 a P-A09-13; calibración sobre ajuste; configuración congelada; tres repeticiones con Q8_0 real y huellas registradas al inicio, en una ventana de GPU planificada aparte de la campaña de A09-1. Benchmark, gold y salidas crudas fuera del repositorio. Estos pendientes son trabajo de A09-2; A10 no rediseña el evaluador.

**Estado al 2026-12-08:** A09-1 validada en GPU real en `g6e.2xlarge`, con el drenaje y el apagado controlado fuera del alcance (D-A09-13). A09-2 evaluada solo con texto en español, con veredicto `fail`. El usuario cerró A09 con esos límites (D-A09-15); la aceptación de A10 sigue pendiente de su acta. El detalle por criterio está en el [plan de A09](../a09-plan.md#criterios-de-cierre-de-a09-registrados-en-a10-2026-12-02).

Un merge, un smoke test simulado o el 43/50 histórico de Q4_K_M no acreditan la calidad de Q8_0.

## 5. Hitos

| Hito | Significado | Quién |
|---|---|---|
| Preparado | artefactos construidos y verificados localmente, con manifiesto | agente (esta sesión) |
| Listo para revisión | preparado + informe con instalación limpia, migraciones, recorrido Python, HTTP y auditoría | agente |
| Aceptado | cierre de A09 + revisión de la evidencia de A10 + acta del usuario | usuario |
| Publicado | subida a un canal (privado para B01, D-A10-03; público cuando se acuerde) | usuario, con autorización aparte |

B01 comienza después de aceptar el candidato y consume el artefacto aceptado, fijado por versión y SHA-256.
