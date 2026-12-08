# A09 — Integración real, evaluación y operación

A08 quedó cerrada por el usuario y mergeada en `55fc607` (PR #7), con el alcance PDF documentado. Este plan desarrolla el hito A09 del playbook interno. Secuencia: A08 → A09-1 → A09-2 → A10. B01 conserva la integración con el backend y los workers de CAWbase.

## A09-1 — Despliegue de inferencia y operación

> **Implementada** en `deploy/inference/` y **validada en GPU real** el 2026-12-08 en `g6e.2xlarge`, con el alcance de D-A09-13 (cerrada por el usuario (2026-12-08, D-A09-15)): [contrato](inference-deployment.md) · [especificación](features/A09-1-despliegue-de-inferencia-y-operacion.md) · [decisiones](decisions/A09-decisions.md) · [informe](a09-1-implementation-report.md).

- **Objetivo AWS vigente (decisión del usuario, 2026-11-20; D-A09-08).** EC2 `g6e.xlarge` (NVIDIA L40S) con Qwen3.6-27B **Q8_0** (`Qwen3.6-27B-Q8_0.gguf`, misma revisión, 28 595 762 752 bytes, SHA-256 `7cdc25ae00036f204a5748a63456f81ea11eec1225c2336064db157adc6f1c7c`) y todos los pesos en GPU (`-ngl all --fit off`; si no entra, falla explícitamente). **Validado en `g6e.2xlarge` el 2026-12-08** ([informe §2.19](a09-1-implementation-report.md#219-validación-en-gpu-real-2026-12-08)). Alternativa de capacidad para la validación (decisión del usuario, 2026-12-02; D-A09-11): `g6e.2xlarge` (la misma L40S), solo tras un rechazo de capacidad de `g6e.xlarge` confirmado, en la misma corrida. BF16, offload a CPU y otras cuantizaciones quedan fuera. La validación empieza con 8k y un slot; la calidad de Q8_0 se informa aparte del 43/50 histórico de Q4_K_M. Las líneas siguientes sobre `g6.xlarge`/L4 y Q4_K_M en AWS se conservan como **histórico** del plan original; on-premise sigue con Q4_K_M.
- **Modelo de referencia (histórico para AWS; vigente on-premise).** Qwen3.6-27B Q4_K_M, artefacto `ggml-org/Qwen3.6-27B-GGUF`, revisión `fec6ff7c0c86cf07f6e5ae0a1391c3a042f2017f`, archivo `Qwen3.6-27B-Q4_K_M.gguf`, SHA-256 `f3ab00cc923590947877bad882e09ada67789f747f5d3cb3c178fdf91b9aaab9`. Referencia externa: llama.cpp `b12329`, perfil `razona512+esquema`, 43/50 casos estrictos en español. Fijar el artefacto Linux del runtime y registrar driver, CUDA, plantilla, contexto, concurrencia y parámetros. Verificar la licencia de los artefactos.
- **AWS.** Despliegue reproducible en EC2 `g6.xlarge`, endpoint privado y pesos persistentes en EBS. Un controlador externo a la GPU arranca la instancia al llegar el primer trabajo durable que necesita inferencia. Coordina arranques concurrentes y conserva el trabajo mientras espera readiness real con límite. Detiene tras 60 minutos continuos sin trabajo pendiente ni activo. Coordina drenaje y nuevos ingresos. Los sondeos de salud no reinician el reloj. Proveer comandos manuales de arranque, apagado con drenaje y estado, con política explícita de pausa y reanudación del autoarranque.
- **Presupuesto de memoria y concurrencia.** Q4_K_M es el perfil inicial en la L4. Q8_0 supera la VRAM disponible solo con los pesos y queda como opción para hardware con más memoria. Medir Q4_K_M con un slot antes de aumentar el contexto por solicitud o probar dos slots. Registrar contexto total y efectivo por slot, espacio para la salida y el razonamiento, pico de VRAM/RAM, latencia, throughput y respuesta a sobrecarga. Solo habilitar límites superiores con evidencia. Encolar el excedente y reportar explícitamente entradas fuera de límite. Si el perfil de referencia no entra o no cumple, documentar la restricción antes de cambiar cuantización, usar offload a CPU o cambiar de instancia.
- **On-premise.** Instalación reproducible que usa el mismo contrato de inferencia y readiness. Documentar hardware, configuración de endpoint, control de acceso y arranque con pesos locales, sin dependencia operativa de AWS.
- **Aceptación.** Demostrar un ciclo completo con un ejecutor de prueba y trabajo durable. Medir por separado arranque EC2, carga de pesos y tiempo hasta readiness. Probar concurrencia, fallos, inactividad, drenaje y control manual. Documentar costos residuales y distinguir evidencia simulada de evidencia obtenida en hardware real. El controlador EC2 vive fuera del núcleo del motor. La conexión con la cola real de CAWbase pertenece a B01.

## A09-2 — Integración real y evaluación

> **Implementada** (adaptador `llama-server` y herramienta de evaluación; probada con un endpoint simulado) y **evaluada** con Qwen3.6-27B Q8_0 real en texto en español: veredicto formal **`fail`** (cerrada por el usuario (2026-12-08, D-A09-15)): [contrato](inference-adapter.md) · [especificación](features/A09-2-adaptador-de-inferencia-y-evaluacion.md) · [plan de evaluación](a09-2-evaluation-plan.md) · [decisiones](decisions/A09-decisions.md#6-a09-2--adaptador-de-inferencia-y-evaluación) · [informe](a09-2-implementation-report.md).

- Integrar el adaptador con el contrato A03, prompts, esquema estructurado, límites de contexto/tokenización, segmentación, reconciliación, posiciones exactas y errores tipados. Tratar el contenido como datos no confiables y operar sin fallback externo.
- Inspeccionar el benchmark y sus condiciones de publicación. Separar datos de ajuste y evaluación y fijar umbrales antes de correr la evaluación formal. Medir español e inglés, falsos negativos y positivos por tipo y categoría, precisión de posiciones, protección y restauración para texto, DOCX y PDF dentro de sus contratos. Medir latencia, throughput, CPU/GPU, memoria y documentos largos.
- Verificar aislamiento, entradas adversariales, caídas, retención, copias y restauración operativa según el alcance. Entregar evidencia reproducible, límites y configuración soportada. La corrida externa y el smoke test de A09-1 son evidencia preliminar. Si el modelo no alcanza los umbrales, informar y consultar antes de evaluar un reemplazo.

A09 se cierra al completar ambas subtareas. A10 incorpora los despliegues de referencia a la distribución independiente. B01 conecta el mecanismo con la cola y los workers reales de CAWbase.

## Criterios de cierre de A09 registrados en A10 (2026-12-02)

A10 (`0.8.0rc1`) depende del cierre de A09 para su aceptación ([especificación de A10 §4](features/A10-distribucion-y-despliegue-independiente.md#4-dependencia-de-a09-criterios-de-cierre)). Estado al 2026-12-08:

| Criterio | Estado |
|---|---|
| A09-1: aprovisionamiento y limpieza, artefacto y runtime, offload completo, arranque y carga, readiness, latencia, RAM/VRAM, concurrencia, saturación | cumplido en `g6e.2xlarge`, el tamaño validado ([informe §2.19 y §2.20](a09-1-implementation-report.md#219-validación-en-gpu-real-2026-12-08)) |
| A09-1: arranque desde `stopped` y parada controlada | fuera del alcance del cierre por decisión del usuario (D-A09-13); no aprobado |
| A09-2: umbrales aprobados antes de la corrida, calibración, configuración congelada, tres repeticiones con Q8_0 real | hecho para texto en español; veredicto **`fail`**: `recall_alta`, `cobertura_proteccion` y recall cerca de cortes ([informe §8](a09-2-implementation-report.md#8-evaluación-con-q8_0-en-gpu-real-2026-12-08)) |
| A09-2: margen de VRAM | cumplido: 18 757 MiB libres en el pico |
| A09-2: inglés (corpus con gold y largos por idioma) | sin medir (Q-A09-10) |
| A09-2: DOCX y PDF, con sus residuos documentales | sin medir (Q-A09-11) |
| Regla S10b (Q-A10-02): la protección DOCX/PDF acepta solo análisis del mock; con `llama-server` falla con `analysis_provenance_unsupported` | decisión del usuario, en A09-2 o en una feature posterior |

**A09 quedó cerrada por el usuario el 2026-12-08 con estos límites** ([D-A09-15](decisions/A09-decisions.md)). Lo que figura sin medir no bloquea el cierre y no cuenta como aprobado. El 43/50 histórico de Q4_K_M no acredita Q8_0.
