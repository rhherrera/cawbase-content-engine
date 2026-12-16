# Registro de cambios

Formato basado en *Keep a Changelog*; versiones según PEP 440. Las fechas de aceptación y el estado de cada feature
viven en `docs/` (informes de implementación y registros de decisiones); este archivo no los reemplaza.

## Sin publicar

Referencia de despliegue (`deploy/inference/`) y documentación; el código del paquete Python no cambia. No forma parte
de los artefactos ya construidos de `0.8.0rc1`.

### Añadido
- `deploy/inference/bin/a09-capacity-search`: busca capacidad On-Demand y Spot en las zonas autorizadas y ejecuta la
  validación de A09-1 cuando EC2 acepta un lanzamiento. Sale con 0 solo si además los stacks base quedaron
  restituidos.
- La validación puede correr la evaluación de A09-2 en la misma instancia, después de la paridad (`evaluation`).
- Resultados con Qwen3.6-27B Q8_0 en GPU real (`g6e.2xlarge`): validación de A09-1 aprobada, paridad 44/50 y evaluación
  de A09-2 en español con veredicto `fail` (tres umbrales no alcanzados). Detalle en los informes de A09-1 y A09-2.
- `PurchaseOption` y `SpotMaxPrice` en la plantilla del host (por defecto, `on-demand`).
- `EnableIdleGuard` en la plantilla del host (`"true"` por defecto, como hasta ahora): con `"false"` la guardia local de
  inactividad queda deshabilitada y detenida, también tras un reinicio, para instalaciones cuyo ciclo de vida
  administra un operador u orquestador externo. La instancia sigue facturando mientras esté encendida.
  `bootstrap.sh` acepta `--enable-idle-guard true|false` (predeterminado `true`) y
  `server/configure-idle-guard.sh` cambia el modo de un host existente. `GuardIdleMinutes` no cambia.

### Cambiado
- `README.md` reescrito en inglés como portada del proyecto: instalación como librería, servicio HTTP, uso con Claude
  Code, alcance y límites. El historial por feature queda enlazado desde ahí.
- Metadatos del paquete listos para PyPI: versión de metadatos 2.4 y descripción con enlaces absolutos.

### Corregido
- **Seguridad:** la guardia de inactividad del host AWS pasaba la API key en los argumentos de `curl`, visibles por
  inspección de procesos mientras corría. Ahora la entrega por la entrada estándar (`--header @-`); una clave con
  caracteres de control, que podía agregar headers, no se envía; tampoco un archivo de clave con un byte NUL, que bash
  descartaba al leerlo y convertía en otra clave.
- **Seguridad:** `bench/parity.sh` pasaba la API key en los argumentos de `curl` y la exportaba a todos sus procesos.
  Ahora `curl` la recibe por la entrada estándar y solo `benchmark.py ejecutar` recibe `LOCAL_LLM_API_KEY`. El
  benchmark externo, sus hashes y sus criterios no cambian.
- **Seguridad:** la guardia y `bench/parity.sh` ya no dependen de un entorno inicial limpio: una variable exportada de
  antemano con el nombre que usan para la clave, `bash -a` o `bash -x` podían llevarla al entorno de otros procesos o a
  stderr.
- La guardia de inactividad del host AWS casi nunca apagaba un servidor sano sin trabajo: el instante de arranque que
  calculaba (`date +%s` menos `/proc/uptime`) alternaba un segundo dentro del mismo arranque, y cada cambio se tomaba
  por un reinicio que contaba como actividad. Ahora el arranque se identifica con el `boot_id` del kernel y su
  instante es `btime` de `/proc/stat`; si no puede leerlos, la guardia no hace nada. Los límites no cambian.
- `configure-idle-guard.sh` exige el estado que systemd imprime: un error de consulta ya no se toma por una guardia
  desactivada.
- La limpieza de `a09-aws-validation` espera el borrado que CloudFormation ya inició, en lugar de informar
  `CLEANUP FAILED`.
- Las fechas del watchdog de `a09-aws-validation` llevan milisegundos (`yyyy-MM-ddTHH:mm:ss.SSSZ`), como exige
  `AWS::Scheduler::Schedule`. Sin ellos, CloudFormation deshacía el stack con la instancia ya lanzada.
- El servidor de inferencia registra dónde quedan los pesos (`-lv 4`, sin la línea que muestra el final de la API key)
  y la validación exige verlos en buffers CUDA, además de `offloaded N/N`. Con el nivel anterior esa evidencia no
  podía aparecer. Si la carga no queda probada en GPU, se guarda `gpu-diagnostic.txt` antes de la limpieza.
- El primer arranque en AWS falla antes de descargar los pesos si `llama-server` no ve un dispositivo CUDA.
- El trabajo y el benchmark de la validación de A09-1 usan esquemas con máximos. Sin ellos, una respuesta que el modelo
  no cierra gasta todo `max_tokens` y termina en `output_truncated`.
- El controlador registra cómo terminó cada generación (motivo, límites y conteos, sin contenido), también cuando
  rechaza la salida.

## [0.8.0rc1] — candidata de A10 (preparada; no aceptada ni publicada)

Distribución y despliegue independiente. Sin cambios de esquema (migración `0006`, `schema_level` 6), de permisos
(29) ni de contratos del núcleo.

### Añadido
- Licencia **Apache-2.0** (`LICENSE`, `NOTICE`), metadatos SPDX `Apache-2.0 AND OFL-1.1` y archivos de licencia en
  la wheel; `THIRD_PARTY_NOTICES.md`, `SECURITY.md`, `CONTRIBUTING.md` y este registro.
- Servicio HTTP independiente: adaptador `llama_server` (A09-2) configurable por entorno
  (`CAWBASE_CONTENT_ENGINE_INFERENCE_LLAMA_URL`, `…_MODEL_ALIAS`, `…_API_KEY[_FILE]` y opcionales), validado sin
  E/S antes de migrar; el mock queda igual. El CLI `worker` también lo compone.
- `examples/worker_host.py`: worker genérico (almacenamiento, aislamiento documental, claves de protección,
  `llama-server`/mock), con modos `--job-id` y `--once` y drenaje con SIGTERM.
- `scripts/release_walkthrough.py`: recorrido de la API pública (catálogo, análisis, protección y restauración de
  texto, DOCX y PDF) con fixtures sintéticos y el mock.
- Referencia de despliegue: `deploy/service/` (imagen desde la wheel verificada por SHA-256, Compose mínimo con
  PostgreSQL y secretos por archivo) y `scripts/compose_smoke.sh`.
- `scripts/build_release.py` (wheel, sdist y paquete de despliegue desde un `git archive` del commit, manifiesto y
  `SHA256SUMS` fuera de lo hasheado) y `scripts/license_inventory.py`.
- Guía del operador (`docs/operator-guide.md`).

### Cambiado
- Documentación de instalación actualizada a la candidata (perfiles de B01, verificación por hash, migración
  explícita en hosts embebidos, orden de despliegue y recuperación).

### Pendiente (no acreditado por esta candidata)
- Validación con GPU real de A09-1 y evaluación formal de A09-2 con Qwen3.6-27B Q8_0: se hicieron después, con
  código posterior a estos artefactos (ver «Sin publicar»).

## [0.7.0] — A08: protección y restauración PDF
- Extractor PDF v2, verificador independiente y migración `0006`. A09-1 (despliegue de inferencia, fuera del paquete)
  y A09-2 (adaptador `LlamaServerAdapter`) se integraron sobre esta versión sin cambiarla.

## [0.6.0] — A07: protección y restauración DOCX
- Migración `0005`; permisos `docx:*`.

## [0.5.0] — A06: protección y restauración de texto
- Migración `0004`; extra `protection`; API solo Python.

## [0.4.0] — A05: trabajos, archivos y ciclo de vida
- Migración `0003`; extra `documents`; trabajos, almacenamiento, limpieza y rutas HTTP.

## [0.3.0] — A03: contrato de inferencia y análisis con mock
- Contrato de inferencia versionado y adaptador simulado.

## [0.2.0] — A02: perfiles, categorías y tipos sensibles
- Migración `0002`; permisos `profiles:*`.

## [0.1.0] — A01: base del producto e instalación independiente
- Núcleo, persistencia PostgreSQL/SQLite, claves API, servicio HTTP y migraciones.

A04 fue una investigación de viabilidad sin versión propia.
