# Avisos de terceros — cawbase-content-engine 0.8.0rc1

Licencia del motor: **Apache-2.0** (`LICENSE`, `NOTICE`). Expresión SPDX del paquete: `Apache-2.0 AND OFL-1.1`
(la segunda parte cubre el subconjunto de fuente redistribuido). Inventario verificado el 2026-12-02 para A10
(`scripts/license_inventory.py` sobre la wheel candidata, lecturas públicas de Hugging Face y GitHub); el detalle de
la evidencia está en [`docs/a10-implementation-report.md`](docs/a10-implementation-report.md).

Se distinguen tres vías. Solo la primera la redistribuye este proyecto.

## 1. Redistribuido en la wheel y el sdist

| Componente | Licencia | Dónde | Aviso |
|---|---|---|---|
| Subconjunto de **Noto Sans Condensed** (`cce-candidate.ttf`) | SIL Open Font License 1.1 | `src/cawbase_content_engine/documents/data/` | Copyright 2022 The Noto Project Authors (https://github.com/notofonts/latin-greek-cyrillic). Texto de la licencia en `documents/data/OFL.txt` y en `.dist-info/licenses/` de la wheel. No se vende por separado. |

Los PDF sintéticos de prueba del sdist (`tests/fixtures/a08/`) llevan incrustados subconjuntos de Noto Sans y Noto Serif
(SIL OFL 1.1), como cualquier documento que usa esas fuentes; el sdist no incluye los archivos de esas fuentes.

El paquete de despliegue (`cawbase-content-engine-deploy-<versión>.tar.gz`) contiene solo archivos de este
repositorio (scripts, plantillas, documentación) bajo Apache-2.0, más `LICENSE`, `NOTICE` y este archivo. **No**
contiene binarios, pesos, imágenes de contenedor ni dependencias.

## 2. Instaladas por el gestor de paquetes (no redistribuidas)

Las instala `pip`/`uv` desde su índice al instalar la wheel con un perfil. Licencias declaradas en sus metadatos
(versiones resueltas el 2026-12-02 en macOS arm64; pueden variar con el tiempo y la plataforma):

| Distribución | Licencia declarada | Perfil que la trae |
|---|---|---|
| SQLAlchemy | MIT | base |
| greenlet | MIT AND PSF-2.0 | base |
| pydantic, pydantic_core, annotated-types, typing-inspection | MIT | base |
| typing_extensions | PSF-2.0 | base |
| asyncpg | Apache-2.0 | `postgres` |
| aiosqlite | MIT | `sqlite` |
| alembic, Mako | MIT | `migrations`, `http` |
| MarkupSafe | BSD-3-Clause | `migrations`, `http` |
| fastapi, annotated-doc | MIT | `http` |
| starlette, uvicorn, click, idna | BSD-3-Clause | `http` |
| anyio, h11 | MIT | `http` |
| opentelemetry-api | Apache-2.0 | `http` (dependencia de una dependencia) |
| lxml | BSD-3-Clause (incluye libxml2/libxslt, MIT, enlazadas en la wheel binaria) | `documents` |
| pikepdf | MPL-2.0 (incluye qpdf, Apache-2.0, y libjpeg, IJG, como bibliotecas nativas) | `documents` |
| pillow | MIT-CMU (incluye bibliotecas nativas de imagen: libjpeg, libpng, zlib-ng, freetype, harfbuzz, libtiff, libwebp, openjpeg, lcms2, libavif, brotli, xz, libxcb, libXau) | `documents` (vía pikepdf) |
| packaging | Apache-2.0 OR BSD-2-Clause | `documents` (vía pikepdf) |
| pypdf | BSD-3-Clause | `documents` |
| cryptography | Apache-2.0 OR BSD-3-Clause (incluye OpenSSL, Apache-2.0, enlazado en la wheel binaria) | `protection` |
| cffi | MIT-0 | `protection` |
| pycparser | BSD-3-Clause | `protection` |

Ninguna distribución resuelta carece de licencia declarada. MPL-2.0 (pikepdf) es *copyleft* por archivo: este
proyecto no modifica ni redistribuye pikepdf.

## 3. Descargados por el operador (no redistribuidos)

| Componente | Versión / origen fijado | Licencia (verificada) |
|---|---|---|
| **llama.cpp** (`llama-server`) | etiqueta `b12329`, commit `0d69255c5205c3af9eb15d8a7fc027594848041f` (GitHub `ggml-org/llama.cpp`); tarballs y SHA-256 en `deploy/inference/manifest.json` | MIT. `LICENSE` del commit fijado: SHA-256 `94f29bbed6a22c35b992c5c6ebf0e7c92f13b836b90f36f461c9cf2f0f1d010d`; la API de licencias de GitHub en ese commit informa `MIT`. |
| Runtime CUDA (`cudart-llama-…` del mismo release) | ver `manifest.json` | Componentes de NVIDIA bajo los términos de NVIDIA (CUDA EULA); el operador los descarga y acepta sus términos. |
| **Qwen3.6-27B GGUF** (`Q8_0` AWS, `Q4_K_M` on-premise) | `ggml-org/Qwen3.6-27B-GGUF`, revisión `fec6ff7c0c86cf07f6e5ae0a1391c3a042f2017f`; archivos, tamaños y SHA-256 en `manifest.json` | `apache-2.0` en el `cardData` de esa revisión; modelo base declarado `Qwen/Qwen3.6-27B`, cuya ficha declara `apache-2.0` con archivo `LICENSE` (Apache License 2.0). Los pesos **nunca** entran en Git ni en los artefactos. |
| Imagen base `python:3.13-slim-bookworm` (referencia HTTP) | Docker Hub, imagen oficial | Python (PSF-2.0) y paquetes de Debian, cada uno con su licencia. El operador construye la imagen; este proyecto no la publica. |
| Imagen `postgres:17-alpine` (Compose de referencia) | Docker Hub, imagen oficial | PostgreSQL License y paquetes de Alpine. |

El benchmark de evaluación de A09-2 **no** tiene licencia declarada (Q-A09-09): se conserva fuera de Git y de los
artefactos.
