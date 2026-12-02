# Informe de implementación de A10

> **Estado: IMPLEMENTADA; candidata `0.8.0rc1` PREPARADA y LISTA PARA REVISIÓN. No aceptada. No publicada.** La aceptación requiere el cierre de A09 (§7) y el acta del usuario. Toda la evidencia es local (macOS, Linux en Docker, Compose en Docker); **GitHub Actions no se ejecutó**. La inferencia de las pruebas es **simulada** (mock de A03 o un `llama-server` falso): nada de este informe mide el modelo.

Especificación y matriz: [A10](features/A10-distribucion-y-despliegue-independiente.md) · decisiones: [A10-decisions](decisions/A10-decisions.md) · operación: [guía del operador](operator-guide.md).

## 1. Rama, commits y candidata

Rama `feature/a10-independent-release`, desde `main` en `2c531fd` (merge del PR #15; `git fetch origin` sin cambios posteriores el 2026-12-02). Solo commits locales: el usuario hace el push, abre la PR y mergea.

| Commit | Contenido |
|---|---|
| `64aae67` | Especificación, matriz AC-A10 y decisiones D-A10-01 a 05 (antes de implementar) |
| `110c247` | `0.8.0rc1`, metadatos Apache-2.0, `llama_server` en el servicio HTTP, worker de ejemplo, recorrido de la API y sus pruebas |
| `d2c800c` | Imagen y Compose de referencia, smoke con endpoint simulado |
| `9ad02e1` | Builder de la entrega, inventario de licencias, avisos de terceros y políticas del proyecto |
| `47af22f` | Comandos de instalación con la wheel candidata; `llama_server` en el servicio documentado |
| (commit fuente) | Documentación de A10 (guía del operador, documentos permanentes, README, `CLAUDE.md`), pruebas de distribución de A10. **Commit fuente de la candidata** |
| (siguiente) | Este informe con los resultados de la candidata (solo documentación; no cambia lo construido) |

**Candidata identificada:** `0.8.0rc1` construida desde el commit fuente que registra `release-manifest.json` (ver §3). Un cambio de código posterior la convierte en `0.8.0rc2` (D-A10-01).

Sin cambios de esquema (cabeza `0006`, `schema_level` 6, `min_runtime_level` 1), permisos (29), rutas HTTP, códigos de error ni contratos del núcleo. Archivos del paquete modificados: `_version.py` y `http/service.py` (composición de `llama_server`).

## 2. Hitos

| Hito | Estado |
|---|---|
| Preparado (artefactos construidos y verificados localmente, con manifiesto) | **sí** (§3) |
| Listo para revisión (instalación limpia, migraciones, recorrido Python, HTTP y auditoría) | **sí** (§4–§6) |
| Aceptado (cierre de A09 + revisión de A10 + acta del usuario) | **no** |
| Publicado (canal privado de B01 u otro) | **no**; requiere autorización aparte |

## 3. Artefactos

*(Se completa en el commit de evidencia que sigue al commit fuente de la candidata, con los resultados medidos sobre ella.)*

## 4. Checks y resultados por ambiente

Niveles: **M** macOS 27 (arm64) local · **LX** Linux en Docker (no es GitHub Actions) · **C** Compose en Docker · **S** inferencia simulada · **A** auditoría local · **R** lectura remota pública.

*(Se completa en el commit de evidencia que sigue al commit fuente de la candidata, con los resultados medidos sobre ella.)*

## 5. Licencias

- `LICENSE` (Apache-2.0 canónica) y `NOTICE` con `Copyright 2026 Rodrigo Herrera Fernandez`. `License-Expression: Apache-2.0 AND OFL-1.1` en la wheel y el sdist (Metadata 2.4+); `LICENSE`, `NOTICE` y `OFL.txt` en `.dist-info/licenses/`; el sdist y el paquete de despliegue llevan además `THIRD_PARTY_NOTICES.md`.
- **Inventario por perfil** (`scripts/license_inventory.py`, macOS arm64, 2026-12-02): 30 distribuciones en la unión de los 7 perfiles; todas declaran licencia (MIT, BSD-3-Clause, Apache-2.0, PSF-2.0, MIT-0, MIT-CMU, MPL-2.0, `Apache-2.0 OR BSD-3-Clause`). Bibliotecas nativas incluidas en wheels de terceros: `pikepdf` (qpdf, libjpeg) y `pillow` (bibliotecas de imagen); `lxml` y `cryptography` enlazan libxml2/libxslt y OpenSSL estáticamente. Nada de eso lo redistribuye este proyecto: lo instala el gestor de paquetes. Perfil API/Lambda: 9 distribuciones, sin `fastapi`, `uvicorn`, `alembic`, `lxml`, `pikepdf`, `pypdf` ni `cryptography`.
- **Descargado por el operador** (lecturas públicas del 2026-12-02): llama.cpp `b12329` = commit `0d69255c…` (la etiqueta apunta a ese commit), `LICENSE` MIT (API de licencias de GitHub en ese commit: `MIT`; SHA-256 del archivo `94f29bbe…010d`); Qwen3.6-27B GGUF `ggml-org/Qwen3.6-27B-GGUF` en la revisión `fec6ff7c…` (`sha` de la API = revisión fijada): `cardData.license = apache-2.0`, `base_model = Qwen/Qwen3.6-27B`, cuya ficha declara `apache-2.0` con `LICENSE` Apache 2.0. Archivos, tamaños y SHA-256 de pesos y runtime: `deploy/inference/manifest.json` (sin cambios). Runtime CUDA bajo términos de NVIDIA; imágenes base con sus licencias. Detalle en [`THIRD_PARTY_NOTICES.md`](../THIRD_PARTY_NOTICES.md).
- Pesos, benchmark (sin licencia declarada, Q-A09-09), gold y salidas crudas: fuera de Git y de los artefactos (verificado en §6).

## 6. Auditoría de secretos y datos privados

Patrones (E-A10-07): claves `cce1`, bloques de clave privada, credenciales AWS (`AKIA`/`ASIA`, secretos), tokens de GitHub/Slack/Hugging Face, ARN con cuenta, ids de VPC/subred/instancia, nombre del perfil AWS local, correo del titular, URLs de conexión con contraseña. Solo se registraron conteos y ubicaciones; ningún valor se imprimió.

| Objeto | Resultado |
|---|---|
| Árbol versionado (1445 archivos) | sin credenciales; 5 ARN y 11 ids de recursos, **todos ficticios** (cuenta `123456789012` y patrones de ejemplo) en pruebas y ejemplos; sin perfil local ni correo |
| Artefactos de la candidata | se completa con la candidata |
| Historial (líneas añadidas, todas las ramas locales y remotas) | 3 cadenas con forma de `AKIA`/`ASIA` en `deploy/inference/controller/tests/test_aws_validation.py` (`9a28cab`): constantes sintéticas de una prueba de selección de identidad (`PROFILE_KEY`, `ENV_KEY`, `OTHER_KEY`); 19 ARN, todos ficticios. **Hallazgo Q-A10-06:** un id de VPC y uno de subred reales de la cuenta del usuario, en `503c97c` (en `main`, 2026-11-24; ya retirados del árbol) y en `46b74d7` (rama local `validation/a09-1-g6e-q8-001`, sin rama remota); el nombre del perfil AWS local en cuatro commits de documentación en `main` (`889e2fe`, `de3e8e2`, `8c6828b`, `09c9429`). No son credenciales. El historial **no** se reescribió: decidirlo es del usuario |

## 7. Pendientes de aceptación

**A10:**

1. Revisión de esta evidencia por el usuario y acta (AC-A10-23).
2. Q-A10-01: habilitar el informe privado de vulnerabilidades de GitHub (hoy deshabilitado) o definir otro canal privado.
3. Q-A10-03/04/05: canal privado de B01, publicación y registro de imágenes (requieren autorización aparte).
4. Q-A10-06: decidir sobre los datos de red y el nombre del perfil en el historial publicado.
5. GitHub Actions sobre la rama o el merge (no ejecutado).

**A09 (bloquean la aceptación de A10; [plan de A09](a09-plan.md#criterios-de-cierre-de-a09-registrados-en-a10-2026-12-02)):**

1. A09-1: campaña real (aprovisionamiento y limpieza verificados por separado, offload completo, arranque y carga, readiness, latencia, RAM/VRAM, concurrencia, saturación, drenaje y apagado) con Q8_0 en L40S; `g6e.xlarge` o, ante falta de capacidad confirmada, `g6e.2xlarge` (se nombra el tamaño validado). Releer la cuota G/VT de Oregon (última lectura 4 vCPU, aumento a 8 en `CASE_OPENED`) y desplegar su stack base con autorización.
2. A09-2: aprobación de P-A09-08 a 13; corpus inglés con gold; largos por idioma; DOCX reales; PDF del benchmark dentro de A05/A08; cobertura ES/EN; criterios no automatizados; calibración, configuración congelada y tres repeticiones con Q8_0 real en una ventana de GPU planificada.
3. Q-A10-02 (S10b): decidir si la protección DOCX/PDF acepta análisis con procedencia `model`.

Un merge, el smoke simulado de este informe o el 43/50 histórico de Q4_K_M no acreditan Q8_0.

## 8. Matriz AC-A10

*(Se completa en el commit de evidencia que sigue al commit fuente de la candidata, con los resultados medidos sobre ella.)*

## 9. Limitaciones

- El inventario de licencias se resolvió en macOS arm64; las wheels de Linux de las mismas distribuciones pueden incluir otras bibliotecas nativas (misma licencia de la distribución).
- La reproducibilidad byte a byte se verificó para el paquete de despliegue; la wheel y el sdist usan `SOURCE_DATE_EPOCH` del commit, pero su igualdad entre máquinas no se comprobó.
- La imagen de referencia depende de la etiqueta `python:3.13-slim-bookworm`; el digest usado en el smoke se registra en §4, no se fija en el Dockerfile.
- El CLI `worker` no compone protección (Q-A10-07).
- ShellCheck informa advertencias preexistentes (SC2164) en `scripts/linux_inner.sh` y `scripts/sqlite_floor_inner.sh`, no modificados en A10; los scripts de `deploy/` y `scripts/compose_smoke.sh` están limpios.
