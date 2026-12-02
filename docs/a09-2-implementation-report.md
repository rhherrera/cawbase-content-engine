# Informe de implementación de A09-2

> **Estado: IMPLEMENTADA en el paquete, con evidencia solo SIMULADA. La evaluación formal contra Qwen3.6-27B Q8_0 está PENDIENTE** (requiere GPU operativa, Q-A09-08) y necesita antes la aprobación de los umbrales propuestos (P-A09-08 a P-A09-13). **No aceptada**: falta la revisión y el acta del usuario. Contrato: [inference-adapter.md](inference-adapter.md). Plan de evaluación: [a09-2-evaluation-plan.md](a09-2-evaluation-plan.md). Especificación y matriz: [A09-2](features/A09-2-adaptador-de-inferencia-y-evaluacion.md). Decisiones: [A09-decisions.md](decisions/A09-decisions.md) §6.

Ninguna cifra de este informe mide el modelo. Todo lo que dice «pasa» se probó contra un `llama-server` **falso**, en proceso, con respuestas programadas (`tests/a09_2_fake_server.py`), o contra un benchmark sintético propio de las pruebas.

## 1. Commits y alcance

Rama `feature/a09-2-inference-adapter`, creada desde `main` en `9c0da4f`. Solo commits locales: el usuario hace el push, abre la PR y mergea.

| Commit | Contenido |
|---|---|
| `0656a05` | Documentación previa: contrato del adaptador, plan de evaluación, matriz AC-A09-2, decisiones (rev. 12, §6), estado en el plan de A09 |
| `545e692` | Adaptador `LlamaServerAdapter` / `LlamaServerConfig`, cliente HTTP mínimo, prompt y esquema versionados, segmentación y reconciliación, `llama-server` simulado y pruebas del adaptador |
| `2b0aff0` | Herramienta de evaluación `deploy/inference/eval/evaluate.py` y sus pruebas, documentos permanentes y README, este informe |
| `80beb28` | Pruebas de A07/A08: la manipulación del cifrado siempre cambia un byte (§2.1) |
| commit de la corrección de `score` | Corrección de dos defectos de `score` (§2.2, E-A09-54), pruebas de regresión, `CLAUDE.md`, plan, matriz y decisiones (rev. 13) |

Sin cambios de versión (`0.7.0`), esquema, migraciones, permisos (29), extras ni dependencias. El paquete no importa AWS ni ningún SDK de proveedores. La herramienta de evaluación vive en `deploy/inference/eval/`, fuera de la wheel y del sdist.

**Archivos nuevos del paquete:**

- `src/cawbase_content_engine/inference/_http.py`: cliente HTTP/1.1 sobre asyncio de la biblioteca estándar. Aborta la conexión al cancelar, limita el tamaño de la respuesta y rechaza URLs con credenciales, query o fragmento.
- `src/cawbase_content_engine/inference/prompting.py`: `cce-prompt-1`, `cce-output-1` y plantillas es/en.
- `src/cawbase_content_engine/inference/segmentation.py`: planificación y división de segmentos, localización de fragmentos, reconciliación y clasificación ponderada.
- `src/cawbase_content_engine/inference/llama_server.py`: configuración, parseo estricto de la salida, adaptador, `probe()`, presupuesto y errores.

**Pruebas:**

- `tests/a09_2_fake_server.py`
- `tests/test_a09_2_adapter.py`: 40 pruebas; las de motor corren en SQLite y en PostgreSQL.
- `tests/test_a09_2_evaluation.py`: 12 pruebas.

## 2. Ambientes y checks

| Ambiente | Qué se ejecutó | Resultado |
|---|---|---|
| macOS, SQLite | `uv run pytest -q -rs tests/test_a09_2_adapter.py tests/test_a09_2_evaluation.py` | 85 pasan, 47 omitidas (las parametrizadas con PostgreSQL, sin servidor) |
| macOS, SQLite + PostgreSQL 17 descartable (`CCE_TEST_POSTGRES_URL`, `CCE_REQUIRE_POSTGRES=1`, bases `cce_t_*`) | las mismas pruebas de A09-2 | 132 pasan, 0 omitidas (tras la corrección de §2.2; antes, 129) |
| macOS, SQLite | suite completa `uv run pytest -q -rs` (sobre `2b0aff0`, antes de §2.1 y §2.2) | 1159 pasan, 662 omitidas (529 por falta de `CCE_TEST_POSTGRES_URL`), **1 fallo intermitente preexistente de A08** (§2.1) |
| macOS | `uv run pytest -m dist -q -rs` | 9 pasan, 1 omitida (sin PostgreSQL) |
| macOS | `uv run ruff check .`, `uv run ruff format --check src tests examples scripts deploy/inference/eval`, `uv run mypy`, `python scripts/check_doc_links.py` | sin errores |
| Linux local (Docker) | — | **no ejecutado** para A09-2 |
| GitHub Actions | — | **no ejecutado** |
| GPU real con Q8_0 | — | **pendiente** (Q-A09-08) |

### 2.1 Suite completa

En la suite completa (macOS, SQLite) falló una vez `tests/test_a08_lifecycle.py::test_key_absent_and_tampered_rows_fail_closed[sqlite]`: la restauración no falló con `mapping_integrity_failed`. Repetida cinco veces de forma aislada, pasó las cinco.

La causa probable está en la propia prueba. La alteración `ciphertext[:-1] + b"\x00"` no modifica nada cuando el último byte del cifrado ya vale `0x00`, lo que ocurre con probabilidad 1/256 por corrida. A09-2 no toca el código de A08: fuera de `inference/` el único cambio del paquete es la exportación de `inference/__init__.py`.

**Corrección (solo en las pruebas).** La prueba equivalente de A07 (`tests/test_a07_lifecycle.py`) tenía el mismo patrón. En las dos, la alteración ahora invierte un bit del último byte (`^ 0x01`), así que siempre modifica el cifrado. No cambian ni el código del paquete ni lo que se verifica.

Tras la corrección:

- `tests/test_a07_lifecycle.py` y `tests/test_a08_lifecycle.py` en SQLite y PostgreSQL: 53 pasan, 1 omitida (generación de evidencia de A07).
- Las dos pruebas de manipulación repetidas ocho veces en ambos backends: 32 de 32 pasan.

### 2.2 Corrección de `score` (dos defectos reproducidos)

1. **`pass` formal sin predicciones.** `score` tomaba los casos de los propios archivos de predicciones: un directorio con archivos vacíos (o sin ellos) no tenía casos ni idiomas, no evaluaba ningún umbral y daba `pass`.
   - Ahora `run` registra en `run.json`, antes de la primera inferencia, el alcance esperado: split, límite, IDs de casos, idiomas, IDs de documentos largos y protección.
   - `score` recalcula ese alcance desde el benchmark y lo exige idéntico. Verifica cada repetición: un archivo, caso, idioma, documento largo, fila de protección o registro de operación faltante, o una corrida no terminada, ⇒ `incomplete`, con los motivos en `repetitions[].coverage`.
   - Un ID ajeno al alcance (otro split incluido), un ID duplicado, un archivo de una repetición no registrada o un `run.json` sin alcance ⇒ rechazo explícito (`EvalError`, salida 2).
2. **Umbrales con otra huella.** `score` aceptaba umbrales distintos de los registrados en `run.json` y además reemplazaba la huella registrada por la nueva.
   - Ahora el veredicto formal exige la huella registrada al iniciar la corrida, umbrales aprobados por el usuario y el benchmark fijado. Recalcular con otros umbrales está permitido, pero el resultado es siempre `preliminary:`.
   - `summary.json` conserva la huella original en `thresholds_sha256` y anota en `scoring` la usada, si coincide y los motivos (`formal_blockers`). Una corrida iniciada sin umbrales nunca se vuelve formal.

Al alinear el código con este informe (§4) se aplicó también lo que ya estaba documentado: con un benchmark no fijado (`--allow-unpinned`) el veredicto nunca es formal. Las pruebas que necesitan un veredicto formal simulan un paquete fijado (`pinned()` en las pruebas); el benchmark sintético no puede coincidir con las huellas reales. `score` por CLI ahora sale con 1 si el veredicto no es `pass` ni `preliminary:pass` (antes, siempre 0).

**Pruebas de regresión:**

- `test_score_verifies_every_expected_prediction`: corrida completa ⇒ `pass` formal. Variantes vacía, sin un archivo, parcial en casos, parcial en protección, sin documentos largos y no terminada ⇒ `incomplete`. Variantes con ID ajeno, ID de otro split, duplicado, repetición extra, sin alcance o con alcance distinto ⇒ rechazo.
- `test_score_requires_every_expected_language`: alcance con `es` y `en`; sin las filas `en` ⇒ `incomplete`.
- `test_score_formal_verdict_only_with_the_thresholds_recorded_at_start`: otros umbrales aprobados (por API y por CLI) ⇒ `preliminary:pass` con la huella original conservada; los registrados ⇒ `pass`; corrida iniciada sin umbrales ⇒ nunca formal.
- `test_run_with_approved_thresholds_and_a_model_that_misses_a_type` ahora usa un archivo de umbrales aprobado con su huella real; el mismo directorio con el benchmark no fijado ⇒ `preliminary:fail`.

Resultado: `tests/test_a09_2_evaluation.py`, 12 pasan. Con las pruebas del adaptador en SQLite y PostgreSQL, 132 pasan. La suite completa no se volvió a ejecutar tras §2.2: el cambio está en `deploy/inference/eval/` y sus pruebas, fuera del paquete.

## 3. Trazabilidad AC-A09-2

Leyenda: **S** = simulado (endpoint falso, por la entrada real del motor); **U** = unidad pura; **D** = documental; **G** = requiere GPU real.

| AC | Evidencia | Pruebas / documento | Estado |
|---|---|---|---|
| 01 | S, U | `test_invalid_configuration_is_rejected`, `test_construction_does_no_io_and_hides_the_key`, `test_spanish_analysis_through_the_engine` | cumplido (simulado) |
| 02 | S | `test_spanish_analysis_through_the_engine`, `test_http_route_with_the_adapter` | cumplido (simulado) |
| 03 | U | `test_configuration_id_tracks_inference_settings_not_url_or_key`, `test_configuration_id_changes_with_prompt_version`, `test_prompt_and_schema_are_versioned_and_language_specific` | cumplido |
| 04 | S | `test_capabilities_subset_and_context_as_data`, `test_adversarial_document_cannot_break_the_frame`, `test_output_that_escapes_the_schema_is_rejected` | cumplido (simulado): el marco no cambia y la salida fuera del esquema se rechaza. **Que el modelo real resista la inyección no está medido** |
| 05 | S | `test_spanish_analysis_through_the_engine`, `test_english_profile_unicode_and_crlf_offsets`, `test_segment_boundaries_never_split_crlf` | cumplido (simulado) |
| 06 | S | `test_exact_token_budget_splits_before_sending`, `test_server_context_error_splits_when_counting_is_off`, `test_unsplittable_context_overflow_is_declared_partial_and_a06_refuses` | cumplido (simulado) |
| 07 | S, U | `test_long_text_segments_reconcile_without_duplicates`, `test_repeated_findings_and_same_fragment_under_two_types`, `test_plan_segments_…`, `test_split_segment`, `test_locate_levels`, `test_reconcile_drops_edge_truncated_duplicates_only`, `test_weighted_scores` | cumplido (simulado) |
| 08 | S | `test_segment_cap_is_partial_coverage_and_protection_refuses` | cumplido (simulado) |
| 09 | S | `test_invalid_model_output`, `test_too_many_findings_and_too_large_response`, `test_output_that_escapes_the_schema_is_rejected` | cumplido (simulado) |
| 10 | S | `test_truncated_output_splits_the_segment_and_retries_the_halves`, `test_truncated_output_of_an_unsplittable_segment_is_invalid` | cumplido (simulado) |
| 11 | S | `test_server_errors_map_to_inference_unavailable`, `test_dropped_connection_and_unreachable_endpoint`, `test_wrong_key_and_unexpected_4xx_are_internal_errors` | cumplido (simulado) |
| 12 | S | `test_engine_timeout_closes_the_connection`, `test_caller_cancellation_propagates_and_closes_the_connection` | cumplido (simulado) |
| 13 | S | `test_concurrency_is_bounded_by_max_concurrency` | cumplido (simulado) |
| 14 | S | `test_probe_states_and_no_decoding` | cumplido (simulado) |
| 15 | S | `test_logs_never_carry_content_or_secrets` | cumplido (simulado). Revisa los loggers `cawbase_content_engine*`; los de terceros (p. ej. aiosqlite en DEBUG) son responsabilidad de la configuración del host, igual que en A02 (I-A02-07) |
| 16 | S | `test_text_protection_round_trip_with_adapter_detection` | cumplido (simulado) |
| 17 | U | `test_package_stays_independent_of_aws_and_new_dependencies` | cumplido |
| 18 | D | [plan de evaluación §1](a09-2-evaluation-plan.md) | cumplido (documental) |
| 19 | D, S | [plan §2–§4](a09-2-evaluation-plan.md), `deploy/inference/eval/thresholds.proposed.json` (`approved_by_user: false`), `test_run_with_a_perfect_simulated_model` (`preliminary:pass`), `test_run_with_approved_thresholds_and_a_model_that_misses_a_type` (`fail`), `test_verdict_and_worst`, `test_score_formal_verdict_only_with_the_thresholds_recorded_at_start` | cumplido (simulado). **Umbrales pendientes de aprobación** |
| 20 | S, D | [plan §5](a09-2-evaluation-plan.md); `test_inventory_refuses_unpinned_files_and_reports_counts`, `test_run_refusals`, `test_errors_are_recorded_by_code`, `test_calibration_split_and_memory_commands`, `test_compose_long_shifts_gold_offsets`, `test_cli_run_end_to_end`, `test_score_verifies_every_expected_prediction`, `test_score_requires_every_expected_language` | cumplido (simulado). DOCX/PDF todavía fuera de la herramienta (§5) |
| 21 | G | — | **pendiente**: requiere GPU, umbrales aprobados y Q-A09-09 a 11 |

## 4. Benchmark: inventario y condiciones

El detalle está en el [plan de evaluación §1](a09-2-evaluation-plan.md). Resumen:

- El paquete `cawbase_resultados_2026-11-13.zip` contiene `CAWbase_benchmark_v1.1` y queda **fuera de Git**.
- Tiene 75 casos sintéticos, todos en español: 25 de calibración y 50 de evaluación, con 55 entidades y 25 negativos. Usa 25 categorías y 39 tipos. Su gold incluye posiciones verificadas.
- Las huellas SHA-256 están fijadas en la herramienta; un paquete distinto se rechaza salvo con `--allow-unpinned`, que nunca da un veredicto formal.
- El paquete se declara una «primera criba funcional» y no declara licencia (Q-A09-09).

**Faltantes:**

- corpus en inglés (Q-A09-10);
- negativos de ajuste;
- documentos largos nativos (se derivan);
- corpus DOCX y la comprobación de los PDF frente al subconjunto de A05/A08 (Q-A09-11);
- GPU operativa (Q-A09-08).

La cifra de 43/50 es de **Q4_K_M** (A09-1) y no dice nada sobre Q8_0.

## 5. Límites conocidos

- **Solo simulado.** El `llama-server` falso reproduce el contrato HTTP de b12329 que usa el adaptador, no el comportamiento del modelo. No hay medición de calidad, posiciones reales, resistencia a inyección del modelo real, latencia, tokens/s ni memoria.
- **Conteo de tokens del simulador.** El falso aproxima un token cada 4 caracteres. El presupuesto real depende del tokenizador servido; el adaptador siempre lo consulta (`/apply-template` + `/tokenize`) cuando `exact_token_count` está activo.
- **DOCX y PDF.** La herramienta evalúa texto (análisis y protección/restauración A06). La evaluación DOCX (A07) y PDF (A08) con el modelo real está planificada (plan §2.4) y no implementada.
- **Documentos largos con varios idiomas.** `compose_long` concatena casos del split sin separar por idioma y analiza el documento con el perfil del primer caso. Con el benchmark actual (solo español) no importa. Con un corpus inglés habrá que componer los largos por idioma antes de la corrida formal.
- **Memoria.** La herramienta no la mide por sí misma: invoca los comandos externos de muestreo de A09-1 (`--memory-start-cmd` / `--memory-stop-cmd`).
- **Servicio HTTP independiente.** Configurar el adaptador desde el entorno del servicio independiente queda para A10. En A09-2 el host lo compone en Python (`InferenceSetup`).
- **Integración con CAWbase.** Es B01: cola, workers y backend, después de A10.

### 5.1 Pendientes explícitos

- **Aprobación de los umbrales** P-A09-08 a P-A09-13 (y del corpus y la separación), antes de la corrida formal.
- **Evaluación con Q8_0 real** en GPU (AC-A09-2-21; capacidad, Q-A09-08). Ninguna cifra de calidad, posiciones, latencia, throughput ni memoria de Q8_0 existe todavía.
- **Cobertura de inglés** (no hay corpus con gold, Q-A09-10), **DOCX** y **PDF** (sin corpus DOCX; los PDF del benchmark sin comprobar contra el subconjunto de A05/A08; la herramienta no los evalúa todavía, Q-A09-11).
- Licencia y condiciones de publicación del benchmark (Q-A09-09).
- Linux local y GitHub Actions no ejecutados para A09-2; revisión y aceptación del usuario.

## 6. Receta de la corrida real (pendiente)

1. El usuario aprueba (o ajusta) P-A09-08 a 13 y resuelve Q-A09-09 a 11. Los umbrales aprobados se copian **fuera del repositorio** con `approved_by_user: true`.
2. Se levanta A09-1 en `g6e.xlarge` (o `g6e.2xlarge`, D-A09-11) con `qwen3.6-27b-q8_0`, solo con autorización expresa del usuario, porque cada corrida es gasto. Se abre el túnel al puerto 8080.
3. Se corre `evaluate.py inventory`, luego `run --split calibracion` (ajuste) y, con la configuración congelada, `run --split evaluacion --thresholds …` con el archivo aprobado, como indica el [plan §5](a09-2-evaluation-plan.md). Todo `--out` va fuera del repositorio. El veredicto formal solo vale con ese mismo archivo (huella registrada en `run.json`).
4. Se para la instancia y se verifica que quedó `stopped`.
5. Al repositorio entran solo los agregados y el veredicto, si el usuario lo aprueba.

## 7. Simulado frente a pendiente

| Simulado (hecho) | Pendiente (GPU / decisión del usuario) |
|---|---|
| Composición vía `InferenceSetup`, Python y HTTP, A03 estricto | Calidad por idioma, categoría y tipo de Q8_0 |
| Prompt y esquema versionados; documento como dato; rechazo de salidas fuera del esquema | Resistencia del modelo real a instrucciones adversariales |
| Presupuesto, segmentación, reconciliación, cobertura parcial | Recall cerca de cortes y caída en documentos largos con el modelo real |
| Errores, timeout, cancelación, concurrencia, `probe()` | Latencia, tokens/s y memoria en la L40S |
| Ida y vuelta A06 con detección del adaptador | Fidelidad y restauración DOCX y PDF con el modelo real |
| Herramienta de evaluación con benchmark sintético | Corrida sobre el benchmark real; umbrales aprobados |
