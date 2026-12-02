# cawbase-content-engine

> ## Estado: A01–A08 cerradas por decisión del usuario, con sus alcances documentados · **A09-1 y A09-2 mergeadas, pendientes de validación con GPU real y de aceptación** · **A10: candidata `0.8.0rc1` preparada y lista para revisión (no aceptada ni publicada)**
>
> | Feature | Estado |
> |---|---|
> | **A01** — base del producto (`0.1.0`) | Implementada, **cerrada y aceptada por el usuario**. Commit aceptado: `1b5ffab`. GitHub Actions aprobado en `main` y `feature/a01-product-foundation`, según confirmación explícita del usuario |
> | **A02** — perfiles, categorías y tipos sensibles (`0.2.0`) | Implementada, **cerrada y aceptada por el usuario**. Commit aceptado: `f4ad3e7`. GitHub Actions pasó sobre ese commit, según confirmación explícita del usuario. El merge `e149146` (PR #1) en `main` es posterior y no es el commit aceptado. Evidencia histórica y límites en el [informe de A02](docs/a02-implementation-report.md) |
> | **A04** — viabilidad y contrato de documentos | **Documentada y experimentada** (mergeada en `main` mediante el merge `58001e0` del PR #3 (verificado en el historial; el merge es posterior y distinto de los commits de código experimental `b7608e7`, del informe `0342cb4` y del cierre `ec4d951`)): contrato, matrices, experimentos EXP-01 a 10 y controles CN-01 a 07 ejecutados en macOS y Linux local (Docker) sobre documentos **sintéticos**, con el [informe de viabilidad](docs/a04-feasibility-report.md). Viabilidad demostrada **solo en el subconjunto probado y con restricciones**; **cerrada y aceptada por el usuario** como investigación acotada (evidencia sobre `b7608e7`, informe `0342cb4`); Los experimentos no se ejecutaron en GitHub Actions (histórico); el estado de cualquier ejecución de Actions sobre el merge no se verificó con la evidencia disponible y no se infiere del merge; **ningún soporte PDF/DOCX en `0.3.0`**. Condición para A08 (D-A04-04): comprobación representativa con PDF de herramientas habituales antes de implementar su pipeline |
> | **A03** — contrato de inferencia y análisis con mock (`0.3.0`) | Implementada, **cerrada y aceptada por el usuario**, según su declaración explícita: commit de implementación y regresiones `20d9211`; `e3ca6da` contiene la documentación y evidencia posterior; mergeada en `main` (merge `ae19ef3`, PR #2). Probada en macOS y en Linux local (Docker) según el [informe de A03](docs/a03-implementation-report.md); resultado de GitHub Actions no verificado con la evidencia disponible. Solo ingeniería del contrato con un mock: **no** acredita calidad de inferencia (A09) |
> | **A05** — trabajos, archivos y ciclo de vida (`0.4.0`) | **Implementada y aceptada por el usuario (con 22 criterios parciales), mergeada en `main` (merge `f21baaf`, PR #4)** (rama `feature/a05-jobs-files-lifecycle`). Probada en macOS y en Linux local (Docker) según el [informe de A05](docs/a05-implementation-report.md), que describe el estado previo al merge (no se ejecutó Actions durante la entrega local; la primera ejecución de Actions del check de distribución falló por el tiempo de importación y pasó al reejecutarla con el límite original de D-33, según informó el usuario; no verificado por el agente). Solo ingeniería: **no** acredita calidad de detección (A09) ni protección (A06–A08); soporte documental limitado a la matriz conservadora del contrato |
> | **A06** — protección y restauración de texto (`0.5.0`) | Implementada y **cerrada por decisión del usuario** (merge `5bcf4b6`, PR #5). API **solo Python** (sin HTTP ni cola), migración `0004`, extra `protection`. Probada en macOS y en Linux local (Docker) según el [informe de A06](docs/a06-implementation-report.md); **no** ejecutada en GitHub Actions. Solo ingeniería: **no** acredita calidad de detección (A09) |
> | **A07** — protección y restauración DOCX (`0.6.0`) | Implementada y **cerrada por decisión del usuario** (merge `c6590ec`, PR #6). Contrato: [protección y restauración DOCX](docs/docx-protection.md); alcance y matriz: [especificación de A07](docs/features/A07-proteccion-y-restauracion-docx.md); decisiones: [A07-decisions](docs/decisions/A07-decisions.md); evidencia: [informe de A07](docs/a07-implementation-report.md). Probada en macOS y en Linux local (Docker); no ejecutada en GitHub Actions |
> | **A08** — protección y restauración PDF (`0.7.0`) | **Implementada en `0.7.0` (migración `0006`, `schema_level` 6, permisos 29); cerrada por el usuario y mergeada en `55fc607` (PR #7).** La etapa 3 fue autorizada por el usuario con un alcance PDF acotado: texto digital, selecciones de una línea, TB/`Z1`/`Z2`/RZ, `/ActualText` acotado y criterio visual. Contrato: [protección y restauración PDF](docs/pdf-protection.md); evidencia: [informe de A08](docs/a08-implementation-report.md); [decisiones](docs/decisions/A08-decisions.md). Las etapas 2 (0/20) y 2B (2/10) se conservan como evidencia histórica. Probada en macOS y en Linux local (Docker); no ejecutada en GitHub Actions. Hallazgos del mock: **no** acredita calidad de detección (A09) |
> | **A09-1** — despliegue de inferencia y operación | **Implementada en `deploy/inference/` (fuera del paquete, que sigue en `0.7.0`); validación en GPU real y aceptación pendientes.** Qwen3.6-27B + llama.cpp `b12329` fijados por SHA-256 (AWS: `g6e.xlarge` con Q8_0, D-A09-08, y `g6e.2xlarge` como alternativa de capacidad de la validación, D-A09-11; on-premise: Q4_K_M); plantilla AWS (endpoint privado, pesos en EBS), instalación on-premise, controlador externo con autoarranque, readiness real, despacho coordinado, autoapagado a los 60 min y comandos `start`/`stop`/`status`. Simulación probada en macOS y Linux local; **sin GPU real** todavía; la validación AWS se ejecuta con un comando local, con la identidad AWS del operador ([validación AWS](docs/a09-1-aws-validation-automation.md), probada con AWS simulado; sin acceso de GitHub a AWS). Contrato: [despliegue de inferencia](docs/inference-deployment.md); evidencia: [informe de A09-1](docs/a09-1-implementation-report.md) |
> | **A09-2** — adaptador de inferencia real y evaluación | **Implementada en el paquete (`0.7.0`, sin cambio de versión, esquema, permisos ni dependencias); evaluación formal contra Qwen3.6-27B Q8_0 pendiente de una GPU operativa; aceptación pendiente.** `LlamaServerAdapter` para el endpoint `llama-server` de A09-1, compuesto por el host con `InferenceSetup` (URL, alias y clave del host): prompt `cce-prompt-1` y esquema estricto versionados, documento como dato no confiable, presupuesto de tokens, segmentación y reconciliación con offsets exactos, errores tipados, timeout y cancelación; sin AWS ni fallback. Probada con un endpoint **simulado** (macOS; SQLite y PostgreSQL); no ejecutada en Linux local ni en GitHub Actions. Contrato: [adaptador de inferencia](docs/inference-adapter.md); evaluación: [plan](docs/a09-2-evaluation-plan.md); evidencia: [informe de A09-2](docs/a09-2-implementation-report.md). **No** acredita calidad del modelo |
> | **A10** — distribución y despliegue independiente (`0.8.0rc1`) | **Implementada; candidata preparada y lista para revisión; no aceptada ni publicada.** Licencia Apache-2.0; wheel, sdist y paquete de despliegue construidos desde un `git archive` del commit, con manifiesto y `SHA256SUMS`; servicio HTTP con `llama_server`; imagen y Compose de referencia; worker de ejemplo; recorrido de la API (texto, DOCX, PDF) con el mock. Sin cambios de esquema (`0006`) ni permisos (29). Verificada en macOS, Linux local (Docker) y Compose local con endpoint **simulado**; no ejecutada en GitHub Actions. La aceptación requiere el cierre de A09 y el acta del usuario. Especificación: [A10](docs/features/A10-distribucion-y-despliegue-independiente.md); evidencia: [informe de A10](docs/a10-implementation-report.md); operación: [guía del operador](docs/operator-guide.md) |
>
> El paquete **no está publicado** (no se afirma disponibilidad del nombre en PyPI). Licencia: **Apache-2.0** ([LICENSE](LICENSE), [NOTICE](NOTICE), [avisos de terceros](THIRD_PARTY_NOTICES.md)). Fuera de lo implementado: calidad de detección medida con el modelo real (A09), rutas HTTP y cola para protección/restauración, e integración con CAWbase (B01).

Motor independiente de clasificación, detección y transformación de contenido, preparado para distribuirse como paquete Python y, más adelante, abrirse como código abierto. CAWbase será un consumidor del paquete; el motor no depende de CAWbase.

- Distribución: `cawbase-content-engine` · Import Python: `cawbase_content_engine` · Python 3.13 · PostgreSQL y SQLite.
- API pública asíncrona; núcleo liviano con extras opcionales; adaptador HTTP opcional con API keys.

## A01 — Base del producto e instalación independiente (cerrada)

La primera feature define la base instalable: empaquetado, configuración e inicialización explícitas, persistencia y migraciones propias, contexto autorizado y aislamiento por alcance, adaptador HTTP con API keys, diagnóstico y readiness, errores, observabilidad y límites. Excluye clasificación, inferencia, documentos y todo lo propio de CAWbase.

Estado de A01: **implementada, cerrada y aceptada** (commit `1b5ffab`).

## A02 — Perfiles, categorías y tipos sensibles (cerrada y aceptada)

> **Implementada en `0.2.0`; cerrada y aceptada (commit `f4ad3e7`).** Sin inferencia, sin clasificación efectiva y sin mock: solo configura, versiona y resuelve la configuración de análisis. Ejemplo ejecutable: `uv run python examples/profiles_host.py`.

Contrato: perfiles que pertenecen a un scope, con categorías y tipos sensibles propios; configuración editable separada de **versiones publicadas inmutables**; perfil predeterminado opcional por scope; catálogo inicial versionado de tipos sensibles copiado al crear el perfil; configuración de ranking/resolución; permisos `profiles:read|write` (2 nuevos sobre los 8 de A01). Entrada: [especificación de A02](docs/features/A02-perfiles-categorias-y-tipos-sensibles.md).

## A03 — Contrato de inferencia y análisis con mock (cerrada y aceptada)

> **Implementada en `0.3.0`; cerrada y aceptada.** Una operación de análisis de texto (`ScopedOperations.analyze_text` y `POST /v1/scopes/{scope_id}/analyze-text`, mismo núcleo, resultado en la misma llamada, sin persistencia ni trabajos) sobre versiones publicadas de A02, con el permiso nuevo `analysis:execute`, una interfaz de adaptador de inferencia, validación estricta de su salida y un **mock determinista** sobre fixtures sintéticos. No elige modelo, no incluye inferencia real y **no acredita calidad de detección** (A09). Ejemplo ejecutable: `uv run python examples/analysis_host.py`. Contrato: [inferencia y análisis](docs/inference-and-analysis.md); entrada: [especificación de A03](docs/features/A03-contrato-de-inferencia-y-analisis-con-mock.md).

## A04 — Viabilidad y contrato de documentos (cerrada y aceptada como investigación acotada)

> **Documentada y experimentada (documentos sintéticos; sin soporte en el motor).** Define seis capas (inventario, extracción, mapeo, cobertura de extracción, cobertura de inferencia, transformación/verificación), matrices de soporte y rechazo de DOCX y PDF, bibliotecas candidatas y licencias (D-A04-01), y una batería de experimentos con fixtures sintéticos y controles negativos. Los experimentos (`experiments/a04/`, entorno independiente, fuera de la wheel y del sdist) comprueban la viabilidad dentro del subconjunto probado; no hay código en `src`, dependencias del paquete, API ni soporte documental. Contrato: [procesamiento de documentos](docs/document-processing.md); entrada: [especificación de A04](docs/features/A04-viabilidad-y-contrato-de-documentos.md).

## A05 — Trabajos, archivos y ciclo de vida (implementada en `0.4.0`; aceptado y mergeado)

> **Implementada, aceptada por el usuario (22 criterios parciales) y mergeada en `main` (merge `f21baaf`, PR #4).** Archivos administrados y referencias externas, trabajos durables (`document_analysis`, `text_analysis`) con lease y *fencing* sobre la base del motor, validación y extracción aisladas del subconjunto A04, resultados por unidad con A03, idempotencia, cuotas, retención aprobada (D-A05-01) y limpieza explícita. Contrato: [trabajos, archivos y ciclo de vida](docs/jobs-files-and-lifecycle.md); entrada: [especificación de A05](docs/features/A05-trabajos-archivos-y-ciclo-de-vida.md); evidencia: [informe de A05](docs/a05-implementation-report.md). Extra nuevo: `documents` (`lxml`, `pikepdf`).

## A06 — Protección y restauración de texto (implementada en `0.5.0`; cerrada por decisión del usuario)

API **Python** (sin HTTP ni cola) para proteger texto —redacción irreversible o seudonimización reversible con marcadores `[[CCE1:…]]`— y restaurarlo con un permiso distinto: contextos persistentes `conversation`/`job` de vigencia fija (7 días por defecto), correspondencias cifradas (AES-256-GCM) con claves versionadas que suministra el host, política estricta ante detecciones inconclusas, marcadores no autorizados y datos sensibles nuevos. El análisis se vincula **al texto exacto** (análisis inline o resultado de A05). Requiere el extra `protection` (`cryptography`), que **no** se importa con el paquete. Migración `0004`; 4 permisos nuevos (21 en total); restricción de despliegue: no emitir claves con ellos hasta actualizar todos los runtimes.

```bash
uv run --extra protection python examples/protection_host.py   # protege, restaura una respuesta y borra el contexto (SQLite)
```

Contrato: [protección y restauración de texto](docs/text-protection.md); alcance y matriz: [especificación de A06](docs/features/A06-proteccion-y-restauracion-de-texto.md); decisiones: [A06-decisions](docs/decisions/A06-decisions.md); evidencia y límites: [informe de A06](docs/a06-implementation-report.md). La detección de la que dependen es la de A03 (mock en las pruebas): **la calidad de detección es de A09**.

## A07–A09

A07 (DOCX, `0.6.0`) y A08 (PDF, `0.7.0`) están implementadas y cerradas por decisión del usuario, con sus alcances documentados. A09-1 (despliegue de inferencia en `deploy/inference/`) y A09-2 (adaptador `llama-server` en el paquete) están mergeadas y **pendientes de la validación con GPU real y de la aceptación**: un smoke simulado o el 43/50 histórico de Q4_K_M no acreditan Q8_0. Ver la tabla de estado y el [plan de A09](docs/a09-plan.md).

## A10 — Distribución y despliegue independiente (candidata `0.8.0rc1`)

> **Preparada y lista para revisión; no aceptada ni publicada.** Se instala desde los artefactos de una entrega verificada por SHA-256 (canal privado para B01, D-A10-03).

```bash
cd RELEASE_DIR && shasum -a 256 -c SHA256SUMS
pip install "cawbase-content-engine[postgres] @ file://$PWD/artifacts/cawbase_content_engine-0.8.0rc1-py3-none-any.whl"                         # API/Lambda
pip install "cawbase-content-engine[postgres,documents,protection] @ file://$PWD/artifacts/cawbase_content_engine-0.8.0rc1-py3-none-any.whl"   # worker
pip install "cawbase-content-engine[postgres,migrations] @ file://$PWD/artifacts/cawbase_content_engine-0.8.0rc1-py3-none-any.whl"             # tarea que migra
```

Construir una entrega desde el repositorio: `uv run python scripts/build_release.py` (salida en `dist/release/<versión>/`). Servicio HTTP de referencia (imagen y Compose): [`deploy/service/README.md`](deploy/service/README.md). Worker genérico: [`examples/worker_host.py`](examples/worker_host.py). Operación completa (AWS y on-premise): [guía del operador](docs/operator-guide.md). Seguridad: [SECURITY.md](SECURITY.md); contribuir: [CONTRIBUTING.md](CONTRIBUTING.md); cambios: [CHANGELOG.md](CHANGELOG.md).

## Probar rápidamente

```bash
uv sync --group dev
uv run python examples/analysis_host.py        # A03: análisis de texto con el mock determinista (SQLite)
uv run --extra protection python examples/protection_host.py  # A06: protege un texto, restaura una respuesta y borra el contexto (SQLite)
uv run python examples/profiles_host.py        # A02: perfil, categorías, publicación, predeterminado y resolución (SQLite)
uv run python examples/python_host.py          # host Python: migra, crea alcances, aislamiento, transacción del host (SQLite)
bash examples/standalone_service.sh            # servicio HTTP real: migra, bootstrap, escucha (SQLite)
uv run pytest -q                               # SQLite; con CCE_TEST_POSTGRES_URL también PostgreSQL (ver docs/development.md)
bash scripts/linux_docker_validate.sh /tmp/ev  # validación en Linux (Docker): Python 3.13 + PostgreSQL 15-18
uv run python scripts/make_walkthrough_fixtures.py /tmp/fx && uv run python scripts/release_walkthrough.py /tmp/walk.db /tmp/fx /tmp/work   # A10: recorrido completo de la API (mock)
```

## Documentación

| Documento | Contenido |
|---|---|
| [Especificación de A01](docs/features/A01-base-del-producto-instalacion-independiente.md) | Alcance, matriz de aceptación y evidencia requerida |
| [Arquitectura](docs/architecture.md) | Componentes, dependencias, estructura propuesta |
| [API pública](docs/public-api.md) | API Python, transacciones, idempotencia, errores, contrato HTTP |
| [Persistencia y migraciones](docs/persistence-and-migrations.md) | Modelo, namespaces, migraciones, PostgreSQL vs. SQLite |
| [Seguridad y aislamiento](docs/security-and-isolation.md) | Alcances, permisos, API keys, bootstrap, retención |
| [Instalación y operación](docs/installation-and-operations.md) | Extras, configuración, readiness, observabilidad, límites |
| [Desarrollo](docs/development.md) | Proceso, entorno y verificaciones planificadas |
| [Decisiones de A01](docs/decisions/A01-decisions.md) | Decisiones aprobadas, propuestas pendientes y diferencias con el playbook |
| [Informe de implementación](docs/a01-implementation-report.md) | Qué se implementó, checks ejecutados, matriz AC trazable, mediciones y límites |
| [Especificación de A02](docs/features/A02-perfiles-categorias-y-tipos-sensibles.md) | Alcance, decisiones y matriz de aceptación de A02 |
| [Perfiles y catálogo](docs/profiles-and-catalog.md) | Modelo, estados, revisiones, versiones, ranking/resolución y catálogo inicial |
| [Decisiones de A02](docs/decisions/A02-decisions.md) | Decisiones aprobadas, elecciones técnicas derivadas, diferencias con el playbook y backlog |
| [Informe de implementación de A02](docs/a02-implementation-report.md) | Qué se implementó, correspondencia con la matriz, comandos y resultados reales, límites y restricción de despliegue de permisos |
| [Especificación de A03](docs/features/A03-contrato-de-inferencia-y-analisis-con-mock.md) | Alcance, decisiones y matriz de aceptación de A03 (solo especificada) |
| [Inferencia y análisis](docs/inference-and-analysis.md) | Contrato completo de A03: fronteras, entrada, adaptador, validación, resultado, mock, errores y HTTP |
| [Decisiones de A03](docs/decisions/A03-decisions.md) | Decisiones aprobadas, elecciones técnicas derivadas, diferencias con el playbook y backlog |
| [Informe de implementación de A03](docs/a03-implementation-report.md) | Qué se implementó, matriz AC-A03 trazable a pruebas, comandos y resultados reales por ambiente, límites |
| [Especificación de A04](docs/features/A04-viabilidad-y-contrato-de-documentos.md) | Alcance, experimentos EXP-01 a 10, controles negativos y matriz de aceptación de A04 (con resultados observados) |
| [Procesamiento de documentos](docs/document-processing.md) | Contrato conceptual de A04: capas, identidad, mapeo, cobertura, matrices DOCX/PDF, bibliotecas y licencias (no implementado) |
| [Informe de viabilidad de A04](docs/a04-feasibility-report.md) | Resultados de los experimentos por ambiente, hashes, renders, conclusiones DOCX/PDF × eliminación/sustitución/restitución y consecuencias para A05/A07/A08 |
| [Decisiones de A04](docs/decisions/A04-decisions.md) | D-A04-01 a 03 aprobadas, elecciones técnicas, diferencias con el playbook y backlog |
| [Especificación de A05](docs/features/A05-trabajos-archivos-y-ciclo-de-vida.md) | Alcance y matriz de aceptación AC-A05 (implementada en `0.4.0`) |
| [Trabajos, archivos y ciclo de vida](docs/jobs-files-and-lifecycle.md) | Contrato de A05: storage, consistencia, estados, lease, reintentos, idempotencia, aislamiento, extracción, límites, retención, API, permisos y persistencia (implementado) |
| [Informe de implementación de A05](docs/a05-implementation-report.md) | Qué se implementó, trazabilidad AC-A05 → pruebas, comandos y resultados por ambiente, criterios sin evidencia y límites |
| [Decisiones de A05](docs/decisions/A05-decisions.md) | D-A05-01 y 02 aprobadas, elecciones técnicas, diferencias con el playbook y backlog |
| [Especificación de A06](docs/features/A06-proteccion-y-restauracion-de-texto.md) | Alcance y matriz de aceptación AC-A06 (implementada en `0.5.0`) |
| [Protección y restauración de texto](docs/text-protection.md) | Contrato de A06 (implementado): contextos, marcadores, restauración, cifrado y claves, persistencia, concurrencia, permisos y límites |
| [Informe de implementación de A06](docs/a06-implementation-report.md) | Qué se implementó, trazabilidad AC-A06 → pruebas → ambiente → resultado, comandos, mediciones D-33, limitaciones y estado de Git |
| [Decisiones de A06](docs/decisions/A06-decisions.md) | D-A06-01 a 04 (1A–4A) y propuestas P-A06-01 a 06 aprobadas, elecciones técnicas, diferencias con el playbook y backlog |
| [Especificación de A07](docs/features/A07-proteccion-y-restauracion-docx.md) | Alcance y matriz de aceptación AC-A07 (implementada en `0.6.0`) |
| [Protección y restauración DOCX](docs/docx-protection.md) | Contrato de A07 (implementado): fuente de hallazgos, matriz de transformación, limpieza, verificación, restauración del derivado exacto, permisos, bloqueos y persistencia |
| [Decisiones de A07](docs/decisions/A07-decisions.md) | D-A07-01 a 05 y P-A07-01 a 07 aprobadas, elecciones técnicas, backlog y tensiones |
| [Informe de implementación de A07](docs/a07-implementation-report.md) | Qué se implementó, trazabilidad AC-A07 → pruebas → ambiente → resultado, renders de LibreOffice, mediciones D-33, limitaciones y estado de Git |
| [Plan de A09](docs/a09-plan.md) | A09-1 despliegue y operación; A09-2 integración real y evaluación |
| [Especificación de A09-1](docs/features/A09-1-despliegue-de-inferencia-y-operacion.md) | Alcance y matriz AC-A09-1 con niveles de evidencia |
| [Despliegue de inferencia y operación](docs/inference-deployment.md) | Contrato de A09-1: servicio, readiness, límites, controlador, comandos, AWS, on-premise, permisos y costos |
| [Decisiones de A09](docs/decisions/A09-decisions.md) | Requisitos del usuario D-A09-01 a 09, elecciones técnicas, propuestas y bloqueos |
| [Validación AWS de A09-1](docs/a09-1-aws-validation-automation.md) | Comando local (`plan`, `setup`, `run`, `cleanup`) con la identidad del operador: solicitud fuera del checkout, stack base, limpieza y watchdog, evidencia (probado con AWS simulado); historial de la automatización por GitHub retirada |
| [Informe de implementación de A09-1](docs/a09-1-implementation-report.md) | Evidencia por nivel (simulación, artefactos reales, GPU), trazabilidad y receta de la validación pendiente |
| [Especificación de A08](docs/features/A08-proteccion-y-restauracion-pdf.md) | Alcance, etapas y matriz AC-A08 (implementada en `0.7.0`) |
| [Protección y restauración PDF](docs/pdf-protection.md) | Contrato de A08 (implementado): extractor v2, matriz PDF exacta, zonas TB/`Z1`/`Z2`, transformación, verificador independiente, restauración del derivado exacto, permisos y persistencia |
| [Informe de implementación de A08](docs/a08-implementation-report.md) | Qué se implementó, trazabilidad AC-A08 → pruebas → ambiente, renders con PDFium y Poppler, limitaciones y estado de Git |
| [Protocolo y corpus de D-A04-04](docs/a08-pdf-corpus-protocol.md) | Corpus de 20 PDF nativos de cinco familias, controles, oráculo, zonas, máscaras, verificaciones y criterio de avance, fijados antes de medir |
| [Informe D-A04-04 de A08](docs/a08-feasibility-report.md) | Medición del corpus PDF nativo y de los controles, causas, hipótesis y opciones |
| [Decisiones de A08](docs/decisions/A08-decisions.md) | D-A08-01 a 06 aprobadas, elecciones técnicas, propuestas pendientes y cuestiones materiales |
| [Especificación de A09-2](docs/features/A09-2-adaptador-de-inferencia-y-evaluacion.md) | Alcance y matriz AC-A09-2 |
| [Adaptador de inferencia](docs/inference-adapter.md) | Contrato del adaptador `llama-server` |
| [Plan de evaluación de A09-2](docs/a09-2-evaluation-plan.md) | Corpus, métricas, umbrales propuestos y procedimiento |
| [Informe de implementación de A09-2](docs/a09-2-implementation-report.md) | Evidencia simulada y pendientes de la evaluación formal |
| [Especificación de A10](docs/features/A10-distribucion-y-despliegue-independiente.md) | Alcance, perfiles, matriz AC-A10, dependencia de A09 e hitos |
| [Decisiones de A10](docs/decisions/A10-decisions.md) | D-A10-01 a 05, elecciones técnicas y cuestiones abiertas |
| [Informe de implementación de A10](docs/a10-implementation-report.md) | Candidata, artefactos, evidencia por criterio y ambiente, auditoría y pendientes |
| [Guía del operador](docs/operator-guide.md) | Artefactos, perfiles, migraciones, worker, HTTP, AWS y on-premise |
| [Reglas para agentes](CLAUDE.md) | Instrucciones de trabajo del repositorio |

`docs/STAGE_3_PLAYBOOK.md` puede existir en el árbol de trabajo como **copia local de referencia** del playbook (revisión 6, 11 de noviembre de 2026), pero está en `.gitignore`: **no forma parte del repositorio**, un checkout limpio no la contiene y nada (tests, enlaces, wheel, sdist) la necesita. La fuente canónica está fuera de este repositorio.

## Convención de estado

Los comandos de este README existen y se ejecutaron (A01). Los ejemplos en los documentos permanentes son ilustrativos; la versión ejecutable y verificada está en `examples/` y `tests/`. «Implementado» no significa aceptado.
