# A10 — Registro de decisiones

> **Estado: revisión 1 — especificación de A10 (antes de la implementación).** Decisiones aprobadas por el usuario en el encargo del 2026-12-02 (D-A10-01 a 05). Las elecciones técnicas (E-A10-nn) y las cuestiones abiertas (Q-A10-nn) se completan con la implementación.
>
> - **Documentos.** Alcance y matriz: [especificación de A10](../features/A10-distribucion-y-despliegue-independiente.md); evidencia (al implementarse): `docs/a10-implementation-report.md`.

Categorías (no mezclarlas): **decisiones aprobadas** (§2, solo las cambia el usuario) · **elecciones técnicas derivadas** (§3, no son decisiones de producto) · **cuestiones abiertas y pendientes** (§4).

## 0. Historial de revisiones

| Rev. | Contenido |
|---|---|
| 1 | Especificación de A10 en `feature/a10-independent-release` desde `main` en `2c531fd` (merge del PR #15, que incluye la corrección de `score` `dc7842e`; `git fetch origin` sin cambios posteriores). D-A10-01 a 05 registran lo que el usuario fijó en el encargo. |

## 1. Base

- `main` = `origin/main` = `2c531fd` verificado con `git fetch origin` el 2026-12-02. Rama `feature/a10-independent-release` creada desde ese commit.
- Punto de partida del paquete: `0.7.0`, migración `0006`, `schema_level` 6, 29 permisos. Los `0.7.0` de `dist/` son históricos (anteriores al adaptador `llama-server`) y no se reutilizan.
- Estado de las features según el encargo: A01–A08 cerradas por decisión del usuario, con sus alcances documentados; A09-1 y A09-2 mergeadas, pendientes de validación real y de aceptación.

## 2. Decisiones aprobadas (encargo del usuario, 2026-12-02)

| ID | Decisión |
|---|---|
| D-A10-01 | **Versión candidata `0.8.0rc1`**; `0.8.0` queda reservada para después de cumplir los criterios de A09 y A10. Se usa la fuente de versión existente (`_version.py`). A10 no requiere cambios de esquema, permisos ni contratos del núcleo. Si cambia un candidato ya identificado para revisión, se le asigna el siguiente RC (`0.8.0rc2`, …) y se construyen artefactos nuevos. |
| D-A10-02 | **Licencia Apache-2.0** para el código propio. Titular exacto: `Rodrigo Herrera Fernandez`; aviso: `Copyright 2026 Rodrigo Herrera Fernandez`. Se conservan las licencias y avisos respectivos de la fuente, las herramientas, los pesos y los demás componentes de terceros. Resuelve la cuestión de licencia pendiente desde A01 (Q-01). |
| D-A10-03 | **Canal de B01:** wheel por un canal **privado** de artefactos, fijado por versión y SHA-256. A10 deja el wheel instalable por archivo y documenta cómo verificar el hash. El proveedor del canal y la publicación se resuelven después; B01 consume el artefacto aceptado. |
| D-A10-04 | **Modo HTTP opcional** existente entregado como **referencia**, con imagen y Compose mínimo. Para AWS se reutiliza CloudFormation y para on-premise el instalador existente. Protección y restauración se exponen por **Python** según el contrato acordado. La cola, los workers y las entidades de CAWbase quedan para B01. |
| D-A10-05 | **Despliegue de inferencia de referencia:** AWS con Qwen3.6-27B Q8_0 íntegro en GPU sobre L40S, `g6e.xlarge` como referencia inicial y `g6e.2xlarge` como alternativa ante falta de capacidad confirmada, con limpieza previa y cuota, tiempo y presupuesto suficientes (aplica D-A09-08 y D-A09-11); si solo se valida un tamaño, se identifica ese tamaño como el validado. On-premise con Q4_K_M, operable sin AWS. La campaña corre desde la Mac del operador con su perfil AWS; ni el perfil ni datos de cuenta o red se graban en el repositorio. |

## 3. Elecciones técnicas derivadas

*(Se completan con la implementación.)*

## 4. Cuestiones abiertas y pendientes

*(Se completan con la implementación.)*
