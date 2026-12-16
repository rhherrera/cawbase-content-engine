# Informe de implementación de A09-1

> **Estado: A09-1 implementada y VALIDADA EN GPU REAL el 2026-12-08, con Qwen3.6-27B Q8_0 en una `g6e.2xlarge` (NVIDIA L40S, Spot, `us-west-2b`) y el alcance de D-A09-13 ([§2.19](#219-validación-en-gpu-real-2026-12-08), [§2.20](#220-paridad-de-q8_0-y-sesión-de-cierre-2026-12-08)); cerrada por el usuario (2026-12-08, D-A09-15).** `g6e.xlarge` arrancó y cargó el modelo en GPU (§2.18), pero no completó la validación. On-premise (Q4_K_M) no se probó en hardware real. Las secciones 2.1 a 2.18 conservan la evidencia y el estado de cada entrega: cuando dicen que la GPU está pendiente, describen ese momento. Contrato: [inference-deployment.md](inference-deployment.md); matriz: [especificación](features/A09-1-despliegue-de-inferencia-y-operacion.md); decisiones: [A09-decisions](decisions/A09-decisions.md).
>
> **Modificación posterior al cierre (2026-12-15, D-A09-16):** credencial de la guardia fuera de los argumentos de curl y parámetro `EnableIdleGuard`, en la rama `fix/inference-idle-guard-security-and-configuration`; probada con simulaciones en macOS y Linux local, sin AWS; no mergeada ni aceptada ([§2.21](#221-modificación-posterior-al-cierre-credencial-de-la-guardia-y-enableidleguard-2026-12-15)). Segunda ronda en la misma rama, tras la revisión independiente del usuario: Q-A09-12 corregida, claves con NUL rechazadas, estado de systemd verificado por su valor y clave de `parity.sh` fuera de argv ([§2.22](#222-segunda-ronda-identidad-del-arranque-nul-systemd-y-paritysh-2026-12-15)); sin AWS, no mergeada ni aceptada.

## 1. Qué se entregó

| Pieza | Ubicación |
|---|---|
| Manifiesto fijado (modelo, runtime, perfil y hashes de la referencia externa, AWS) | `deploy/inference/manifest.json` |
| Instaladores verificados del runtime y del modelo; `run-server.sh`; perfiles; unidad systemd; guardia de inactividad | `deploy/inference/server/` |
| Plantilla CloudFormation generada, `bootstrap.sh` del primer arranque | `deploy/inference/aws/` |
| Instalación on-premise | `deploy/inference/onprem/install.sh` |
| Controlador `cce-inference-controller` 0.1.0 (reglas puras, store SQLite con lease, backends EC2/comando/falso, cliente del contrato, ejecutor de prueba, CLI) | `deploy/inference/controller/` |
| Script de operación `start`/`stop`/`status` | `deploy/inference/bin/cce-inference` |
| Medición (`measure.py`, con veredicto por perfil), muestreo de memoria en el host (`mem-sample.sh`), comando por SSM (`ssm-run.sh`), hechos del host, línea de tiempo de arranque y paridad | `deploy/inference/bench/` |
| Secuencia de validación en GPU con parada protegida (`gpu-validation.py`) y cambio de perfil en el host (`server/switch-profile.sh`) | `deploy/inference/bench/`, `deploy/inference/server/` |

El paquete del motor no cambia (sin cambios en `src/`, versión, esquema, permisos ni dependencias). La única modificación fuera de `deploy/` es la configuración de ruff de la raíz (`per-file-ignores` para `deploy/*`).

## 2. Evidencia

### 2.1 Simulación (pruebas automáticas)

Suite del controlador (`deploy/inference/controller/tests`, 99 pruebas): reglas puras con reloj controlado (`test_decide.py`, 20), controlador + store + backend falso con concurrencia (`test_controller.py`, 11), compuerta de readiness y despacho de la revisión 1 (`test_readiness_gating.py`, 7), extremo a extremo por HTTP real contra un `llama-server` falso que emula `/health` 503→200, `/v1/models`, `/props`, `/apply-template`, `/tokenize`, `response_format`, slots en cola, error `exceed_context_size_error` y `/metrics` (`test_e2e.py`, 7), evidencia de memoria y veredicto (`test_measure.py`, 17), secuencia de validación en GPU con herramientas simuladas (`test_gpu_validation.py`, 12) scripts y CLI con un host simulado que arranca `run-server.sh` real con el binario falso, para el destino AWS (Q8_0) y para una instalación on-premise Q4_K_M anterior a la selección (`test_scripts.py`, 6) y selección del modelo (`test_model_selection.py`, 17). El modelo es simulado; transporte, readiness, slots, admisión de contexto, timeouts y mapeo de errores son código real. Ninguna prueba usa AWS: la secuencia de validación corre con un `aws` falso (`tests/fake_aws.py`) que ejecuta los comandos SSM en local, los rechaza si el host simulado no está `running` (como el servicio real) y opera el host simulado; `tests/fake_measure.py` envuelve `measure.py` para inyectar una medición fallida o colgada.

| Ambiente | Comando | Resultado |
|---|---|---|
| macOS (Apple M1, Python 3.13, uv) | `cd deploy/inference/controller && uv run pytest -q -rs` | **98 aprobadas**, 1 omitida (guardia de inactividad: necesita `/proc/uptime`, no cuenta como aprobada) |
| Linux local (Docker `python:3.13-bookworm`, aarch64, Python 3.13.18) | `PYTHONPATH=src python3 -m pytest -q -rs -p no:cacheprovider tests` (copia de `deploy/inference` en el contenedor) | **99 aprobadas**, sin omisiones |
| macOS | `uv run ruff check .`, `uv run ruff format --check .`, `uv run mypy` (estricto) en el controlador | sin hallazgos |
| macOS | `shellcheck -S warning` de todos los scripts de `deploy/inference` | sin hallazgos |

### 2.2 Artefactos y servicios reales (sin GPU)

- **Modelo** (solo metadatos, sin descarga): `HEAD` de la URL fijada → `x-repo-commit fec6ff7c0c86cf07f6e5ae0a1391c3a042f2017f`, `x-linked-size 19403683392`, `x-linked-etag f3ab00cc…aaab9` (coincide con el manifiesto del plan).
- **Runtime**: tag `b12329` = commit `0d69255c5205c3af9eb15d8a7fc027594848041f`, publicado 2026-11-12T22:22:59Z. Descargados los dos tarballs Linux x64 CUDA 13.5 (fuera del repositorio); SHA-256 y tamaños coinciden con los *digests* publicados. En Linux x64 local (Docker `ubuntu:24.04` `linux/amd64`, emulado): `install-runtime.sh` verificó e instaló; `llama-server --version` → `version: 0.9.0-dev (build 12329, commit 0d69255c5)`, `built with GNU 13.3.0 for Linux x86_64`; las flags usadas existen en ese binario. **Hallazgo:** el binario necesita `libgomp.so.1` (paquete `libgomp1`), ausente en Ubuntu base; el instalador ahora lo exige y `bootstrap.sh` lo instala si falta. `libcuda.so.1` lo aporta el driver (aviso sin driver). Un tarball alterado se rechaza (tamaño/hash).
- **No existe** imagen `ghcr.io/ggml-org/llama.cpp:server-cuda-b12329` (ni variantes `cuda12`/`cuda13`); de ahí E-A09-01.
- **AWS (solo lectura, perfil del operador, `us-east-1`)**: identidad válida; `g6.xlarge` ofrecida en las 5 AZ (L4 22 888 MiB, 4 vCPU, 16 GiB); **cuota «Running On-Demand G and VT instances» = 0 vCPU**; AMI DLAMI Ubuntu 24.04 actual `ami-0fcbed7f428844048` (20261119, raíz 75 GiB); `aws cloudformation validate-template` aceptó la plantilla (requiere `CAPABILITY_IAM`); precios de la API de precios (§4.2 del contrato); `describe-instances` sin instancias en ningún estado (no se creó ningún recurso).
- **Evidencia externa** (ZIP `cawbase_resultados_2026-11-13.zip`, abierto en un directorio temporal fuera del repositorio): `resumen.json` de `qwen3.6-27b@razona512+esquema` confirma perfil `razona_512` (`--reasoning on --reasoning-format deepseek --reasoning-budget 512`), `ctx 8192`, `max_tokens 3072`, `timeout_caso 180`, build `cuda-13.5`, `+19123 MiB` de VRAM, 43/43/43, mediana 7,60 s, ≈ 73,5 tok/s. Los metadatos de cada repetición muestran temperatura 0 y `system_sha256 e0720bce…f866d`, igual al SHA-256 de `prompt_sistema.txt`. El esquema se aplicó **por solicitud** con `response_format` `json_schema` `strict` mediante `proxy_esquema.py` (el informe registra que `--json-schema-file` devolvía HTTP 400 con la plantilla de Qwen en `b12329`). El log del servidor registra `n_slots = 1, n_ctx_slot = 8192, kv_unified = 'false'` y una carga de ≈ 8,3 s desde disco local en Windows. **Reproducción desde las salidas crudas:** `benchmark.py evaluar` sin cambios sobre `evaluacion-r{1,2,3}-i1.jsonl` da **43, 43 y 43** casos estrictos, validez 1,0 y F1 de entidades 0,9358; el archivo de métricas es idéntico al publicado salvo redondeo de punto flotante (`macro_f1_categoria` 0,916 frente a 0,9159999…, `latencia_media_segundos`). Tamaños de la carga de referencia: prompt ≤ 1764 tokens (mediana 1735), salida ≤ 652 (mediana 558), total ≤ 2399; `finish_reason` siempre `stop`.

### 2.3 GPU real

Las mediciones están en §2.19 y §2.20 (2026-12-08). Los intentos anteriores no las produjeron: una instancia Spot se lanzó sin ejecutar el modelo (§2.16), otra lo cargó sin probar que estuviera en la GPU (§2.17) y una On-Demand lo cargó completo en la GPU, pero su primer trabajo quedó truncado (§2.18). En la entrega inicial no se levantó ninguna instancia.

### 2.4 Correcciones de la revisión 1 (sobre `889e2fe`)

Tres hallazgos del usuario. Cada defecto se **reprodujo antes de corregirlo**; las regresiones nuevas fallan sobre el código anterior y pasan ahora. Todo es evidencia **S** (simulación); lo que requiere la L4 está separado al final.

**1. Readiness y despacho.** Reproducción con un script descartable (fuera del repositorio) contra el código de `889e2fe`:

| Caso | Antes (`889e2fe`) | Ahora |
|---|---|---|
| `start` → `stop` → `start` mientras el modelo carga | `ready` y un trabajo reclamado **sin canario exitoso** (`apply_command` pasaba de `draining` a `ready`) | `starting` con nuevo plazo; despacho cerrado hasta un sondeo completo exitoso |
| Un sondeo fallido con EC2 `running` en `ready` | fase `ready` y reclamación **permitida** hasta el umbral de 3 | despacho cerrado desde el primer fallo (`failed_probes > 0`); el umbral solo decide volver a `starting` |
| Canario exitoso que termina 5 s después del plazo | `ready` y reclamación permitida (se evaluaba `ready` antes del plazo) | `readiness_timeout`: `stopping`, intento contado, sin despacho |

Cambios: `Readiness.verified` (solo un sondeo completo, alias + canario, verifica; el de vida nunca); `dispatch_allowed = ready ∧ failed_probes = 0`, usado también por la reclamación del ejecutor y por `status`; `probe_is_full` pide el sondeo completo en `starting` y en `ready` con fallos; en `starting` el plazo se evalúa primero con la hora tomada después del sondeo; `start` durante `draining` vuelve a `starting`; el controlador descarta un sondeo si la generación del estado cambió mientras corría (`stale_probe_discarded`); eventos `dispatch_closed` y `dispatch_reopened`. Un estado persistido con el nombre anterior (`unhealthy_count`) se lee como `failed_probes`. Regresiones: `test_readiness_gating.py` (reanudación durante la carga, reanudación durante el drenaje con trabajo activo que termina bajo su lease, cierre y reapertura solo con sondeo verificado, umbral con trabajo activo que sobrevive, sin autoapagado con trabajo activo, canario tardío, sondeo de un intento anterior) y tres reglas puras nuevas en `test_decide.py`; `test_manual_start_resumes_a_drain_and_starts_a_stopped_host` afirmaba el comportamiento defectuoso y se corrigió.

**2. Medición de VRAM/RAM.** El `Sampler` de `measure.py` leía `nvidia-smi` y `/proc/meminfo` de la máquina que ejecutaba `measure.py`; con la receta anterior era el operador, no EC2, y sin GPU devolvía picos 0. Ahora `mem-sample.sh` muestrea **en el host medido** (arrancado y detenido por SSM alrededor de la misma carga, o en local con `--memory-local`); el resultado registra host, cantidad de muestras y ventana, y es `unavailable` sin cifras cuando no hay muestras, la ventana no cubre la carga o el host no es el esperado (contrato §6.1). `measure.py verdict` aplica los criterios fijados y da `incomplete` (no `pass`) con memoria sin evidencia. Pruebas sin GPU: muestreo con `nvidia-smi` simulado (≥ 3 muestras, pico 17 000 de 23 034 MiB, host `i-0sim`) y sin `nvidia-smi` (`no_samples`, sin picos, veredicto `incomplete`), más los motivos de `unavailable` y el umbral de 1024 MiB.

**3. Receta de validación real.** La receta anterior anunciaba un ciclo disparado por trabajo pero solo ejecutaba `stop --wait`, y probaba perfiles después de detener la instancia. Ahora `bench/gpu-validation.py` (contrato §6.2) parte de `stopped`, encola un trabajo durable y exige el arranque por demanda, la readiness verificada y el trabajo exitoso; prueba los perfiles con la instancia disponible; detiene por el controlador y, **siempre**, verifica `stopped` (parada de respaldo si hace falta) o falla de forma visible (`CLEANUP FAILED`, salida 4). Probado con herramientas simuladas, sin recursos AWS: ciclo completo con dos perfiles (salida 0; arranque solo por el controlador, `start-instances` directo = 0; perfil original restituido), memoria sin muestras (salida 1, veredicto `incomplete`, escalamiento), fallo en la campaña (salida 1, parada de respaldo, perfil restituido), interrupción por SIGTERM, SIGINT y SIGHUP mientras se espera readiness (salida 130, instancia detenida por la limpieza), fallo de la limpieza (salida 4, `CLEANUP FAILED` en stderr, instancia `running` registrada), rechazo si la instancia no está detenida (nada tocado) y rechazo de evidencia dentro del repositorio.

**Verificado localmente** (S, macOS y Linux local): todo lo anterior. **Requiere la L4** (G): que el canario real verifique el modelo, que el muestreador lanzado por SSM sobreviva al fin del comando y produzca muestras de la GPU real, el túnel SSM real, la secuencia completa de `gpu-validation.py` contra EC2 y la parada verificada; ninguno de estos puntos se ejecutó.

### 2.5 Correcciones de la revisión 2 (sobre `de3e8e2`)

Cada defecto se reprodujo sobre `de3e8e2` antes de corregirlo; las regresiones nuevas fallan sobre `de3e8e2` y pasan con la corrección.

**1. Restitución del perfil.** `gpu-validation.py` ejecutaba `stop --wait` y recién después intentaba restituir el perfil original por Run Command, que no llega a una instancia detenida. Reproducción: con un `aws` falso que, como el servicio real, rechaza Run Command si la instancia no está `running`, la corrida completa de `de3e8e2` terminó con salida 0 y `validated`, pero la restitución falló (`InvalidInstanceId`) y el host quedó con el último perfil medido. Corrección (contrato §6.2, pasos 5 y «Siempre»): el perfil se restituye (`switch-profile.sh ORIGINAL --no-restart`) y se **verifica** (`--current`) con la instancia en `running`, antes de la parada del controlador; ante fallo o interrupción, la limpieza lo intenta antes de detener, solo si la instancia sigue `running`, y un fallo se registra sin impedir la parada ni la verificación de `stopped`. `final-state.json` registra por separado EC2 (`state`, `instance_stopped`, `fallback_stop`) y el perfil (`profile.status`, perfil leído, intentos); una restitución fallida impide declarar validada la corrida (salida 1). Regresiones en `test_gpu_validation.py`: ciclo completo (restitución verificada antes de la parada del controlador, un solo intento, sin parada de respaldo), restitución que falla (EC2 detenida por la limpieza, perfil `not_restored` con dos intentos, salida 1, nunca `validated`) e interrupción durante la campaña (perfil restituido y luego instancia detenida, salida 130).

**2. Integridad del veredicto.** `gpu-validation.py` solo pasaba a `measure.py verdict` los archivos de las mediciones con salida 0, y el veredicto no sabía qué corridas esperar. Reproducción: sobre `de3e8e2`, `measure.py verdict` con la carga de un perfil de dos slots, `limits` y una única corrida a concurrencia 1 dio `pass` (salida 0). Corrección (contrato §6.1 y §6.2): `verdict --slots N [--reference]` exige cada corrida esperada (`c1`; `c2` con dos slots; `overload` en la referencia), identificada por `tag` y a la concurrencia esperada, y que los slots del servidor coincidan con los de la definición del perfil; una corrida ausente o un archivo ilegible dan `incomplete`; una medición ejecutada y fallida queda registrada (`status: failed`, salida, error) y da `fail`, con el detalle en `failures`. `gpu-validation.py` toma los slots de `server/profiles/` (rechaza perfiles desconocidos sin efectos), deja siempre el archivo de cada medición y pasa todos al veredicto. Regresiones en `test_measure.py` (perfil de dos slots solo con `c1` ⇒ `incomplete`; referencia sin `overload` ⇒ `incomplete`; corrida, `limits` o `load` fallidos ⇒ `fail` registrado; concurrencia, slots o evidencia ilegible ⇒ nunca `pass`) y en `test_gpu_validation.py` (la corrida `c2` falla de verdad en la campaña: queda `status: failed`, el veredicto es `fail` con `runs = {c1: pass, c2: fail}` y el perfil se restituye antes de detener).

**Intérprete.** La receta ejecutaba `gpu-validation.py` con `python3` del sistema mientras `cce-inference` usaba `CCE_PYTHON`; ahora el script se ejecuta con `"$CCE_PYTHON"` (el entorno del controlador), fija ese mismo intérprete para `cce-inference` y `measure.py`, lo registra en `preflight.json` y rechaza sin efectos un `CCE_PYTHON` distinto o un Python < 3.13.

**Verificado localmente** (S, macOS y Linux local): todo lo anterior, con `aws` y mediciones simulados. **Requiere la L4** (G): la restitución por Run Command real con la instancia encendida y su verificación, y los veredictos con mediciones reales; no se ejecutó ninguno.

### 2.6 Cambio de objetivo AWS: `g6e.xlarge` + Q8_0 (decisión del usuario, D-A09-08)

Rama `fix/a09-1-g6e-q8-inference`, creada desde `origin/main` en `5a1943e` (merge del PR #8, verificado como ancestro de `origin/main` tras `git fetch`).

**Artefacto (A).** `ggml-org/Qwen3.6-27B-GGUF`, revisión `fec6ff7c0c86cf07f6e5ae0a1391c3a042f2017f` (la misma de Q4_K_M; `main` apunta a ella), `Qwen3.6-27B-Q8_0.gguf`, **28 595 762 752 bytes**, SHA-256 **`7cdc25ae00036f204a5748a63456f81ea11eec1225c2336064db157adc6f1c7c`**, URL inmutable `…/resolve/fec6ff7c…/Qwen3.6-27B-Q8_0.gguf`. Verificado el 2026-11-20 en tres fuentes coincidentes: el árbol de la revisión (`/api/models/…/tree/<rev>`: tamaño y `lfs.oid`), la API de blobs (`lfs.sha256`) y el HEAD de la URL inmutable (`x-repo-commit` = la revisión, `x-linked-size`, `x-linked-etag`). La licencia declarada en la ficha de esa revisión es `apache-2.0`. No se descargó el archivo: la descarga completa y su SHA-256 se verifican en el primer arranque (G).

**Qué cambió.**
- `manifest.json` v2: `models` (Q8_0 y Q4_K_M), `targets` (`aws` = Q8_0, `onprem` = Q4_K_M), `aws` con `g6e.xlarge` y el objetivo L4 como `historical`; el 43/50 queda rotulado como resultado **solo de Q4_K_M**.
- `install-model.sh --model ID` lee el manifiesto (sin valores fijos en el script), comprueba el espacio libre, elimina un archivo final que no verifica y conserva la instalación atómica y la verificación de tamaño y SHA-256; `--check` y `run-server.sh --check` (`ExecStartPre`) validan id, ruta, alias, tamaño y registro antes de arrancar.
- `bootstrap.sh` exige `--model`; la plantilla le pasa `qwen3.6-27b-q8_0` (de `targets.aws`) y escribe `CCE_MODEL_ID`, la ruta y el alias del manifiesto en `server.env`.
- Plantilla: `InstanceType` por defecto `g6e.xlarge`; volumen de pesos con mínimo **30 GiB** generado del tamaño exacto (antes 25 GiB, por debajo de los 26,63 GiB del GGUF); `mkfs.ext4 -m 0`.
- *User data*: con el manifiesto completo y las cabeceras de los scripts la plantilla superaba el límite (19 293 bytes); ahora el paquete lleva un manifiesto reducido al destino AWS y los scripts sin cabecera de documentación, y `build_template.py` calcula el peor caso con los valores más largos de los parámetros: **13 849 de 16 384 bytes**; plantilla de 21,5 KB (límite en línea de CloudFormation: 51 200 bytes).
- Alias real: `controller.aws.example.toml` usa `qwen3.6-27b-q8_0`; `measure.py --model` lo envía y exige en `/v1/models`, y el veredicto agrega el criterio `model`; `gpu-validation.py` rechaza otro alias del controlador y falla si el host sirve otro artefacto; `parity.sh` ya no tiene `qwen3.6-27b-q4km` fijo: exige `--model`, lo comprueba, registra el artefacto exacto y los hashes de las herramientas, y reporta el 43/50 de Q4_K_M aparte.
- On-premise: `onprem/install.sh` usa `targets.onprem` (Q4_K_M) por defecto y escribe `CCE_MODEL_ID`; un `server.env` anterior sin `CCE_MODEL_ID` resuelve a Q4_K_M y el registro de verificación anterior sigue siendo válido. Requisito nuevo: `python3` en el host.

**Regresiones** (`test_model_selection.py`, 17; además `test_scripts.py` y `test_gpu_validation.py` corren ahora con un manifiesto de prueba que conserva ids, archivos y alias reales y reemplaza tamaño, hash y URL por un archivo diminuto): manifiesto y plantilla seleccionan Q8_0 y `g6e.xlarge`; el volumen alcanza el artefacto; el paquete lleva la entrada Q8_0 idéntica y scripts válidos; el bootstrap exige `--model`; la unidad verifica antes de arrancar; el controlador y las herramientas usan el alias servido; discrepancias que fallan de forma explícita (archivo Q4_K_M con id Q8_0, alias distinto, id desconocido, sin registro, tamaño alterado; archivo que no es el fijado, sin espacio, alias no servido); instalación on-premise Q4_K_M anterior a la selección; instalador on-premise sin AWS. En la secuencia simulada: alias del controlador distinto ⇒ rechazo sin efectos; host que sirve otro artefacto ⇒ salida 1 e instancia detenida; ciclo completo con Q8_0 verificado en el host, en cada carga y en los veredictos. Todas fallan sobre `5a1943e` (9 fallos y 26 errores) y pasan con el cambio.

**Verificado localmente** (S y A): todo lo anterior, sin AWS ni GPU. **Requiere la L40S** (G): la descarga real de 28,6 GB y su SHA-256, la carga con `-ngl all --fit off` en la L40S, VRAM/RAM medidas en el host, tiempos de arranque y carga, la campaña de perfiles desde `reference-8k-1slot`, la calidad de Q8_0 con la metodología de la referencia y la parada verificada. Nada de esto se ejecutó.

### 2.7 Validación AWS automatizada con GitHub Actions (encargo del usuario, 2026-11-24)

Rama `ci/a09-1-aws-gpu-validation`, creada desde `origin/main` en `1c7385b` (merge del PR #9, verificado tras `git fetch`). Contrato, habilitación inicial y garantías: [validación AWS automatizada](a09-1-aws-validation-automation.md).

**Qué se entregó.** Workflow `a09-1-aws-gpu-validation` (jobs `detect` sin AWS, `validate` y `cleanup` con OIDC); diagnóstico `a09-1-oidc-diagnostic` (imprime el `sub` observado, nunca el token); orquestador `deploy/inference/ci/aws_validation.py` (Python estándar, AWS por la CLI); IaC de la habilitación inicial `deploy/inference/aws/github-validation-access.yaml` (rol OIDC, rol de ejecución de CloudFormation, límite de permisos del host, watchdog); directorio vigilado `deploy/inference/validation-requests/` (sin solicitudes) y ejemplo no vigilado `deploy/inference/ci/request.example.json`. Cambios en lo existente: `cloudformation.template.yaml` acepta `HostPermissionsBoundaryArn` (opcional; el *user data* no cambia: 13 849 de 16 384 bytes); `gpu-validation.py` guarda el journal del servidor y exige `offloaded N/N layers to GPU` en cada carga (cold start y campaña); `manifest.json` registra el precio por hora usado para el techo de gasto; `fake_llama_server.py` imprime la línea de offload y `fake_aws.py` simula la cuenta (CloudFormation, SSM, Scheduler, cuotas, red, AMI, S3).

**Evidencia S (AWS simulado).** `test_ci_validation.py` (44) y `test_gpu_validation.py` (18, cuatro nuevas de offload): detección sobre historia git real (merge normal, README, solicitud nueva, modificada, renombrada, dos a la vez, push sin commit previo); esquema y techo de gasto (15 solicitudes inválidas); claims OIDC sin token; corrida completa con `delete` (preflight, reserva, stack con los parámetros pedidos y el rol de ejecución, watchdog armado apenas existe la instancia, bootstrap, primera carga con todas las capas en GPU, instancia detenida, `gpu-validation.py` validado, borrado verificado de stack, instancia, volumen, API key y watchdog; el host simulado lee la API key de SSM como el real); `keep-stopped`, reintento del mismo id (salida 3, ningún `create-stack` nuevo) y otra solicitud que reutiliza el stack; 12 rechazos del preflight sin reservar ni crear nada (cuota, otra GPU encendida, AZ, ruta, IP pública, oferta, stack existente, red del stack de acceso, stack de acceso ausente, AMI, `session-manager-plugin`, SHA-256 del ZIP); paridad (ZIP verificado y predicciones crudas retenidas); fallo de validación con limpieza verificada; offload parcial en la primera carga; fallo de limpieza (salida 5, volumen restante, watchdog armado); SIGTERM durante el bootstrap (salida 130, limpieza verificada); runner muerto con SIGKILL y el watchdog que detiene la instancia por su cuenta; redacción de la API key y de credenciales (también en binarios). `tests/test_a09_aws_validation_ci.py` (22, raíz) fija el contrato estático del workflow, del diagnóstico y de la IaC (trust `aud` + `sub` exacto, patrón que rechaza comodines, `pull_request` y otras ramas; sin `UpdateStack`; límite de permisos; tipo y subred).

| Ambiente | Comando | Resultado |
|---|---|---|
| macOS (Apple M1, Python 3.13, uv) | `cd deploy/inference/controller && uv run pytest -q -rs` | **146 aprobadas**, 1 omitida (guardia de inactividad: necesita `/proc/uptime`) |
| Linux local (Docker `python:3.13-bookworm`, aarch64, Python 3.13.18) | `PYTHONPATH=src python3 -m pytest -q -rs -p no:cacheprovider tests` (copia de `.github` y `deploy`) | **147 aprobadas**, sin omisiones |
| macOS | `uv run pytest -q tests/test_a09_aws_validation_ci.py tests/test_ci_contract.py` (raíz) | 30 aprobadas |
| macOS | `actionlint` (con shellcheck) de los dos workflows nuevos; ruff, `ruff format --check` y `mypy --strict` del orquestador | sin hallazgos |

**Evidencia A (servicios reales, solo lectura, perfil del operador, 2026-11-24).** `aws cloudformation validate-template` aceptó `github-validation-access.yaml` (`CAPABILITY_NAMED_IAM`) y la plantilla regenerada del host (`CAPABILITY_IAM`, con `HostPermissionsBoundaryArn`); la cuenta ya tiene el proveedor OIDC de GitHub (`token.actions.githubusercontent.com`, se reutiliza); la cuota G/VT `L-DB2E81BA` en `us-east-1` se leyó en **4 vCPU** (antes 0; Q-A09-01). `aws-actions/configure-aws-credentials` v6.3.0 = commit `e1253824…`, comprobado con `git ls-remote --tags`. No se creó ningún recurso.

**No verificado (G y GitHub).** Ninguna ejecución en GitHub Actions ni contra AWS real; la habilitación inicial no se había aplicado (se aplicó después: §2.9); la semántica real de las políticas IAM (`validate-template` no la evalúa), el `sub` real del repositorio, EventBridge Scheduler, la propagación de las etiquetas del stack, el borrado real y `session-manager-plugin` en `ubuntu-latest` se comprueban en la primera corrida. La primera solicitud con gasto va en una PR aparte, cuando el usuario autorice la red y el gasto.

### 2.8 Revisión 1 de la validación automatizada (sobre `09c9429`)

Rama `ci/a09-1-aws-gpu-validation`; los commits previos se conservan.

**1. Limpieza con verificación de propiedad.** Reproducción (prueba descartable fuera del repositorio, AWS simulado, código de `09c9429`): una solicitud `create`+`delete` que nombra un stack preexistente con su instancia encendida → preflight rechazado (salida 2, nada reservado) → el job `cleanup` salió 0 y dejó el stack en `DELETE_COMPLETE`, la instancia detenida y el volumen borrado. Corrección (E-A09-28): token en la reserva, registro de propiedad por stack escrito antes de `CreateStack`, adopción explícita en `reuse`, limpieza solo de lo propio (por `StackId` y por la instancia concreta). Regresiones: `test_an_unclaimed_request_never_stops_or_deletes_anything` (el caso reproducido: `not_claimed`, sin `stop-instances` ni `delete-stack`), `test_a_claimed_request_preserves_a_stack_recreated_under_its_name`, `test_a_claimed_request_preserves_a_stack_adopted_by_another`, `test_retry_of_an_old_request_preserves_resources_adopted_later` (id1 crea y conserva, id2 adopta con `reuse`, la instancia queda en uso; el reintento de id1 da salida 3 y su limpieza, `keep-stopped` o `delete`, no detiene ni borra nada; el dueño actual sí puede) y `test_reuse_refuses_a_stack_without_a_matching_ownership_record`.

**2. Parada en AWS desde el aprovisionamiento.** El schedule pasa a ser un recurso del stack (E-A09-29): CloudFormation lo crea con la instancia, con el inicio fijado desde la reserva (límite de gasto sin cambios). Regresión `test_runner_lost_right_after_create_stack_the_instance_is_stopped_without_runner_or_cleanup`: el `aws` simulado acepta `CreateStack` y mata al runner con SIGKILL antes de devolverle el `StackId`; CloudFormation simulado termina la creación por su cuenta 1,5 s después; la instancia aparece encendida junto con su schedule (inicio ≤ reserva + 75 min) y el schedule la detiene sin `stop-instances` del runner ni del job `cleanup`; un job `cleanup` posterior reconoce el stack por la etiqueta `cce:claim-token` y lo borra por `StackId`.

**3. Habilitación automatizada.** `deploy/inference/ci/enable_access.py` (E-A09-30) con `tests/test_enable_access.py` (19, `gh` simulado en `tests/fake_gh.py`): plan sin cambios; aplicación verificada (todas las llamadas con el perfil del operador, aunque el entorno traiga una clave estática y otro `AWS_PROFILE`) e idempotente (segunda vez: `no_changes`, la variable no se reescribe); diagnóstico disparado si nunca corrió; doce rechazos sin desplegar ni escribir la variable (perfil, repositorio, rama, `pull_request`, audiencia, plantilla con `job_workflow_ref`, log sin claims, run fallido, AZ, ruta, proveedor, oferta); trust distinto del observado ⇒ salida 1 sin escribir la variable; cambio de subred que actualiza y verifica.

| Ambiente | Comando | Resultado |
|---|---|---|
| macOS (Apple M1, Python 3.13, uv) | `cd deploy/inference/controller && uv run pytest -q -rs` | **171 aprobadas**, 1 omitida (guardia de inactividad: necesita `/proc/uptime`) |
| Linux local (Docker `python:3.13-bookworm`, aarch64, Python 3.13.18) | `PYTHONPATH=src python3 -m pytest -q -rs -p no:cacheprovider tests` (copia de `.github` y `deploy`) | **172 aprobadas**, sin omisiones |
| macOS | `uv run pytest -q tests/test_a09_aws_validation_ci.py tests/test_ci_contract.py` (raíz) | 33 aprobadas (patrón del `sub` idéntico en orquestador e IaC; schedule en la plantilla; permisos de los registros) |
| macOS | `actionlint` de los workflows nuevos; ruff; `mypy --strict` de `aws_validation.py` y `enable_access.py`; `build_template.py --check`; shellcheck | sin hallazgos |
| AWS, solo lectura (perfil del operador, 2026-11-24) | `aws cloudformation validate-template` de `github-validation-access.yaml` y de la plantilla del host regenerada | válidas (`CAPABILITY_NAMED_IAM`, `CAPABILITY_IAM`); *user data* sin cambios (13 849 de 16 384 bytes) |

**No verificado**: igual que §2.7, más el recurso `AWS::Scheduler::Schedule` real dentro del stack (formato de fechas, rollback) y la operación de habilitación contra AWS y GitHub reales. No se creó ningún recurso ni se escribió ninguna variable.

### 2.9 Habilitación inicial aplicada (2026-11-24)

Autorizada por el usuario (stack de acceso y variable del repositorio; la corrida con GPU se autoriza aparte). Ejecutada sobre `main` en `f7bf33d` con `deploy/inference/ci/enable_access.py` (perfil del operador, `us-east-1`, `gh` autenticado, Python 3.13): `plan` (salida 0, `create`), `apply` (salida 0, `enabled_and_verified`) y una repetición de `apply` (salida 0, `no_changes`). Ya no está en el contrato vigente (la automatización se retiró, §2.10; ver su [historial](a09-1-aws-validation-automation.md#11-historial-automatización-por-github-actions-retirada)).

- **Evidencia A (servicios reales, con cambios autorizados):** diagnóstico OIDC `45459844898` exitoso en `main`; `sub` observado de `main` (formato con identificadores inmutables `repo:<owner>@<owner_id>/<repo>@<repo_id>:ref:…`, aceptado por el patrón de la IaC); proveedor OIDC de la cuenta reutilizado; red: la VPC por defecto de la cuenta y una subred de `us-east-1a` (salida por IGW; única VPC de la cuenta; identificadores fuera del árbol desde §2.10); stack `cce-a09-github-access` en `CREATE_COMPLETE` con el trust exacto `aud` + `sub` comprobado aparte con `iam get-role`; variable `CCE_A09_AWS_ROLE_ARN` registrada y releída con `gh variable list`. Informes `enablement.json` fuera del repositorio.
- **Sigue sin verificar:** `AssumeRoleWithWebIdentity` desde el workflow de validación, la semántica real de las políticas IAM y todo lo que depende de la primera corrida (§2.7). Ninguna solicitud creada ni instancia encendida.

### 2.10 Validación local y retiro de GitHub Actions (decisión del usuario, 2026-11-24)

Rama `fix/a09-1-local-aws-validation`, creada desde `origin/main` en `e7e08b3` (tras `git fetch`). D-A09-09: la validación GPU corre desde la máquina del operador con su identidad AWS; el repositorio público queda sin acceso a la cuenta y sin datos de ella. Contrato: [validación AWS](a09-1-aws-validation-automation.md).

**Qué cambió.**
- **Retirado**: `.github/workflows/a09-1-aws-gpu-validation.yml`, `.github/workflows/a09-1-oidc-diagnostic.yml`, `deploy/inference/validation-requests/`, `deploy/inference/ci/enable_access.py` (y sus pruebas y `fake_gh.py`), la plantilla `github-validation-access.yaml` con el rol OIDC. El CI normal (`ci.yml`) no cambia.
- **Movido y adaptado**: `deploy/inference/ci/` → `deploy/inference/validation/` (`aws_validation.py`, ejemplo ficticio `request.example.json` con `schema_version` 2); `github-validation-access.yaml` → `validation-base.yaml` sin `ValidationRole` ni parámetros de GitHub o S3 (mismos ids lógicos y nombres de los roles que siguen en uso).
- **Nuevo**: comando `deploy/inference/bin/a09-aws-validation` (`check`, `plan`, `setup [--apply]`, `run`, `cleanup`) en el entorno del controlador; identidad única para la CLI, boto3 y los hijos, verificada con STS (CLI = boto3, cuenta esperada) antes de cualquier escritura (E-A09-32); solicitud, evidencia, trabajo y ZIP de paridad fuera del checkout (E-A09-33); `setup` del stack base con detección de roles con confianza federada (E-A09-34); informe VALIDATION/CLEANUP y salida 5 si la limpieza falla (E-A09-35).
- **Sin cambios de fondo**: preflight, reserva del id, propiedad, parada en AWS creada con la instancia, `gpu-validation.py`, mediciones, perfiles, verificación de todas las capas en GPU, redacción y retención de las salidas de paridad. La plantilla del host solo cambia en dos descripciones (regenerada; *user data* sin cambios).
- **Datos reales fuera del árbol**: identificadores de red, `sub` de OIDC y nombres de perfiles locales se reemplazaron por ejemplos ficticios o descripciones genéricas en `CLAUDE.md`, el contrato, este informe y el registro de decisiones; una prueba (`test_the_versioned_tree_has_no_real_account_or_network_identifier`) lo vigila. El historial de Git no se reescribió.

**Evidencia S (AWS simulado, macOS).** `test_aws_validation.py` (67): §10 del contrato (corrida completa `delete` y `keep-stopped` con un perfil nombrado; todas las llamadas —también las de `gpu-validation.py`, `ssm-run.sh`, el controlador y el host simulado— con la misma clave y `us-east-1`; boto3 real contra un STS falso con la misma identidad; trampa `gh` nunca llamada; credenciales temporales sin perfil; cuenta equivocada en los cuatro comandos con una sola llamada a STS; CLI ≠ boto3; sin credenciales; `--profile` con claves en el entorno; solicitud inválida o dentro del checkout sin llamadas a AWS; `plan` sin escrituras; `setup` crea, es idempotente y revoca un rol con confianza federada conservando los demás; `run` rechazado mientras ese rol exista; catorce rechazos del preflight sin escrituras; paridad local; fallo de validación ≠ fallo de limpieza (salida 5); SIGTERM y SIGINT; SIGKILL con la parada del schedule; propiedad). `tests/test_a09_aws_validation_local.py` (raíz, 9): ningún workflow con `id-token` ni credenciales de AWS; stack base sin confianza federada; nombres de roles conservados; ningún identificador real en el árbol versionado.

**Evidencia A (AWS real, solo lecturas, 2026-11-24).** Con la solicitud local (fuera del checkout) y la identidad del operador: `setup` (plan) del stack de acceso anterior → `to_remove: ValidationRole (cce-a09-github-validation)` con confianza federada (`token.actions.githubusercontent.com`, `AssumeRoleWithWebIdentity`), parámetros `GitHubOidcProviderArn`, `GitHubSubject` y `ParityObjectArn` descartados, red sin cambios, ningún recurso a agregar; `plan` → identidad igual por la CLI y por boto3 en `us-east-1` y en la cuenta esperada, corrida rechazada porque el stack base aún tiene el rol federado; `get-template` devuelve el cuerpo original como texto, igual a la plantilla desplegada. Lectura del estado (IAM, CloudFormation, SSM, Scheduler, EC2): el único rol que confía en este repositorio es `cce-a09-github-validation`, nunca usado; el proveedor OIDC lo comparten roles de otros repositorios (se conserva); ningún stack de validación, parámetro `/cce/…`, schedule ni instancia G. Ninguna escritura.

**No verificado / pendiente.** La revocación externa (Q-A09-07) se aplicó después (§2.11); la corrida con GPU (gasto aparte) y el túnel SSM real siguen pendientes. GitHub Actions no se ejecutó para este cambio.

| Ambiente | Comando | Resultado |
|---|---|---|
| macOS (Apple M1, Python 3.13, uv) | `cd deploy/inference/controller && uv run pytest -q -rs` | **169 aprobadas**, 1 omitida (guardia de inactividad: necesita `/proc/uptime`) |
| Linux local (Docker `python:3.13-bookworm`, aarch64, Python 3.13.18) | `PYTHONPATH=src python3 -m pytest -q -rs -p no:cacheprovider tests` (copia de `deploy` y `.github` en un repositorio git temporal) | **170 aprobadas**, sin omisiones |
| macOS | `uv run pytest -q -rs` (raíz, SQLite; sin `CCE_TEST_POSTGRES_URL`) | **1072 aprobadas**, 615 omitidas (variantes PostgreSQL sin servidor y opcionales), 10 deseleccionadas (`dist`), 0 fallos; incluye `tests/test_a09_aws_validation_local.py` (9) |
| macOS | `uv run ruff check .`, `uv run ruff format --check src tests examples scripts`, `uv run mypy` (raíz); `mypy` y `mypy --strict ../validation/aws_validation.py`, `ruff check` y `ruff format --check` del controlador | sin hallazgos |
| macOS | `python3 deploy/inference/aws/build_template.py --check`; `shellcheck -S warning` de `deploy/inference` (con `bin/a09-aws-validation`); `deploy/inference/bin/a09-aws-validation check`; `python3 scripts/check_doc_links.py` | al día; sin hallazgos; 1 solicitud, 0 errores; `bad 0` |
| macOS | `actionlint .github/workflows/*.yml` | solo el aviso SC2035 de `ci.yml`, anterior y sin tocar |

No se ejecutaron PostgreSQL, `pytest -m dist` ni las validaciones Docker del motor: el paquete del motor no cambió.

### 2.11 Revocación aplicada y `plan` real (2026-11-24)

Con la autorización expresa del usuario (detalle en el [§5.3 del contrato](a09-1-aws-validation-automation.md#53-revocación-aplicada-2026-11-24)):

- **Change set real** `revoke-github-oidc`, creado sin ejecutar: un único cambio, `Remove ValidationRole (cce-a09-github-validation)`, sin `Add` ni `Modify`, red y tipo de instancia sin cambios. Ejecutado: `UPDATE_COMPLETE`; el rol ya no existe (`NoSuchEntity`); se conservan los otros cuatro recursos, el proveedor OIDC compartido y los roles de otros repositorios. `setup` (plan) → `ready`, sin confianza federada, plantilla igual.
- **GitHub**: variable `CCE_A09_AWS_ROLE_ARN` eliminada (ausente en el listado; la API responde 404).
- **`plan` real** (perfil del operador, solicitud local): salida 0, `ready`. Identidad igual por la CLI y por boto3 en `us-east-1`; cuota G/VT 4 vCPU, 0 en uso; subred con salida por IGW; DLAMI de Amazon resuelta y `available`; peor caso 8,22 USD; paridad `pending` (sin ZIP); ningún parámetro `/cce/` creado.
- **Defecto hallado y corregido**: la primera ejecución de `plan` rechazó la DLAMI legítima porque el preflight leía `OwnerAlias`; `DescribeImages` devuelve `ImageOwnerAlias` (el simulador repetía el nombre equivocado, heredado de la versión de CI). Corrección en `aws_validation.py`; el simulador usa la forma real de la respuesta; regresión `ami_without_owner_alias`. `test_aws_validation.py`: **68 aprobadas** (macOS); ruff, `ruff format --check` y `mypy --strict` sin hallazgos.

### 2.12 Validación en `us-west-2` y diagnóstico por `StackId` (decisión del usuario, 2026-12-01)

Rama `fix/a09-1-validation-us-west-2`, creada desde `main` en `e665616` (tras `git fetch`). D-A09-10: habilitar Oregon manteniendo Virginia; misma instancia y modelo. Contrato: [§1.1 de la validación AWS](a09-1-aws-validation-automation.md#11-región).

**Antecedente (evidencia local del operador, leída el 2026-12-01).** Las corridas `a09-1-g6e-q8-001` a `004` del 2026-11-25, una por AZ (`us-east-1a` a `d`), terminaron con `failed: stack …: DELETE_COMPLETE []` y limpieza verificada. Leídos por el `StackId` guardado en su registro de propiedad, los eventos de los cuatro stacks eliminados dan la misma causa: `Host CREATE_FAILED`, «We currently do not have sufficient g6e.xlarge capacity in the Availability Zone you requested». Ninguna instancia arrancó; no queda ningún stack de validación ni instancia G en `us-east-1` (quedan los cuatro registros de propiedad en SSM, sin costo).

**Qué cambió.**
- **Región única** (E-A09-36): `aws.region` de la solicitud ∈ {`us-east-1`, `us-west-2`} (claves de `manifest.json aws.on_demand_usd_per_hour.regions`); la sesión AWS se liga a esa región y la heredan boto3, SSM, CloudFormation, Scheduler, `gpu-validation.py`, `ssm-run.sh`, el túnel y el controlador. Cruces de región rechazados antes de escribir (AZ, VPC, subred, AMI, `StackId` del stack base y del reutilizado, salidas IAM del stack base, región de boto3).
- **Stack base en ambas regiones** (E-A09-37): regla `SupportedRegions`; nombres IAM sin cambios en `us-east-1` y con sufijo `-us-west-2` en Oregon (condición `UnsuffixedIamNames`); `setup` y el plan detectan nombres IAM ocupados fuera del stack antes de desplegar. La plantilla del host solo cambia en una descripción (regenerada; *user data* sin cambios).
- **Tarifa regional verificada** (E-A09-38): el manifiesto guarda la tarifa por región; `check` calcula el peor caso con la de la región; el preflight la contrasta con la Price List API (endpoint `us-east-1`, filtrada por región) y rechaza si AWS cobra más. La DLAMI se resuelve en la región.
- **Diagnóstico por `StackId`** (E-A09-39): el `StackId` de `CreateStack` se guarda y el estado y los eventos se leen por él (también tras `--on-failure DELETE`); la causa raíz va al mensaje del fallo y los eventos a `stack-events.json`.

**Evidencia S (AWS simulado, macOS).** El `aws` falso ahora separa el estado por región (los ids de una región no existen en otra; IAM global con detección de nombres ocupados; un stack borrado se encuentra por `StackId` y no por nombre, con sus eventos; Price List API solo en su endpoint). Pruebas nuevas en `test_aws_validation.py`: regiones admitidas = tarifa del manifiesto = regla de la plantilla; techo de gasto con la tarifa de la región; corrida completa en `us-west-2` con todas las llamadas (hijos y host incluidos) en esa región salvo la Price List API, boto3 en `us-west-2`, roles y límite sufijados y el controlador con `region = "us-west-2"`; coexistencia de los stacks base de ambas regiones (Virginia sin cambios, ambos planes listos, `setup` de Virginia sin cambios); nombre IAM ocupado rechazado antes de desplegar; ocho rechazos de región o tarifa (VPC, subred y AMI de Virginia, salidas o `StackId` del stack base de Virginia, stack reutilizado de Virginia, tarifa de AWS mayor, tarifa ausente) sin escrituras; y la **regresión** del fallo de creación: causa `Host CREATE_FAILED` con el motivo de AWS, `stack-events.json`, `describe-stack-events` siempre por `StackId`, limpieza verificada (con la lectura por nombre anterior, la prueba falla con «no failed event found … does not exist»). `tests/test_a09_aws_validation_local.py` (raíz): nombres IAM evaluados en ambas regiones = los del orquestador y disjuntos; la regla admite exactamente las dos regiones; todo ARN no IAM de la plantilla base usa `${AWS::Region}`; ninguna región fija en el orquestador salvo el endpoint de precios y la región sin sufijo.

**Evidencia A (AWS real, solo lecturas, 2026-12-01, perfil del operador).** `validate-template` de `validation-base.yaml` en `us-east-1` y `us-west-2` y de `cloudformation.yaml` en `us-west-2`: válidas. `us-west-2`: identidad igual por la CLI y por boto3 en `us-west-2`; VPC por defecto con cuatro subredes por defecto (IP pública automática, salida por IGW); `g6e.xlarge` ofrecida en las cuatro AZ; cuota G/VT 4 vCPU, ninguna instancia G; ningún stack; DLAMI `20261120` de Amazon resuelta en la región; Price List API: 1,861 USD/h en `us-east-1` y `us-west-2` (vigencia 2026-11-01). `setup` (plan) de Oregon: stack base `absent`, `action: create`, nombres `-us-west-2`, `iam_conflicts: []`. `plan` de Oregon: rechazado porque el stack base no existe (salida 2, nada escrito); las demás lecturas del preflight, ejecutadas aparte con las mismas funciones (red, cuota, DLAMI, tarifa, stack e id libres): todas aprobadas, peor caso 8,22 USD ≤ 10. Cruce real: `setup` con la VPC de Virginia en una solicitud de Oregon → `VPC … not found in us-west-2` (salida 2); la DLAMI de Virginia en Oregon → `InvalidAMIID.NotFound`. `setup` (plan) del stack base de Virginia con la plantilla nueva: `ready: true`, `action: update` solo porque cambia el texto de la plantilla (regla y condición), sin recursos ni parámetros que cambien.

**No verificado / pendiente.** El stack base de Oregon no se desplegó (`setup --apply`, con autorización del usuario); por lo tanto ni `plan` completo ni `run` en Oregon. La capacidad real de `g6e.xlarge` en `us-west-2a` no se puede saber sin lanzar (Q-A09-08). `setup --apply` en Virginia (actualización sin cambios de recursos) no se ejecutó ni es necesario para correr allí. Linux local (Docker) no se ejecutó para este cambio. GitHub Actions no se ejecutó.

| Ambiente | Comando | Resultado |
|---|---|---|
| macOS | `cd deploy/inference/controller && uv run pytest -q -rs` | **186 aprobadas**, 1 omitida (guardia de inactividad: necesita `/proc/uptime`); `test_aws_validation.py`: 84 |
| macOS | `uv run pytest -q -rs` (raíz, SQLite) | **1074 aprobadas**, 615 omitidas (variantes PostgreSQL sin servidor y opcionales), 10 deseleccionadas (`dist`), 0 fallos; incluye `tests/test_a09_aws_validation_local.py` (11) |
| macOS | `uv run ruff check .`, `uv run ruff format --check src tests examples scripts deploy`, `uv run mypy` (raíz); `mypy`, `mypy --strict ../validation/aws_validation.py`, `ruff check` y `ruff format --check` del controlador | sin hallazgos |
| macOS | `python3 deploy/inference/aws/build_template.py --check`; `shellcheck -S warning` de `deploy/inference`; `deploy/inference/bin/a09-aws-validation check` (ejemplo y solicitudes locales); `python3 scripts/check_doc_links.py` | al día; sin hallazgos; 0 errores; `bad 0` |
| macOS | `uv build` (wheel y sdist) y `uv run python scripts/audit_artifacts.py dist/*` | construidos; 0 hallazgos; ningún archivo de `deploy/` en la wheel ni en el sdist |
| macOS | `uv run pytest -m dist -q` | 9 aprobadas, 1 omitida (PostgreSQL sin `CCE_TEST_POSTGRES_URL`) |

### 2.13 Alternativa de capacidad `g6e.2xlarge` (decisión del usuario, 2026-12-02)

Rama `fix/a09-1-g6e-2xlarge`, creada desde `main` en `0eccb24` (merge del PR #13, al día con `origin`). D-A09-11: una solicitud puede declarar la secuencia `g6e.xlarge` → `g6e.2xlarge` y una sola corrida la ejecuta. Contrato: [§1.2 de la validación AWS](a09-1-aws-validation-automation.md#12-alternativa-de-capacidad).

**Antecedente (evidencia local del operador, leída el 2026-12-02).** Con el stack base de Oregon ya desplegado (subred de `us-west-2b`), las corridas `a09-1-g6e-q8-usw2-001` (`us-west-2a`) y `usw2-002` (`us-west-2b`) terminaron con «timed out waiting for the instance of the stack (1200s)». Leídos por `StackId`, los eventos de ambas dicen `Host CREATE_FAILED: We currently do not have sufficient g6e.xlarge capacity in the Availability Zone you requested`, seguido de `DELETE_COMPLETE`: la espera no leía el fallo porque CloudFormation devolvía el `Host` sin `PhysicalResourceId`.

**Qué cambió.**
- **Host sin `PhysicalResourceId`** (E-A09-40): la espera de la instancia lee estado y eventos por `StackId` y termina con la causa en cuanto el stack falla (integra el parche local preparado para este caso, con su simulación y su regresión).
- **Manifiesto por tipo** (E-A09-42): `aws.instance_types.<tipo>` con vCPU, memoria, rol y tarifa por región; `aws.capacity_fallback` = `["g6e.xlarge", "g6e.2xlarge"]`; `aws.instance_type` sigue siendo el primario. `build_template.py` inserta las `AllowedValues` del `InstanceType` en la plantilla del host (regenerada: *user data* 13 849 de 16 384 bytes, sin cambios en el paquete del host); el stack base admite los mismos dos tipos.
- **Solicitud** (E-A09-41): `aws.instance_type` (cualquiera de los dos; flujo de una instancia sin cambios) o `aws.instance_types` (= la secuencia del manifiesto, sin `reuse`). `check` exige la tarifa de cada tipo en la región y el techo con el primero.
- **`plan`**: por intento, orden, vCPU, cuota libre y necesaria, tarifa verificada con la Price List API y peor caso; el primero debe estar listo; la alternativa puede quedar `blocked` (cuota, oferta, tarifa, presupuesto) sin rechazar el plan.
- **`run`**: intento 1 normal; ante un `StackCreationFailed`, la alternativa se considera solo si todos los `CREATE_FAILED` no cancelados son del `Host` con el mensaje de capacidad de ese tipo y AZ; luego `DELETE_COMPLETE` por `StackId`, ningún `DELETE_FAILED`, ninguna instancia ni volumen con la etiqueta del stack, el nombre libre y el diagnóstico repetido sobre los eventos finales; luego cuota, tiempo y presupuesto restante de la misma corrida, comprobados otra vez justo antes del `CreateStack` de la alternativa, tras el cambio de tipo del stack base (`precheck.json`); la alternativa figura `launched` solo cuando AWS acepta ese `CreateStack`. Antes de cada intento, si hace falta, el stack base cambia su `InstanceType` (verificado) y al final vuelve al primer tipo. Cualquier otro fallo detiene la corrida; cada tamaño, una vez. Informe: `INSTANCE TYPE`, `ALTERNATIVE` y `BASE STACK TYPE`; evidencia por intento en `attempts/<n>-<tipo>/` y `attempts.json`.
- **Corregido durante las pruebas**: la tarifa de la alternativa se comparaba con la del primario (la alternativa quedaba siempre bloqueada); la limpieza final de la corrida pisaba la del intento fallido (ahora `cleanup-run.json` aparte); `setup` leía `aws.instance_type` y fallaba con una solicitud de secuencia (lo detectó el `setup` real de solo lectura; regresión agregada); revisión del usuario sobre `0ce4f9e` (parche aplicado): la recomprobación de la cuota, el tiempo y el presupuesto se repite después del cambio de tipo del stack base, justo antes del `CreateStack` de la alternativa, y la alternativa no figura `launched` si el cambio de tipo falla.

**Evidencia S (AWS simulado, macOS).** El `aws` falso rechaza por capacidad los tipos indicados (o con otra causa: IAM, otra AZ, otro error), simula el rol de ejecución limitado al `InstanceType` del stack base (lanzar otro tipo falla como IAM), un borrado `DELETE_FAILED` con el volumen restante y eventos ilegibles; las ofertas, las CPU y las tarifas son por tipo. Pruebas nuevas en `test_aws_validation.py` (14 funciones, 27 casos, dos de ellas de la revisión del usuario sobre `0ce4f9e`, más los dos casos de la regresión del `Host` sin id en la prueba del fallo de creación): los dos tamaños en el manifiesto, las plantillas y el generador; secuencias inválidas; un solo tipo con cualquiera de los dos; `setup` de una solicitud de secuencia (regresión); `plan` con la alternativa bloqueada sin cuota o sin presupuesto; éxito del primario sin segundo lanzamiento ni cambio del stack base; rechazo de capacidad y éxito de la alternativa (`delete` y `keep-stopped`: un solo `cloudformation deploy` hacia `g6e.2xlarge`, verificado, y otro de vuelta a `g6e.xlarge`; misma AZ y subred; plazo y watchdog de la corrida); alternativa omitida por cuota, presupuesto o tiempo; limpieza fallida del primer intento (salida 5, o salida 1 si la limpieza de la corrida la recupera; sin alternativa en ambos casos); fallos que no la habilitan (IAM, otro fallo de creación, capacidad de otra AZ, eventos ilegibles, bootstrap, offload parcial); cada tamaño una vez; el rol de ejecución solo lanza el tipo del stack base. `tests/test_a09_aws_validation_local.py`: `AllowedValues` del stack base = tipos del manifiesto, predeterminado `g6e.xlarge`.

**Evidencia A (AWS real, solo lecturas, 2026-12-02, perfil del operador).** `us-west-2`: `g6e.xlarge` (4 vCPU, 32 GiB) y `g6e.2xlarge` (8 vCPU, 64 GiB, L40S) ofrecidas en las cuatro AZ; Price List API: 1,861 y 2,24208 USD/h en `us-east-1` y `us-west-2` (vigencia 2026-11-01), iguales al manifiesto; cuota G/VT 4 vCPU, con el aumento a 8 en `CASE_OPENED` (pedido por el usuario el 2026-12-02); ninguna instancia G; solo el stack base (`UPDATE_COMPLETE`, `InstanceType` `g6e.xlarge`, subred de `us-west-2b`). Solicitud nueva de Oregon **fuera de Git** (id nuevo, `us-west-2c`, subred por defecto de la AZ verificada: VPC por defecto, IP pública automática, ruta `0.0.0.0/0` activa por IGW; secuencia de los dos tipos; 240 min; `max_spend_usd` 10; `keep-stopped`): `check` sin errores; `setup` (plan): `action: update`, `parameters_changed: [SubnetId]` y plantilla distinta (las `AllowedValues` nuevas), sin recursos a agregar o quitar, sin confianza federada ni conflictos IAM; `plan`: rechazado (salida 2, nada escrito) hasta `setup --apply`. Las demás lecturas del preflight, con las mismas funciones: red aprobada; `g6e.xlarge` lista (4 vCPU libres, peor caso 8,22 USD ≤ 10); `g6e.2xlarge` ofrecida en la AZ, tarifa verificada, peor caso 9,90 USD ≤ 10, **bloqueada por cuota** (necesita 8 vCPU). Id y nombre del stack libres.

**No verificado / pendiente.** `setup --apply` en Oregon (subred de `us-west-2c` y plantilla nueva; requiere la autorización del usuario) y, por lo tanto, `plan` completo y `run`. La alternativa necesita la cuota de 8 vCPU. Un cambio real del `InstanceType` del stack base durante una corrida (y la propagación de IAM tras él, con 30 s de espera), un lanzamiento real de `g6e.2xlarge` y la capacidad real de ambos tipos en `us-west-2c` (Q-A09-08). Linux local (Docker) no se ejecutó para este cambio. GitHub Actions no se ejecutó.

| Ambiente | Comando | Resultado |
|---|---|---|
| macOS | `cd deploy/inference/controller && uv run pytest -q -rs` | **216 aprobadas**, 1 omitida (guardia de inactividad: necesita `/proc/uptime`); `test_aws_validation.py`: 114 (tras la corrección de la revisión) |
| macOS | `uv run pytest -q -rs` (raíz, SQLite) | **1074 aprobadas**, 615 omitidas (variantes PostgreSQL sin servidor y opcionales), 10 deseleccionadas (`dist`), 0 fallos; incluye `tests/test_a09_aws_validation_local.py` (11) |
| macOS | `uv run ruff check .`, `uv run ruff format --check src tests examples scripts deploy`, `uv run mypy` (raíz); `mypy`, `mypy --strict ../validation/aws_validation.py`, `ruff check` y `ruff format --check` del controlador | sin hallazgos |
| macOS | `python3 deploy/inference/aws/build_template.py --check`; `shellcheck -S warning` de `deploy/inference`; `deploy/inference/bin/a09-aws-validation check` (ejemplo y las siete solicitudes locales, incluidas las de un solo tipo anteriores); `python3 scripts/check_doc_links.py` | al día; sin hallazgos; 0 errores; `bad 0` |
| macOS | `uv build` (wheel y sdist) y `uv run python scripts/audit_artifacts.py dist/*` | construidos; 0 hallazgos; ningún archivo de `deploy/` en la wheel ni en el sdist |
| macOS | `uv run pytest -m dist -q` | 9 aprobadas, 1 omitida (PostgreSQL sin `CCE_TEST_POSTGRES_URL`) |

### 2.14 Limpieza corregida y buscador de capacidad (encargo del usuario, 2026-12-07)

Rama `fix/a09-1-capacity-retries`, desde `main` en `52af50e`. Contrato: [§1.3, §1.4 y §12 de la validación AWS](a09-1-aws-validation-automation.md#12-buscador-de-capacidad).

**Limpieza (`c757280`, E-A09-55).** En las corridas reales 003 y 004, EC2 rechazó ambos tamaños por capacidad y CloudFormation empezó a borrar el stack; con `keep-stopped`, el validador informó `CLEANUP FAILED` durante `DELETE_IN_PROGRESS` y dejó el stack base en `g6e.2xlarge`. Ahora espera por `StackId` con un plazo, verifica que no queden instancias ni volúmenes, retira la clave y el registro de propiedad si siguen siendo suyos y recién entonces restituye el stack base. Regresiones: borrado en curso durante varios sondeos con ambos tamaños rechazados, `DELETE_FAILED`, plazo vencido y nombre reutilizado por otro intento.

**Buscador y Spot (D-A09-12, E-A09-56 a 59).** Comando `a09-capacity-search`; `aws.purchase_option` en la solicitud; launch template Spot `one-time` en la plantilla del host; permisos acotados en el stack base; bloqueo local compartido por los dos comandos.

**Evidencia S (AWS simulado, macOS).** `test_capacity_search.py` cubre la secuencia completa con cambios de zona, región y modalidad y vuelta al principio; el intervalo contado después de la limpieza; el presupuesto acumulado, también entre ejecuciones; el éxito y la validación fallida que detienen la búsqueda; modalidad sin cuota y nada elegible; rechazos que continúan y errores que detienen; el bloqueo entre procesos; Ctrl+C en la espera y durante un intento; la recuperación de procesos perdidos y de una limpieza sin verificar; y la interrupción Spot. `test_aws_validation.py` agrega Spot y los tipos de rechazo.

**Evidencia A (AWS real, solo lecturas, 2026-12-07).** `validate-template` aceptó ambas plantillas. Cuota G/VT: Spot 0 en `us-east-1` y `us-west-2`; bajo demanda, 4 y 8 vCPU. `AWSServiceRoleForEC2Spot` no existe. Tarifas de gp3, IPv4 pública y NAT leídas con la Price List API. `a09-capacity-search plan` con las ocho AZ ya usadas en las solicitudes locales: 12 combinaciones elegibles bajo demanda; `g6e.2xlarge` en `us-east-1` y todo Spot, no elegibles por cuota. Todas requieren actualizar antes el stack base (plantilla nueva).

**No verificado / pendiente.** Nada se lanzó ni se cambió en AWS. Faltan la limpieza corregida y el buscador contra AWS real, los permisos IAM efectivos de Spot, una interrupción real y la validación de Q8_0. Linux local y GitHub Actions no se ejecutaron para este cambio.

| Ambiente | Comando | Resultado |
|---|---|---|
| macOS | `cd deploy/inference/controller && uv run pytest -q -rs` | **280 aprobadas**, 1 omitida (guardia de inactividad: necesita `/proc/uptime`). Después se agregó el nombre del stack base por región y se repitió solo `test_capacity_search.py`: **37 aprobadas** |
| macOS | `uv run pytest -q -rs` (raíz, SQLite) | **1193 aprobadas**, 670 omitidas (PostgreSQL sin servidor y opcionales), 16 deseleccionadas, 0 fallos |
| macOS | ruff, formato y mypy de la raíz y del controlador; `mypy --strict` de `aws_validation.py` y `capacity_search.py` | sin hallazgos |
| macOS | `build_template.py --check`; ShellCheck de `deploy/inference`; `check` de los dos comandos; `check_doc_links.py` | al día; sin hallazgos; 0 errores; `bad 0` |

### 2.15 Cierre del buscador (encargo del usuario, 2026-12-07)

Sobre `ee94846`, misma rama (E-A09-60). Antes, si la validación pasaba y la restitución del stack base fallaba, el buscador solo advertía y podía salir con 0. Además, si el proceso se perdía durante el borrado, o justo después de registrar el intento, repetir la sesión podía lanzar otra GPU. Contrato: [§12](a09-1-aws-validation-automation.md#12-buscador-de-capacidad). El ejemplo usa ahora `after_run: delete`.

**Evidencia S (AWS simulado, macOS).** Casos nuevos en `test_capacity_search.py`: éxito con borrado, stack base restituido y salida 0; restitución fallida (validación aprobada y no aprobada) con salida 6, repetición sin lanzamientos y, una vez posible, salida original con un único `deploy`; validador cortado durante su limpieza; `keep-stopped` con éxito y restitución posterior al borrar la instancia.

| Ambiente | Comando | Resultado |
|---|---|---|
| macOS | `cd deploy/inference/controller && uv run pytest -q -rs tests/test_capacity_search.py` | **42 aprobadas** |
| macOS | `uv run pytest -q -rs tests/test_aws_validation.py` (el validador cambió) | **144 aprobadas** |
| macOS | ruff, formato, mypy y `mypy --strict` de los dos scripts de validación; `git diff --check` | sin hallazgos |

No se repitieron la suite completa del controlador ni la de la raíz, salvo `tests/test_a09_aws_validation_local.py`. Nada se lanzó ni se cambió en AWS.

### 2.16 Formato de las fechas del watchdog (encargo del usuario, 2026-12-07)

Rama `fix/a09-1-watchdog-date-format`, desde `main` en `d7ed0a1` (E-A09-61).

**Evidencia A (AWS real, búsqueda ejecutada por el usuario; eventos y parámetros leídos de su evidencia local).** Tras 26 rechazos por capacidad, el intento 27 lanzó una `g6e.xlarge` Spot en `us-west-2b`. El `Host` llegó a `CREATE_COMPLETE` y el `Watchdog` a `CREATE_FAILED`: `Invalid request provided: EndDate needs to follow the format yyyy-MM-ddTHH:mm:ss.SSSZ`. El stack se borró, la instancia quedó `terminated` y los dos stacks base volvieron a sus parámetros, todo verificado por el buscador. La validación no se ejecutó.

**Causa.** El orquestador calculaba bien los instantes, pero los convertía con `iso()`, que termina en segundos (`…:SSZ`). Ese texto viajaba sin cambios: parámetros `WatchdogStart` y `WatchdogEnd` de `CreateStack`, cuyo `AllowedPattern` admitía solo esa forma, y de ahí por `!Ref` a `StartDate` y `EndDate`. El formato nunca tuvo milisegundos; no se perdían en el camino. On-Demand y Spot comparten ese código, así que ambos fallaban; antes no se vio porque ninguna creación había pasado del `Host`. El simulador aceptaba cualquier fecha.

**Corrección.** `schedule_date()` emite `…:SS.000Z` para el schedule del stack y para el propio de `reuse`; el `AllowedPattern` exige los milisegundos. Los instantes, los plazos, la acción del watchdog, la limpieza y el presupuesto no cambian.

**Evidencia S (AWS simulado, macOS).** El `aws` falso valida el `AllowedPattern` en `CreateStack` y el formato en el recurso, con la instancia ya lanzada. Regresiones en On-Demand y Spot: valores exactos enviados a CloudFormation (reserva + límite + 15 min, y 3 h más); el código y el patrón anteriores reproducen el rechazo observado, con limpieza verificada; con la plantilla nueva, la fecha anterior se rechaza sin lanzar nada. Además, las fechas de `reuse` y una sesión del buscador detenida por un error inesperado, que sigue con su saldo y su próxima combinación. Sin la corrección, las pruebas de valores exactos fallan con el mensaje de AWS.

| Ambiente | Comando | Resultado |
|---|---|---|
| macOS | `cd deploy/inference/controller && uv run pytest -q -rs` | **293 aprobadas**, 1 omitida (guardia de inactividad: necesita `/proc/uptime`); incluye `test_aws_validation.py` (148) y `test_capacity_search.py` (43) |
| macOS | `uv run pytest -q tests/test_a09_aws_validation_local.py` | **14 aprobadas** |
| macOS | ruff, formato y mypy; `build_template.py --check`; `check` de los dos comandos; `check_doc_links.py` | sin hallazgos; al día; 0 errores; `bad 0` |
| AWS real, solo lecturas | `validate-template` de `cloudformation.yaml`; esquema público de `AWS::Scheduler::Schedule` (`describe-type`) | aceptada; los permisos que pide su creación y su borrado ya están en el rol de ejecución |

**No verificado.** La creación real del schedule con las fechas corregidas: `validate-template` no ejecuta el recurso. No se lanzó ni se cambió nada en AWS. Linux local y GitHub Actions no se ejecutaron para este cambio.

### 2.17 Evidencia de la carga en GPU (encargo del usuario, 2026-12-08)

Rama `fix/a09-1-gpu-offload-evidence`, desde `7b7a97e` (§2.16, todavía sin merge en `main`). E-A09-62 y E-A09-63.

**Evidencia A (AWS real, búsqueda ejecutada por el usuario; leída de su evidencia local).** El intento 28 lanzó una `g6e.2xlarge` Spot en `us-west-2b`. El stack llegó a `CREATE_COMPLETE` con el schedule del watchdog: **las fechas de E-A09-61 quedan verificadas en AWS real**. El bootstrap instaló el runtime `b12329` (CUDA 13.5) y el Q8_0 verificado, y `llama-server` registró `model loaded`. La corrida se detuvo antes del benchmark con `no_evidence`; instancia terminada y limpieza verificada.

**Causa.** El servidor corría con `verbosity = 3`, el valor por defecto. En el commit fijado, `common_log_get_verbosity` asigna el nivel 4 a los mensajes INFO de libllama, entre ellos los de `load_tensors`. La línea que exigía el validador **no podía aparecer nunca**, con GPU o sin ella. El journal se capturó completo y la expresión del parser coincide con el texto de `b12329`: no fue un recorte ni un mensaje mal interpretado. El simulador imprimía la línea sin mirar el nivel.

**Qué no se puede saber del intento 28.** Si los pesos estaban en la GPU. No se guardó `nvidia-smi` ni ninguna línea de buffers, y la instancia ya no existe.

**Defectos relacionados, corregidos en el mismo cambio.**

- `offloaded N/N` repite lo pedido: con `--device none`, un `llama-server` real la imprime completa con todos los pesos en `CPU_Mapped`. El criterio anterior habría aprobado ese caso.
- Sin dispositivo CUDA, `b12329` no imprime la línea: se confundía con falta de evidencia.
- Con nivel 4, una carga puede superar los 24 000 caracteres que devuelve Run Command: las líneas se extraen en el host.
- El nivel 4 registra los últimos cuatro caracteres de la API key: `run-server.sh` descarta esa línea.

**Evidencia A (sin GPU NVIDIA ni AWS).** `llama-server` de Homebrew (`0.7.0`, build 11669, Metal; no es `b12329`) con un GGUF sintético, a través del `run-server.sh` real: nivel 3 sin líneas de carga, nivel 4 con ellas; carga parcial y `--device none` clasificadas bien; ni la clave ni el prompt en el log; parada con salida 0. Ubuntu 24.04 con systemd real en Docker local (arm64), el paquete real de la plantilla y un `llama-server` simulado: sin CUDA, `bootstrap.sh` termina antes de descargar; con CUDA, la unidad arranca, reinicia y se detiene bien con el filtro del log. La cabecera del GGUF fijado (solo lectura) da 64 bloques más la salida (65 capas) y `token_embd` de 1288 MiB.

**Evidencia S (AWS simulado, macOS).** El simulador reproduce el nivel de log, el límite de Run Command y la línea de la clave. Regresiones en On-Demand y Spot: el fallo del intento 28, sin evidencia, parcial, CPU y CPU con `65/65`; cada una falla antes del benchmark, guarda el diagnóstico antes de borrar o terminar, no deja la clave en ningún archivo y verifica la limpieza y el watchdog. Además: CUDA no disponible en el bootstrap, diagnóstico ilegible que no bloquea la limpieza y 17 logs del parser.

| Ambiente | Comando | Resultado |
|---|---|---|
| macOS | `cd deploy/inference/controller && uv run pytest -q -rs` | **324 aprobadas**, 1 omitida (guardia de inactividad: necesita `/proc/uptime`); incluye `test_aws_validation.py` (159), `test_capacity_search.py` (43) y `test_gpu_validation.py` (35) |
| macOS | `uv run pytest -q tests/test_a09_aws_validation_local.py` | **14 aprobadas** |
| macOS | ruff, formato y mypy; `shellcheck -S warning`; `build_template.py --check`; `check` de los dos comandos; `check_doc_links.py` | sin hallazgos; al día; 0 errores; `bad 0` |

**No verificado.** En GPU real: que `check-gpu.sh` vea la L40S con las restricciones de la unidad, las líneas de `load_tensors` de `b12329` con CUDA y el reparto de memoria previsto. No se lanzó ni se cambió nada en AWS. GitHub Actions no se ejecutó para este cambio.

### 2.18 Salida truncada del primer trabajo por demanda (encargo del usuario, 2026-12-08)

Rama `fix/a09-1-watchdog-date-format`, sobre `0e5820f` (incluye §2.16 y §2.17). E-A09-64 y E-A09-65.

**Evidencia A (AWS real, búsqueda ejecutada por el usuario; leída de su evidencia local).** El intento 33 lanzó una `g6e.xlarge` On-Demand en `us-west-2a`. **Verificado en GPU real por primera vez:** `check-gpu.sh` vio la L40S; las dos cargas (provisión y arranque por demanda) dieron `offloaded 65/65`, 25 972 MiB en `CUDA0` y 1288 MiB en el host; el trabajo encendió la instancia y el canario verificó la disponibilidad en 229 s. El trabajo terminó en `output_invalid:output_truncated` y la campaña no empezó. Limpieza verificada. **Sigue sin haber ninguna medición de los perfiles.**

**Confirmado.**

- La señal es `finish_reason = "length"` de `llama-server`: `LlamaClient` la traduce a `output_truncated` y el ejecutor a `output_invalid:output_truncated`.
- El límite fue `max_tokens` del trabajo: 3072 tokens generados de 3072, en 129 s (23,7 tokens/s).
- No intervinieron la ventana de contexto (46 tokens de prompt, 3117 de 8192, `truncated = 0`) ni el plazo de 180 s.
- El esquema del trabajo admitía una respuesta sin fin: arreglo sin `maxItems` y strings sin `maxLength`.

**Inferido, no observado.** Que el razonamiento se cortó en 512 y los otros 2500 tokens, aproximadamente, fueron un JSON que no cerraba. Lo apoyan el muestreador de `b12329` y la corrida externa (mismo build y presupuesto; Q4_K_M, otro prompt y otro esquema, también sin máximos): sus 175 respuestas terminaron en `stop` con 514 a 652 tokens. Las líneas que lo habrían mostrado existían en el nivel 4 y quedaron en el tramo recortado del log: el progreso, una línea cada 3 s, ocupó el final.

**No se puede saber del intento 33.** Qué escribió el modelo: un string interminable, elementos repetidos u otra cosa. La respuesta no se guarda y el detalle del error estaba vacío.

**Corrección.** El trabajo y `measure.py`, que tenía el mismo defecto y era el paso siguiente, usan esquemas finitos. `max_tokens`, el contexto y el presupuesto de razonamiento no cambian. Una salida truncada se sigue rechazando, y `structured_result` ahora exige `stop` y todos los campos. Instrumentación en E-A09-65.

**Evidencia A (sin GPU NVIDIA ni AWS).** `llama-server` de Homebrew (build 11669, no es `b12329`) con los argumentos del servicio, un GGUF sintético y sesgos que le impiden cerrar strings o arreglos. Con el esquema del intento 33: `length`, 3072 tokens, 511 caracteres de razonamiento y 2552 de JSON abierto, `truncated = 0`. Con los esquemas nuevos: `stop` y JSON válido, con 581 a 871 tokens. Es un modelo sin entrenar: prueba el mecanismo, no qué hará Qwen. Las reglas de la gramática se leyeron en el código del commit fijado.

**Evidencia S (simulado, macOS).** El servidor simulado puede no cerrar nunca una respuesta. Con el código anterior, la secuencia completa falla como el intento 33; con el nuevo, termina validada con arranque por demanda. Además: cota de la respuesta más larga de cada esquema, detalle sin contenido, respuestas incompletas rechazadas y las líneas del razonamiento conservadas en el log.

| Ambiente | Comando | Resultado |
|---|---|---|
| macOS | `cd deploy/inference/controller && uv run pytest -q -rs` | **335 aprobadas**, 1 omitida (guardia de inactividad: necesita `/proc/uptime`) |
| macOS | `uv run pytest -q tests/test_a09_aws_validation_local.py` | **14 aprobadas** |
| macOS | ruff, formato y mypy; `shellcheck -S warning`; `build_template.py --check`; `check` de los dos comandos; `check_doc_links.py` | sin hallazgos; al día; 0 errores; `bad 0` |

**No verificado.** Que Qwen Q8_0 cierre el trabajo en GPU real y toda la campaña de perfiles. No se lanzó ni se cambió nada en AWS. GitHub Actions no se ejecutó para este cambio.

### 2.19 Validación en GPU real (2026-12-08)

**Evidencia G (AWS real; búsqueda `q8-search-02` ejecutada por el usuario, leída de su evidencia local).** Trece rechazos por capacidad y, en el intento 14, una `g6e.2xlarge` **Spot** en `us-west-2b`: salida 0, validación aprobada y limpieza verificada. NVIDIA L40S (46 068 MiB), driver 620.70.10, Ubuntu 24.04.5, llama.cpp `b12329` (CUDA 13.5).

- **Artefacto.** Q8_0 descargado en el host: 28 595 762 752 bytes y el SHA-256 del manifiesto.
- **Pesos en GPU.** Todas las cargas dieron `offloaded 65/65`, con 25 972 MiB en `CUDA0`. Los otros 1288 MiB son los embeddings de entrada, que llama.cpp deja siempre en el host.
- **Trabajo estructurado.** Un trabajo durable pasó por el controlador y terminó en `succeeded`, con `stop`, 522 tokens y todos los campos del esquema. El contenido era inventado (para un texto sin datos respondió una categoría y cuatro entidades): prueba el camino, no la calidad.

Campaña con 20 solicitudes por corrida (6 en la de sobrecarga), prompts de unos 1800 tokens y salida estructurada: todas terminaron sin errores ni cortes.

| Perfil | Veredicto | Mediana por solicitud | Generación | Pico de VRAM (libre) |
|---|---|---|---|---|
| `reference-8k-1slot`, 1 a la vez | `pass` | 24,0 s (p95 24,1 s) | 23,5 tokens/s | 27 309 MiB (18 759) |
| `reference-8k-1slot`, 3 a la vez (cola) | `pass` | 71,3 s | 23,5 tokens/s | 27 309 MiB (18 759) |
| `candidate-16k-1slot`, 1 a la vez | `pass` | 24,0 s | 23,6 tokens/s | 27 829 MiB (18 239) |
| `candidate-16k-2slot` (8k por slot), 1 a la vez | `pass` | 24,0 s | 23,6 tokens/s | 27 971 MiB (18 097) |
| `candidate-16k-2slot`, 2 a la vez | `pass` | 27,0 s | 39,5 tokens/s en total | 27 973 MiB (18 095) |

- **Memoria del host.** Pico de 11,6 GiB de RAM usada.
- **Arranque.** Primera instalación: 161 s hasta la instancia, 228 s hasta SSM y 825 s hasta terminar el bootstrap, con la descarga. Reinicio del servidor con los pesos en la caché de páginas: 3,3 s de carga de pesos y 14,5 s hasta el canario verificado.
- **Límites.** Con 16k se admitieron 13 312 tokens de prompt; una entrada mayor que el contexto se rechazó con 400.
- **Limpieza.** Instancia terminada, stack en `DELETE_COMPLETE`, sin volúmenes ni solicitudes Spot, clave SSM borrada y stack base restituido. Comprobada otra vez con lecturas de AWS al preparar este cierre. Costo contado por la herramienta, como cota superior: 2,73 USD en la sesión.

Una instancia Spot se termina, no se detiene. El arranque por demanda desde `stopped` y la parada final por el controlador solo ocurrieron en el intento 33 de `q8-search-01` (§2.18), cuya validación no se aprobó. D-A09-13 deja ese ciclo fuera del alcance del cierre; **no figura como aprobado**.

### 2.20 Paridad de Q8_0 y sesión de cierre (2026-12-08)

**Evidencia G (AWS real; búsqueda `q8-search-03`, con gasto autorizado por el usuario hasta 17,27 USD; código `28f4858`, árbol limpio).** El intento 1 (`g6e.xlarge` On-Demand, `us-west-2a`) fue rechazado por capacidad. El intento 2 consiguió una `g6e.2xlarge` **Spot** en `us-west-2b`. En esa única instancia corrieron el trabajo estructurado, el perfil de referencia (`pass`), la paridad y la evaluación de A09-2, con `offloaded 65/65` en todas las cargas.

**Paridad.** Mismo corpus, prompt, parámetros y evaluador que la corrida externa, con las huellas del manifiesto. Son 50 casos en español y tres repeticiones, con el mismo resultado en las tres.

| | Q8_0 en L40S (este proyecto) | Q4_K_M en RTX 5090 (corrida externa, histórica) |
|---|---|---|
| **Casos estrictos** | **44/50** | 43/50 |
| Exactitud de categoría / macro-F1 | 0,94 / 0,936 | 0,92 / 0,916 |
| Entidades, estricto: precisión / recall / F1 | 0,944 / 0,927 / 0,936 | F1 0,936 |
| Negativos con falsos positivos | 0 de 25 | 0 de 25 |
| Latencia media por caso | 24,1 s | no comparable (otro hardware) |

Son artefactos y equipos distintos: cada resultado vale solo para el suyo, y un caso de diferencia sobre 50 no prueba que uno sea mejor. La paridad usa el prompt del benchmark, no el adaptador del motor. La calidad del motor la mide A09-2, cuyo veredicto es **`fail`** ([informe de A09-2 §8](a09-2-implementation-report.md#8-evaluación-con-q8_0-en-gpu-real-2026-12-08)).

**Costo.** 12,45 USD contados por la herramienta, como cota superior (0,01 del intento rechazado y 12,44 del aceptado), de los 17,27 autorizados. No es la factura de AWS.

**Limpieza.** La sesión terminó con salida 0. Lecturas independientes de AWS en las dos regiones lo confirmaron: instancia `terminated`, ningún volumen, solicitud Spot cancelada, los dos stacks de la sesión en `DELETE_COMPLETE`, sin schedules, clave de API de la corrida borrada de SSM y stacks base en `g6e.xlarge`. Quedan los registros de cada corrida en SSM, que impiden repetir un id. También quedan, de las corridas del 2026-11-25 y del 2026-12-02, seis claves de API sin servidor; no se tocaron.

### 2.21 Modificación posterior al cierre: credencial de la guardia y `EnableIdleGuard` (2026-12-15)

**Encargo.** Modificación puntual aprobada por el usuario después del cierre de A09 (D-A09-16), rama `fix/inference-idle-guard-security-and-configuration` desde `main` en `d386010`. No reabre A09: modelo, cuantización, runtime, perfiles, umbrales, resultados, controlador, buscador y validación no cambian; tampoco el paquete del motor (`src/`, versión `0.8.0rc1`, esquema, dependencias). Evidencia anterior (§2.1 a §2.20) sin cambios.

**1. Credencial en los argumentos de curl (E-A09-67).** `idle-guard.sh` construía el header con `curl -H "Authorization: Bearer $(head -n1 "$KEY_FILE")"`: la clave quedaba en el argv de curl, legible en `/proc/<pid>/cmdline` y con `ps` mientras corría, y en el paquete embebido en `cloudformation.yaml`. Se acreditó antes de corregir, con una clave sintética aleatoria que no se imprime: sobre el script de `d386010` (repositorio y copia embebida), 20 de las nuevas pruebas fallaron (macOS, curl 8.7.1): la clave estaba en el argv registrado de curl, en la traza de `bash -x`, y un CR dentro de la clave agregó un header `X-Injected`. La prueba `test_harness_detects_the_previous_implementation_exposing_the_key` conserva la línea anterior y comprueba que el arnés la detecta (argv registrado y, en Linux, `/proc`). Corrección: `read` y `printf` (builtins) y `curl -fsS -m 5 -H @-`; una clave vacía o con caracteres de control no se envía (métricas sin leer, aviso sin el valor); `xtrace` y `allexport` apagados dentro de la sustitución. Se conservan el límite de 5 s, el no seguimiento de redirecciones, el `|| true` de la lectura y todo el cálculo de inactividad, el estado y el apagado.

**2. `EnableIdleGuard` (D-A09-16, E-A09-68).** Parámetro `String`, `["true", "false"]`, predeterminado `"true"`; `GuardIdleMinutes` sigue en 120, 90 y 1440. La plantilla pasa `--enable-idle-guard ${EnableIdleGuard}` a `bootstrap.sh` (predeterminado `true`; otro valor, rechazado con los argumentos, antes de cambiar nada), que habilita y reinicia el servidor y después llama a `server/configure-idle-guard.sh`. Con `false`: unidades instaladas, timer deshabilitado y detenido, servicio *oneshot* detenido; nada lo vuelve a arrancar en un reinicio. Ningún otro recurso de la plantilla depende del parámetro (watchdog, Spot, comportamiento de apagado, volúmenes, IAM).

**Tamaño del *user data*** (`build_template.py --report`):

| | `d386010` | tras la corrección de la credencial | final |
|---|---|---|---|
| `bundle_b64_bytes` | 14 864 | 15 020 | 15 500 |
| `user_data_worst_case_bytes` (límite 16 384) | 15 465 (margen 919) | 15 621 (763) | **16 127 (257)** |
| `template_bytes` | 27 496 | 27 652 | 29 082 |

Para caber, la documentación nueva va en las cabeceras de los scripts (el generador no las embebe) y los mensajes embebidos son cortos. No se quitó ninguna verificación ni se tocó el límite. Dos generaciones seguidas dan el mismo archivo (SHA-256 `6660719f…4ede28`); `--check` al día. Una prueba compara cada archivo del paquete embebido con su fuente transformada por el generador, y las pruebas de la guardia y de la configuración ejecutan también la copia embebida.

**Evidencia** (S: simulada; ninguna prueba usa AWS, GPU, root ni un apagado real):

| Ambiente | Comando | Resultado |
|---|---|---|
| macOS (Apple M1, bash 3.2.57, curl 8.7.1, uv) | pruebas nuevas de la guardia sobre el script de `d386010`, antes de corregir | 20 fallidas, 29 aprobadas: exposición acreditada (argv, traza, header inyectado) |
| macOS | `cd deploy/inference/controller && uv run pytest -q -rs` (árbol final) | **480 aprobadas**, 3 omitidas (necesitan Linux: `/proc/uptime` y dos con `systemctl --root`), 0 fallos |
| macOS, línea base | la misma suite sobre una copia de `d386010` (`git archive`, sin repositorio) | 340 aprobadas, 1 omitida, 1 fallo ajeno: `checkout.commit` vacío porque la copia no es un repositorio git |
| Linux local (Docker `ubuntu:24.04`, aarch64; bash 5.2.21, curl 8.5.0, systemd 255, Python 3.12.3) | `tests/test_idle_guard.py`, `tests/test_idle_guard_config.py` y `test_idle_guard_dry_run`, con muestreo de `/proc` y `systemctl --root` reales | **142 aprobadas**, sin omisiones |
| Linux local (Docker `python:3.13-bookworm`, aarch64; bash 5.2.15, curl 7.88.1, Python 3.13.18) | suite completa del controlador (copia del árbol en un repositorio git temporal) | **481 aprobadas**, 2 omitidas (sin `systemctl` en la imagen; cubiertas en Ubuntu) |
| macOS | ruff, formato, mypy del controlador y de la raíz; ShellCheck `-S warning` de `deploy/inference`; `build_template.py --check`; `check` de la validación y del buscador sin credenciales; `tests/test_a09_aws_validation_local.py`; enlaces | sin hallazgos; `bad 0` |

**Hallazgo preexistente, no corregido (Q-A09-12).** El `BOOT` de la guardia oscila ±1 s: en Ubuntu 24.04 (Docker), 604 de 2000 muestras de la fórmula dieron el otro valor y 92 de 300 ejecuciones reales de la guardia, con contadores quietos, cambiaron `last_boot`; cada cambio con métricas legibles cuenta como actividad. Probablemente impide que la guardia apague un servidor sano e inactivo. Queda abierto para decisión del usuario.

**No verificado / pendiente.** Nada se ejecutó en AWS: ni `validate-template`, ni un stack, ni un arranque con `EnableIdleGuard=false` o `true`, ni la persistencia real tras un reinicio de EC2, ni un cambio del parámetro en un stack existente (actualizar el *user data* detiene y arranca la instancia y no reconfigura el host; documentado, no probado). El YAML se analizó solo localmente, lo que no prueba que CloudFormation acepte la plantilla. Los contenedores fueron `aarch64`; el host real es `x86_64`. GitHub Actions no ejecuta las pruebas del controlador. Los artefactos ya construidos de la candidata `0.8.0rc1` (paquete de despliegue incluido) no contienen este cambio; no se reconstruyeron.

### 2.22 Segunda ronda: identidad del arranque, NUL, systemd y `parity.sh` (2026-12-15)

**Encargo.** Tras su revisión independiente de la §2.21, el usuario autorizó en la misma rama cuatro correcciones acotadas (decisiones, rev. 24): Q-A09-12, claves con NUL, la verificación de systemd al deshabilitar y la clave de `bench/parity.sh`. Los límites de inactividad (120/90/1440), `EnableIdleGuard`, el controlador, la validación, el benchmark externo, el modelo, los hashes, el runtime y los resultados históricos no cambian; `src/`, `pyproject.toml` y `uv.lock` siguen idénticos a `d386010`. Evidencia anterior (§2.1 a §2.21) sin cambios.

**1. Identidad del arranque (Q-A09-12, E-A09-69).** Causa: `BOOT=$(( $(date +%s) - $(cut -d. -f1 /proc/uptime) ))` resta dos valores truncados a segundos; según la fracción del instante, el resultado alterna entre dos segundos dentro del mismo arranque. La guardia tomaba cada cambio por un reinicio, reiniciaba el estado y, con métricas legibles, contaba la ejecución como actividad. Corrección: la identidad es el `boot_id` del kernel (`/proc/sys/kernel/random/boot_id`) y el instante es `btime` de `/proc/stat`, ambos validados antes de usarlos; ya no se lee `/proc/uptime`. `btime` sola no alcanza porque se mueve si el reloj de pared salta (NTP); un salto así no reinicia nada. Un estado de la versión anterior (sin `last_boot_id`) se reinicia contando desde ahora, lo que solo puede retrasar un apagado. Si una de las fuentes falta o es inválida, la guardia sale con 1 antes de leer métricas, sin tocar el estado ni apagar; con systemd 255 real, el timer siguió disparando el servicio fallido (4 ejecuciones en 14 s con un intervalo de prueba de 3 s). No se agregó ninguna tolerancia.

Pruebas deterministas, con reloj controlado y sin apagado real (`CCE_GUARD_DRY_RUN=1` y un `systemctl` que solo registra):

- *Reproducción*: `LEGACY_GUARD`, la guardia de `d386010`, con la misma alternancia de un segundo que se midió en Linux, registra dos arranques distintos y nunca pasa de 0 min de inactividad en 150 min sin tráfico.
- *Misma línea de tiempo con la guardia corregida*: una sola identidad; inactividad de 0, 5, 10… 150 min; apaga desde los 120.
- *Bordes del límite*: 119 min 59 s, sin apagado; 120 min, apagado; 125 min, apagado.
- *Sin métricas*: la cuenta empieza en `btime`.
- *Actividad*: contadores que cambian o una solicitud en curso reinician la cuenta; `/health` no la toca (solo se mueven otras líneas).
- *Reinicio real*: un `boot_id` nuevo reinicia el estado, con métricas y sin ellas.
- *Salto del reloj*: con el mismo `boot_id`, no es un reinicio.
- *Estado de la versión anterior*: no adelanta ningún apagado.
- *Fuentes inválidas* (12 casos): falta el archivo, falta `btime`, `btime` vacío, con texto, negativo, repetido o con `$(…)`, y un `boot_id` faltante, vacío, mal formado, en mayúsculas o demasiado largo. En todos: salida 1, estado intacto, ninguna solicitud y ningún `poweroff`.

**2. Clave con NUL (E-A09-70).** `read` de bash descarta los NUL, de modo que `clave\0X-Injected: 1` llegaba como otra clave de aspecto válido. La prueba anterior lo admitía con una excepción. Ahora la guardia y `parity.sh` detectan un NUL en cualquier posición del archivo con `read -r -d ''` (builtin, sin procesos ni temporales) y no hacen la solicitud. La prueba no tiene excepción: seis variantes con NUL y las cuatro de caracteres de control exigen ninguna solicitud HTTP y ningún curl.

**3. Verificación de systemd (E-A09-71).** Con `false`, la condición anterior (`if is-enabled || is-active || is-active; then falla`) tomaba cualquier código distinto de cero como confirmación. Un error de comunicación con systemd, una consulta fallida o un estado `activating`/`deactivating` pasaban por «guardia desactivada». Ahora se compara el estado impreso con el exigido y se informa en stderr el valor visto. `failed` cuenta como «no en marcha»: con systemd 255 real, tras `systemctl stop`, el servicio de una ejecución fallida sigue en `failed`; sin aceptarlo, la configuración fallaría en ese caso.

**4. `bench/parity.sh` (E-A09-72).** La clave iba en el argv de `curl` hacia `/v1/models` y `LOCAL_LLM_API_KEY` se exportaba a todos los procesos del script. En el paquete externo solo `benchmark.py ejecutar` lee esa variable (para enviar el header); `proxy_esquema.py` reenvía `Authorization` y `evaluar` no la usa. Se comprobó con una búsqueda de texto en el código del ZIP, sin ejecutarlo ni modificarlo. Ahora `curl -H @-` recibe la clave por la entrada estándar y solo ese proceso recibe la variable. Un archivo de clave vacío, con caracteres de control o con NUL se rechaza con salida 2 antes de cualquier solicitud; un CRLF final se quita (antes rompía el header). Hashes, parámetros y criterios sin cambios.

**5. *User data* (E-A09-73).** El paquete ya no lleva las líneas que son solo comentario (salvo `# shellcheck` y el contenido de *here-documents*). Una prueba compara cada línea de código de cada script con su fuente, rechaza una línea quitada dentro de comillas y pasa `bash -n` por cada script embebido.

| | `d386010` | §2.21 | final |
|---|---|---|---|
| `bundle_b64_bytes` | 14 864 | 15 500 | 15 344 |
| `user_data_worst_case_bytes` (límite 16 384) | 15 465 (margen 919) | 16 127 (257) | **15 971 (413)** |
| `template_bytes` | 27 496 | 29 082 | 28 926 |

Dos generaciones seguidas dan el mismo archivo (SHA-256 `797ca92e…0b065ffc44`); `--check` al día; el paquete embebido coincide con las fuentes transformadas.

**Evidencia** (S: simulada; ninguna prueba usa AWS, GPU, root del host ni un apagado real; clave sintética aleatoria, nunca impresa):

| Ambiente | Comando | Resultado |
|---|---|---|
| macOS (Apple M1, bash 3.2.57, curl 8.7.1, uv) | pruebas nuevas sobre el código de `a191d3b` (copia con `git archive`), antes de corregir | **107 fallidas**: 10 de NUL (cinco de las seis variantes, en las dos copias), 42 de la identidad del arranque, 4 por el campo nuevo del estado (`last_boot_id`), 38 de systemd (30 de consultas fallidas con `false`, 4 de `activating`/`deactivating` tomados por apagado, 4 de `masked` con salida 0 aceptado con `true`) y 13 de `parity.sh` (clave en el argv de curl; con CRLF ni siquiera autenticaba). La reproducción de Q-A09-12 usa la fórmula anterior y pasa en ambos árboles |
| macOS | `cd deploy/inference/controller && uv run pytest -q -rs` (árbol final) | **611 aprobadas**, 5 omitidas (necesitan Linux: `/proc` real en tres, `systemctl --root` en dos; cubiertas en Ubuntu), 0 fallos |
| Linux local (Docker `ubuntu:24.04`, aarch64; bash 5.2.21, curl 8.5.0, systemd 255, Python 3.12.3) | guardia, configuración, `parity.sh` y `test_idle_guard_dry_run`, con `/proc` real | **275 aprobadas**, sin omisiones (sobre `git archive HEAD` y antes sobre el árbol de trabajo) |
| Linux local (Docker `ubuntu:24.04`), `/proc` y reloj reales, 300 ejecuciones seguidas con contadores quietos | fórmula anterior frente a la corregida | Anterior: el arranque registrado cambió en 8 de 300 ejecuciones y 4 contaron como actividad (en otra corrida, 5 y 3; en la §2.21, 92 de 300: la frecuencia depende de la fracción de segundo del arranque). Corregida: 0 cambios y 0 actividades, un solo `boot_id`. La prueba `test_real_proc_gives_one_identity_over_many_runs` repite este control con la guardia corregida dentro de la suite |
| Linux local (Docker `ubuntu:24.04` con systemd 255 como PID 1, contenedor desechable) | `configure-idle-guard.sh` real; el `ExecStart` de la guardia es un stub | `true`, `true`, `false`, `false`, `true`: todos con salida 0 y el estado pedido (`enabled/active` o `disabled/inactive`); `false` tras una ejecución fallida: servicio `failed`, aceptado; sin el socket de systemd: salida 1; timer con un servicio que falla: sigue disparando |
| Linux local (Docker `python:3.13-bookworm`, aarch64) | suite completa del controlador | **614 aprobadas**, 2 omitidas (sin `systemctl` en la imagen; cubiertas en Ubuntu); `git archive HEAD` en un repositorio git temporal |
| macOS | ruff, formato y mypy del controlador y de la raíz; ShellCheck `-S warning` de `deploy/inference`; `build_template.py` (`--check`, `--report`); `git diff --check`; enlaces | sin hallazgos |

**No verificado / pendiente.** Lo mismo que en la §2.21: nada se ejecutó en AWS. En particular, no se verificó en EC2 real (`x86_64`, AMI objetivo) que `btime` y el `boot_id` se comporten igual tras un *stop/start* de la instancia; los contenedores comparten el kernel de la VM de Docker. `parity.sh` no se ejecutó contra el ZIP real ni contra un servidor real.

### 2.23 Credencial con un entorno inicial no confiable (2026-12-15)

**Encargo.** Corrección puntual autorizada por el usuario tras su revisión de los ocho commits hasta `4ef0a60` (decisiones, rev. 25, E-A09-74). El usuario reprodujo el defecto con valores sintéticos.

**Causa.** Bash conserva el atributo de exportación de un nombre exportado cuando se le asigna otro valor, incluso si se declara `local`. Efectos:
- `idle-guard.sh`: con `key` exportada por el entorno, la clave llegaba al entorno de curl.
- `parity.sh`: con `KEY` exportada, llegaba al entorno de 16 procesos.
- `parity.sh` con `bash -a`: exportaba la clave.
- `parity.sh` con `bash -x`: escribía la clave en stderr.

**Corrección.** `read_metrics` hace `export -n key nul` después de `set +xa` y antes de leer la clave. `parity.sh` empieza con `set +xa` y `unset KEY whole LOCAL_LLM_API_KEY`. La entrega a curl por la entrada estándar y a `benchmark.py ejecutar` por asignación no cambia; tampoco la lógica de inactividad, systemd, autenticación, benchmark ni plantilla.

**Pruebas.** Scripts reales con una clave sintética que nunca se imprime, en cuatro variantes:
- entorno con `key`/`nul` (guardia) o `KEY`/`whole`/`LOCAL_LLM_API_KEY` (paridad) exportadas de antemano;
- `bash -x`;
- `bash -a`;
- `bash -x -a` combinado con las variables exportadas.

En cada variante se exige:
- la clave no aparece en ningún argv ni en stdout o stderr;
- ningún proceso recibe la clave en su entorno salvo `benchmark.py ejecutar`;
- la autenticación funciona.

Sobre el código de `4ef0a60` fallaron 8 de los 12 casos: los cuatro con variables exportadas de la guardia (repositorio y copia embebida) y los cuatro de `parity.sh`. Con la corrección pasan los 12.

**Tamaño.** `bundle_b64_bytes` 15 352; *user data* en el peor caso **15 979 de 16 384** (margen 405); plantilla 28 934 bytes. Dos generaciones dan el mismo SHA-256 (`27580106…ccdf3fc3`); `--check` al día.

| Ambiente | Comando | Resultado |
|---|---|---|
| macOS | `test_idle_guard.py`, `test_idle_guard_config.py`, `test_parity_key.py`, `test_model_selection.py`, `test_scripts.py` | **307 aprobadas**, 5 omitidas (necesitan Linux; cubiertas abajo), 0 fallos |
| Linux local (Docker `ubuntu:24.04`, con muestreo de `/proc`) | guardia, configuración, `parity.sh`, selección de modelo y `test_idle_guard_dry_run` | **304 aprobadas**, sin omisiones |
| macOS | ShellCheck `-S warning`, ruff, formato y mypy del controlador, `build_template.py --check`, `git diff --check` | sin hallazgos |

Sin AWS.

## 3. Trazabilidad AC-A09-1

| AC | Prueba / evidencia | Nivel | Resultado |
|---|---|---|---|
| 01 | metadatos HF (Q4_K_M; Q8_0 en §2.6); `test_install_model_verifies_hash_size_and_is_atomic`; `test_model_selection.py` | A, S | cumplido, también en G (§2.19) |
| 02 | descarga y hashes de los tarballs; instalación y `--version` en Linux x64; chequeo de `libgomp` | A | cumplido; driver 620.70.10 en G (§2.19) |
| 03 | `test_run_server_command_line_is_the_reference_profile`; `test_full_cycle_over_http` (forma de la solicitud) | S | cumplido |
| 04 | re-evaluación 43/43/43 con el evaluador sin cambios; ZIP fuera de Git | A | cumplido |
| 05 | `test_readiness_is_required_running_instance_is_not_enough`, `test_wrong_api_key_is_not_ready`, `test_full_cycle_over_http`; revisión 1: `test_readiness_gating.py` (7), `test_entering_ready_needs_a_verified_probe_before_the_deadline`, `test_failed_probe_closes_dispatch_and_verified_probe_reopens` | S | cumplido; canario real en G (§2.19) |
| 06 | `test_concurrent_requests_and_controllers_coordinate_one_start` (20 envíos, 4 controladores: 1 arranque efectivo, 1 llamada) | S | cumplido |
| 07 | `test_submit_is_durable_and_never_touches_the_cloud`, `test_readiness_never_reached_stops_the_host_and_keeps_work` | S | cumplido |
| 08 | `test_readiness_timeout_stops_retries_with_backoff_then_blocks` (300/600/1200 s, bloqueo, desbloqueo manual); e2e de readiness nunca alcanzada | S | cumplido |
| 09 | `test_inference_timeout_is_retried_and_does_not_change_readiness` | S | cumplido |
| 10 | `test_idle_stop_exactly_after_sixty_continuous_minutes` (3599 s / 3600 s), `test_idle_clock_restarts_with_work_and_ignores_health_checks` (1000 sondeos), `test_full_cycle_with_sixty_minute_idle_stop` | S | cumplido |
| 11 | `test_stop_decision_and_claims_are_serialized` (carrera aleatoria), `test_arrival_during_shutdown_is_kept_and_restarts`, regla pura equivalente | S | cumplido |
| 12 | `test_controller_crash_and_restart_resume_the_cycle`, `test_restart_in_the_middle_of_a_stop` | S | cumplido |
| 13 | `test_manual_stop_drains_active_work_and_keeps_pending`, `test_status_reports_instance_readiness_pause_and_idle_timer`, `test_cli_start_stop_status_cycle_with_a_simulated_host`, `test_resume_during_drain_with_active_work_revalidates_before_dispatch` | S | cumplido |
| 14 | `test_input_over_the_admitted_context_is_rejected_explicitly`, `test_work_beyond_capacity_waits_durably_in_the_queue`, `test_two_slots_admit_two_in_flight` | S | cumplido; límites reales en G (§2.19) |
| 15 | `validate-template` (también la plantilla regenerada para `g6e.xlarge` + Q8_0, 2026-11-20: válida, `CAPABILITY_IAM`, `InstanceType` = `g6e.xlarge`, `WeightsVolumeGiB` = 40); `test_cloudformation_template_is_generated_from_the_sources`; `test_template_selects_g6e_and_q8_0_with_a_volume_that_fits_it` | A, S | cumplido; stacks reales creados y borrados en G (§2.17 a §2.19) |
| 16 | `onprem/install.sh` revisado con shellcheck; mismo runtime/unidad; Q4_K_M por defecto: `test_existing_on_premise_q4_k_m_installation_keeps_working`, `test_on_premise_installer_defaults_to_q4_k_m_without_aws`, ciclo CLI `onprem-legacy-q4km` | D, S | cumplido en S; **pendiente** en hardware |
| 17 | `test_idle_guard_dry_run` | S (Linux) | cumplido en Linux; omitida en macOS. Desde §2.21, además `test_idle_guard.py` (script real, credencial) y `test_idle_guard_config.py` (`EnableIdleGuard`), en macOS y Linux; desde §2.22, identidad del arranque con reloj controlado (Q-A09-12) y 300 ejecuciones con `/proc` real en Linux |
| 18 | herramientas probadas contra el servidor falso; memoria en el host: `test_measure.py`; alias servido: `test_measurements_require_the_served_alias` | S | medido en G en `g6e.2xlarge` (§2.19), salvo el arranque desde `stopped`: fuera del alcance del cierre (D-A09-13), no aprobado |
| 19 | §2.19 (canario y trabajo estructurado), §2.20 (paridad) | G | cumplido: el camino funciona; la calidad se informa aparte |
| 20 | contrato §4.1–§4.2; API de precios | D, A | cumplido |
| 21 | parada protegida probada en simulación (`test_gpu_validation.py`); no se levantó GPU; `describe-instances` vacío | S | cumplido en S; en G, instancia Spot terminada y verificada (§2.19) |
| 22 | §5 | S | ver §5 |
| 23 | `test_measure.py` (17): host y muestras registrados; `unavailable` sin cifras; veredicto `incomplete`; revisión 2: corridas esperadas por perfil (ausente ⇒ `incomplete`, fallida ⇒ `fail` registrado) | S | cumplido; muestreo real en la L40S (§2.19) |
| 24 | `test_gpu_validation.py` (12) con `aws` simulado que rechaza Run Command en una instancia detenida; revisión 2: restitución verificada antes de la parada, fallo de restitución (EC2 detenida, perfil `not_restored`, no validada), interrupción durante la campaña | S | cumplido en S; en G, campaña y restitución del perfil (§2.19). Partir de `stopped` y la parada controlada: fuera del alcance del cierre (D-A09-13), no aprobado |
| 25 | `test_model_selection.py` (17), `test_scripts.py` (ciclos `aws-q8_0` y `onprem-legacy-q4km`), `test_gpu_validation.py` (alias del controlador y artefacto del host); metadatos HF de Q8_0 (§2.6) | S, A | cumplido; descarga y carga reales en G (§2.19) |
| 26 | `parity.sh` con `--model`, artefacto registrado y 43/50 aparte (revisión y prueba estática) | D, G | cumplido: §2.20 |
| 27 | §2.10 (reformulado por D-A09-09): `test_aws_validation.py` (corrida completa local, `plan` sin escrituras, reintento sin gasto, reutilización, rechazos del preflight, paridad local, offload); `test_gpu_validation.py` (offload); `tests/test_a09_aws_validation_local.py`; lecturas reales (`setup` plan, `plan`) | S, A | cumplido; corrida real completa en G, con Spot (§2.19) |
| 28 | §2.10: identidad única CLI/boto3/hijos y cuenta verificada antes de escribir (cuenta equivocada, CLI ≠ boto3, sin credenciales, perfil ambiguo), sin GitHub ni OIDC, stack base sin confianza federada y revocación del rol de CI en simulación, limpieza solo de lo propio, parada creada con la instancia, fallo de validación ≠ fallo de limpieza (`test_aws_validation.py`); IaC y árbol sin datos reales (`test_a09_aws_validation_local.py`); plan real del stack base | S, A | cumplido en S/A; revocación real aplicada y verificada (§2.11); en G, los roles permitieron la corrida y su limpieza (§2.19) |
| 29 | §2.14 y §2.15: `test_capacity_search.py`, `test_aws_validation.py` (Spot, rechazos y limpieza), `tests/test_a09_aws_validation_local.py` (sin Spot persistente, ejemplo ficticio) | S | cumplido; búsqueda real completa en G (§2.19). Una interrupción Spot real no ocurrió |

## 4. Receta de la validación en GPU real

**Con un comando local (§2.10).** Los pasos A y B se ejecutan desde la máquina del operador con `deploy/inference/bin/a09-aws-validation run --request <solicitud local>` ([validación AWS](a09-1-aws-validation-automation.md)), tras `plan` (solo lecturas) y, si hace falta, `setup --apply` (stack base). La receta manual de abajo sigue siendo válida y es la que el comando automatiza.

Objetivo: `g6e.xlarge` (L40S) + Q8_0, todos los pesos en GPU (D-A09-08); con la secuencia de §2.13, `g6e.2xlarge` (la misma L40S) si EC2 rechaza `g6e.xlarge` por capacidad (D-A09-11; solo por el comando local). Requiere cuota G/VT y capacidad en la región, la autorización de gasto del usuario en cada corrida y la red (Q-A09-03). Costo estimado: preparación (primer arranque con descarga de 28,6 GB) ≈ 0,5 h y validación 1,5–2,5 h de `g6e.xlarge` a 1,861 USD/h (≈ 3,7–5,6 USD en total), más EBS mientras exista el stack (≈ 14,6 USD/mes con 80 + 40 GiB). Usar solo el perfil AWS que indique el usuario. Todas las salidas van a un directorio **fuera del repositorio** (`$EV`). Herramientas del operador: AWS CLI v2, `session-manager-plugin`, `uv` y Python ≥ 3.13.

**A. Preparación (una sola vez; no es la validación).** Termina con la instancia **detenida**.

```bash
export AWS_PROFILE=<perfil> AWS_REGION=us-east-1 EV=$HOME/cce-a09-1-evidence; mkdir -p "$EV"
# A0. cuota G/VT: la solicitud ya está abierta; comprobar que la cuota aplicada sea >= 4 vCPU antes de seguir
aws service-quotas get-service-quota --service-code ec2 --quota-code L-DB2E81BA --query Quota.Value
# A1. API key en SSM (SecureString) y copia local 0600 para el controlador
umask 077; openssl rand -hex 32 > "$EV/api-key"
aws ssm put-parameter --name /cce/inference/api-key --type SecureString --value "file://$EV/api-key"
# A2. AMI fijada (registrar el id usado)
AMI=$(aws ssm get-parameter --name /aws/service/deeplearning/ami/x86_64/base-oss-nvidia-driver-gpu-ubuntu-24.04/latest/ami-id --query Parameter.Value --output text)
echo "$AMI" > "$EV/ami-id"
# A3. stack (VpcId, SubnetId, AZ y ClientCidr/ClientSecurityGroupId según Q-A09-03)
python3 deploy/inference/aws/build_template.py --check
python3 deploy/inference/aws/build_template.py --report   # g6e.xlarge, qwen3.6-27b-q8_0, pesos >= 30 GiB, user data < 16384
aws cloudformation deploy --stack-name cce-inference-a09 --template-file deploy/inference/aws/cloudformation.yaml \
  --capabilities CAPABILITY_IAM --parameter-overrides VpcId=vpc-… SubnetId=subnet-… AvailabilityZone=us-east-1a \
  AssignPublicIp=true ClientCidr=10.0.0.0/16 ImageId="$AMI" ServerProfile=reference-8k-1slot
aws cloudformation describe-stacks --stack-name cce-inference-a09 --query 'Stacks[0].Outputs' > "$EV/stack-outputs.json"
IID=$(aws cloudformation describe-stacks --stack-name cce-inference-a09 \
  --query "Stacks[0].Outputs[?OutputKey=='InstanceId'].OutputValue" --output text)
# A4. primer arranque: bootstrap (descarga y SHA-256 de 28,6 GB de Q8_0); esperar «units installed; server started»,
#     «model selected: qwen3.6-27b-q8_0» en el log y el servidor activo (la unidad verifica el artefacto antes de arrancar)
aws ssm start-session --target "$IID"   # en el host: tail -f /var/lib/cce-inference/bootstrap.log; systemctl is-active cce-inference
# A5. dejar la instancia DETENIDA: la validación parte de stopped
aws ec2 stop-instances --instance-ids "$IID"; aws ec2 wait instance-stopped --instance-ids "$IID"
# A6. operador: boto3 para el backend EC2 del controlador (entorno local, ignorado por Git)
uv sync --project deploy/inference/controller --extra aws
export CCE_PYTHON=$PWD/deploy/inference/controller/.venv/bin/python
```

**B. Validación (repetible; cada corrida con un estado del controlador nuevo).**

```bash
RUN=$EV/run-$(date -u +%Y%m%dT%H%M%SZ); mkdir -p "$RUN"
sed -e "s|^db_path = .*|db_path = \"$RUN/state.db\"|" \
    -e "s|^base_url = .*|base_url = \"http://127.0.0.1:18080\"|" \
    -e "s|^api_key_file = .*|api_key_file = \"$EV/api-key\"|" \
    -e "s|^instance_id = .*|instance_id = \"$IID\"|" \
    -e "s|^profile = .*|profile = \"$AWS_PROFILE\"|" \
    deploy/inference/controller/controller.aws.example.toml > "$RUN/controller.toml"
"$CCE_PYTHON" deploy/inference/bench/gpu-validation.py --config "$RUN/controller.toml" --instance-id "$IID" \
  --key-file "$EV/api-key" --evidence "$RUN" --parity-pkg /ruta/cawbase_resultados   # ZIP descomprimido, fuera de Git
echo "exit=$?"   # 0 validado · 1 falló/incompleta · 2 rechazada sin efectos · 130 interrumpida · 4 CLEANUP FAILED
# comprobación independiente al terminar, cualquiera haya sido la salida
aws ec2 describe-instances --instance-ids "$IID" --query 'Reservations[0].Instances[0].State.Name' --output text   # stopped
```

Qué hace `gpu-validation.py` (contrato §6.2) y qué deja en `$RUN`:

1. Verificación previa sin efectos (`preflight.json`, con el artefacto objetivo): instancia `stopped`, estado del controlador nuevo, evidencia fuera del repositorio, perfiles definidos (con sus slots), `model_alias` del controlador = alias de Q8_0 e intérprete del controlador (también para los procesos hijos).
2. Ciclo disparado por trabajo: túnel SSM (`tunnel.log`), `serve` (`controller.log`) y un worker (`worker.log`); encola un trabajo sintético (`job.json`) y exige el arranque por demanda, `running`, la readiness verificada por el canario real y el trabajo `succeeded` con salida estructurada completa (`job-cycle.json` con cómo terminó la generación, sus límites y conteos, y la línea de tiempo envío → pedido de arranque → `running` observado → `ready` → fin; `events.json`, `job-result.json`). Es la **prueba real de inferencia estructurada** (AC-A09-1-19) y la primera medición del **arranque en frío** desde EBS.
3. Hechos del host y línea de tiempo del arranque (`host-facts.json` con GPU, driver, CUDA, AMI, runtime, `CCE_MODEL_ID` y el registro de verificación del archivo servido, que debe coincidir con Q8_0 del manifiesto; `model-record.json`; `boot-timings.json` con arranque del kernel, inicio de la unidad, «loading model», «model loaded» y «listening»). Junto con `job-cycle.json` separan arranque EC2, arranque del SO, carga de pesos y tiempo hasta readiness.
4. Campaña con la instancia disponible, en el orden de `--profiles` (por defecto `reference-8k-1slot`, `candidate-16k-1slot`, `candidate-16k-2slot`): `load-P.json` (cambio de perfil y reinicio; memoria en el host), `limits-P.json`, `run-P-c1.json`, `run-P-c2.json` con dos slots, `run-P-overload.json` en el primero (3 a la vez sobre 1 slot: cola), `parity-P/` en el primero (calidad de Q8_0 con la metodología del ZIP y el artefacto registrado, aparte del 43/50 de Q4_K_M), y `verdict-P.json` sobre todos ellos (una medición fallida queda como `status: failed`, nunca se omite). Se detiene en el primer perfil que no pasa y lo registra como escalamiento (D-A09-05).
5. Con la instancia en `running`: perfil original restituido en `server.env` por Run Command y verificado (rige desde el próximo arranque).
6. Parada final por el controlador (`stop --wait`); siempre: restitución pendiente intentada antes de detener (si la instancia sigue `running`), instancia verificada `stopped`, `final-state.json` con el perfil y EC2 por separado, `summary.json`.

Criterios para elegir el predeterminado (fijados antes de medir; `measure.py verdict`, contrato §6.1): el perfil debe cargar con `--fit off` sin error de memoria, dejar ≥ 1024 MiB de VRAM libre en el pico **medido en el host** (memoria `unavailable` ⇒ veredicto `incomplete`, nunca `pass`), completar `limits` (prompt admitido con 3072 de salida) y **cada corrida esperada** (`c1`; `c2` con dos slots; `overload` en la referencia) sin errores ni `finish_reason = length` (corrida ausente ⇒ `incomplete`; fallida ⇒ `fail`); entre los que cumplan, se prefiere el que dé más contexto por solicitud con un slot; dos slots solo si la latencia mediana con concurrencia 2 no supera el doble de la de un slot. Si `reference-8k-1slot` no cumple, se aplica D-A09-05 (elevar al usuario). La paridad es evidencia preliminar (A09-2 hace la evaluación formal): se informa la diferencia con 43/50 sin ajustar nada.

## 5. Checks del repositorio

| Check | Resultado |
|---|---|
| `uv run ruff check .` (raíz, incluye `deploy/`) | sin hallazgos |
| `uv run ruff format --check src tests examples scripts deploy` | sin cambios |
| `uv run mypy` (paquete del motor) | sin hallazgos (113 archivos) |
| `uv run pytest -q -rs` con PostgreSQL 17 descartable (`cce_t_*`) y `CCE_REQUIRE_POSTGRES=1` (macOS) | **1662 aprobadas**, 16 omitidas (variantes SQLite de pruebas solo PostgreSQL, generación opcional de evidencia de A07, versión de SQLite no pedida), 10 deseleccionadas (`dist`), 0 fallos, 15 min |
| `python scripts/check_doc_links.py` | `bad 0` |
| `python3 deploy/inference/aws/build_template.py --check` | al día |
| Suite del controlador, mypy estricto, ruff y shellcheck de `deploy/inference` | §2.1 (macOS 98 + 1 omitida; Linux 99) |

Checks de la validación automatizada (§2.7): `actionlint .github/workflows/a09-1-*.yml` sin hallazgos (el aviso SC2035 de `ci.yml` es anterior y no se tocó); `tests/test_a09_aws_validation_ci.py` y `tests/test_ci_contract.py` 30 aprobadas; `python3 deploy/inference/ci/aws_validation.py check` sin errores.

No se ejecutaron `pytest -m dist` ni las validaciones Linux en Docker del motor (`linux_docker_validate.sh`, `sqlite_floor_validate.sh`): el paquete no cambió. GitHub Actions no se ejecutó.

**Checks del cierre (2026-12-08, macOS, sobre `66fae2f` o su mismo contenido antes del commit).**

- Motor, con SQLite y PostgreSQL 17 descartable: 1847 aprobadas, 16 omitidas, 0 fallos. Distribución (`-m dist`): 17 aprobadas.
- Controlador: 341 aprobadas, 1 omitida (necesita `/proc/uptime`).
- Sin hallazgos: ruff, formato, mypy, ShellCheck, enlaces, plantilla al día y `check` de la validación y del buscador.
- Wheel y sdist construidos desde `66fae2f` fuera de `dist/`: `twine check --strict` pasa con twine 6.2 y 7.0; auditoría de artefactos, 0 hallazgos. No reemplazan a la candidata de A10 ni se publicaron.
- No se ejecutaron Linux local ni GitHub Actions para estos commits.

## 6. Limitaciones

- La evidencia en GPU es de `g6e.2xlarge` Spot (§2.19, §2.20). `g6e.xlarge` tiene la misma GPU, pero la mitad de RAM (32 GiB) y no completó la validación. El perfil `candidate-32k-2slot` no se midió.
- La calidad de Q8_0 con el adaptador del motor no alcanzó tres umbrales de A09-2; inglés, DOCX y PDF no se midieron.
- Los scripts empaquetados en el *user data* no llevan su cabecera de documentación ni sus líneas de comentario (límite de 16 KiB); la documentación está en el repositorio. El manifiesto del host contiene solo el modelo del destino AWS.
- On-premise necesita ahora `python3` en el host (la verificación previa al arranque lee el manifiesto).
- `bootstrap.sh` y la plantilla se ejecutaron completos en AWS (§2.19). `onprem/install.sh` solo se validó estáticamente y en contenedores; no se ejecutó completo en un host real.
- El estado del controlador y el ejecutor de prueba comparten un SQLite local; B01 debe ofrecer la misma serialización entre la decisión de apagado y el despacho.
- La paridad depende del ZIP externo y sus datos de evaluación (fuera de Git).
- El paquete del host en el *user data* ocupa 15 352 bytes en base64 (desde §2.23; 15 344 en §2.22; 15 500 en §2.21; antes, 15 204 y luego 14 864): el peor caso del *user data* es 15 979 de 16 384 bytes con el envoltorio. Quedan 405 bytes para agregar algo al paquete.
- El perfil original se restituye en `server.env` sin reiniciar el servidor (`--no-restart`): rige desde el próximo arranque; hasta la parada, el proceso en marcha conserva el último perfil medido. Si la limpieza no logra detener la instancia (salida 4), puede quedar encendida con ese perfil en memoria.
- `gpu-validation.py` detiene el controlador durante la campaña de perfiles para que no apague por inactividad bajo las mediciones (que no pasan por la cola); en ese tramo la parada la garantiza el propio script. El autoapagado real a los 60 min no se mide en la L4: se prueba con reloj controlado (AC-A09-1-10).
- Si la máquina del operador se apaga o pierde la red durante la corrida, la limpieza del proceso no puede ejecutarse; quedan como respaldo el schedule de parada creado con la instancia, la guardia de inactividad de la instancia (120 min) y `a09-aws-validation cleanup` al volver.
- La red de la validación es pública (subred por defecto con salida por IGW, §2.9): el host recibe IP pública para la salida, con el puerto 8080 cerrado salvo `client_*`; cambiarla exige `setup --apply` con la nueva red y usarla en la solicitud.
- Validación local: la cadena de credenciales y la sesión SSO son del operador; si la sesión vence durante la corrida, la limpieza puede fallar (salida 5) y queda el schedule de parada hasta repetir `cleanup` con una sesión nueva. Si el stack no se borra, el EBS sigue costando hasta corregirlo (la limpieza falla visible). Los commits y logs de GitHub ya publicados conservan identificadores de red y el `sub` (sin número de cuenta en Git); el historial no se reescribió (Q-A09-07).
