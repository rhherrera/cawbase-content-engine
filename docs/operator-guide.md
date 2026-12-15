# Guía del operador — `cawbase-content-engine` 0.8.0rc1 (A10)

> **Estado: candidata `0.8.0rc1` preparada; no aceptada ni publicada.** Esta guía parte de los artefactos entregados
> (wheel, sdist y paquete de despliegue con su manifiesto) y reúne los pasos de instalación y operación sin CAWbase.
> Los contratos detallados siguen en sus documentos: [instalación y operación](installation-and-operations.md),
> [despliegue de inferencia](inference-deployment.md), [validación AWS](a09-1-aws-validation-automation.md),
> [adaptador de inferencia](inference-adapter.md). La inferencia en AWS se validó en GPU real el 2026-12-08, con límites
> de calidad que conviene leer antes de usarla (§5); la instalación on-premise no se probó en hardware real.

## 1. Artefactos y verificación

Una entrega (`dist/release/<versión>/`, fuera de Git) contiene:

```text
release-manifest.json      versión, commit fuente, nombres, tamaños y SHA-256 (generado DESPUÉS del build)
SHA256SUMS                 sumas de los tres artefactos
artifacts/cawbase_content_engine-0.8.0rc1-py3-none-any.whl
artifacts/cawbase_content_engine-0.8.0rc1.tar.gz
artifacts/cawbase-content-engine-deploy-0.8.0rc1.tar.gz
```

Antes de instalar, verificá las sumas (el canal privado de B01 fija versión y SHA-256, D-A10-03):

```bash
cd RELEASE_DIR && shasum -a 256 -c SHA256SUMS
```

El paquete de despliegue trae `deploy/inference/` (servidor, AWS, on-premise, controlador sin sus pruebas,
validación, mediciones), `deploy/service/` (imagen y Compose del servicio HTTP), `examples/worker_host.py`, esta guía
y los documentos de operación, `LICENSE`, `NOTICE`, `THIRD_PARTY_NOTICES.md` y `BUNDLE-FILES.sha256` (hash de cada
archivo). **No** trae pesos, binarios, secretos ni datos de cuenta o red.

```bash
tar -xzf artifacts/cawbase-content-engine-deploy-0.8.0rc1.tar.gz
cd cawbase-content-engine-deploy-0.8.0rc1 && shasum -a 256 -c BUNDLE-FILES.sha256
```

Reconstrucción desde el repositorio (mismo commit ⇒ mismo paquete de despliegue, byte a byte):

```bash
git checkout COMMIT && uv run python scripts/build_release.py --out /ruta/nueva
```

## 2. Paquete Python: perfiles

| Perfil | Instalación (`W` = ruta de la wheel) | Uso |
|---|---|---|
| API / Lambda | `pip install "cawbase-content-engine[postgres] @ file://W"` | llamadas Python cortas; sin HTTP, Alembic, documentos ni criptografía |
| Worker | `pip install "cawbase-content-engine[postgres,documents,protection] @ file://W"` | trabajos A05–A08 y protección |
| Tarea de despliegue | `pip install "cawbase-content-engine[postgres,migrations] @ file://W"` | `cawbase-content-engine migrate` con la credencial DDL |
| Nodo único SQLite | `pip install "cawbase-content-engine[sqlite,migrations] @ file://W"` (+ `documents,protection`) | un nodo, un escritor |
| Servicio HTTP | `pip install "cawbase-content-engine[http,postgres] @ file://W"` | imagen y Compose de referencia |

No hay extra `inference`: el adaptador `llama-server` usa la biblioteca estándar y se carga solo al componerlo. El sdist
se instala igual (`pip install "cawbase-content-engine[…] @ file://…/cawbase_content_engine-0.8.0rc1.tar.gz"`).

## 3. Base de datos y migraciones

Orden de despliegue de una versión nueva:

1. **Copia de seguridad** (`pg_dump -Fc`; en SQLite, copiar el archivo con el servicio detenido). Las migraciones son
   solo hacia adelante: la recuperación de una actualización fallida es restaurar la copia y volver a la versión
   anterior.
2. **Migrar una vez** desde la tarea de despliegue, con la credencial DDL: `cawbase-content-engine migrate` (una
   transacción y un bloqueo). Los runtimes usan credenciales sin DDL y **nunca** migran.
3. Actualizar los runtimes (API, workers, servicio). `cawbase-content-engine check` verifica el esquema sin migrar.
4. **Después** de que todos los runtimes que acceden a la base estén en la versión nueva, emitir claves con permisos
   nuevos. Un runtime anterior falla al cargar grants que no conoce y revocar la clave no lo corrige.

El servicio HTTP independiente migra antes de escuchar solo si `CAWBASE_CONTENT_ENGINE_MIGRATE_ON_START=true` (sin
HTTP durante la preparación; fallo ⇒ salida ≠ 0). Con varias réplicas, migrá desde la tarea y arrancalas sin migrar.
Un host embebido migra explícitamente (`await upgrade(config)` o el CLI); importar el paquete nunca migra.

## 4. Worker y servicio HTTP

- **Worker:** `examples/worker_host.py` compone almacenamiento, aislamiento documental, trabajos, claves de protección e
  inferencia. Modos: bucle con sondeo, `--once` y `--job-id` (patrón de B01: tu cola notifica, el worker ejecuta).
  SIGTERM drena (termina lo que está en curso). El CLI `worker` no compone protección: usá el ejemplo para trabajos
  DOCX/PDF.
- **Servicio HTTP:** imagen y Compose en [`deploy/service/README.md`](../deploy/service/README.md). Variables del
  adaptador: `CAWBASE_CONTENT_ENGINE_INFERENCE_ADAPTER=llama_server`, `…_INFERENCE_LLAMA_URL`, `…_MODEL_ALIAS`,
  `…_API_KEY` o `…_API_KEY_FILE`. `/readyz` no depende de la inferencia; con el endpoint caído el análisis responde
  `503 inference_unavailable`.
- **Limitación de la candidata (S10b):** la protección DOCX/PDF (A07/A08) acepta solo análisis hechos con el mock de A03.
  Con `llama-server` esos trabajos fallan con `analysis_provenance_unsupported`. La decisión es de A09-2 (Q-A10-02).
  La protección de **texto** (A06) no tiene esa restricción.

## 5. Inferencia en AWS (referencia)

Objetivo (D-A09-08, D-A09-11): Qwen3.6-27B **Q8_0** con todos los pesos en GPU sobre NVIDIA L40S; `g6e.xlarge` es la
referencia inicial y `g6e.2xlarge` la alternativa ante falta de capacidad confirmada. El tamaño validado es
**`g6e.2xlarge`** ([informe de A09-1 §2.19](a09-1-implementation-report.md#219-validación-en-gpu-real-2026-12-08)).

**Calidad de detección: por debajo del objetivo.** Con texto breve en español, tres umbrales no se alcanzaron, entre ellos
el de datos de sensibilidad alta ([informe de A09-2 §8](a09-2-implementation-report.md#8-evaluación-con-q8_0-en-gpu-real-2026-12-08)).
Algún dato sensible puede quedar en claro tras proteger: no uses esta configuración como único control. Inglés, DOCX y
PDF no se midieron.

### 5.1 Instalación

Plantilla `deploy/inference/aws/cloudformation.yaml` (comprobá que esté al día con
`python3 deploy/inference/aws/build_template.py --check`). Parámetros que da el operador: `VpcId`, `SubnetId`,
`AvailabilityZone`, `ClientSecurityGroupId` o `ClientCidr` (quién llega al endpoint), `ImageId` (DLAMI *Base OSS Nvidia
Driver GPU, Ubuntu 24.04*, fijada por id), `InstanceType` (`g6e.xlarge` | `g6e.2xlarge`), `ApiKeyParameterName` (un
SecureString de SSM que creás antes) y, opcionalmente, volúmenes, perfil del servidor y la guardia de inactividad
(`GuardIdleMinutes`, 120 por defecto; `EnableIdleGuard`, `true` por defecto, ver §5.3).
El primer arranque descarga el GGUF fijado y lo verifica por SHA-256 antes de servir.

### 5.2 Endpoint privado, readiness y permisos

- Salida `EndpointUrl`: IP privada estable entre paradas; puerto 8080 solo desde el grupo o la CIDR de los clientes.
  Es el `CCE_INFERENCE_URL` del Compose o el `…_INFERENCE_LLAMA_URL` del worker; alias `qwen3.6-27b-q8_0`.
- Readiness: `/health` 200 y el alias servido; el motor lo consulta con `inference_status()` (sin decodificar).
- Permisos: el controlador usa la política `ControllerPolicyArn` (arrancar/detener solo esa instancia, leer el
  parámetro de la clave); detalle en [despliegue §4.1](inference-deployment.md#41-permisos).

### 5.3 Arranque, drenaje y apagado

Con el controlador (`deploy/inference/bin/cce-inference`, configuración desde `controller.aws.example.toml`):

| Comando | Efecto |
|---|---|
| `status --json` | instancia, readiness, fase, autoarranque pausado o no, inactividad |
| `start --wait 1500` | reanuda el autoarranque y enciende; despacha solo con readiness verificada |
| `stop --wait 1900` | pausa el autoarranque y **drena**: no despacha más, espera el trabajo activo y detiene |
| `serve` | bucle del controlador (autoarranque por demanda, autoapagado tras 60 min sin actividad) |

Respaldo si el controlador muere: guardia de la instancia (120 min sin actividad ⇒ detener; Spot: terminar), activa
por defecto. Un stack que no declara `EnableIdleGuard` la conserva.

**Desactivar la guardia local (`EnableIdleGuard=false`; D-A09-16, posterior a los artefactos ya construidos de esta
candidata).** Solo si un operador o un orquestador externo administra el ciclo de vida de la instancia y la necesita
encendida durante períodos largos sin tráfico. Con `false` el timer queda deshabilitado y detenido, también tras un
reinicio, y nada en el host la apaga por inactividad: **sigue facturando** (≈ 1,86 USD/h en `g6e.xlarge` On-Demand,
más EBS) hasta que algo la detenga. Quien la desactiva debe tener su propio apagado, recuperación ante fallos y
control de recursos y costos. No cambia la regla de 60 min del controlador ni el watchdog absoluto
(`WatchdogStart`/`WatchdogEnd`), que siguen funcionando si los usás. El valor se aplica en el primer arranque: en un
stack existente, cambiarlo no reconfigura el host; ejecutá en él (SSM Session Manager)
`sudo /opt/cce-inference/src/server/configure-idle-guard.sh --enable false --idle-min 120` (o `--enable true`) o
reemplazá la instancia. Detalle: [despliegue §4.3](inference-deployment.md#43-guardia-local-de-inactividad-enableidleguard).

### 5.4 Recuperación y costos residuales

- Host que no llega a readiness: el controlador reintenta (3 intentos con espera exponencial) y luego bloquea; revisá con
  `status` y `events`, corregí y desbloqueá con `start`. Los trabajos pendientes siguen durables en la cola del host.
- Instancia reemplazada dentro del stack: el volumen de pesos sobrevive; si se borra el stack, los pesos se vuelven a
  descargar.
- Costos (tarifas públicas en [despliegue §4.2](inference-deployment.md#42-costos-precios-públicos-us-east-1-consultados-el-2026-11-20-con-la-api-de-precios-de-aws)):
  encendida 1,861 USD/h (`g6e.xlarge`) o 2,24208 USD/h (`g6e.2xlarge`); **detenida ≈ 14,6 USD/mes** de EBS;
  borrar el stack elimina instancia y volúmenes. Tras cualquier prueba, verificá que la instancia quedó `stopped`
  (`status --json` o la consola).

### 5.5 Repetir la validación con GPU real

La campaña corre desde la máquina del operador con su propia identidad AWS
(`deploy/inference/bin/a09-aws-validation check | plan | setup [--apply] | run | cleanup`, [validación AWS](a09-1-aws-validation-automation.md)).
La solicitud (cuenta, red, presupuesto) y la evidencia viven **fuera** del checkout y de los artefactos. Antes de
gastar: releé la cuota G/VT de la región elegida (`g6e.2xlarge` necesita 8 vCPU), desplegá el stack base de la región
con autorización (`setup --apply`) y ejecutá `run` solo con autorización expresa del gasto.

La cuota no garantiza capacidad: EC2 rechazó muchos lanzamientos antes de aceptar uno. El validador espera el borrado que CloudFormation
inicia tras ese rechazo y verifica que no quede nada ([limpieza](a09-1-aws-validation-automation.md#13-limpieza)). Una
salida 5 (`CLEANUP FAILED`) significa que el plazo venció o que el borrado falló: repetí `cleanup` con la misma
solicitud hasta que quede verificada.

Para repetir los intentos en varias zonas hasta conseguir una GPU, usá `deploy/inference/bin/a09-capacity-search
check | plan | run` ([buscador de capacidad](a09-1-aws-validation-automation.md#12-buscador-de-capacidad)): corre en
primer plano, con un presupuesto por sesión, y ejecuta la validación cuando EC2 acepta un lanzamiento. `run` gasta: solo
con autorización expresa. Así se consiguieron las instancias validadas el 2026-12-08.

## 6. Inferencia on-premise (sin AWS)

```bash
sudo deploy/inference/onprem/install.sh --weights-from /ruta/Qwen3.6-27B-Q4_K_M.gguf --bind 10.0.0.5
```

Q4_K_M (`qwen3.6-27b-q4km`, `targets.onprem` del manifiesto), pesos locales verificados por SHA-256, sin servicios ni
credenciales de AWS. Requisitos: Linux x64 con systemd, GPU NVIDIA ≥ 24 GB, driver apto para CUDA 13.5 (o
`--variant cuda-12.8`), `libgomp1`, `python3`. La API key se genera si no se da (0600). El controlador usa el backend
`command` (`controller.onprem.example.toml`: `systemctl start/stop/is-active cce-inference.service`) con los mismos
comandos de §5.3. Sin guardia de inactividad propia. **Pendiente:** ninguna instalación on-premise con GPU real se
verificó en A10; la última medición con Q4_K_M (43/50) es histórica y no acredita Q8_0.

## 7. Qué está verificado en esta candidata

| Paso | Estado |
|---|---|
| Sumas, wheel, sdist, paquete de despliegue reproducible | verificado localmente (macOS) |
| Perfiles de instalación, migraciones PostgreSQL 15–18 y SQLite | verificado localmente (macOS y Linux en Docker) |
| Recorrido Python (texto, DOCX, PDF) y worker | verificado con el mock de A03 (simulado) |
| Imagen, Compose, análisis autenticado | verificado con un endpoint `llama-server` **simulado** |
| Plantilla AWS (`--check`), ShellCheck | verificado localmente |
| Q8_0 en GPU real sobre AWS | validado en `g6e.2xlarge` (2026-12-08), con código posterior a los artefactos de la candidata |
| Calidad del modelo, texto en español | evaluada: **no alcanzó tres umbrales** |
| Calidad en inglés, DOCX y PDF; on-premise en hardware real | **sin evidencia** |
| GitHub Actions | pasó en `main` sobre `52af50e` (merge de A10) y `88233ae`, leído el 2026-12-07; inferencia simulada |

Detalle: [informe de A10](a10-implementation-report.md).
