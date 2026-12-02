# Evaluación de A09-2 — corpus, métricas, umbrales y procedimiento

> **Estado: plan y herramienta PREPARADOS; corrida formal contra Qwen3.6-27B Q8_0 PENDIENTE** (requiere una GPU operativa: sin capacidad de `g6e` hasta el 2026-12-02, Q-A09-08). Los umbrales de §4 son **propuestas** (P-A09-08 a P-A09-13) que el usuario debe aprobar **antes** de la corrida formal; ninguna cifra de este documento es una medición del modelo. La herramienta se probó solo con un endpoint simulado y un benchmark sintético propio de las pruebas ([informe](a09-2-implementation-report.md)). Contrato del adaptador: [inference-adapter.md](inference-adapter.md).

## 1. Benchmark disponible y condiciones de uso

**Inspección (2026-12-02, fuera del repositorio, en un directorio temporal; solo estructura y agregados).**

| Paquete | Ubicación local del operador | Contenido |
|---|---|---|
| `cawbase_resultados_2026-11-13.zip` | fuera del checkout | `CAWbase_benchmark_v1.1/` (casos, `categorias.json`, `tipos_sensibles.json`, `prompt_sistema.txt`, `benchmark.py`, `privado/respuestas_esperadas.{json,csv}`) y `corrida_nocturna/` (entradas preparadas, `proxy_esquema.py`, `esquema_salida.json`, resultados de 19 modelos). Es el paquete que usa `bench/parity.sh` de A09-1 |
| `CAWbase_benchmark_75_casos.zip` | fuera del checkout | la versión 1 (no comparable con la 1.1, según su `CHANGELOG`); no se usa |

- **75 casos sintéticos, todos en español**: 25 de calibración (uno por categoría, todos con datos sensibles) y 50 de evaluación (por categoría, uno con datos sensibles y uno sin ellos; 55 entidades esperadas; 25 negativos). Formatos de origen: 38 TXT/prompt, 19 Markdown, 18 PDF con texto seleccionable; el evaluador trabaja sobre `texto_canonico` (79–220 caracteres; en PDF los espacios y saltos ya están normalizados a un espacio).
- **25 categorías** (`categorias.json`) y **39 tipos** (`tipos_sensibles.json`: 21 de nivel `alta`, 14 `personal`, 4 `confidencial`).
- **Gold con posiciones**: cada entidad tiene `tipo`, `valor`, `inicio` y `fin` (puntos de código Python sobre `texto_canonico`); los 111 offsets del gold reproducen su `valor` exacto (comprobado). El texto de `corrida_nocturna/entradas/evaluacion.jsonl` es idéntico a `texto_canonico` en los 50 casos.
- Huellas SHA-256 fijadas en la herramienta (los archivos no entran en Git): `respuestas_esperadas.json` `a6cfd140…128a`, `categorias.json` `2eee66f0…fc7`, `tipos_sensibles.json` `ef719e07…5f9`, `manifest.json` `58171070…82d`; `evaluacion.jsonl` `c0d20428…a7` y `prompt_sistema.txt` `e0720bce…66d` (las mismas del [manifiesto de A09-1](../deploy/inference/manifest.json)).

**Condiciones de uso declaradas por el paquete** (README y `LEEME_LLM.md`): datos inventados, sin credenciales operativas ni datos personales reales; no enviar al modelo `privado/`, las respuestas ni el README; no ajustar nada mirando la evaluación; es una «primera criba funcional», no una certificación ni un ranking estadísticamente concluyente (dos casos de evaluación por categoría, documentos breves, predominio del español; no cubre OCR, escaneados, tablas complejas, documentos extensos ni archivos dañados). **No declara licencia ni condiciones de publicación** (Q-A09-09): mientras el usuario no lo decida, el paquete, las salidas crudas y las métricas por caso quedan **fuera de Git**; en el repositorio solo entran agregados y, con su aprobación, el resumen de la corrida.

**Exposición del autor del adaptador.** Para inventariar el paquete se leyeron su documentación, conteos, huellas y la forma del gold; al inspeccionar la estructura se vio una muestra parcial de las anotaciones de **un** caso de evaluación (C001). El prompt, el esquema y los parámetros de segmentación **no** se diseñaron a partir de textos ni respuestas del benchmark (son genéricos y se versionan, `cce-prompt-1`).

**Qué falta** (no hay acceso o no existe):

| Falta | Para qué | Estado |
|---|---|---|
| Corpus en **inglés** con gold de posiciones | calidad por idioma (requisito de A09-2) | no existe; Q-A09-10 |
| Negativos de ajuste | la calibración solo tiene positivos (el propio README lo advierte) | crear sintéticos nuevos; nunca derivar de la evaluación |
| Documentos **largos** | segmentación y reconciliación cerca de cortes | derivables de forma determinista (§2.3); no hay largos nativos |
| Corpus **DOCX** con gold | A07 con el modelo real | no existe; derivable de los TXT/MD (§2.4); Q-A09-11 |
| Confirmación de que los 18 PDF del benchmark entran en el subconjunto de A05/A08 | A08 con el modelo real | sin comprobar (requiere correr la extracción; no se hizo sobre datos privados); Q-A09-11 |
| GPU operativa con Q8_0 servido | toda la corrida formal | Q-A09-08 (capacidad) |
| Licencia y condiciones de publicación del benchmark | publicar resultados | Q-A09-09 |

## 2. Corpus y separación entre ajuste y evaluación (P-A09-08)

### 2.1 Particiones

| Partición | Uso permitido | Origen |
|---|---|---|
| **Ajuste** | elegir `max_segment_chars`, solapamiento, presupuesto, versión del prompt; depurar | calibración de la v1.1 (25) + negativos sintéticos nuevos + documentos largos derivados **solo** de la calibración + DOCX derivados de la calibración |
| **Evaluación (reservada)** | una corrida formal por configuración congelada | evaluación de la v1.1 (50) + largos y DOCX derivados **solo** de la evaluación + PDF de evaluación que entren en el subconjunto de A08 + corpus inglés de evaluación (cuando exista) |

Reglas: la configuración (versión de prompt y esquema, `configuration_id`, perfil del servidor y artefacto) se **congela** y los umbrales se **aprueban** antes de la primera corrida sobre la evaluación; ninguna decisión se toma mirando sus resultados. Si después se cambia algo, la nueva configuración se informa como otra corrida y no se combina con la anterior. Un cambio del gold (anotación discutible) versiona el corpus y obliga a reevaluar.

### 2.2 Perfil del motor para el benchmark

La herramienta crea, en una base SQLite temporal dentro del directorio de salida, un perfil `es` con las 25 categorías (ids en minúsculas, prioridad por el orden de `categorias.json`, de modo que `GENERAL`, residual, pierde los empates) y los 39 tipos; modo `resolution`, umbral 0 y tolerancia 0 (gana la puntuación más alta). Como 25 + 39 = 64 elementos superan el máximo predeterminado de A02 (`max_elements_per_profile = 50`), la herramienta sube ese límite **solo en su configuración local** (`Limits`; el predeterminado del paquete no cambia). La categoría predicha es la resolución; los hallazgos son los `FindingLocation` del resultado.

### 2.3 Documentos largos derivados

`--long K` concatena, en K órdenes deterministas (semillas fijas), los casos **de la misma partición** separados por `\n\n` hasta el máximo del motor (8192 caracteres), desplazando los offsets del gold. Con `max_segment_chars = 6000` cada documento tiene dos o más segmentos, de modo que hay entidades cerca de cada corte. Solo se mide detección (la categoría de una concatenación no está definida).

### 2.4 DOCX y PDF

- **DOCX** (A07, pendiente de implementar en la herramienta): un documento por caso TXT/MD, un párrafo por línea, generado de forma determinista; el gold se traslada por el mapa de extracción de A05. Se mide la protección y la restauración de A07 con detección real.
- **PDF** (A08, pendiente): los PDF originales del benchmark, solo los que la extracción de A05 y la protección de A08 admiten (texto digital, selecciones de una línea; el resto se informa como «fuera de contrato», no como fallo del modelo).

## 3. Métricas

Se calculan por repetición (3 repeticiones; se informa cada una y si coinciden), **por idioma** y, dentro de cada idioma, por categoría, por tipo y por nivel de sensibilidad del tipo.

| Grupo | Métrica | Definición |
|---|---|---|
| Validez | `validez` | casos analizados sin error (`inference_output_invalid`, `inference_timeout`, `inference_unavailable`, `internal_error`) y con ambas capacidades `completed` / total; errores por código |
| Clasificación | `accuracy_categoria`, `macro_f1_categoria` | categoría resuelta vs. gold (los errores cuentan como fallo) |
| Detección | `entidades_micro` (P/R/F1) | pares únicos `(tipo, valor)` por documento, coincidencia exacta (como `benchmark.py`) |
|  | `entidades_flexible` (P/R/F1) | mismo tipo y solapamiento con el gold (cota superior) |
|  | `recall_alta` | recall estricto de los tipos de nivel `alta` |
|  | `cobertura_proteccion` | fracción de caracteres de entidades del gold cubiertos por **algún** hallazgo (de cualquier tipo): lo que A06–A08 protegerían |
|  | `negativos_con_fp`, `negativos_limpios` | casos sin entidades del gold con algún hallazgo / válidos y sin hallazgos |
| Posiciones | `posiciones_validas` | hallazgos con `texto[start:end]` = fragmento (por construcción y por la validación A03; se informa como control: debe ser 1) |
|  | `posiciones_exactas` | entidades del gold acertadas (par exacto) cuyo span exacto `(tipo, inicio, fin)` está entre los hallazgos |
| Largos | `entidades_micro_largos`, `recall_cerca_de_cortes` | detección en §2.3; recall de las entidades del gold a ≤ `overlap_chars` de un corte |
| Protección de texto | `ida_y_vuelta_exacta`, `valores_gold_en_claro` | `protect_text` (seudonimización, `InlineAnalysis`) + `restore_text` del texto protegido devuelven el original exacto; valores del gold que siguen en claro en el texto protegido |
| DOCX / PDF | ídem por formato | dentro del subconjunto de A07/A08; verificadores de cada feature (pendiente) |
| Operación | latencia por caso (mediana, p95, máx.), casos/min, tokens/s | reloj de pared por `analyze_text`; tokens de `/metrics` del servidor (`llamacpp:tokens_predicted_total`, `llamacpp:prompt_tokens_total`) antes y después |
|  | memoria | pico de VRAM y RAM **en el host medido** con `bench/mem-sample.sh` de A09-1 (`--memory-start-cmd/--memory-stop-cmd`); sin muestras ⇒ `unavailable`, nunca 0 |

## 4. Umbrales propuestos (pendientes de aprobación; se fijan antes de la corrida formal)

Archivo: [`deploy/inference/eval/thresholds.proposed.json`](../deploy/inference/eval/thresholds.proposed.json) (`approved_by_user: false`). La herramienta registra su SHA-256 en `run.json` **al iniciar** cada corrida y **solo emite un veredicto formal con ese mismo archivo, aprobado**, y con el benchmark fijado; con uno propuesto, o con otro archivo al recalcular, el veredicto es `preliminary` (§5).

| Id | Grupo | Umbral propuesto (por idioma, partición de evaluación, cada repetición) | Motivo |
|---|---|---|---|
| P-A09-09 | Detección | `entidades_micro.recall ≥ 0,90`, `precision ≥ 0,90`; `recall_alta ≥ 0,95`; `cobertura_proteccion ≥ 0,97`; `negativos_con_fp ≤ 0,08` (≤ 2 de 25) | una omisión es una fuga en A06–A08; referencia externa Q4_K_M con otro prompt: R 0,927, P 0,944, 0 negativos con FP |
| P-A09-10 | Clasificación | `accuracy_categoria ≥ 0,85` y `macro_f1_categoria ≥ 0,85` | referencia externa: 0,92 / 0,916 |
| P-A09-11 | Posiciones y fidelidad | `posiciones_validas = 1`; `posiciones_exactas ≥ 0,90`; largos: `recall_cerca_de_cortes ≥ 0,95` y `entidades_micro_largos.recall ≥ recall de casos − 0,03`; texto, DOCX y PDF: `ida_y_vuelta_exacta = 1` y `valores_gold_en_claro ≤ 1 − cobertura_proteccion` | las posiciones las calcula el adaptador; la restauración no admite pérdidas |
| P-A09-12 | Operación (Q8_0, `g6e.xlarge`, `reference-8k-1slot`, timeout 180 s) | `validez ≥ 0,98`; 0 `inference_timeout`; latencia por caso de benchmark mediana ≤ 30 s y p95 ≤ 60 s; VRAM libre en el pico ≥ 1024 MiB (criterio de A09-1); tokens/s y casos/min se informan sin umbral | la referencia Q4_K_M en una RTX 5090 dio 7,6 s de mediana; la L40S tiene menos ancho de banda y Q8_0 pesa ×1,5 |
| P-A09-13 | Configuración | `InferenceSetup.timeout_s = 180` (como la referencia) hasta medir; `context_tokens = 8192`, `max_output_tokens = 3072`, segmentación 6000/300/16 | valores iniciales; solo se ajustan con la partición de ajuste |

Inglés: los mismos umbrales sobre el corpus inglés de evaluación; mientras no exista, la calidad en inglés queda **sin evidencia** y A09-2 no puede cerrarse por calidad (Q-A09-10). Si el modelo no alcanza un umbral, se informa y se consulta al usuario antes de evaluar un reemplazo ([plan de A09](a09-plan.md)).

## 5. Procedimiento y comando

Preparación (sin GPU, sin red):

```bash
uv run python deploy/inference/eval/evaluate.py inventory --bench /ruta/fuera/del/repo/cawbase_resultados
```

Verifica las huellas fijadas, rechaza un paquete distinto y muestra el inventario (particiones, formatos, categorías, tipos, entidades). No envía nada.

Corrida contra el endpoint real (A09-1 levantado con `targets.aws` = `qwen3.6-27b-q8_0` y `reference-8k-1slot`; túnel SSM o red privada; **no** lanza recursos AWS):

```bash
uv run python deploy/inference/eval/evaluate.py run \
  --bench /ruta/fuera/del/repo/cawbase_resultados --split calibracion \
  --base-url http://127.0.0.1:18080 --key-file /ruta/api-key --model qwen3.6-27b-q8_0 \
  --model-version sha256-7cdc25ae00036f20 --artifact /ruta/evidencia/model-record.json \
  --timeout 180 --reps 1 --long 3 --protect --out /ruta/fuera/del/repo/a09-2-ajuste-1
```

y, con la configuración congelada y los umbrales aprobados:

```bash
uv run python deploy/inference/eval/evaluate.py run \
  --bench /ruta/fuera/del/repo/cawbase_resultados --split evaluacion \
  --base-url http://127.0.0.1:18080 --key-file /ruta/api-key --model qwen3.6-27b-q8_0 \
  --model-version sha256-7cdc25ae00036f20 --artifact /ruta/evidencia/model-record.json \
  --thresholds /ruta/thresholds.approved.json --timeout 180 --reps 3 --long 3 --protect \
  --memory-start-cmd "deploy/inference/bench/ssm-run.sh … mem-sample.sh start" \
  --memory-stop-cmd "deploy/inference/bench/ssm-run.sh … mem-sample.sh stop" \
  --out /ruta/fuera/del/repo/a09-2-evaluacion-1
```

- `--out` debe estar **fuera del repositorio** (se rechaza si no) y no existir; ahí quedan la base temporal, `predictions-r<N>.jsonl` (ids, estado, categoría, hallazgos con offsets; **sin** textos), `metrics-r<N>.json`, `summary.json` (artefacto servido, `configuration_id`, versiones de prompt y esquema, huellas del benchmark y de los umbrales, parámetros, métricas y veredicto) y los registros de memoria. Nada de eso entra en Git.
- `--split evaluacion` exige `--thresholds`; con `approved_by_user: false` el veredicto es `preliminary`.
- `--model` debe figurar en `/v1/models` (se comprueba antes de empezar); `--artifact` es el registro de verificación del archivo servido (`model-record.json` de A09-1): sin él, el resumen dice `artifact: null` y la corrida no vale como evidencia del artefacto.
- **Alcance registrado.** Antes de la primera inferencia, `run.json` registra el alcance esperado (split, límite, IDs de casos, idiomas, IDs de documentos largos, protección) y la huella de los umbrales; al terminar pasa a `state: finished`.
- `score` recalcula las métricas de un directorio existente (`evaluate.py score --bench … --run-dir … [--thresholds …]`), sin red. Recalcula el alcance desde el benchmark y lo exige idéntico al registrado; verifica **cada repetición**:
  - un archivo, caso, idioma, documento largo, fila de protección o registro de operación faltante, o una corrida que no terminó ⇒ `incomplete` (los motivos, con nombres de archivo y conteos, quedan en `repetitions[].coverage`);
  - un ID ajeno al alcance, uno duplicado, un archivo de una repetición no registrada, un benchmark distinto o un `run.json` sin alcance ⇒ rechazo (salida 2).
- **Umbrales al recalcular.** El veredicto formal exige los umbrales cuya huella se registró al iniciar la corrida, aprobados por el usuario, y el benchmark fijado. Con otros umbrales (aunque estén aprobados), el resultado es `preliminary:`. `summary.json` conserva en `thresholds_sha256` la huella original y anota en `scoring` la usada, si coincide y los motivos que impiden un veredicto formal. Una corrida iniciada sin umbrales nunca se vuelve formal.
- Salida de `run` y `score`: 0 con `pass` o `preliminary:pass`; 1 con cualquier otro veredicto; 2 si se rechaza.
- La clave se lee de `--key-file` y no se imprime ni se guarda.

## 6. Evidencia: simulada frente a pendiente

| Qué | Evidencia actual | Pendiente |
|---|---|---|
| Adaptador, prompt, esquema, segmentación, reconciliación, errores, timeout, cancelación | **simulada**: endpoint `llama-server` falso con respuestas programadas, por la entrada real del motor (`analyze_text`, ruta HTTP, A06) | repetir el subconjunto de humo contra el servidor real |
| Herramienta de evaluación (inventario, perfil, corrida, métricas, verificación del alcance y de la huella de umbrales, veredicto) | **simulada**: benchmark sintético de las pruebas y modelo falso que responde el gold; benchmark «fijado» simulado en las pruebas del veredicto formal | corrida sobre el benchmark real |
| Calidad por idioma, categoría y tipo; posiciones; largos; protección de texto | ninguna | corrida formal (§5) con la GPU |
| DOCX y PDF con el modelo real | ninguna; la herramienta aún no los cubre | implementar §2.4 y correr |
| Latencia, throughput, memoria de Q8_0 en la L40S | ninguna | corrida formal + muestreo de A09-1 |
