# Validación AWS de A09-1 desde la máquina del operador

> **Estado: IMPLEMENTADA y probada con AWS SIMULADO (macOS); lecturas reales contra AWS (`setup` y `plan`, sin escrituras) el 2026-11-24; ninguna corrida completa: las cuatro corridas reales en `us-east-1` del 2026-11-25 (una por AZ, a–d) fallaron al crear la instancia por falta de capacidad de `g6e.xlarge` y ninguna instancia llegó a arrancar ([§10](#10-pruebas-y-límites)). Desde el 2026-12-01 admite `us-east-1` y `us-west-2`, tomada de la solicitud (D-A09-10, [§1.1](#11-región)); en `us-west-2` las dos corridas del 2026-12-02 (`us-west-2a` y `us-west-2b`) también fallaron por capacidad de `g6e.xlarge`. Desde el 2026-12-02 una solicitud puede declarar la secuencia `g6e.xlarge` → `g6e.2xlarge` y una sola corrida prueba la alternativa tras un rechazo de capacidad confirmado (D-A09-11, [§1.2](#12-alternativa-de-capacidad)); probada solo con AWS simulado. Desde el 2026-12-07 hay un buscador de capacidad en primer plano (D-A09-12, [§12](#12-buscador-de-capacidad)) y una solicitud puede pedir Spot ([§1.4](#14-tipo-de-compra)); la primera búsqueda real (2026-12-07) consiguió una Spot en su intento 27 y se detuvo, con la limpieza verificada, porque el Scheduler rechazó el formato de las fechas del watchdog (E-A09-61, corregido y probado con AWS simulado; [§10](#10-pruebas-y-límites)).** La validación en GPU se ejecuta **localmente**, con la identidad AWS del operador; el repositorio público no tiene acceso a la cuenta ni datos de ella. La automatización anterior por GitHub Actions (merge de una solicitud versionada, OIDC) se **retiró** el 2026-11-24 por decisión del usuario (D-A09-09, [§11](#11-historial-automatización-por-github-actions-retirada)); la revocación de su confianza en IAM y de la variable del repositorio se **aplicó y verificó el 2026-11-24** con la autorización del usuario ([§5.3](#53-revocación-aplicada-2026-11-24)). Pertenece a A09-1 ([contrato](inference-deployment.md), [especificación](features/A09-1-despliegue-de-inferencia-y-operacion.md), [decisiones](decisions/A09-decisions.md), [informe](a09-1-implementation-report.md)). A09-2 y B01 quedan fuera.

Automatiza los pasos A (preparación) y B (validación) del [§4 del informe](a09-1-implementation-report.md#4-validación-pendiente-en-gpu-real) con **un comando** que el operador ejecuta en su máquina: no se despliega ni se opera nada a mano. Reutiliza `deploy/inference/aws/cloudformation.yaml` y `deploy/inference/bench/gpu-validation.py` y conserva el objetivo de D-A09-08: `g6e.xlarge` (con `g6e.2xlarge` como alternativa de capacidad si la solicitud la declara, D-A09-11) en la región de la solicitud (`us-east-1` o `us-west-2`, D-A09-10), Qwen3.6-27B Q8_0 con todas las capas en GPU, endpoint de inferencia privado y túnel SSM.

| Pieza | Ubicación |
|---|---|
| Comando (`check`, `plan`, `setup`, `run`, `cleanup`) | [`deploy/inference/bin/a09-aws-validation`](../deploy/inference/bin/a09-aws-validation) (ejecuta el orquestador en el entorno del controlador, con boto3) |
| Orquestador (Python estándar; AWS por la CLI; sonda de identidad con boto3) | [`deploy/inference/validation/aws_validation.py`](../deploy/inference/validation/aws_validation.py) |
| IaC del stack base (rol de ejecución, límite del host, watchdog) | [`deploy/inference/aws/validation-base.yaml`](../deploy/inference/aws/validation-base.yaml) |
| Buscador de capacidad (`check`, `plan`, `run`; §12) | [`deploy/inference/bin/a09-capacity-search`](../deploy/inference/bin/a09-capacity-search), [`capacity_search.py`](../deploy/inference/validation/capacity_search.py) y su ejemplo **ficticio** [`capacity-search.example.json`](../deploy/inference/validation/capacity-search.example.json) |
| Ejemplo **ficticio** de solicitud | [`deploy/inference/validation/request.example.json`](../deploy/inference/validation/request.example.json) |
| Solicitud real, evidencia y directorio de trabajo | **fuera del checkout** (§3, §8) |

## 1. Flujo

```text
a09-aws-validation plan  --request ~/…/<id>.json [--profile P]   solo lecturas: identidad, stack base, preflight completo
a09-aws-validation setup --request ~/…/<id>.json [--profile P]   plan del stack base (solo lecturas)
a09-aws-validation setup --request … --apply                     crea o actualiza el stack base (idempotente) y lo verifica
a09-aws-validation run   --request ~/…/<id>.json [--profile P] [--parity-zip ZIP]
 0. solicitud válida y fuera del checkout                              → si no: salida 2, ninguna llamada a AWS
 1. identidad (solo lecturas, ANTES de cualquier escritura): STS por la AWS CLI y por boto3 en el intérprete del
    controlador; misma ARN, región = aws.region, cuenta = aws.account_id → si no: salida 2, nada escrito
 2. preflight sin efectos, todo en aws.region (§1.1): reserva previa del id, plantilla al día, stack base listo
    (exactamente sus recursos, sin confianza federada, de la región y con sus nombres IAM, red de la solicitud), cuota
    G/VT, oferta en la AZ, subred/VPC/AZ y ruta de salida, AMI DLAMI, stack (create|reuse), tarifa regional verificada
    con la Price List API y techo de gasto, session-manager-plugin, ZIP de paridad (si se da) → rechazo = salida 2
 3. reserva atómica del id en SSM (/cce/inference/validation-runs/<id>, sin --overwrite, con token) → ya existe = 3
 4. paso A: API key nueva (SecureString); registro de propiedad del stack (antes de CreateStack); stack con el rol de
    ejecución y, DENTRO del stack, el schedule de parada (CloudFormation lo crea con la instancia); CREATE_COMPLETE,
    SSM online, bootstrap, primera carga (/health 200 y los pesos en buffers CUDA según el log), instancia DETENIDA.
    Con aws.instance_types (§1.2): un intento por tipo, en orden; el siguiente SOLO tras un rechazo de capacidad
    confirmado, el intento anterior verificado limpio y la cuota, el tiempo y el presupuesto vueltos a comprobar
 5. paso B: gpu-validation.py por túnel SSM (ciclo por demanda, evidencia del host, offload, campaña de los perfiles,
    veredictos, restitución del perfil, parada verificada)
 6. SIEMPRE (también tras fallo, Ctrl-C, SIGTERM o SIGHUP; señales ignoradas durante la limpieza): limpieza de lo
    PROPIO según la solicitud (keep-stopped | delete; §1.3) y su verificación; tipo del stack base; redacción; informe con la VALIDACIÓN y la
    LIMPIEZA por separado
a09-aws-validation cleanup --request …   la misma limpieza, idempotente (tras un proceso perdido o una limpieza fallida)
```

**Salidas de `run`**: 0 validada; 1 la validación falló o quedó incompleta (también un aprovisionamiento fallido); 2 rechazada antes de escribir (solicitud, identidad, cuenta o preflight: nada reservado ni creado); 3 id ya reservado (sin gasto nuevo); 130 interrumpida; **5 LIMPIEZA FALLIDA**, que prevalece sobre el resultado de la validación (los recursos no quedaron verificados). `cleanup`: 0 verificada; 1 verificada, pero el tipo del stack base no se pudo restituir; 5 fallida. `plan`/`setup`: 0 listo o plan escrito; 2 rechazado; 1 `setup --apply` no verificado; `plan` de un id reservado: 3.

**Informe final** (en pantalla y en `outcome.json`/`cleanup-run.json`), siempre con dos líneas separadas:

```text
== A09-1 AWS validation <id> (<region>, stack <stack>, after_run keep-stopped)
   VALIDATION (tests): validated | failed: … | interrupted: … | refused (exit N)
   CLEANUP:            verified | FAILED | not_needed  instance={…} stack=…
   PARITY:             pending | ran | not_run
   INSTANCE TYPE:      <tipo aprovisionado> | none provisioned
   ALTERNATIVE:        <tipo> launched | omitted | not_needed | not_launched: <motivo>   (solo con una secuencia)
   BASE STACK TYPE:    restore verified (<primer tipo>) | FAILED: … | skipped: …        (solo si el stack base cambió de tipo)
```

**Parada en AWS ligada a la creación.** El schedule de parada es un recurso del propio stack (`Watchdog` de `cloudformation.yaml`): EventBridge Scheduler llama a `ec2:StopInstances` sobre `!Ref Host` cada 10 min durante 3 h desde `reserva + max_runtime_minutes + 15 min`. `WatchdogStart` y `WatchdogEnd` van en UTC con el formato que exige `AWS::Scheduler::Schedule`, `yyyy-MM-ddTHH:mm:ss.SSSZ` (tres dígitos de milisegundos y `Z`), en On-Demand y en Spot; la plantilla rechaza otro formato en `CreateStack`, antes de lanzar la instancia (E-A09-61). Lo crea CloudFormation en la misma creación que la instancia (si no pudiera, el stack vuelve atrás); no depende del proceso local: si la máquina del operador se apaga, pierde la red o el proceso muere con SIGKILL, la instancia igual queda detenida. Un stack **reutilizado** (`reuse`) ya tiene su instancia, detenida: el proceso arma un schedule propio (`cce-a09-<id>`) antes de cualquier arranque y la limpieza lo borra solo tras verificarla detenida. Respaldo adicional: la guardia de inactividad de la instancia (120 min, E-A09-11).

**Propiedad** (sin cambios respecto de la versión anterior, E-A09-28). La limpieza solo detiene o borra lo que la solicitud **creó o adoptó**: el id debe estar reservado; el registro `/cce/inference/validation-stacks/<stack>` debe nombrar a esa reserva (id y token); el stack debe ser ese (`StackId`, o la etiqueta `cce:claim-token` si el proceso se perdió antes de conocerlo); solo se toca la instancia concreta de ese stack, y el borrado es por `StackId`. `reuse` exige un registro coincidente: un stack desplegado a mano no se puede adoptar.

### 1.1 Región

- **Única fuente: `aws.region` de la solicitud** (D-A09-10). Regiones admitidas: `us-east-1` y `us-west-2`, las claves de la tarifa del tipo primario, `manifest.json aws.instance_types.g6e.xlarge.on_demand_usd_per_hour.regions` (hasta el 2026-12-01, `aws.on_demand_usd_per_hour.regions`); la regla `SupportedRegions` de `validation-base.yaml` admite las mismas (una prueba lo vigila). El orquestador liga su sesión AWS a esa región (`AWS_REGION` y `AWS_DEFAULT_REGION`, que pisan las del shell o del perfil) y la pasa a la AWS CLI, a boto3, a SSM, a CloudFormation, a EventBridge Scheduler, a `gpu-validation.py`, a `ssm-run.sh`, al túnel y al controlador (`region` de su configuración). El host la recibe de su stack (`bootstrap.sh --region ${AWS::Region}`).
- **Única excepción**: la lectura de la tarifa en la AWS Price List API, cuyo endpoint es `us-east-1`, filtrada por `regionCode` = región de la solicitud (un catálogo público, no un recurso de la cuenta).
- **Cruces de región, rechazados antes de crear nada** (salida 2): una AZ que no es de la región (ya en `check`, sin AWS); VPC o subred que no existen en la región (los ids son regionales) o una subred cuya ARN es de otra región; una AMI fijada que no existe en la región (con `resolve-latest`, la DLAMI se resuelve en la región); boto3 en otra región; un stack base cuyo `StackId` no es de la región o cuyas salidas nombran los recursos IAM de otra región; un stack reutilizado (`reuse`) de otra región. La reserva, la propiedad y la evidencia (`claim.json`, `provision.json`, `outcome.json`, `cleanup*.json`) registran la región.
- **Capacidad**: la cuota y el preflight **no garantizan capacidad**: `RunInstances` puede fallar por falta de `g6e.xlarge` en la AZ elegida (pasó en las cuatro AZ probadas de `us-east-1` y en `us-west-2a` y `us-west-2b`). El fallo se informa con la causa que da AWS, leída de los eventos del stack **por su `StackId`** (guardado al crearlo), aunque `--on-failure DELETE` ya lo haya eliminado (§6); si el recurso `Host` vuelve sin id de instancia, la espera lee el estado por `StackId` y termina con la causa en lugar de agotar el plazo genérico (E-A09-40). Para probar otra AZ: subred de esa AZ en la solicitud y en el stack base (`setup --apply`), con un id nuevo. Para probar otro tamaño en la misma corrida: la secuencia de §1.2.

### 1.2 Alternativa de capacidad

Una solicitud puede declarar `aws.instance_types: ["g6e.xlarge", "g6e.2xlarge"]` en lugar de `aws.instance_type` (D-A09-11). La secuencia debe ser exactamente `manifest.json aws.capacity_fallback`; no se admite con `stack.mode: reuse`. Modelo (Q8_0, SHA-256 fijado), perfil inicial (8k, un slot), todas las capas en GPU, región, AZ y subred son los mismos en ambos intentos. Una solicitud de un solo tipo (`aws.instance_type`, cualquiera de los dos) sigue el flujo de una instancia sin cambios.

| Paso | Qué se hace | Si no se cumple |
|---|---|---|
| `plan` | por intento: orden, tipo, vCPU, cuota libre y necesaria, tarifa regional verificada con la Price List API, peor caso de gasto con el límite de la corrida, `ready` o `blocked` con sus motivos (`offering:`, `price:`, `quota:`, `budget:`). El plan exige que el **primer** intento esté listo; con 4 vCPU libres, la alternativa aparece `blocked` por cuota y el plan igual está listo (se vuelve a comprobar antes de lanzarla) | primer intento bloqueado: salida 2 |
| Tipo del stack base | antes de cada intento cuyo tipo no sea el del stack base: `cloudformation deploy` del stack base con la red de la solicitud y ese `InstanceType`, verificado leyendo el stack (`ready`, parámetro = tipo) antes de lanzar; espera de 30 s por la consistencia de IAM. Al final, con la limpieza verificada, vuelve al primer tipo (el estado que deja `setup --apply`), también verificado | cambio no verificado: parada, sin lanzar |
| Intento 1 (`g6e.xlarge`) | el paso A normal | ver la fila siguiente |
| ¿Rechazo de capacidad? | **todos** los `CREATE_FAILED` no cancelados del stack, leídos por `StackId`, son del `Host` (`AWS::EC2::Instance`) con `InsufficientInstanceCapacity` o «We currently do not have sufficient `g6e.xlarge` capacity», del tipo del intento y, si AWS la nombra, de la AZ de la solicitud | IAM, red, AMI, arranque, modelo, validación, eventos ilegibles, sin causa o mixtos: **parada** con el error; la alternativa queda `omitted` con el motivo |
| Limpieza del intento 1 | `DELETE_COMPLETE` por `StackId` sin ningún `DELETE_FAILED`; ninguna instancia (salvo `terminated`) ni volumen con la etiqueta `aws:cloudformation:stack-id` del intento; el nombre del stack libre; el diagnóstico de capacidad se repite con los eventos finales | **parada** (`clean_failed_attempt`): la limpieza de la corrida reintenta y, si no verifica, salida 5 |
| Recomprobación | cuota G/VT libre ≥ 8 vCPU ahora; tiempo hasta el límite de la corrida ≥ arranque + 600 s de validación + reserva de limpieza; presupuesto: cota de lo ya cobrado (tarifa × tiempo desde `CreateStack` del intento 1) + tarifa de la alternativa × tiempo hasta la primera parada del watchdog tras el **mismo** límite ≤ `max_spend_usd`. El límite, el watchdog y el presupuesto no se reinician. Se comprueba al decidir la alternativa (tras la limpieza) y **otra vez justo antes de su `CreateStack`**, después del cambio de tipo del stack base (que puede tardar), con la cuota leída en ese momento; `precheck.json` guarda la última | alternativa `omitted` con el motivo; salida 1 (también si el cambio de tipo falla: la alternativa nunca figura `launched` sin un `CreateStack` aceptado) |
| Intento 2 (`g6e.2xlarge`) | el paso A normal con el mismo nombre de stack (ya libre), luego el paso B | cualquier fallo, también otro rechazo de capacidad: parada (cada tamaño, una vez) |

`after_run` (`keep-stopped` o `delete`) se aplica al stack del intento que llegó a aprovisionarse. Un stack de la alternativa conservado detenido se reutiliza con una solicitud `reuse` de un solo tipo `g6e.2xlarge` (el tipo del stack debe ser el de la solicitud).

### 1.3 Limpieza

La limpieza del `run` y el comando `cleanup` son la misma, idempotente, y solo tocan lo propio (E-A09-55):

| Estado del stack propio | Con `keep-stopped` | Con `delete` |
|---|---|---|
| Creación terminada (`CREATE_COMPLETE`, `UPDATE_COMPLETE`) | instancia detenida y verificada; stack, clave y registro de propiedad se conservan | se elimina y se verifica |
| `DELETE_IN_PROGRESS` (CloudFormation ya lo borra: `--on-failure DELETE`) | **se espera** por `StackId` hasta 40 min, sin pedir otro borrado, y se verifica | igual |
| Creación en curso o fallida, o `DELETE_FAILED` | no hay una instancia sana que conservar: se borra por `StackId` y se verifica | igual |
| Ya eliminado | se verifica | igual |

Verificar la eliminación exige `DELETE_COMPLETE` por `StackId` y ninguna instancia (salvo `terminated`) ni volumen con la etiqueta `aws:cloudformation:stack-id` del intento. Recién entonces se retiran la API key de SSM y el registro de propiedad, y solo si el nombre del stack está libre y el registro, releído en ese momento, sigue siendo de esta reserva; si el nombre ya es de otro intento, se conservan. La reserva del id (auditoría) nunca se borra. Con la limpieza verificada se restituye el tipo del stack base, si la corrida lo cambió.

Si vence el plazo o el borrado termina en `DELETE_FAILED` (se reintenta una vez), la salida es 5 y quedan la reserva, la propiedad y la clave: repetir `cleanup` retoma desde el estado real y, una vez verificada, también restituye el tipo del stack base (la reserva registra `base_switched`). Un error transitorio de AWS durante la espera (límite de llamadas, red) se vuelve a consultar dentro del mismo plazo. `CreateStack` lleva un token de idempotencia por intento y no se corta por una señal: Ctrl-C se atiende apenas se conoce el `StackId`.

### 1.4 Tipo de compra

`aws.purchase_option` de la solicitud: `on-demand` (por defecto; el flujo descrito arriba) o `spot`. Spot admite un solo `aws.instance_type`, `stack.mode: create` y `after_run: delete` (E-A09-56):

| Aspecto | Con `spot` |
|---|---|
| Lanzamiento | `AWS::EC2::Instance` no tiene opciones de mercado: el stack crea un `AWS::EC2::LaunchTemplate` con `MarketType: spot`, `SpotInstanceType: one-time` e `InstanceInterruptionBehavior: terminate`. Una solicitud `one-time` no se reabre tras una interrupción; las persistentes no se usan, ni `RequestSpotInstances` o Spot Fleet (API heredadas) |
| Precio máximo | la tarifa bajo demanda verificada, redondeada hacia arriba a 4 decimales: el techo de gasto es el mismo que bajo demanda |
| Preflight | cuota Spot G/VT propia (`L-3819A6DF`, descontadas las instancias Spot y las solicitudes abiertas) y rol `AWSServiceRoleForEC2Spot`, que se crea **una vez** por cuenta: `aws iam create-service-linked-role --aws-service-name spot.amazonaws.com`. El validador no lo crea |
| Validación | una instancia Spot `one-time` no se puede detener: la campaña corre sobre la instancia recién creada. **No cubre** el arranque por demanda, el arranque en frío desde `stopped` ni la parada controlada (`not_covered` en `summary.json`); esos puntos necesitan una corrida bajo demanda |
| Interrupción | se confirma con el motivo que da EC2 y la instancia en terminación: `interruption.json`, resultado `incomplete: Spot interruption (…)`, salida 1. Sin esa confirmación es un fallo común |
| Limpieza | cancela las solicitudes Spot del intento, termina la instancia (cancelar la solicitud no la termina) y verifica que no quede ninguna de las dos, además de lo de §1.3 |
| Watchdog | el schedule del stack llama a `TerminateInstances`; el rol solo puede terminar instancias con `cce:purchase-option = spot` |

Fuentes de AWS: [solicitudes Spot](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/spot-requests.html), [interrupciones](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/spot-interruptions.html), [`CancelSpotInstanceRequests`](https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_CancelSpotInstanceRequests.html) y [rol vinculado a Spot](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/service-linked-roles-spot-instance-requests.html).

## 2. Identidad y credenciales

- **Cadena estándar de AWS** (variables `AWS_ACCESS_KEY_ID`/`AWS_SECRET_ACCESS_KEY`/`AWS_SESSION_TOKEN`, `AWS_PROFILE`, SSO, credenciales temporales de un rol asumido) o `--profile NOMBRE`. Admite la sesión activa (por ejemplo, tras `aws sso login`). **Nunca** se copian claves al repositorio ni a la solicitud.
- **Misma identidad y región en todo**: el orquestador construye un único entorno (`AWS_REGION`/`AWS_DEFAULT_REGION` = `aws.region` de la solicitud, §1.1; con `--profile`, `AWS_PROFILE`) y lo pasa a la AWS CLI, a la sonda de boto3, a `gpu-validation.py`, a `ssm-run.sh`, al túnel y al controlador (cuyo `profile` queda vacío: cadena estándar de ese mismo entorno). `--profile` junto con claves en el entorno es ambiguo (la CLI y boto3 podrían resolver identidades distintas): se rechaza sin llamar a AWS.
- **Verificación con STS antes de cualquier escritura**: `sts get-caller-identity` por la CLI y por boto3 (en el intérprete del controlador, como los procesos hijos); deben coincidir la ARN y la cuenta, la región de boto3 debe ser la de la solicitud y la cuenta debe ser `aws.account_id` de la solicitud. Si no, salida 2 y nada escrito (con otra cuenta, ni siquiera se hacen lecturas adicionales). Lo verifican `plan`, `setup`, `run` y `cleanup`.
- **Sin GitHub ni OIDC**: el flujo no llama a `gh`, no usa variables de GitHub ni `AssumeRoleWithWebIdentity`.

**Permisos de la identidad del operador.** Para `run` y `cleanup`: lo que hacía el antiguo rol de CI, ahora con la identidad del operador: `cloudformation:CreateStack` de `cce-inference-*` con el rol de ejecución (`iam:PassRole` de `cce-a09-cfn-execution` a CloudFormation y de `cce-a09-watchdog` a Scheduler), `DeleteStack`/`Describe*`/`ListStackResources`/`GetTemplate`; `ec2:Describe*`, `Start/StopInstances` de las instancias con `cce:validation-id` (Spot, §1.4: `TerminateInstances` de esas instancias, `CancelSpotInstanceRequests` e `iam:GetRole` de `AWSServiceRoleForEC2Spot`); `ssm:SendCommand` (`AWS-RunShellScript`), `ssm:StartSession` (`AWS-StartPortForwardingSession`), `ssm:GetCommandInvocation`, `DescribeInstanceInformation`; `ssm:Get/PutParameter` de `/cce/inference/validation-runs/*`, `ssm:Get/Put/DeleteParameter` de `/cce/inference/validation-stacks/cce-inference-*` y `/cce/inference/validation/cce-inference-*` (SecureString: `kms:Encrypt`/`Decrypt` vía SSM); `ssm:GetParameter` del parámetro público de la DLAMI; `scheduler:Create/Delete/GetSchedule` del grupo `cce-inference-watchdog`; `servicequotas:GetServiceQuota`; `iam:GetRole` (verificación del stack base); `sts:GetCallerIdentity`. Para `setup --apply`, además, crear y actualizar el stack base (`CAPABILITY_NAMED_IAM`: roles, política gestionada y grupo de schedules). Un administrador de la cuenta o un permission set de SSO equivalente alcanza.

## 3. La solicitud local

Un archivo JSON **fuera del checkout** (por ejemplo `~/.config/cce-inference/a09-validation/<id>.json`, modo 0600): contiene la cuenta, la red y el presupuesto, que no entran en Git. El comando rechaza una solicitud dentro del checkout. Todo campo de gasto o limpieza es explícito; las claves desconocidas se rechazan. Comprobación sin AWS: `a09-aws-validation check RUTA` (sin argumentos valida el ejemplo ficticio).

| Campo | Regla |
|---|---|
| `schema_version` | `2` |
| `id` | `[a-z0-9-]`, 3–32; un id se ejecuta una sola vez (reserva en SSM) |
| `purpose` | texto |
| `authorization` | `spend_approved` y `network_approved` en `true`, `approved_by`, `approved_on` (AAAA-MM-DD), `max_spend_usd` ∈ (0, 100] y ≥ peor caso del límite de tiempo (§9) |
| `aws` | `account_id` (12 dígitos, como texto: la cuenta esperada, verificada con STS), `region` ∈ {`us-east-1`, `us-west-2`} (§1.1) y **uno** de: `instance_type` (un tipo de `manifest.json aws.instance_types`: `g6e.xlarge`, el primario, o `g6e.2xlarge`) o `instance_types` (= `manifest.json aws.capacity_fallback`: `["g6e.xlarge", "g6e.2xlarge"]`, §1.2); opcionales `base_stack` (por defecto `cce-a09-validation-base`) y `purchase_option` (`on-demand`, por defecto, o `spot`, §1.4). Cada tipo debe tener tarifa en la región |
| `model` | = `manifest.json targets.aws` (`qwen3.6-27b-q8_0`) |
| `network` | `vpc_id`, `subnet_id`, `availability_zone` (una AZ de `aws.region`, p. ej. `us-west-2a`), `assign_public_ip`; opcionales `client_cidr` (privada) y `client_security_group_id`. Debe coincidir con la red del stack base. Sin `client_*`, el puerto 8080 no admite a nadie: el operador llega por túnel SSM |
| `ami` | `"resolve-latest"` (parámetro público de la DLAMI, resuelto y registrado) o un `ami-…` fijado |
| `stack` | `name` (`cce-inference-…`), `mode` (`create` = stack nuevo; `reuse` = adoptar uno creado por otra solicitud, detenido, con la misma plantilla y registro de propiedad coincidente), **`after_run`**: `keep-stopped` (se conserva detenido para A09-2) o `delete` (se elimina y se verifica) |
| `limits` | `max_runtime_minutes` 60–480 (límite de la corrida y del watchdog); `bootstrap_timeout_minutes` 15–120 (por defecto 60) |
| `validation` | opcional: `profiles` (el primero es la referencia; por defecto los tres del §4 del informe), `server_profile`, `requests`, `prompt_tokens` |
| `parity` | `null` o `{"zip_path": "/ruta/absoluta/local.zip", "sha256": "…"}` (`sha256` opcional; §8). `--parity-zip RUTA` lo da por línea de comandos |
| `evaluation` | `null` o `{"thresholds_path": "/ruta/absoluta/umbrales.json", "thresholds_sha256": "…"}`, con `reps` (1–5, por defecto 3) y `long` (0–10, por defecto 3) opcionales: además de la paridad, corre la evaluación de A09-2 (§8). Requiere `parity`, porque el benchmark está en el mismo ZIP |

Ejemplo ficticio: [`request.example.json`](../deploy/inference/validation/request.example.json) (cuenta `123456789012`, `vpc-0123456789abcdef0`): copiarlo fuera del checkout y completar la cuenta, la red y la autorización reales. Con 240 min, el peor caso de instancia es 1,861 USD/h × (240 + 25) min ≈ 8,22 USD con `g6e.xlarge` y 2,24208 USD/h × 265 min ≈ 9,90 USD con `g6e.2xlarge` (las mismas tarifas en ambas regiones, §9).

## 4. Idempotencia, duplicados y serialización

- **Sin repetir el gasto**: el id se reserva con `ssm put-parameter` **sin** `--overwrite` antes de crear nada; la reserva no se borra. Repetir `run` con el mismo id encuentra la reserva: salida 3, sin gasto; `cleanup` vuelve a verificar. Para otra corrida: un id nuevo. Un rechazo del preflight no reserva el id.
- **Una corrida a la vez**: el preflight exige las vCPU del primer tipo libres en la cuota G/VT (4 para `g6e.xlarge`, 8 para `g6e.2xlarge`; instancias G/VT `pending`/`running`/`stopping` de la cuenta); la alternativa de una secuencia exige sus 8 vCPU justo antes de lanzarla (§1.2). Spot usa su propia cuota (§1.4). En la misma máquina, `run`, `cleanup` y `setup --apply` toman además un bloqueo por cuenta, región y stack base: si está ocupado, salida 2 (§12.6).
- **`plan` nunca reserva ni crea**: solo lecturas en AWS (escribe `plan.json` en el directorio local de evidencia).

## 5. Stack base (`setup`)

Recursos que las corridas reutilizan y que **no** dependen de ningún mecanismo de confianza federada: `cce-a09-cfn-execution` (CloudFormation crea y borra los stacks `cce-inference-*` y su schedule), `cce-a09-host-boundary` (límite de permisos del rol del host), `cce-a09-watchdog` y el grupo de schedules `cce-inference-watchdog` (parada de respaldo). Cada rol solo confía en un servicio de AWS de la misma cuenta (`aws:SourceAccount`). Parámetros: `VpcId`, `SubnetId`, `InstanceType` (`AllowedValues` = `manifest.json aws.instance_types`: `g6e.xlarge`, predeterminado, o `g6e.2xlarge`). `setup` lo deja en el tipo de la solicitud (el primero de una secuencia); una corrida con secuencia lo cambia por intento y lo restituye (§1.2).

**Un stack base por región.** Cada región admitida tiene su propio stack base, desplegado con `setup --apply` y una solicitud de esa región; todo lo regional (grupo de schedules, ARN de EC2, SSM y Scheduler, `kms:ViaService` del límite) queda acotado a la región del stack. Los nombres de IAM son **globales** en la cuenta: `us-east-1` conserva los nombres con los que se creó su stack (al actualizarlo no se reemplaza nada); cualquier otra región los lleva con el sufijo de la región, de modo que ambos stacks coexisten:

| Recurso (id lógico) | `us-east-1` | `us-west-2` |
|---|---|---|
| `CfnExecutionRole` | `cce-a09-cfn-execution` | `cce-a09-cfn-execution-us-west-2` |
| `HostPermissionsBoundary` (política administrada) | `cce-a09-host-boundary` | `cce-a09-host-boundary-us-west-2` |
| `WatchdogRole` | `cce-a09-watchdog` | `cce-a09-watchdog-us-west-2` |
| `WatchdogScheduleGroup` (regional) | `cce-inference-watchdog` | `cce-inference-watchdog` |

El rol de ejecución de cada región solo crea roles del host `cce-inference-*` con **su** límite de permisos y solo pasa **su** rol de watchdog a Scheduler. Los roles del host y la política del controlador de cada stack (nombres que genera CloudFormation a partir del nombre del stack, con un sufijo aleatorio) comparten el espacio `cce-inference-*` de IAM en ambas regiones sin colisionar; los roles de ejecución de ambas regiones pueden administrar ese espacio (riesgo residual aceptado: solo CloudFormation los asume, para los stacks que crea el operador).

| Paso de `setup` | Qué hace y verifica | Si falla |
|---|---|---|
| Identidad | §2 (CLI = boto3, cuenta y región esperadas) | salida 2, nada cambia |
| Red | en la región de la solicitud: VPC existente, subred en esa VPC y AZ, `g6e.xlarge` ofrecida en la AZ, ruta `0.0.0.0/0` activa (IGW o NAT) | salida 2 |
| Nombres IAM | ningún nombre IAM del stack base de la región existe fuera de ese stack (IAM es global); el `StackId` del stack es de la región | salida 2, sin desplegar |
| Plan (siempre, solo lecturas) | estado del stack; recursos a agregar o **quitar** respecto de `validation-base.yaml` (por id lógico); roles del stack cuya confianza es **federada** (`Principal.Federated` o `AssumeRoleWithWebIdentity`); parámetros que cambian o se descartan; si la plantilla desplegada difiere | — |
| `--apply` | `cloudformation deploy --no-fail-on-empty-changeset` (sin cambios = no-op) | salida 1 |
| Verificación | `ready`: stack completo y de la región, **exactamente** los recursos de la plantilla, ningún rol con confianza federada, salidas presentes y con los nombres IAM de la región, red = la de la solicitud | salida 1 (`SETUP NOT VERIFIED`) |

`run` y `plan` rechazan un stack base que no esté `ready`. Repetir `setup --apply` no cambia nada y vuelve a verificar.

### 5.1 Adoptar el stack de acceso anterior

Los roles del antiguo stack de acceso de GitHub tienen los **mismos ids lógicos y nombres** que los de `validation-base.yaml`. Con `aws.base_stack` = nombre de ese stack (por defecto era `cce-a09-github-access`), `setup --apply` lo **actualiza en el lugar**: CloudFormation elimina solo el rol de CI (`ValidationRole`, `cce-a09-github-validation`) y con él su confianza OIDC; conserva `cce-a09-cfn-execution`, `cce-a09-host-boundary`, `cce-a09-watchdog` y el grupo de schedules; descarta los parámetros `GitHubOidcProviderArn`, `GitHubSubject` y `ParityObjectArn`. El **proveedor OIDC** de la cuenta no pertenece al stack y no se toca (puede estar en uso por otros repositorios).

### 5.2 Revocación de la confianza OIDC del stack anterior

Cambio externo, reversible, que se ejecuta **solo con la autorización del usuario**:

1. **AWS** (con la solicitud local cuyo `aws.base_stack` es el stack anterior):

   ```bash
   deploy/inference/bin/a09-aws-validation setup --request ~/.config/cce-inference/a09-validation/<id>.json --profile <perfil>
   ```

   ```bash
   deploy/inference/bin/a09-aws-validation setup --request ~/.config/cce-inference/a09-validation/<id>.json --profile <perfil> --apply
   ```

   El primero muestra el plan (`to_remove: ValidationRole`, `federated_trust`); el segundo lo aplica y verifica que no quede ningún rol con confianza federada. **Reversión**: volver a desplegar la plantilla anterior con sus parámetros (`git show <commit>:deploy/inference/aws/github-validation-access.yaml > /tmp/old.yaml`, luego `aws cloudformation deploy --stack-name <stack> --template-file /tmp/old.yaml --capabilities CAPABILITY_NAMED_IAM --parameter-overrides GitHubOidcProviderArn=… GitHubSubject=…`), que recrea el rol con el mismo trust.
2. **GitHub**: `gh variable delete CCE_A09_AWS_ROLE_ARN --repo <owner>/<repo>`. **Reversión**: `gh variable set CCE_A09_AWS_ROLE_ARN --repo <owner>/<repo> --body <arn>`. Sin el workflow (retirado), la variable ya no tiene uso; su valor contiene el ARN del rol (y por lo tanto el número de cuenta).

### 5.3 Revocación aplicada (2026-11-24)

Con la autorización expresa del usuario, desde `fix/a09-1-local-aws-validation`, con la identidad del operador y la solicitud local:

| Paso | Resultado |
|---|---|
| Change set real `revoke-github-oidc` sobre el stack de acceso anterior (`validation-base.yaml`, parámetros con `UsePreviousValue`), creado **sin ejecutar** | `CREATE_COMPLETE`; **un único cambio**: `Remove ValidationRole (AWS::IAM::Role cce-a09-github-validation)`; ningún `Add` ni `Modify`; VPC, subred y tipo de instancia sin cambios |
| Ejecución del change set | stack en `UPDATE_COMPLETE`; recursos: `CfnExecutionRole`, `HostPermissionsBoundary`, `WatchdogRole`, `WatchdogScheduleGroup` (los cuatro conservados); salidas sin `ValidationRoleArn` ni `GitHubSubject` |
| Verificación en IAM | `iam get-role cce-a09-github-validation` → `NoSuchEntity`; ningún rol de la cuenta confía en este repositorio; el proveedor OIDC compartido sigue (uno) y los roles de otros repositorios que lo usan siguen intactos; `cce-a09-cfn-execution`, `cce-a09-watchdog` y el grupo de schedules (`ACTIVE`) existen; `setup` (plan) → `ready: true`, `action: none`, `federated_trust: {}`, `template_matches: true` |
| GitHub | `gh variable delete CCE_A09_AWS_ROLE_ARN`; la variable ya no figura en `gh variable list` y la API devuelve 404 |
| `plan` (solo lecturas) | `ready: run would claim the id and create the stack` (salida 0); ninguna escritura en AWS |

## 6. Garantías por modo de fallo

| Situación | Qué detiene la GPU | Qué se informa |
|---|---|---|
| La validación falla (medición, veredicto, carga sin prueba de estar en GPU, bootstrap) | `gpu-validation.py` y la limpieza del `run` | `VALIDATION: failed …`, salida 1; `CLEANUP` aparte (`cleanup-run.json`) |
| Ctrl-C, SIGTERM o SIGHUP | limpieza del `run` (señales ignoradas mientras corre) | `VALIDATION: interrupted`, salida 130; `CLEANUP` aparte |
| Proceso muerto con SIGKILL, máquina apagada o sin red (también apenas aceptado `CreateStack`) | el schedule del stack (creado por CloudFormation con la instancia); luego `cleanup`, que reconoce el stack por la etiqueta de la reserva | la reserva queda sin `cleanup`; `cleanup` la completa |
| Falta de capacidad u otro fallo de `CreateStack` (`--on-failure DELETE`) | CloudFormation no crea la instancia o la borra con el stack; la limpieza lo verifica | `VALIDATION: failed: stack …: DELETE_COMPLETE; Host CREATE_FAILED: <motivo de AWS>`, salida 1; eventos completos en `stack-events.json`, leídos por `StackId` (por nombre, un stack borrado ya no existe) |
| El borrado automático sigue en curso cuando empieza la limpieza (corridas reales 003 y 004: ambos tamaños rechazados) | CloudFormation; la limpieza espera por `StackId` y verifica (§1.3) | salida 1 con `CLEANUP: verified` y el tipo del stack base restituido; salida 5 solo si vence el plazo o falla el borrado |
| Ctrl-C con el stack todavía en creación | la limpieza cancela la creación (borra el stack), también con `keep-stopped` | salida 130; nada puede lanzarse después |
| Interrupción Spot (§1.4) | EC2 termina la instancia; la limpieza cancela la solicitud y verifica | `VALIDATION: incomplete: Spot interruption (…)`, salida 1; `interruption.json` |
| Secuencia (§1.2): rechazo de capacidad confirmado del primer tipo, intento limpio, cuota, tiempo y presupuesto alcanzan | — (CloudFormation no creó la instancia) | se lanza la alternativa; `ALTERNATIVE: g6e.2xlarge launched` y el resultado de su validación |
| Secuencia: fallo que no es de capacidad, diagnóstico ambiguo, cuota, tiempo o presupuesto insuficientes | la limpieza del `run` | `VALIDATION: failed …`, `ALTERNATIVE: … omitted: <motivo>`, salida 1 |
| Secuencia: la limpieza del primer intento no se verifica (`DELETE_FAILED`, instancia o volumen restante) | schedule del stack mientras exista; limpieza del `run` | parada sin alternativa; salida 5 si la limpieza del `run` tampoco verifica |
| Secuencia: el cambio de tipo del stack base falla o no se verifica | — (ningún lanzamiento con ese tipo) | salida 1; `BASE STACK TYPE` con el resultado de la restitución |
| Falla la limpieza (stack no se borra, instancia no verificada) | schedule del stack (sigue con él) o del proceso (no se desarma) | salida **5** (`CLEANUP FAILED`, con el comando para repetirla) aunque la validación haya pasado; `outcome.json` conserva el resultado de la validación |
| Solicitud no reservada (rechazo) y luego `cleanup` | — | `cleanup.json`: `not_claimed`, nada detenido ni borrado |
| Reintento de una solicitud cuyo stack adoptó otra | — | `cleanup.json`: `not_owned`, recursos preservados |
| Mismo id otra vez | — (nada creado) | `DUPLICATE … no new spend`, salida 3 |
| Cuenta equivocada, CLI ≠ boto3, sin credenciales, `--profile` + claves en el entorno, solicitud inválida o dentro del checkout | — (nada escrito) | salida 2 |
| Región cruzada (§1.1), nombre IAM del stack base ocupado, tarifa de AWS mayor que la del manifiesto o ilegible | — (nada escrito) | salida 2 |

## 7. Permisos de los roles (mínimo privilegio, acotado por recurso y etiqueta)

| Principal | Puede | No puede |
|---|---|---|
| Identidad del operador | §2 | — (es la del usuario; el repositorio no la conoce) |
| `cce-a09-cfn-execution` (CloudFormation; `-us-west-2` en Oregon, §5) | crear y borrar los recursos de `cloudformation.yaml`: `RunInstances` solo del tipo del parámetro `InstanceType` del stack base (el del intento en curso, §1.2) y solo en la subred autorizada, grupos de seguridad solo en la VPC autorizada, volúmenes cifrados, rol del host `cce-inference-*` **solo con el límite** de su región (`cce-a09-host-boundary[-<región>]`) y solo con `AmazonSSMManagedInstanceCore`, el schedule `cce-inference-*` del grupo y `PassRole` del rol del watchdog a Scheduler; para Spot, crear, usar y borrar launch templates con `cce:role = inference` | quitar o cambiar el límite de permisos; otros tipos de instancia o subredes |
| Rol del host (por stack) | agente SSM y leer su API key, acotado por el límite | nada fuera de SSM |
| `cce-a09-watchdog` (Scheduler; `-us-west-2` en Oregon) | `ec2:StopInstances` en instancias `cce:role = inference` con `cce:validation-id`; `ec2:TerminateInstances` solo si además tienen `cce:purchase-option = spot` | nada más |

## 8. Evidencia, secretos y paridad

Evidencia y trabajo **fuera del checkout** (el comando lo exige): por defecto `${XDG_STATE_HOME:-~/.local/state}/cce-inference/a09-validation/<id>/<comando>-<UTC>/` y `…-work/` al lado; `--evidence` y `--workdir` los cambian.

| Archivo | Contenido |
|---|---|
| `request.json`, `plan.json`, `setup.json`, `identity.json` | la solicitud; el plan; el stack base antes y después; la identidad verificada |
| `preflight.json`, `claim.json` | región, identidad (CLI y boto3), herramientas locales (`aws`, `session-manager-plugin`, Python), cuota y uso, red y ruta de salida, AMI, stack base, hash de la plantilla, tarifa regional (AWS y manifiesto) y peor caso de gasto, paridad; reserva del id (región, operador, commit del checkout, token) |
| `provision.json`, `watchdog.json` | región, `StackId`, parámetros del stack, salidas, registro de propiedad (sin token), línea de tiempo, primera carga en GPU, fallo del stack con su causa; schedule de parada |
| `launch.json`, `interruption.json` | el lanzamiento aceptado por EC2 (instancia, tipo, AZ, tipo de compra); la interrupción Spot con el motivo de EC2 |
| `stack-events.json` | si la creación falla: los eventos del stack, del más antiguo al más reciente, leídos por `StackId` (el del último intento fallido) |
| `attempts/<n>-<tipo>/` | por intento: `provision.json` (resultado, `StackId`, diagnóstico de capacidad, cota de lo cobrado), `stack-events.json`, `cleanup.json` (limpieza del intento fallido o de la corrida) y `cleanup-run.json` (la de la corrida, si el intento ya tenía la suya), `base-stack.json` (tipo antes y después, cambio verificado) y, para la alternativa, `precheck.json` (cuota, tiempo y presupuesto justo antes de lanzarla) |
| `attempts.json` | resumen: tipos pedidos, tipo aprovisionado y validado, cada intento y el destino de la alternativa con su motivo (también en `outcome.json`) |
| `bootstrap.log`, `cloud-init-status.txt`, `bootstrap-server-journal.log`, `bootstrap-gpu-offload.json` | primer arranque y **dónde quedaron los pesos** (`verified`, `partial`, `cpu_fallback` o `no_evidence`, con su motivo; [contrato §6.2](inference-deployment.md)) |
| `gpu-diagnostic.txt` | solo si el primer arranque falla con SSM disponible (bootstrap, CUDA no disponible, servidor, carga no probada en GPU): `nvidia-smi`, dispositivos, comando y log del servidor y resultado del parser, tomados **antes de la limpieza**. Son dos lecturas con plazo; si no se pueden hacer, lo dice y la limpieza sigue igual |
| `gpu-validation/` | toda la evidencia de `gpu-validation.py` (contrato §6.2) |
| `outcome.json`, `cleanup-run.json`, `cleanup.json` | resultado de la validación, limpieza del `run` y limpieza de `cleanup`, por separado |

**Secretos**: la API key se genera localmente, va a SSM como SecureString y a un archivo 0600 en el directorio de trabajo (fuera de la evidencia); nunca se imprime. Al terminar, `redact` reemplaza toda aparición de la API key y de las credenciales del entorno (`AWS_*`) en la evidencia y elimina archivos con nombre de clave.

**Paridad (ZIP opcional, local, fuera de Git)**: con `parity.zip_path` o `--parity-zip`, el preflight verifica que exista fuera del checkout, su SHA-256 (si la solicitud lo fija; si no, lo registra), rutas seguras y la estructura (`CAWbase_benchmark_v1.1/` y `corrida_nocturna/`); el `run` lo descomprime en el directorio de trabajo antes de reservar el id, y `gpu-validation.py` ejecuta `parity.sh` en el perfil de referencia. Las predicciones crudas y el log del proxy reproducen el corpus privado: se mueven fuera de la evidencia (`withheld.json` con su SHA-256). **Sin ZIP**, la paridad queda **pendiente** (`parity.status = pending`): la corrida da el resto (AC-A09-1-15, 18, 21, 23, 24, 25 y la parte estructurada de 19); la calidad de Q8_0 con la metodología de la referencia (parte de AC-A09-1-19 y AC-A09-1-26) sigue pendiente.

**Evaluación de A09-2 en la misma instancia (E-A09-66)**: con `evaluation`, después de la paridad y de aprobar el perfil de referencia, `gpu-validation.py` ejecuta [`evaluate.py`](a09-2-evaluation-plan.md) con el intérprete del repositorio (`.venv`, o `CCE_EVAL_PYTHON`): la calibración (una repetición, un documento largo) y, solo si al menos el 80 % de sus casos dio una respuesta válida, la partición reservada con `--protect`. Antes de reservar el id se comprueban la huella de los umbrales, que estén fuera del checkout, el intérprete y las huellas del benchmark. Se corta 10 min antes del fin del tiempo de la validación; las repeticiones terminadas quedan en `gpu-validation/evaluation-<partición>/`. La paridad y la evaluación miden el modelo: su resultado figura en `steps.parity` y `steps.evaluation` de `summary.json`, y en las líneas `PARITY` y `A09-2 EVALUATION` del informe, y **no cambia** `VALIDATION`.

## 9. Costos

Peor caso de instancia por solicitud = tarifa Linux bajo demanda del tipo en la **región de la solicitud** (`manifest.json aws.instance_types.<tipo>.on_demand_usd_per_hour.regions`: `g6e.xlarge` 1,861 USD/h y `g6e.2xlarge` 2,24208 USD/h, ambas en `us-east-1` y en `us-west-2`, vigencia 2026-11-01, verificadas con la Price List API el 2026-12-01 y el 2026-12-02) × (`max_runtime_minutes` + 15 + 10) / 60; debe ser ≤ `max_spend_usd` o la solicitud se rechaza (`check` lo comprueba sin AWS). El preflight de `plan` y `run` vuelve a leer la tarifa de AWS para esa región: si es **mayor** que la del manifiesto, rechaza (salida 2: actualizar el manifiesto antes de gastar); si es menor, el techo usa la del manifiesto. Con una secuencia, `check` comprueba el techo con el primer tipo; `plan` calcula el peor caso de cada intento y bloquea la alternativa si no entra; antes de lanzarla, el presupuesto restante de la **misma** corrida debe cubrir lo ya cobrado más la alternativa hasta la parada del watchdog (§1.2). Con 240 min y `max_spend_usd` 10, ambos intentos entran (8,22 y 9,90 USD). El límite de gasto, el schedule de parada creado con la instancia y la verificación de la limpieza no cambian con la región. Con `keep-stopped`, el stack detenido cuesta ≈ 14,6 USD/mes de EBS (contrato §4.2) hasta que se elimine. El stack base, el watchdog, los parámetros estándar de SSM y la reserva de ids no tienen costo apreciable.

## 10. Pruebas y límites

**Probado con AWS simulado** (`deploy/inference/controller/tests/test_aws_validation.py`, 159 pruebas; el `aws` falso de `tests/fake_aws.py` resuelve la identidad como la cadena estándar —claves del entorno, luego `AWS_PROFILE` en el archivo de credenciales— y un STS falso responde a **boto3 real** por `AWS_ENDPOINT_URL_STS`; una trampa `gh` falla si se la llama): corrida completa `delete` y `keep-stopped` con un perfil nombrado (todas las llamadas, también las de los procesos hijos y del host simulado, con la misma clave y `us-east-1`; sin `gh` ni OIDC); credenciales temporales en el entorno sin perfil; cuenta equivocada en `plan`, `setup`, `run` y `cleanup` (una sola llamada, a STS); CLI ≠ boto3; sin credenciales; `--profile` con claves en el entorno; solicitud inválida o dentro del checkout (ninguna llamada a AWS); `plan` sin escrituras y con id reservado; `setup` que crea, es idempotente y **revoca un rol de CI con confianza federada** conservando los demás; `run` rechazado mientras ese rol exista; red inutilizable y `deploy` fallido; reintento sin gasto; `reuse`; quince rechazos del preflight (entre ellos, una AMI sin `ImageOwnerAlias`) sin escribir nada; paridad local (SHA-256, rutas inseguras, estructura, `--parity-zip` en el plan); fallo de validación ≠ fallo de limpieza (salida 5 y dos líneas); offload parcial; SIGTERM y SIGINT durante el bootstrap; proceso muerto con SIGKILL y la parada por el schedule del stack; proceso perdido apenas aceptado `CreateStack`; propiedad (no reservado, recreado, adoptado, reintento antiguo, `reuse` sin registro); redacción. **Regiones** (el `aws` falso separa el estado por región; IAM es global): corrida completa en `us-west-2` con todas las llamadas en esa región salvo la Price List API; coexistencia de los stacks base de ambas regiones; nombre IAM ocupado rechazado antes de desplegar; ocho rechazos de región o tarifa sin escrituras; techo de gasto con la tarifa de la región; y la regresión de `DELETE_COMPLETE []` (fallo de creación diagnosticado por `StackId`), también con el `Host` sin `PhysicalResourceId` (E-A09-40: la corrida termina con la causa, sin agotar el plazo). **Secuencia de capacidad** (§1.2; el `aws` falso rechaza por capacidad los tipos que se le indiquen, simula el rol de ejecución limitado al `InstanceType` del stack base, un borrado `DELETE_FAILED` con su volumen y eventos ilegibles): ambos tamaños parametrizados en el manifiesto, las plantillas y el generador; secuencias inválidas rechazadas sin AWS; solicitudes de un solo tipo con cualquiera de los dos; `plan` con cada intento y la alternativa bloqueada sin cuota; éxito del primario sin segundo lanzamiento; rechazo de capacidad seguido del éxito de la alternativa (`delete` y `keep-stopped`, stack base cambiado, verificado y restituido); alternativa omitida por cuota, presupuesto o tiempo; limpieza fallida del primer intento (con y sin recuperación en la limpieza de la corrida); fallos que no habilitan la alternativa (IAM, otro fallo de creación, capacidad de otra AZ, eventos ilegibles, bootstrap, offload parcial); cada tamaño una sola vez; el rol de ejecución solo lanza el tipo que permite el stack base; la recomprobación de la cuota entre el cambio de tipo y el `CreateStack` de la alternativa; un cambio de tipo fallido no informa la alternativa como lanzada. Contrato estático en `tests/test_a09_aws_validation_local.py` (ningún workflow con `id-token` ni credenciales de AWS; stack base sin confianza federada; nombres IAM de `us-east-1` conservados y los de `us-west-2` sufijados, iguales a los del orquestador; regla de regiones; `AllowedValues` del `InstanceType` del stack base = tipos del manifiesto; ARN regionales acotados a su región; ninguna región fija en el orquestador salvo el endpoint de precios; ningún identificador real de cuenta o red en el árbol versionado).

**Buscador, probado con AWS simulado** (`deploy/inference/controller/tests/test_capacity_search.py`, 43 pruebas): secuencia completa con cambios de zona, región y modalidad; intervalo después de la limpieza; presupuesto acumulado; fin con el resultado de la validación; bloqueo entre procesos; Ctrl+C; recuperación; interrupción Spot. Detalle en el [informe §2.14](a09-1-implementation-report.md#214-limpieza-corregida-y-buscador-de-capacidad-encargo-del-usuario-2026-12-07).

**Verificado contra AWS real, solo lecturas (2026-11-24)**: `setup` (plan) y `plan` con la identidad del operador: identidad igual por la CLI y por boto3; el plan del stack anterior muestra exactamente `to_remove: ValidationRole` con su confianza federada, parámetros GitHub descartados y la red sin cambios; `plan` rechaza la corrida mientras ese rol exista; `get-template` devuelve el cuerpo original, comparable con la plantilla del repositorio. Tras la revocación (§5.3): `plan` listo con la identidad del operador (CLI = boto3), cuota de 4 vCPU libre, red con salida por IGW, la DLAMI de Amazon resuelta y el stack base `ready`. La primera lectura real reveló que el preflight leía un campo inexistente (`OwnerAlias` en lugar de `ImageOwnerAlias` de `DescribeImages`) y rechazaba la DLAMI legítima; el simulador repetía el mismo nombre. Corregido, con el simulador en la forma real de la respuesta y una regresión.

**Corridas reales en `us-east-1` (2026-11-25, ejecutadas por el usuario)**: cuatro solicitudes, una por AZ (`a` a `d`), fallaron al crear la instancia; la limpieza quedó verificada en las cuatro y no quedó ningún stack ni instancia. El informe decía solo `DELETE_COMPLETE []` porque los eventos se leían por nombre de un stack ya eliminado; leídos por `StackId` (2026-12-01), los cuatro dicen `Host CREATE_FAILED: We currently do not have sufficient g6e.xlarge capacity in the Availability Zone you requested`. Corregido (E-A09-39, regresión en las pruebas).

**Verificado contra AWS real, solo lecturas (2026-12-01)**: `validate-template` de la plantilla base en ambas regiones; en `us-west-2`, identidad CLI = boto3 en la región, VPC por defecto con salida por IGW, `g6e.xlarge` ofrecida en sus cuatro AZ, cuota G/VT de 4 vCPU libre, DLAMI de Amazon resuelta en la región y tarifa de la Price List API igual al manifiesto; `setup` (plan) de Oregon: `create` con los nombres sufijados y sin conflictos IAM; `plan` de Oregon rechazado hasta que exista su stack base; un cruce real (VPC de Virginia en una solicitud de Oregon) rechazado antes de escribir. Detalle en el [informe §2.12](a09-1-implementation-report.md#212-validación-en-us-west-2-y-diagnóstico-por-stackid-decisión-del-usuario-2026-12-01).

**Corridas reales en `us-west-2` (2026-12-02, ejecutadas por el usuario)**: `usw2-001` (`us-west-2a`) y `usw2-002` (`us-west-2b`), con el stack base de Oregon ya desplegado, terminaron con «timed out waiting for the instance of the stack (1200s)»: CloudFormation devolvía el `Host` sin id de instancia y la espera no leía el fallo. Leídos por `StackId`, los eventos de ambos dicen `Host CREATE_FAILED: We currently do not have sufficient g6e.xlarge capacity in the Availability Zone you requested`, seguido de `DELETE_COMPLETE`. Corregido (E-A09-40); dio lugar a la alternativa de capacidad (D-A09-11).

**Verificado contra AWS real, solo lecturas (2026-12-02)**: en `us-west-2`, `g6e.xlarge` (4 vCPU, 32 GiB) y `g6e.2xlarge` (8 vCPU, 64 GiB, la misma L40S) ofrecidas en las cuatro AZ; Price List API: 1,861 y 2,24208 USD/h en ambas regiones (vigencia 2026-11-01), iguales al manifiesto; cuota G/VT de 4 vCPU con el aumento a 8 en `CASE_OPENED`; ninguna instancia G; stack base de Oregon `UPDATE_COMPLETE` con `InstanceType` = `g6e.xlarge`. Detalle en el [informe §2.13](a09-1-implementation-report.md#213-alternativa-de-capacidad-g6e2xlarge-decisión-del-usuario-2026-12-02).

**Verificado contra AWS real, solo lecturas (2026-12-07)**: `validate-template` de ambas plantillas con Spot; cuota Spot G/VT **0** en `us-east-1` y `us-west-2` (bajo demanda: 4 y 8 vCPU); el rol `AWSServiceRoleForEC2Spot` no existe en la cuenta; tarifas de `aws.associated_costs`; `plan` del buscador en ambas regiones, con los stacks base reales. Mientras la cuota y el rol falten, el buscador omite Spot.

**Primera búsqueda real (2026-12-07, ejecutada por el usuario)**: 26 intentos rechazados por capacidad (24 On-Demand en ambas regiones y 2 Spot en `us-west-2`), con cambios reales de subred y tipo del stack base entre intentos. En el 27, EC2 lanzó una `g6e.xlarge` Spot en `us-west-2b` y el recurso `Watchdog` falló: `EndDate needs to follow the format yyyy-MM-ddTHH:mm:ss.SSSZ`. CloudFormation borró el stack, la instancia quedó `terminated` y el buscador verificó la limpieza y la restitución de ambos stacks base. La validación no llegó a ejecutarse. Corregido (E-A09-61); detalle en el [informe §2.16](a09-1-implementation-report.md#216-formato-de-las-fechas-del-watchdog-encargo-del-usuario-2026-12-07).

**Segunda y tercera instancia de la búsqueda (2026-12-08, ejecutada por el usuario)**: el intento 28 (Spot) creó el stack completo, con el schedule del watchdog, y cargó el modelo sin evidencia de dónde ([informe §2.17](a09-1-implementation-report.md#217-evidencia-de-la-carga-en-gpu-encargo-del-usuario-2026-12-08)). El 33, una `g6e.xlarge` On-Demand en `us-west-2a`, probó la carga completa en GPU, el túnel SSM, el arranque por demanda, la parada y el borrado del stack; su trabajo terminó en `output_truncated` y la campaña de perfiles no empezó ([informe §2.18](a09-1-implementation-report.md#218-salida-truncada-del-primer-trabajo-por-demanda-encargo-del-usuario-2026-12-08)).

**No verificado en Spot y en el buscador**: una interrupción real y la validación completa.

**No verificado**: que el watchdog actúe en una corrida real (su schedule se creó, pero la limpieza normal llegó antes), la alternativa de capacidad dentro de una misma corrida de `a09-aws-validation` (§1.2) y la campaña de perfiles en GPU.

## 11. Historial: automatización por GitHub Actions (retirada)

Del 2026-11-24 (merge del PR #10) hasta este cambio existió una variante en la que mergear a `main` una solicitud versionada `deploy/inference/validation-requests/<id>.json` ejecutaba la validación en GitHub Actions con un rol OIDC (`cce-a09-github-validation`) del stack de acceso `cce-a09-github-access`, una variable del repositorio `CCE_A09_AWS_ROLE_ARN` y un workflow de diagnóstico del `sub`. Nunca se ejecutó con gasto: el rol no se asumió nunca. Por decisión del usuario (D-A09-09) se retiraron el workflow, el diagnóstico, el directorio vigilado, la operación de habilitación para GitHub (`enable_access.py`) y la plantilla con el rol OIDC; el orquestador, la plantilla del host, la parada en AWS, la propiedad, las garantías de limpieza y las pruebas simuladas se conservan, adaptados a la ejecución local. Elecciones de aquella variante: E-A09-21 a E-A09-30 (las que siguen vigentes, adaptadas, se indican en el registro de decisiones). El historial de Git conserva aquellos archivos y la evidencia de la habilitación aplicada; este cambio no reescribe el historial.

## 12. Buscador de capacidad

`deploy/inference/bin/a09-capacity-search` prueba, de a una, las combinaciones autorizadas (tipo de compra, región, AZ, subred y tamaño) hasta que EC2 acepta un lanzamiento, y ejecuta sobre esa instancia la validación de este documento (D-A09-12). Corre en primer plano: no instala un daemon ni programa nada que lo inicie.

```text
a09-capacity-search check [--config F]               sin AWS: orden de los intentos, reservas y límites
a09-capacity-search plan  --config F [--profile P]   solo lecturas: qué combinaciones son elegibles ahora y por qué no las otras
a09-capacity-search run   --config F [--profile P]   la búsqueda; GASTA cuando EC2 acepta un lanzamiento
```

### 12.1 Preparación y uso

1. Cada región de la lista necesita su stack base, creado una vez con `a09-aws-validation setup --apply` (§5). El buscador solo lo actualiza.
2. Para Spot, además: cuota Spot G/VT y el rol vinculado (§1.4). Si faltan, esas combinaciones se informan como no elegibles y la búsqueda sigue con las otras.
3. Copiar el ejemplo fuera del checkout y completar la cuenta, las redes y la autorización:

```bash
mkdir -p ~/.config/cce-inference/a09-capacity
cp deploy/inference/validation/capacity-search.example.json ~/.config/cce-inference/a09-capacity/q8-search-01.json
deploy/inference/bin/a09-capacity-search check --config ~/.config/cce-inference/a09-capacity/q8-search-01.json
deploy/inference/bin/a09-capacity-search plan  --config ~/.config/cce-inference/a09-capacity/q8-search-01.json --profile mi-perfil
caffeinate -i deploy/inference/bin/a09-capacity-search run --config ~/.config/cce-inference/a09-capacity/q8-search-01.json --profile mi-perfil
```

`caffeinate -i` evita que la Mac entre en reposo por inactividad mientras corre; no impide el reposo al cerrar la tapa.

### 12.2 Configuración

Ejemplo completo, con datos **ficticios** ([`capacity-search.example.json`](../deploy/inference/validation/capacity-search.example.json)):

```json
{
  "schema_version": 1,
  "session_id": "q8-search-01",
  "purpose": "EJEMPLO FICTICIO: copiarlo FUERA del checkout y completar la cuenta, las redes y la autorización reales. Busca una g6e en las zonas autorizadas y ejecuta la validación de A09-1 (Qwen3.6-27B Q8_0).",
  "authorization": {
    "spend_approved": true,
    "network_approved": true,
    "base_stack_update_approved": true,
    "approved_by": "REEMPLAZAR: quien autoriza el gasto, las redes y los cambios del stack base",
    "approved_on": "2026-01-01",
    "max_spend_usd_per_run": 10,
    "max_spend_usd_session": 25
  },
  "aws": {
    "account_id": "123456789012",
    "base_stack": {
      "us-east-1": "cce-a09-validation-base-east",
      "us-west-2": "cce-a09-validation-base"
    }
  },
  "search": {
    "modes": ["on-demand", "spot"],
    "interval_minutes": 15
  },
  "on_demand": [
    {
      "region": "us-west-2",
      "availability_zone": "us-west-2a",
      "vpc_id": "vpc-0123456789abcdef0",
      "subnet_id": "subnet-0123456789abcdef0",
      "assign_public_ip": true,
      "instance_types": ["g6e.xlarge", "g6e.2xlarge"]
    },
    {
      "region": "us-west-2",
      "availability_zone": "us-west-2b",
      "vpc_id": "vpc-0123456789abcdef0",
      "subnet_id": "subnet-11111111111111111",
      "assign_public_ip": true,
      "instance_types": ["g6e.2xlarge"]
    }
  ],
  "spot": [
    {
      "region": "us-east-1",
      "availability_zone": "us-east-1d",
      "vpc_id": "vpc-22222222222222222",
      "subnet_id": "subnet-22222222222222222",
      "assign_public_ip": true,
      "instance_types": ["g6e.xlarge"]
    }
  ],
  "run": {
    "after_run": "delete",
    "ami": "resolve-latest",
    "limits": {
      "max_runtime_minutes": 240,
      "bootstrap_timeout_minutes": 60
    },
    "validation": {
      "profiles": ["reference-8k-1slot", "candidate-16k-1slot", "candidate-16k-2slot"],
      "server_profile": "reference-8k-1slot"
    },
    "parity": null
  }
}
```

| Campo | Regla |
|---|---|
| `session_id` | 1–20 caracteres `[a-z0-9-]`; identifica el estado y el presupuesto acumulado. Una sesión con resultado de validación está terminada: otra búsqueda lleva otro id. La nueva cuenta su gasto desde cero: para conservar el tope ya autorizado, su `max_spend_usd_session` es el saldo de la anterior |
| `authorization` | como en la solicitud (§3), más `base_stack_update_approved` (el buscador cambia la subred y el tipo del stack base), `max_spend_usd_per_run` (instancia, por corrida) y `max_spend_usd_session` (todo lo contado, hasta 1000) |
| `aws` | `account_id` y, opcional, `base_stack`: un nombre para todas las regiones o un objeto región → nombre, si difieren (por defecto `cce-a09-validation-base`). `us-east-1` puede conservar el stack adoptado en §5.1 |
| `search.modes` | qué tipos de compra se prueban y en qué orden: `["on-demand"]`, `["spot"]`, o ambos en cualquier orden |
| `search.interval_minutes` | 1–1440; se cuenta desde que terminó el intento anterior **y su limpieza** |
| `on_demand`, `spot` | listas ordenadas e independientes; cada entrada da región, AZ, VPC, subred, `assign_public_ip` e `instance_types` (`g6e.xlarge`, `g6e.2xlarge`, en el orden deseado) |
| `run` | lo común a todos los intentos: `after_run` (`delete`, el del ejemplo, borra los recursos del intento al terminar; `keep-stopped`, elegido a propósito, conserva la instancia detenida; Spot usa siempre `delete`), `limits`, y opcionales `ami` (`resolve-latest`, o un objeto región → `ami-…`), `validation`, `parity` y `evaluation`, con las reglas de §3 |

El orden es el de la configuración. `plan` muestra el precio Spot actual para orientarlo; no se consultan puntajes de capacidad. Solo la respuesta de EC2 al lanzamiento confirma la capacidad.

### 12.3 Qué hace `run`

1. Toma los bloqueos locales (sesión y stack base de cada región). Si otro proceso los tiene, sale con 3.
2. Resuelve cualquier intento propio sin final verificado, antes de lanzar otro.
3. Elige la siguiente combinación elegible: identidad, red, oferta, cuota del tipo de compra, tarifa, stack base y presupuesto, leídos en ese momento. Si ninguna lo es, espera el intervalo y vuelve a comprobar.
4. Apunta el stack base a la subred y al tipo del intento (`setup --apply`, verificado) si hace falta.
5. Ejecuta `a09-aws-validation run` con una solicitud generada de id único (`<sesión>-<n>-<4 hex>`): su propia reserva, stack y token de idempotencia.
6. Según el resultado:

| Resultado del intento | Qué sigue |
|---|---|
| Rechazo de EC2 por capacidad, precio Spot, cuota o límite de llamadas, confirmado por los eventos del stack; respuesta transitoria explícita de AWS antes de crear nada | con la limpieza verificada, intervalo y combinación siguiente; después de la última, la primera |
| Lanzamiento aceptado | `CAPACITY FOUND`: la búsqueda se suspende y corre la validación |
| Validación terminada, aprobada o no | fin con ese resultado, tras verificar la limpieza y restituir los stacks base; si la restitución falla, salida 6 |
| Interrupción Spot confirmada y limpia | intento `incomplete`; intervalo y combinación siguiente |
| Otro error (identidad, IAM, plantilla, arranque, validación) | fin con la evidencia |
| Limpieza sin verificar | fin con salida 5; ningún lanzamiento hasta resolverla |

Al terminar, cada stack base vuelve a los parámetros que tenía al empezar, salvo que quede un intento sin verificar o una instancia conservada, que dependen de los actuales. La plantilla del stack base sí queda en la versión del checkout. Antes de escribir en un stack base se vuelve a verificar la identidad.

La salida 0 exige las tres cosas: validación aprobada, limpieza del intento verificada y stacks base restituidos (los que corresponda según el párrafo anterior). Si la restitución falla, la sesión queda `restore_pending` y sale con 6: `state.json` guarda el resultado de la validación (`validation_result`) y, por región, el stack, los parámetros a restituir y el error (`restore_pending`). Una búsqueda que termina por otro motivo (presupuesto, interrupción, error) conserva su código de salida y también registra `restore_pending`.

Salida ilustrativa, con datos ficticios (las líneas con `|` son del validador):

```text
[10:00:02] capacity search q8-search-01: 4 combination(s), one attempt at a time, 15 min after each verified cleanup; at most 10 USD of instance per run and 25 USD in the session (0.00 already counted)
[10:00:09] ATTEMPT 1 (q8-search-01-001-3fa2): ON-DEMAND g6e.xlarge, us-west-2a, subnet-0123456789abcdef0; reserve 8.41 of 25.00 USD left (instance at most 1.8610 USD/h)
[10:00:12]   | …
[10:03:40] RESULT of attempt 1: rejected: capacity: EC2 rejected g6e.xlarge in us-west-2a: … Cleanup verified; charged at most 0.01 USD, 24.99 left
[10:03:40] NEXT ATTEMPT at 2026-01-01 10:18:40 -03 (in 15.0 min): on-demand g6e.2xlarge in us-west-2a (subnet-0123456789abcdef0), if eligible
```

### 12.4 Presupuesto

Antes de cada lanzamiento, el saldo de la sesión debe cubrir la **reserva** del intento:

- instancia: tarifa bajo demanda (también el precio máximo en Spot) × (`max_runtime_minutes` + 25 min del watchdog);
- recursos asociados: los dos volúmenes gp3, la IPv4 pública o el tráfico NAT de las descargas, y 0,05 USD para tráfico y llamadas (`manifest.json aws.associated_costs`).

Con el ejemplo: 8,41 USD para `g6e.xlarge` y 10,10 USD para `g6e.2xlarge`. Al terminar el intento, la reserva se reemplaza por una cota de lo usado: el tiempo transcurrido a esa tarifa o, si no hubo instancia, solo los centavos de los recursos asociados. Un intento sin verificar conserva la reserva completa. Si el saldo no alcanza para el intento más barato, la sesión termina con salida 4.

Son cotas calculadas localmente, no la factura de AWS. Quedan fuera los impuestos, las horas de un NAT gateway propio y los volúmenes de una instancia conservada detenida (≈ 14,6 USD/mes). Se mantienen el límite por corrida y el watchdog (§1, §9).

### 12.5 Ctrl+C, estado y recuperación

Ctrl+C (también SIGTERM y SIGHUP) impide nuevos lanzamientos. Durante la espera, la búsqueda termina enseguida. Con un intento activo, se cancela y se espera su limpieza acotada, que puede tardar hasta 40 min si CloudFormation está borrando el stack. Sale con 130 si todo quedó verificado y con 5 si no.

El estado vive en `${XDG_STATE_HOME:-~/.local/state}/cce-inference/a09-capacity/<session_id>/`:

| Archivo | Contenido |
|---|---|
| `state.json` | estado, próxima combinación y hora, y por intento: id, stack, `StackId`, instancia, resultado y gasto contado. Se escribe antes de cada acción que describe |
| `session.log`, `config.json`, `plan-*.json` | todo lo mostrado en consola; la configuración usada; cada `plan` |
| `requests/<id>.json`, `attempts/<id>/` | la solicitud generada y la evidencia del validador (§8) |

Para recuperar una sesión interrumpida, o retomar una que se detuvo por un error inesperado ya corregido, se repite el mismo `run`: primero resuelve lo pendiente (lee el resultado si el validador terminó solo, o ejecuta `cleanup`), conserva el gasto contado y sigue desde la próxima combinación. También se puede limpiar a mano con `a09-aws-validation cleanup --request <requests/id.json>`.

Si la validación ya había terminado, el mismo `run` **no lanza ni valida nada**: resuelve la limpieza si falta, reintenta solo la restitución pendiente y, una vez verificada, sale con el resultado original (0 aprobada, 1 no aprobada). El validador guarda su resultado en `attempts/<id>/run/validation.json` antes de limpiar, así que también se conserva si el proceso se corta durante el borrado. Una sesión ya cerrada sale con 2.

**Guardar el log y la evidencia en `~/pruebas_aws`.** Todo lo de la sesión se escribe bajo `XDG_STATE_HOME`; no hace falta redirigir la consola:

```bash
XDG_STATE_HOME="$HOME/pruebas_aws" caffeinate -i deploy/inference/bin/a09-capacity-search run --config ~/.config/cce-inference/a09-capacity/q8-search-01.json --profile mi-perfil
```

| Qué | Dónde, con `session_id` `q8-search-01` |
|---|---|
| Log de la sesión | `~/pruebas_aws/cce-inference/a09-capacity/q8-search-01/session.log` |
| Estado y resultado | `…/q8-search-01/state.json` |
| Evidencia de cada intento | `…/q8-search-01/attempts/<id>/` (`run/`, `run.log` y, si hubo, `setup/` y `cleanup-<UTC>/`) |

Para recuperar la sesión, repetir ese comando con **el mismo `XDG_STATE_HOME` y el mismo `session_id`**: con otra ruta, el buscador no ve el estado y empezaría una sesión nueva, que podría lanzar otra GPU. Los bloqueos locales (§12.6) también viven bajo `XDG_STATE_HOME`: mientras la sesión exista, usar la misma variable en `a09-capacity-search plan` y en cualquier `a09-aws-validation` ejecutado a mano.

Si un intento falló después de arrancar y `after_run` es `keep-stopped`, la instancia queda detenida para el diagnóstico y bloquea una búsqueda nueva de la misma sesión; el mensaje indica cómo borrarla.

**Salidas de `run`**: 0 validada; 1 la validación falló o un error inesperado detuvo la búsqueda; 2 rechazada (configuración, identidad, red, stack base, sesión terminada); 3 otro proceso tiene la sesión o un stack base; 4 presupuesto agotado; 5 limpieza sin verificar; 6 hay resultado de validación pero un stack base sin restituir (repetir `run`: solo restituye); 130 interrumpida, con la limpieza verificada. `check` y `plan`: 0, o 2 si hay algo que corregir.

### 12.6 Límites

- El bloqueo entre procesos es **de esta máquina** (`flock` por cuenta, región y stack base). `a09-aws-validation run`, `cleanup` y `setup --apply` usan el mismo y salen con 2 si está ocupado. No evita que otra máquina use el mismo stack base.
- Si la Mac se apaga o pierde la red durante un intento, el watchdog de AWS detiene (o termina, en Spot) la instancia; el resto se resuelve al repetir `run`.
- Con AWS real, la búsqueda, los rechazos por capacidad, la limpieza y la restitución de los stacks base; la validación sobre la instancia obtenida, solo con AWS simulado (§10).
