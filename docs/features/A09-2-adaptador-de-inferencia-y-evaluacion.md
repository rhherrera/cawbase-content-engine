# A09-2 — Adaptador de inferencia real y evaluación

> **Estado: IMPLEMENTADA (adaptador `llama-server` y herramienta de evaluación), probada con un endpoint simulado en macOS y EVALUADA con Qwen3.6-27B Q8_0 en GPU real (2026-12-08, texto en español): veredicto formal `fail`, tres umbrales no alcanzados ([resultados](../a09-2-implementation-report.md#8-evaluación-con-q8_0-en-gpu-real-2026-12-08)); cerrada por el usuario (2026-12-08, D-A09-15) con ese límite.** No ejecutada en Linux local ni en GitHub Actions.
>
> - **Documentos.** Contrato: [inference-adapter.md](../inference-adapter.md); plan de evaluación: [a09-2-evaluation-plan.md](../a09-2-evaluation-plan.md); decisiones: [A09-decisions §6](../decisions/A09-decisions.md#6-a09-2--adaptador-de-inferencia-y-evaluación); evidencia: [informe de A09-2](../a09-2-implementation-report.md); plan: [A09](../a09-plan.md).
> - **Mandato.** El usuario pidió en una sola sesión (2026-12-02) documentar, implementar el adaptador, probarlo con un endpoint simulado y dejar preparada la evaluación, en `feature/a09-2-inference-adapter` desde `main` en `9c0da4f`. Ese pedido autoriza la implementación sin una ronda documental previa separada; el contrato se entrega en un commit propio, antes del código, y queda para su revisión.
> - **Paquete del motor.** `0.7.0` sin cambios de versión, esquema, migraciones, permisos ni dependencias; API Python nueva solo en `cawbase_content_engine.inference` (carga perezosa).

## 1. Objetivo, alcance y exclusiones

**Objetivo.** Un `InferenceAdapter` real para el endpoint OpenAI-compatible de `llama-server` de A09-1 que cumpla el contrato A03 sin debilitarlo, y una evaluación reproducible contra Qwen3.6-27B Q8_0 con umbrales fijados antes de correrla.

**Incluye:** configuración aportada por el host (URL, alias, clave); integración por `InferenceSetup`; prompt y esquema versionados; contenido como datos no confiables; presupuesto de entrada y salida; segmentación; reconciliación con offsets exactos; errores tipados, timeout y cancelación; registro sin contenido; pruebas con endpoint simulado por la entrada real del motor; inventario del benchmark; plan de corpus, métricas y umbrales; herramienta y comando de evaluación.

**Excluye:** AWS, encendido y apagado (A09-1); fallback; reintentos automáticos; cola, workers y composición en CAWbase (B01, después de A10); variables de entorno del servicio independiente para este adaptador (A10); la corrida formal (hecha después, el 2026-12-08); DOCX y PDF en la herramienta de evaluación (preparados en el plan, no implementados); corpus inglés (no existe, Q-A09-10).

## 2. Matriz de aceptación AC-A09-2

Niveles: **S** = endpoint simulado (servidor HTTP falso en proceso, respuestas programadas) por la entrada real del motor; **U** = prueba unitaria pura; **D** = documental; **G** = modelo real en GPU. Resultado en el [informe](../a09-2-implementation-report.md#3-trazabilidad-ac-a09-2).

| AC | Garantía | Evidencia esperada |
|---|---|---|
| AC-A09-2-01 | El host compone el adaptador con `InferenceSetup`; URL, alias y clave vienen del host; construir no hace E/S; configuración inválida ⇒ `configuration_invalid`; la clave no aparece en `repr` | S, U |
| AC-A09-2-02 | `analyze_text` (Python y HTTP) con el adaptador devuelve un `AnalysisResult` validado por A03 con `provenance.kind = "model"` y el modelo del host | S |
| AC-A09-2-03 | Prompt y esquema versionados; `configuration_id` cambia con ellos y con los parámetros que afectan la inferencia, no con la URL ni la clave | U |
| AC-A09-2-04 | Documento y contexto viajan solo como datos JSON en el mensaje de usuario; instrucciones adversariales en ellos no alteran el marco; la salida que intenta campos, ids o fragmentos ajenos se rechaza | S |
| AC-A09-2-05 | Español e inglés: plantilla por idioma del perfil; offsets exactos con acentos, emojis (fuera del BMP) y CRLF | S |
| AC-A09-2-06 | Presupuesto: conteo exacto antes de enviar; un segmento que excede se divide; el 400 de contexto del servidor también; nunca se trunca | S |
| AC-A09-2-07 | Segmentación con solapamiento; hallazgos repetidos y cerca de cortes se reconcilian sin duplicados ni trozos; clasificación ponderada | S, U |
| AC-A09-2-08 | Tope de segmentos ⇒ `inconclusive` / `partial_coverage` con la región procesada; A06 no protege con ella | S |
| AC-A09-2-09 | JSON inválido, sobre inesperado, esquema violado, fragmento no localizable o respuesta demasiado grande ⇒ `inference_output_invalid` con códigos del catálogo, sin contenido | S |
| AC-A09-2-10 | Respuesta truncada (`length`): se divide y repite; indivisible ⇒ `inference_output_invalid` | S |
| AC-A09-2-11 | Errores del servidor: 503 ⇒ `loading`; 429/5xx y corte ⇒ `transient_failure`; conexión rechazada ⇒ `unreachable`; 401 ⇒ `internal_error` (clase registrada); sin reintentos ni fallback | S |
| AC-A09-2-12 | Timeout del motor ⇒ `inference_timeout`; cancelación del llamador se propaga y la conexión con el servidor se cierra | S |
| AC-A09-2-13 | Concurrencia acotada por `max_concurrency` | S |
| AC-A09-2-14 | `probe()`: `ready` solo con `/health` 200 y alias listado; `loading` con 503; `unavailable` en otro caso; no decodifica | S |
| AC-A09-2-15 | Registros sin texto, contexto, fragmentos, prompt, respuesta, URL con credenciales ni clave | S |
| AC-A09-2-16 | Protección y restauración de texto (A06) con detección del adaptador: ida y vuelta exacta | S |
| AC-A09-2-17 | Paquete independiente de AWS: sin dependencias nuevas; importar el paquete no carga el adaptador | U |
| AC-A09-2-18 | Benchmark inspeccionado y condiciones de uso documentadas; faltantes declarados | D |
| AC-A09-2-19 | Corpus, separación ajuste/evaluación, métricas y umbrales propuestos antes de correr; veredicto formal solo con umbrales aprobados **cuya huella se registró al iniciar la corrida** y con el benchmark fijado; recalcular con otros umbrales es preliminar y conserva la huella original | D, S |
| AC-A09-2-20 | Comando de evaluación documentado: verifica huellas, alias servido y artefacto; salida fuera del repositorio; sin textos en las predicciones; métricas por idioma, categoría, tipo; posiciones; largos; protección de texto; latencia, tokens/s y memoria; `score` verifica cada repetición contra el alcance registrado al iniciar (faltantes ⇒ `incomplete`; IDs ajenos o duplicados ⇒ rechazo) | S, D |
| AC-A09-2-21 | Calidad de Q8_0 por idioma y categoría, posiciones, fidelidad y restauración (texto, DOCX, PDF), latencia, throughput y memoria **medidas** y comparadas con umbrales aprobados | **G (parcial)**: medido para texto en español, con `fail`; inglés, DOCX y PDF sin medir |
