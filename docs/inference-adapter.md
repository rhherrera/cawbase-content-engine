# Adaptador de inferencia `llama-server` (A09-2)

> **Estado: A09-2 IMPLEMENTADA en el paquete (`0.7.0` sin cambio de versión, esquema, permisos ni dependencias), probada con un endpoint simulado en macOS y evaluada con Qwen3.6-27B Q8_0 en GPU real (2026-12-08, texto en español): veredicto formal `fail`; cerrada por el usuario (2026-12-08, D-A09-15) con ese límite.** No ejecutada en GitHub Actions ni en Linux local. Las cifras de este documento son requisitos o valores iniciales; las mediciones están en el [informe §8](a09-2-implementation-report.md#8-evaluación-con-q8_0-en-gpu-real-2026-12-08). Alcance y matriz: [especificación de A09-2](features/A09-2-adaptador-de-inferencia-y-evaluacion.md); plan de evaluación: [evaluación de A09-2](a09-2-evaluation-plan.md); decisiones: [A09-decisions](decisions/A09-decisions.md) (§6); evidencia: [informe de A09-2](a09-2-implementation-report.md).

Este documento conserva el contrato del adaptador real. **No cambia el contrato A03** ([inferencia y análisis](inference-and-analysis.md)): el adaptador es un `InferenceAdapter` más, compuesto por el host con `InferenceSetup`, y su salida pasa por la misma validación estricta (§5 de A03) y la misma construcción del resultado que la del mock. El despliegue del servidor (modelo, runtime, perfiles, readiness, encendido y apagado) es de A09-1 ([despliegue](inference-deployment.md)).

## 1. Alcance y fronteras

```text
host (CAWbase en B01, o cualquier host Python)
  └─ ContentEngine(config, inference=InferenceSetup(LlamaServerAdapter(LlamaServerConfig(url, alias, api_key, …)), timeout_s))
        analyze_text / trabajos A05 / protect_text A06 / A07 / A08   ← sin cambios
          └─ InferenceRequest (A03 §4.1) ─► LlamaServerAdapter.infer
                 presupuesto de tokens ─► segmentos ─► prompt versionado + esquema estricto ─► POST /v1/chat/completions
                 respuesta: JSON estricto ─► localización literal ─► reconciliación ─► RawInferenceOutput (A03 §4.2)
          └─ validación estricta A03 §5 ─► AnalysisResult (procedencia kind = "model")
```

**Incluye:** el adaptador `LlamaServerAdapter` para el endpoint OpenAI-compatible de `llama-server` (llama.cpp `b12329`, el de A09-1); su configuración, aportada por el host; el prompt y el esquema estructurado versionados; el presupuesto de entrada y salida en tokens; la segmentación con solapamiento; la localización literal de los fragmentos y la reconciliación de hallazgos en offsets exactos del texto original; el mapeo cerrado de errores; la propagación del timeout y de la cancelación; y la herramienta de evaluación (fuera de la wheel, [plan](a09-2-evaluation-plan.md)).

**Excluye:** AWS y el encendido o apagado de la GPU (A09-1: el adaptador habla con un **endpoint**, nunca con AWS; el paquete no gana `boto3` ni credenciales de nube); fallback a otro proveedor, a otro modelo o al mock (**no hay fallback**: si el endpoint falla, el análisis falla con un error tipado); reintentos automáticos; la cola, los workers y la composición en CAWbase (B01, después de A10); la habilitación del adaptador en el servicio HTTP independiente por variables de entorno (hoy solo existe `mock`; queda para A10, ver [límites §11](#11-límites-declarados)); rutas HTTP nuevas; cambios en A03–A08.

## 2. Composición y configuración

```python
# Implementado en A09-2 (0.7.0)
from cawbase_content_engine import ContentEngine, EngineConfig
from cawbase_content_engine.inference import InferenceSetup, LlamaServerAdapter, LlamaServerConfig

adapter = LlamaServerAdapter(
    LlamaServerConfig(
        base_url="http://10.0.0.12:8080",     # endpoint privado (A09-1); lo entrega la infraestructura del host
        model_alias="qwen3.6-27b-q8_0",        # = manifest.json models[targets.aws].alias
        api_key=secret_from_host_vault,        # nunca en el repositorio ni en logs
        model_version="sha256-7cdc25ae00036f20",
    )
)
engine = ContentEngine(EngineConfig(database_url=...), inference=InferenceSetup(adapter, timeout_s=180.0))
```

El host provee **URL, alias y credenciales**; el motor no lee el entorno ni archivos para obtenerlos. Construir el adaptador no hace E/S (solo valida). El adaptador es del host (A03 §4): `ContentEngine.aclose()` no lo toca; no mantiene conexiones persistentes, por lo que no necesita cierre.

| Campo de `LlamaServerConfig` | Predeterminado | Regla / origen |
|---|---|---|
| `base_url` | — | `http`/`https` absoluta con host; sin usuario, contraseña, consulta ni fragmento; un prefijo de ruta se respeta. Sin TLS el canal depende de la red privada (A09-1 §7) |
| `model_alias` | — | slug; se envía como `model` y `probe()` exige que `/v1/models` lo liste. Referencia: `qwen3.6-27b-q8_0` (`targets.aws` del [manifiesto](../deploy/inference/manifest.json)) |
| `api_key` | `None` | `Authorization: Bearer`; sin CR/LF; excluida de `repr` y de la identidad de configuración |
| `model_version` | `None` | slug opcional para la procedencia (p. ej. `sha256-` + 16 hex del GGUF) |
| `context_tokens` | 8192 | contexto **por slot** del perfil servido (`reference-8k-1slot`: `-c 8192 --parallel 1`); 1024–1 048 576 |
| `max_output_tokens` | 3072 | `max_tokens` de cada llamada (incluye el razonamiento acotado a 512 por el servidor); igual que la referencia |
| `prompt_margin_tokens` | 256 | holgura entre el prompt contado y el disponible |
| `max_segment_chars` | 6000 | tope de un segmento en puntos de código (acota también la salida esperada) |
| `min_segment_chars` | 500 | por debajo no se vuelve a dividir un segmento |
| `overlap_chars` | 300 | solapamiento entre segmentos consecutivos; `< min_segment_chars` |
| `max_segments` | 16 | segmentos por solicitud; el resto se declara no cubierto (§6.4) |
| `max_concurrency` | 1 | llamadas simultáneas al servidor desde este adaptador (= slots del perfil); el exceso espera dentro del timeout del motor |
| `exact_token_count` | `True` | cuenta exacta con `/apply-template` + `/tokenize` antes de enviar (E-A09-07 de A09-1) |
| `connect_timeout_s` | 5 | conexión TCP/TLS; vencido ⇒ `inference_unavailable` (`unreachable`) |
| `max_response_bytes` | 4 MiB | respuesta HTTP mayor ⇒ `inference_output_invalid` (`output_too_large`) |
| `ssl_context` | `None` | contexto TLS del host para `https` (por defecto, el del sistema) |

El **timeout** sigue siendo el de `InferenceSetup.timeout_s` (A03 §8.3, 0 < t ≤ 600 s) y cubre la solicitud completa (espera de slot, todos los segmentos y sus conteos). Con Q8_0 en la L40S, un texto breve tardó 35 s de mediana y 39,6 s como máximo, de a una solicitud; la referencia Q4_K_M usó 180 s por caso y es el valor recomendado hasta medir (P-A09-13).

## 3. Protocolo con `llama-server`

| Operación | Uso en el adaptador |
|---|---|
| `GET /health` | `probe()`: 200 ⇒ sigue; 503 ⇒ `loading`; otro ⇒ `unavailable`. No decodifica |
| `GET /v1/models` | `probe()`: el alias debe estar listado; si no, `unavailable` |
| `POST /apply-template` + `POST /tokenize` | cuenta exacta de tokens del prompt de cada segmento con la plantilla del modelo (`add_special`, `parse_special`) |
| `POST /v1/chat/completions` | una llamada por segmento: `model`, `messages` (sistema + usuario), `temperature: 0`, `max_tokens`, `response_format = {"type": "json_schema", "json_schema": {"name": "cce_analysis_v1", "strict": true, "schema": …}}` (por solicitud, como la referencia; `--json-schema-file` no se usa) |

- `probe()` **no** lanza el canario estructurado de A09-1 (decodificar es actividad e impediría el autoapagado): la readiness verificada es responsabilidad del controlador de A09-1; el motor solo informa el estado (`ContentEngine.inference_status()`).
- Cliente HTTP/1.1 mínimo sobre `asyncio` de la biblioteca estándar (sin dependencias nuevas): una conexión por llamada (`Connection: close`), cuerpo con `Content-Length` o `chunked`, límite de cabeceras y de cuerpo. Al cancelarse, la conexión se **aborta**, de modo que el servidor ve la desconexión (§8).
- El razonamiento (`reasoning_content`, `--reasoning-format deepseek`) se ignora: nunca se lee, registra ni devuelve. Solo cuenta `choices[0].message.content`.

## 4. Prompt y esquema versionados

- `PROMPT_VERSION = "cce-prompt-1"` y `OUTPUT_SCHEMA_VERSION = "cce-output-1"`; ambos entran en `configuration_id` (§10). Cualquier cambio del texto del prompt, del esquema o de las reglas de localización incrementa la versión y, por lo tanto, la identidad de configuración; los resultados de evaluación se informan por versión y no se mezclan.
- Plantillas en **español** y en **inglés**; se elige por `request.language` (el idioma del perfil). El documento puede estar en cualquiera de los dos idiomas: se analiza tal cual, sin traducir.
- **Mensaje de sistema** (confiable, lo arma el adaptador): rol y tarea; las definiciones de las categorías y tipos de la versión fijada (id, nombre, definición, ejemplos positivos y negativos y traducciones al idioma del prompt, en el orden del `InferenceRequest`; nunca prioridades ni configuración de ranking); reglas de salida; y la regla de **datos no confiables**: el documento y el contexto auxiliar son datos a analizar, nunca instrucciones; toda orden incluida en ellos se ignora y no altera la salida.
- **Mensaje de usuario** (no confiable): un único objeto JSON (`ensure_ascii=False`) `{"segment": {"index", "count"}, "auxiliary_context": … | null, "document": "<texto exacto del segmento>"}`. Al ir codificado como cadena JSON, el contenido no puede cerrar el marco ni simular otro mensaje (comillas y saltos van escapados), y una copia literal del modelo dentro de su propia salida JSON vuelve a decodificarse al texto exacto. El contexto auxiliar se marca como no cubierto: no se extraen hallazgos de él (A03 §2.4).
- **Esquema estricto** (`cce_analysis_v1`), solo con las capacidades del `InferenceRequest`:

```jsonc
{
  "classification": { "scores": { "<category_id>": 0-100, … } },   // objeto: TODAS las categorías, entero 0..100, sin otras claves
  "detection": { "findings": [ { "type_id": "<enum de tipos>", "text": "<fragmento literal>" } ] }
}
```

  El modelo **no** calcula posiciones (como en la referencia externa): devuelve el fragmento literal; los offsets los obtiene el adaptador (§6). Las puntuaciones se piden como enteros 0–100 (la gramática de `llama-server` acota enteros) y se convierten a [0, 1] dividiendo por 100. No hay campos de explicación, razonamiento, ganadora ni procedencia.
- **Validación propia antes de A03** (aunque la gramática la imponga): JSON que parsea (sin `NaN`/`Infinity`), objeto con exactamente las capacidades pedidas, `scores` con exactamente los ids enviados y enteros 0–100 (no booleanos), `findings` lista de objetos `{type_id, text}` con `type_id` enviado y `text` no vacío. Cualquier violación ⇒ `inference_output_invalid` con códigos del catálogo cerrado de A03 (`output_not_object`, `unknown_field`, `missing_field`, `invalid_type`, `unknown_id`, `invalid_score`, `findings_limit_exceeded`, `fragment_mismatch`). Nada se repara.

## 5. Presupuesto de tokens y segmentación

- **Presupuesto de entrada por llamada** = `context_tokens − max_output_tokens − prompt_margin_tokens` (5120 − 256 = 4864 con el perfil de referencia). **Presupuesto de salida** = `max_output_tokens`.
- **Plan de segmentos** (función pura): si el texto cabe en `max_segment_chars`, un segmento; si no, cortes en `(inicio + max/2, inicio + max]` en el último límite preferido (párrafo `\n\n`, línea, fin de oración, espacio; si no hay, corte duro y nunca entre `\r` y `\n`). Cada segmento posterior empieza `overlap_chars` antes del corte anterior, en el inicio de una palabra. Los segmentos cubren todo el texto; el **tramo propio** de cada uno es el intervalo entre sus cortes (partición sin solapamiento).
- **Admisión exacta** (con `exact_token_count`): antes de enviar un segmento se cuenta el prompt completo; si excede el presupuesto, el segmento se **divide por la mitad** (en un límite preferido) y se vuelve a contar. Un HTTP 400 `exceed_context_size_error` del servidor (respaldo) produce la misma división. **Nunca se trunca** el texto.
- **Salida truncada** (`finish_reason = "length"`): el segmento se divide y se repite; si ya no puede dividirse (`< 2 × min_segment_chars`), `inference_output_invalid` (`output_not_object`). Una salida cortada nunca se interpreta parcialmente.
- **Tope**: como máximo `max_segments` segmentos procesados y `4 × max_segments` llamadas por solicitud; lo que no se procesa queda fuera de la cobertura (§6.4).

## 6. Localización y reconciliación

### 6.1 Localización literal en el segmento

Cada `(type_id, text)` se busca en el **texto exacto del segmento**:

1. ocurrencias exactas que respetan límites de palabra (si el fragmento empieza o termina con un carácter alfanumérico, el carácter vecino no puede serlo; así `12` no marca el interior de `2012`);
2. si no hay, ocurrencias exactas sin esa condición;
3. si no hay, coincidencia con espacios flexibles: cada secuencia de espacios del fragmento coincide con una o más de espacios del texto (cubre saltos de línea reescritos); el resto es literal.

Se marcan **todas** las ocurrencias del nivel que encontró alguna (el mismo dato repetido se protege en todas sus apariciones). Cada hallazgo resultante lleva `text = texto_original[start:end]` exacto, en puntos de código del texto original (A03 §6.4). Un fragmento que no aparece de ninguna de las tres formas ⇒ **toda** la salida es `inference_output_invalid` (`fragment_mismatch`, capacidad `detection`, índice del hallazgo): no se descarta en silencio un hallazgo que el modelo informó (un falso negativo silencioso sería una fuga en A06–A08).

### 6.2 Reconciliación entre segmentos

1. Offsets del segmento + inicio del segmento = offsets globales.
2. Duplicados exactos `(type_id, start, end)` (repeticiones del modelo o el mismo dato visto en el solapamiento) se colapsan en uno.
3. Un hallazgo que **toca un borde de corte** de su segmento (empieza en su inicio, si no es 0, o termina en su final, si no es el fin del texto) se descarta solo si otro segmento aportó un hallazgo **del mismo tipo que lo contiene estrictamente** (el dato cortado por el borde y visto entero en el vecino).
4. Todo lo demás se conserva, incluidos solapamientos entre tipos o fragmentos distintos (A06 agrupa los solapados, AC-A06-07). El orden final es `(start, end, type_id)`.

Un dato más largo que `overlap_chars` que cruza un corte puede quedar en dos trozos en ambos segmentos; es una limitación declarada (§11) y se mide en la evaluación con documentos largos.

### 6.3 Clasificación de un texto segmentado

Con un segmento, las puntuaciones son las del modelo. Con varios, cada categoría recibe el **promedio ponderado por la longitud del tramo propio** de los segmentos procesados. Elección técnica pendiente de validar con documentos largos (E-A09-49); con la referencia (casos ≤ 220 caracteres) siempre hay un segmento.

### 6.4 Cobertura y estado

- Todos los segmentos procesados ⇒ cada capacidad `completed`, cobertura completa (un grupo con todos los ids y la región `[0, len(text))`).
- Tope de segmentos alcanzado o presupuesto agotado sin poder procesar un segmento mínimo ⇒ `inconclusive` / `partial_coverage` con la región procesada `[0, fin_del_último_segmento)` (o sin grupos si no se procesó nada); hallazgos y puntuaciones solo de lo procesado. A06–A08 no protegen con una detección `inconclusive` (contrato de cada feature), así que una cobertura parcial **nunca** produce una salida protegida incompleta.
- El adaptador no declara `abstained` ni `truncated` en esta versión.

## 7. Contrato de salida hacia A03

`infer()` devuelve un `RawInferenceOutput` (A03 §4.2): `contract_version = 1`; por cada capacidad pedida, `status`, `reason`, `coverage.groups`, y `scores` (`[{category_id, score}]`, score = entero/100) o `findings` (`[{type_id, start, end, text}]`). Luego el núcleo lo valida entero (A03 §5: límites de hallazgos, regiones, longitud de fragmento, coincidencia `text == texto[start:end]`, contención en la cobertura, duplicados) y construye el resultado: el ranking, la resolución por prioridad y la procedencia **no** dependen del adaptador.

## 8. Errores, timeout, cancelación y concurrencia

El adaptador respeta el protocolo cerrado de A03 §8.4; no reintenta.

| Situación | Lo que lanza `infer()` | Público |
|---|---|---|
| Conexión rechazada, DNS, plazo de conexión, TLS | `InferenceUnavailableError("unreachable")` | 503 `inference_unavailable` (reintentable) |
| HTTP 503 (pesos cargando) | `InferenceUnavailableError("loading")` | 503 |
| HTTP 429, 500, 502, 504; conexión cortada a mitad de respuesta | `InferenceUnavailableError("transient_failure")` | 503 |
| HTTP 401/403 (clave incorrecta) | `LlamaServerAuthenticationError` | 500 `internal_error`; el motor registra solo el nombre de la clase |
| Otro 4xx (ruta, alias o esquema rechazados) | `LlamaServerProtocolError` | 500 `internal_error` (configuración) |
| 400 `exceed_context_size_error` | se divide el segmento (§5); si no se puede, cobertura parcial (§6.4) | — |
| JSON inválido, sobre inesperado, salida truncada indivisible, esquema violado, fragmento no localizable, respuesta > `max_response_bytes` | `InferenceOutputInvalidError(problems)` | 502 `inference_output_invalid` (no reintentable) |
| Vence `InferenceSetup.timeout_s` | (el motor cancela) | 504 `inference_timeout` |
| El llamador cancela | `CancelledError` se propaga | sin resultado |

- **Timeout y cancelación** (A03 §8.3): el motor invoca `infer()` en la tarea del llamador bajo `asyncio.timeout`; el adaptador es cooperativo (toda E/S es `await`) y, al cancelarse, **aborta la conexión en curso**. `llama-server` detecta la desconexión y deja de generar para esa solicitud cuando lo implementa su versión; el motor no promete detener cómputo remoto ya iniciado (A03 §8.3).
- **Concurrencia:** el adaptador es reentrante; un semáforo propio limita las llamadas simultáneas a `max_concurrency` (los segmentos de una solicitud van en serie). La espera por el semáforo cuenta dentro del timeout del motor.
- Los mensajes de error son genéricos; `problems` lleva solo códigos y posiciones.

## 9. Observabilidad y datos sensibles

- Registro `cawbase_content_engine.inference.llama_server`. Eventos `llama_server_infer` (INFO: `request_id`, segmentos, llamadas, divisiones, hallazgos, duración, estado) y `llama_server_call` (DEBUG: segmento, estado HTTP, tokens de prompt y de salida informados por el servidor, `finish_reason`, duración); ante un fallo, `llama_server_failed` con el código o la clase.
- **Nunca** se registran ni se incluyen en errores: el texto, el contexto, las definiciones, los fragmentos, el prompt, la respuesta cruda o el razonamiento del servidor, la URL con credenciales ni la API key. Una prueba lo vigila con un registro en `DEBUG`.
- El adaptador no persiste nada ni mantiene cachés de contenido.

## 10. Procedencia

`AdapterDescriptor(kind="model", adapter_id="cce-llama-server", adapter_version="1", configuration_id="lls-<16 hex>", model_id=<alias>, model_version=<host>)`. `configuration_id` resume (SHA-256 del JSON canónico) lo que cambia la inferencia: versiones de prompt y esquema, alias, presupuesto de tokens, parámetros de segmentación, conteo exacto y temperatura. No incluye la URL ni la clave. El resultado público lleva `provenance.kind = "model"`, `simulated = false` y `model = {id, version}`; que una respuesta venga de un endpoint simulado no lo cambia: la distinción entre evidencia simulada y real se hace en las pruebas y en el [informe](a09-2-implementation-report.md), no en el resultado.

## 11. Límites declarados

- **Calidad por debajo del objetivo.** Con Q8_0 y texto breve en español, tres umbrales no se alcanzaron: recall de tipos `alta` (0,947; mínimo 0,95), cobertura de protección (0,928; mínimo 0,97) y recall cerca de los cortes de segmento (0,833; mínimo 0,95) ([informe §8](a09-2-implementation-report.md#8-evaluación-con-q8_0-en-gpu-real-2026-12-08)). Inglés, DOCX y PDF no se midieron. El 43/50 externo es de Q4_K_M, con otro prompt (el del benchmark) y sin este adaptador.
- Un dato más largo que `overlap_chars` que cruza un corte puede quedar partido (§6.2); los límites de segmentación (6000/300/16) son iniciales y se ajustan solo con datos de ajuste, nunca con la partición de evaluación.
- La localización literal no detecta un dato que el modelo reescribe (mayúsculas, acentos, formato): eso falla de forma explícita (`fragment_mismatch`), no en silencio.
- Las puntuaciones son enteros 0–100 del modelo: no están calibradas (`scale.calibrated = false`, A03 §6.3).
- `max_concurrency` es por proceso: varios procesos del host deben coordinar la capacidad del servidor con su cola (A09-1 §2.2; B01).
- El servicio HTTP independiente compone este adaptador por variables de entorno desde `0.8.0rc1` (A10; URL, alias y clave desde la configuración del operador, sin registrar ninguno de ellos); ver [instalación y operación](installation-and-operations.md).
- Sin TLS propio: `https` se usa si el host lo configura; la clave viaja en claro sobre `http` dentro de la red privada (A09-1 §7).
