# A10 — Registro de decisiones

> **Estado: revisión 4 — A10 implementada; candidata `0.8.0rc1` preparada, no aceptada ni publicada.** Decisiones aprobadas por el usuario en el encargo del 2026-12-02 (D-A10-01 a 05) y después de la entrega (D-A10-06); elecciones técnicas E-A10-01 a 09 (no son decisiones de producto) y cuestiones Q-A10-01 a 07 (Q-A10-06 cerrada por D-A10-06).
>
> - **Documentos.** Alcance y matriz: [especificación de A10](../features/A10-distribucion-y-despliegue-independiente.md); evidencia: [informe de A10](../a10-implementation-report.md); operación: [guía del operador](../operator-guide.md).

Categorías (no mezclarlas): **decisiones aprobadas** (§2, solo las cambia el usuario) · **elecciones técnicas derivadas** (§3, no son decisiones de producto) · **cuestiones abiertas y pendientes** (§4).

## 0. Historial de revisiones

| Rev. | Contenido |
|---|---|
| 1 | Especificación de A10 en `feature/a10-independent-release` desde `main` en `2c531fd` (merge del PR #15, que incluye la corrección de `score` `dc7842e`; `git fetch origin` sin cambios posteriores). D-A10-01 a 05 registran lo que el usuario fijó en el encargo. |
| 2 | Implementación en la misma sesión: §3 (E-A10-01 a 08) y §4 (Q-A10-01 a 07). |
| 3 | D-A10-06 (decisión del usuario sobre el hallazgo de Q-A10-06): el historial publicado se deja como está. Solo documentación; la candidata `0.8.0rc1` (construida desde `ada41ca`) no cambia. |
| 4 | Revisión para open source (2026-12-07): E-A10-09 y estado de Q-A10-04. Sin decisiones nuevas. |

## 1. Base

- `main` = `origin/main` = `2c531fd` verificado con `git fetch origin` el 2026-12-02. Rama `feature/a10-independent-release` creada desde ese commit.
- Punto de partida del paquete: `0.7.0`, migración `0006`, `schema_level` 6, 29 permisos. Los `0.7.0` de `dist/` son históricos (anteriores al adaptador `llama-server`) y no se reutilizan.
- Estado de las features según el encargo: A01–A08 cerradas por decisión del usuario, con sus alcances documentados; A09-1 y A09-2 mergeadas, pendientes de validación real y de aceptación.

## 2. Decisiones aprobadas (encargo del usuario, 2026-12-02)

| ID | Decisión |
|---|---|
| D-A10-01 | **Versión candidata `0.8.0rc1`**; `0.8.0` queda reservada para después de cumplir los criterios de A09 y A10. Se usa la fuente de versión existente (`_version.py`). A10 no requiere cambios de esquema, permisos ni contratos del núcleo. Si cambia un candidato ya identificado para revisión, se le asigna el siguiente RC (`0.8.0rc2`, …) y se construyen artefactos nuevos. |
| D-A10-02 | **Licencia Apache-2.0** para el código propio. Titular exacto: `Rodrigo Herrera Fernandez`; aviso: `Copyright 2026 Rodrigo Herrera Fernandez`. Se conservan las licencias y avisos respectivos de la fuente, las herramientas, los pesos y los demás componentes de terceros. Resuelve la cuestión de licencia pendiente desde A01 (Q-01). |
| D-A10-03 | **Canal de B01:** wheel por un canal **privado** de artefactos, fijado por versión y SHA-256. A10 deja el wheel instalable por archivo y documenta cómo verificar el hash. El proveedor del canal y la publicación se resuelven después; B01 consume el artefacto aceptado. |
| D-A10-04 | **Modo HTTP opcional** existente entregado como **referencia**, con imagen y Compose mínimo. Para AWS se reutiliza CloudFormation y para on-premise el instalador existente. Protección y restauración se exponen por **Python** según el contrato acordado. La cola, los workers y las entidades de CAWbase quedan para B01. |
| D-A10-05 | **Despliegue de inferencia de referencia:** AWS con Qwen3.6-27B Q8_0 íntegro en GPU sobre L40S, `g6e.xlarge` como referencia inicial y `g6e.2xlarge` como alternativa ante falta de capacidad confirmada, con limpieza previa y cuota, tiempo y presupuesto suficientes (aplica D-A09-08 y D-A09-11); si solo se valida un tamaño, se identifica ese tamaño como el validado. On-premise con Q4_K_M, operable sin AWS. La campaña corre desde la Mac del operador con su perfil AWS; ni el perfil ni datos de cuenta o red se graban en el repositorio. |
| D-A10-06 | **Historial publicado sin reescribir** (decisión del usuario del 2026-12-02, tras la entrega, sobre el hallazgo de Q-A10-06). El id de VPC, el de subred y el nombre del perfil AWS local que quedaron en commits ya publicados se conservan: no se reescribe el historial ni se fuerzan pushes. La regla sigue vigente para lo nuevo: ni el perfil ni datos de cuenta o red entran en el árbol, en commits nuevos ni en los artefactos (D-A10-05, E-A10-07). |

## 3. Elecciones técnicas derivadas

| ID | Elección |
|---|---|
| E-A10-01 | **Configuración `llama_server` del servicio.** Variables `CAWBASE_CONTENT_ENGINE_INFERENCE_LLAMA_URL`, `…_MODEL_ALIAS`, `…_API_KEY` (o `…_API_KEY_FILE`, exclusivas), obligatorias; `…_MODEL_VERSION`, `…_CONTEXT_TOKENS`, `…_MAX_OUTPUT_TOKENS`, `…_MAX_CONCURRENCY` opcionales. Validación sin E/S con `LlamaServerConfig` antes de migrar (salida 2). Timeout por defecto 180 s con este adaptador (P-A09-13), 30 s con los demás (sin cambios). Ajustes `LLAMA_*` con otro adaptador ⇒ rechazo. El log de arranque registra solo el tipo de adaptador. |
| E-A10-02 | **SPDX `Apache-2.0 AND OFL-1.1`** en `License-Expression` (PEP 639; hatchling ≥ 1.27): la wheel redistribuye el subconjunto de Noto Sans Condensed bajo OFL-1.1. `license-files`: `LICENSE`, `NOTICE`, `documents/data/OFL.txt`. |
| E-A10-03 | **Salida de la entrega** `dist/release/<versión>/{artifacts/, release-manifest.json, SHA256SUMS}`, construida por `scripts/build_release.py` desde `git archive` del commit (nunca el árbol), con `SOURCE_DATE_EPOCH` del commit; se niega a sobrescribir una salida existente. Los `0.7.0` de `dist/` no se tocan. |
| E-A10-04 | **Paquete de despliegue** `cawbase-content-engine-deploy-<versión>.tar.gz` determinista (miembros ordenados, dueño 0, modos 0644/0755, fecha del commit, gzip sin marca de tiempo), con `BUNDLE-FILES.sha256` interno. Incluye `deploy/inference/` (sin `controller/tests/` ni `eval/`), `deploy/service/`, `examples/worker_host.py`, la guía del operador y los documentos de operación, licencias y avisos. |
| E-A10-05 | **Imagen de referencia** sobre `python:3.13-slim-bookworm`, usuario uid/gid 10001, wheel verificada con `sha256sum -c` (`WHEEL_SHA256` obligatorio), `EXTRAS` por argumento (por defecto `http,postgres`). **Compose** con `postgres:17-alpine`, secretos por archivo (`…_FILE`), puerto solo en loopback y `stop_grace_period` 30 s. |
| E-A10-06 | **Recorrido y fixtures** en `scripts/`: los fixtures del mock se derivan con los extractores internos del motor (`documents.docx.extract`, `documents.pdf_extract.extract`) solo para producir la salida simulada esperada; el flujo usa únicamente la API pública. |
| E-A10-07 | **Auditoría de secretos** por patrones (claves `cce1`, bloques de clave privada, credenciales AWS, tokens de GitHub/Slack/HF, ARN con cuenta, ids de VPC/subred/instancia, perfil AWS local, correo del titular, URLs de conexión con contraseña) sobre el árbol, los artefactos y las líneas añadidas del historial; solo se informan conteos y ubicaciones, nunca valores. |
| E-A10-08 | **Inventario de licencias** por perfil con `scripts/license_inventory.py` (entornos descartables; metadatos y bibliotecas nativas incluidas en las wheels de terceros). |
| E-A10-09 | **Metadatos para PyPI** (2026-12-07). `core-metadata-version = "2.4"` en la wheel y el sdist, y descripción generada desde `README.md` con `hatch-fancy-pypi-readme` (MIT, solo dependencia de build): los enlaces relativos y las anclas pasan a URL absolutas de GitHub (`main`). El README del repositorio conserva los relativos. |

## 4. Cuestiones abiertas y pendientes

| ID | Cuestión | Estado |
|---|---|---|
| Q-A10-01 | **Canal privado de vulnerabilidades.** El informe privado de GitHub está **deshabilitado** en el repositorio (API de GitHub, 2026-12-02). Habilitarlo es un cambio de configuración de GitHub que requiere al usuario. `SECURITY.md` lo declara pendiente. | abierta (usuario) |
| Q-A10-02 | **Regla S10b de A07/A08.** La protección DOCX/PDF acepta solo análisis con procedencia `mock`; con `llama-server` falla con `analysis_provenance_unsupported`. `0.8.0rc1` la conserva; habilitarla es decisión del usuario dentro de A09-2 o de una feature posterior. | abierta (usuario, A09-2) |
| Q-A10-03 | **Proveedor del canal privado de artefactos de B01** (D-A10-03). | abierta (usuario) |
| Q-A10-04 | **Publicación pública** y nombre en PyPI. El 2026-12-07 el nombre no existía en PyPI (404); no está reservado. | abierta (usuario) |
| Q-A10-05 | **Registro de imágenes**: la imagen de referencia se construye localmente; ninguna publicación autorizada. | abierta (usuario) |
| Q-A10-06 | **Datos privados en el historial publicado.** La auditoría encontró en `main` un id de VPC y uno de subred de la cuenta del usuario (commit `503c97c`, ya retirados del árbol) y el nombre del perfil AWS local en cuatro commits de documentación (2026-11-20/24). No son credenciales; los artefactos de la entrega no los contienen. Reescribir el historial requiere la decisión del usuario; no se hizo. | **cerrada** por D-A10-06 (historial sin reescribir) |
| Q-A10-07 | **CLI `worker`** no compone `ProtectionSetup`: los trabajos de protección DOCX/PDF necesitan un host Python (p. ej. `examples/worker_host.py`). Documentado; cambiar el CLI queda fuera de A10. | registrada |
