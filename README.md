# Content Engine

[![CI](https://github.com/rhherrera/cawbase-content-engine/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/rhherrera/cawbase-content-engine/actions/workflows/ci.yml)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
![Python 3.13+](https://img.shields.io/badge/python-3.13%2B-blue.svg)

`cawbase-content-engine` is a self-hosted Python engine that finds sensitive data in text, DOCX and PDF files, replaces it before the content reaches a language model, and restores the original values afterwards for callers who are allowed to see them.

Use it as a library inside your own application or run it as a standalone HTTP service. It stores its state in PostgreSQL or SQLite. CAWbase is one consumer of this package: the engine runs without the CAWbase platform and knows nothing about its organizations, projects or users.

> **Status: release candidate `0.8.0rc1`, not published to PyPI.** The automated tests use **simulated** detection. The reference model, Qwen3.6-27B Q8_0, has also run on a real GPU: it works end to end, but its detection quality, measured on short Spanish text, **missed three of the project's acceptance thresholds**. See [Status and limits](#status-and-limits) before using it with real data.

**Contents:** [What it does](#what-it-does) · [Quickstart](#quickstart) · [Inference model and hardware](#inference-model-and-hardware) · [Use it as a library](#use-it-as-a-library) · [Run it as a service](#run-it-as-a-service) · [Use it with Claude Code](#use-it-with-claude-code) · [Status and limits](#status-and-limits) · [Documentation](#documentation) · [Contributing, security and license](#contributing-security-and-license)

## What it does

- **Analysis.** Classifies content into categories you define and locates sensitive data with exact character offsets. Categories and sensitive types live in versioned profiles.
- **Redaction.** Replaces a value with `[REDACTED]`. The engine keeps no copy in the protection context, so it cannot be restored.
- **Reversible pseudonymization.** Replaces a value with a marker such as `[[CCE1:WTV2KYNJDBPZMJCA]]`. The original is stored encrypted (AES-256-GCM) with keys that your application supplies.
- **Restoration.** Puts the original values back into a model's reply, under a separate permission. It accepts only markers that you actually delivered to the model, and it checks the reply for new sensitive data first.

```text
your text ──► analyze ──► protect ──► "Contact [[CCE1:…]]. The password is [REDACTED]." ──► model
                                                                                              │
your user ◄── "I will write to Jane Sample today." ◄── restore ◄── "I will write to [[CCE1:…]] today."
```

Every record belongs to a *scope*, the isolation boundary between tenants, teams or applications. Your application authorizes its callers and tells the engine which scope and permissions apply.

### Supported content

| Content | What is supported | What is not |
|---|---|---|
| **Text** | Analysis, redaction, pseudonymization and restoration. Up to 8,192 characters per call by default. | Longer text is refused unless you raise that limit. |
| **DOCX** | Body text, tables, headers, footers, notes and visible link text. Comments and descriptive properties are removed from the protected file. | Tracked changes, text boxes, macros, embedded objects, signatures, encryption and multi-section documents are rejected. Text inside images is not read. |
| **PDF** | Digital, horizontal, left-to-right text. Each value must fit on one line. | No OCR. Scanned pages, forms, layers, attachments, signatures and encryption are rejected. Files with images or drawings other than simple table rules and backgrounds can be analyzed but not protected. |

A document is protected completely or the job fails; partially protected files are never published. DOCX and PDF restoration works only on the exact protected file that the engine produced, not on an edited copy. The full matrices are in the [DOCX](docs/docx-protection.md#42-matriz) and [PDF](docs/pdf-protection.md#5-matriz-pdf-de-la-etapa-3-d3-c6) contracts.

## Quickstart

You need Linux or macOS, Git and [uv](https://docs.astral.sh/uv/getting-started/installation/). uv downloads Python 3.13 if you do not have it. Everything here uses a temporary SQLite database and synthetic data: no model, GPU or account.

```bash
git clone https://github.com/rhherrera/cawbase-content-engine.git
cd cawbase-content-engine
uv sync --python 3.13
uv run python examples/protection_host.py
```

The example protects a Spanish sentence, restores a reply and then deletes the context. Expect this output, with different markers and date:

```text
context: active | kind: conversation | lives until 2026-12-14
protected: Contactar a [[CCE1:WTV2KYNJDBPZMJCA]] ([[CCE1:5N4W2FSMA855T94A]]). Mi contraseña es [REDACTED].
analysis: mock simulated = True
restored: Entendido: escribiré a Ana Ejemplo hoy. | restored
forged marker: marker_not_authorized
after delete: context_unavailable
```

The last two lines are expected refusals: a marker that was never issued, and a context that no longer exists.

More examples:

```bash
uv run python examples/analysis_host.py   # categories, ranking and findings with offsets
uv run python examples/profiles_host.py   # profiles, versions and the starter catalog
uv run python examples/python_host.py     # scopes, isolation and host transactions
```

To run text, DOCX and PDF end to end (the JSON summary ends with `"passed": true`):

```bash
DEMO="$(mktemp -d)"
uv run python scripts/make_walkthrough_fixtures.py "$DEMO/fixtures"
uv run python scripts/release_walkthrough.py "$DEMO/engine.db" "$DEMO/fixtures" "$DEMO/work"
```

### Simulated and real detection

The engine does not bundle a model. It calls an *inference adapter* that you configure:

| | Simulated (`simulated = True`) | Real |
|---|---|---|
| What it is | `MockInferenceAdapter` and the small stand-ins used in the examples | `LlamaServerAdapter`, which calls a [llama.cpp](https://github.com/ggml-org/llama.cpp) `llama-server` that you operate, or your own `InferenceAdapter` |
| What it detects | Nothing by itself: it returns prepared findings for known synthetic text | Whatever the model finds |
| What it is for | Learning, development and tests | Your data, once you have evaluated the model |

There is no automatic fallback between them. If the real endpoint fails, the analysis fails.

## Inference model and hardware

What you need depends on where detection runs.

**Simulated (the quickstart).** Python 3.13 and SQLite are enough. There is no GPU, no model server and no weights to download.

**Remote inference.** The engine connects to a `llama-server` endpoint through the URL, model alias and API key that you configure. The machine that runs the engine needs no GPU and stores no weights: the hardware requirements below apply to the model server.

That server receives the content to analyze **in its original form, before protection**: your text and any auxiliary context, the text extracted from documents, and the model replies checked during restoration. Use a server you trust with that data. The reference server does not provide TLS, so keep it on a private network or put TLS in front of it.

**Self-hosted inference.** You run the model server yourself. The repository includes a reference deployment for AWS and another for your own hardware.

### Reference configuration

The reference model is **Qwen3.6-27B**, in the GGUF files published by `ggml-org/Qwen3.6-27B-GGUF`, served by llama.cpp `b12329`. The [deployment manifest](deploy/inference/manifest.json) pins the exact revision, sizes and SHA-256 hashes.

| | AWS | On-premise |
|---|---|---|
| Model ID and alias | `qwen3.6-27b-q8_0` | `qwen3.6-27b-q4km` |
| Quantization | Q8_0 | Q4_K_M |
| Weights file | `Qwen3.6-27B-Q8_0.gguf`, 28.6 GB (26.6 GiB) | `Qwen3.6-27B-Q4_K_M.gguf`, 19.4 GB (18.1 GiB) |
| Machine | EC2 `g6e.xlarge`: 4 vCPU, 32 GiB RAM. `g6e.2xlarge` (8 vCPU, 64 GiB) is the alternative when EC2 has no capacity | Linux x64 with systemd; no reference CPU or RAM |
| GPU | One NVIDIA L40S, 48 GB, in either size | NVIDIA with 24 GB or more, and a driver that supports CUDA 13.5 (or 12.8 with `--variant cuda-12.8`) |
| Disk | 40 GiB weights volume (the template requires at least 30) and 80 GiB root volume (at least 75) | Room for the weights file, which the installer checks, plus the runtime |

Both start with an 8,192-token context and one request at a time, with all model layers on the GPU. If the model does not fit in GPU memory, the server fails to start instead of falling back to the CPU.

These are reference configurations, **not tested minimums**. The AWS one was validated on `g6e.2xlarge`; the on-premise one has not been run on real hardware, and its 24 GB figure is the installer's stated requirement, not a measurement.

### GPU validation

On December 8, 2026, the AWS configuration passed its validation on a `g6e.2xlarge` Spot instance, with all 65 model layers on the GPU. With an 8,192-token context and one request at a time:

| Measurement | Result |
|---|---|
| GPU memory, peak | 27,309 of 46,068 MiB |
| Generation speed | 23.5 tokens per second |
| Time per request | 24 s median, with prompts of about 1,800 tokens and structured output |
| First start, including the weights download | About 14 minutes |

A 16,384-token context, and two parallel requests with 8,192 tokens each, also passed. `g6e.xlarge` has the same GPU but has not completed the validation. The [report](docs/a09-1-implementation-report.md#219-validación-en-gpu-real-2026-12-08) has the details (in Spanish).

### Model quality

The engine's adapter and prompt were evaluated with Q8_0 on 50 short synthetic texts in Spanish that were kept apart from tuning. The thresholds were fixed before the run. **The result is a fail**: three thresholds were missed. All three repetitions gave the same answers.

| Metric | Result | Threshold | |
|---|---|---|---|
| Valid responses | 100% | ≥ 98% | Met |
| Correct category | 96% | ≥ 85% | Met |
| Precision (exact type and value) | 98.1% | ≥ 90% | Met |
| Recall (exact type and value) | 94.5% | ≥ 90% | Met |
| **Recall of high-sensitivity types** | **94.7%** | ≥ 95% | **Missed** |
| **Sensitive characters covered by a finding** | **92.8%** | ≥ 97% | **Missed** |
| **Recall near segment boundaries in long documents** | **83.3%** | ≥ 95% | **Missed** |
| Texts without sensitive data that got a false finding | 0 of 25 | ≤ 8% | Met |
| Median time per text | 35.2 s | ≤ 45 s | Met |

In this run, 1 of the 55 sensitive values was still fully readable after protection, so do not rely on this configuration as the only safeguard. The sample is small: it is a first screening, not a certification. The [evaluation report](docs/a09-2-implementation-report.md#8-evaluación-con-q8_0-en-gpu-real-2026-12-08) has every metric (in Spanish).

Two other results use the benchmark's own prompt instead of the engine's adapter, so they do not measure the engine. Under strict scoring, **Q8_0** passed 44 of the 50 cases on the L40S. An earlier external run of **Q4_K_M** on an RTX 5090 passed 43. They are different model files on different hardware.

To install and operate the model server, see [Inference deployment](docs/inference-deployment.md) ([AWS](docs/inference-deployment.md#4-aws), [on-premise](docs/inference-deployment.md#5-on-premise)) and the [operator guide](docs/operator-guide.md).

## Use it as a library

The distribution is called `cawbase-content-engine`; the import is `cawbase_content_engine`.

uv and pip are *installers*. PyPI is the *registry* where they look up packages by name. This package is not on PyPI yet, so for now you point either installer at a wheel or at a Git commit.

### Choose the extras

The base install is small. Add only what you use:

| Extra | Adds | When you need it |
|---|---|---|
| `sqlite` | aiosqlite | SQLite database (single node) |
| `postgres` | asyncpg | PostgreSQL database |
| `migrations` | Alembic | Creating or upgrading the schema |
| `protection` | cryptography | Protecting and restoring content |
| `documents` | lxml, pikepdf, pypdf | DOCX and PDF |
| `http` | FastAPI, Uvicorn, Alembic | The HTTP service |

The `llama-server` adapter needs no extra. The commands below use `sqlite,migrations,protection`, which is enough for the example that follows.

If you do not have a project yet, create one that uses Python 3.13, the version the project is tested with:

```bash
uv init --python 3.13 my-app
cd my-app
```

### Install from Git

Pin a full commit. There are no release tags yet; when there are, you can use a tag in the same position.

```bash
# uv, inside your project
uv add "cawbase-content-engine[sqlite,migrations,protection] @ git+https://github.com/rhherrera/cawbase-content-engine@88233aef47207a0446671ede0228d7cd94af55c7"
```

```bash
# pip, inside a Python 3.13 virtual environment
python -m pip install "cawbase-content-engine[sqlite,migrations,protection] @ git+https://github.com/rhherrera/cawbase-content-engine@88233aef47207a0446671ede0228d7cd94af55c7"
```

### Install from a wheel

Build the wheel from a clone. The script packages the current commit and writes checksums next to the artifacts:

```bash
uv run python scripts/build_release.py
(cd dist/release/0.8.0rc1 && shasum -a 256 -c SHA256SUMS)
export WHEEL="$PWD/dist/release/0.8.0rc1/artifacts/cawbase_content_engine-0.8.0rc1-py3-none-any.whl"
```

Then, in the same terminal, go to your own project and install it:

```bash
# uv
uv add "cawbase-content-engine[sqlite,migrations,protection] @ file://$WHEEL"
```

```bash
# pip
python -m pip install "cawbase-content-engine[sqlite,migrations,protection] @ file://$WHEEL"
```

### Install by name (future)

`uv add cawbase-content-engine` and `pip install cawbase-content-engine` **do not work today**. They will once an official release is published to PyPI.

### A small example

Save this as `quickstart.py` in your project. Detection is simulated and the data is synthetic.

```python
import asyncio
import os
import tempfile

from cawbase_content_engine import (
    AdapterDescriptor, AdapterState, AdminPermission, ContentEngine, EngineConfig, InferenceSetup,
    InlineAnalysis, KeyRing, ProtectionPolicy, ProtectionSetup, ScopePermission,
)
from cawbase_content_engine.inference import full_coverage, locate
from cawbase_content_engine.migrations import upgrade

TEXT = "Contact Jane Sample. The password is NotReal-123."
FAKE_FINDINGS = {"Jane Sample": "personal_data", "NotReal-123": "password"}


class SimulatedDetector:
    """Stands in for a model: it only reports the fixed synthetic values above."""

    descriptor = AdapterDescriptor(kind="mock", adapter_id="demo", adapter_version="1", configuration_id="demo-1")

    async def probe(self):
        return AdapterState.READY

    async def infer(self, request):
        types = [t.element_id for t in request.sensitive_types]
        findings = [{"type_id": t, **locate(request.text, v)} for v, t in FAKE_FINDINGS.items() if v in request.text]
        coverage = full_coverage(types, request.text)
        detection = {"status": "completed", "reason": None, "coverage": coverage, "findings": findings}
        return {"contract_version": 1, "detection": detection}


async def main():
    config = EngineConfig(database_url=f"sqlite+aiosqlite:///{tempfile.mkdtemp()}/engine.db")
    await upgrade(config)  # migrations are always an explicit step

    # Demo key only. A real application loads its keys from a secret store and keeps them:
    # without the key, pseudonymized values cannot be restored.
    keys = KeyRing(active="v1", keys={"v1": os.urandom(32)})

    async with ContentEngine(
        config,
        inference=InferenceSetup(SimulatedDetector(), timeout_s=10),
        protection=ProtectionSetup(keys=keys),
    ) as engine:
        # One-time setup: a scope and a published profile with the starter sensitive types.
        await engine.admin(engine.trusted_admin_context(list(AdminPermission))).create_scope("demo", "Demo")
        ops = engine.scoped(engine.trusted_scope_context("demo", list(ScopePermission)))
        profile = (await ops.create_profile("demo", "general", "General", language="en")).value
        await ops.publish_profile("demo", "general", expected_draft_revision=profile.draft_revision)

        # Protect: redact passwords for good, turn everything else into reversible markers.
        context = await ops.create_context("demo", kind="conversation")
        target = {
            "context_id": context.context_id,
            "kind": "conversation",
            "analysis": InlineAnalysis(profile_id="general"),
        }
        policy = ProtectionPolicy("pseudonymize", {"password": "redact"})
        protected = await ops.protect_text("demo", text=TEXT, policy=policy, **target)
        print("send to the model:", protected.text)

        # Restore: only markers present in the material you delivered are accepted.
        reply = f"I will write to {protected.markers[0]} today."
        restored = await ops.restore_text("demo", text=reply, delivered_material=[protected.text], **target)
        print("show to the user: ", restored.text)


asyncio.run(main())
```

Run it with `uv run python quickstart.py` (or `python quickstart.py` in a pip environment):

```text
send to the model: Contact [[CCE1:DDPWJB4PGFBNG5F7]]. The password is [REDACTED].
show to the user:  I will write to Jane Sample today.
```

In a real application, grant each caller only the permissions it needs instead of the full list, and replace `SimulatedDetector` with `LlamaServerAdapter` ([configuration](docs/inference-adapter.md#2-composición-y-configuración)) or your own adapter. The complete API is in [Public API](docs/public-api.md) and [Text protection](docs/text-protection.md).

## Run it as a service

### Start it locally

From the clone, with SQLite. The service listens on `127.0.0.1:8080` by default, and the demo files stay outside the repository:

```bash
export CCE_DEMO="$HOME/cce-demo"
mkdir -p "$CCE_DEMO"
export CAWBASE_CONTENT_ENGINE_DATABASE_URL="sqlite+aiosqlite:///$CCE_DEMO/engine.db"
uv run cawbase-content-engine migrate
uv run cawbase-content-engine bootstrap-admin --secret-file "$CCE_DEMO/admin.key"
uv run cawbase-content-engine serve
```

`bootstrap-admin` works once per database and writes the administrator key to a file that only you can read. In a second terminal, check readiness and make an authenticated request:

```bash
export CCE_DEMO="$HOME/cce-demo"
curl -s http://127.0.0.1:8080/readyz
```

```json
{"status":"ready"}
```

```bash
curl -s -X POST http://127.0.0.1:8080/v1/admin/scopes \
  -H "Authorization: Bearer $(cat "$CCE_DEMO/admin.key")" \
  -H "Content-Type: application/json" \
  -d '{"scope_id":"demo","display_name":"Demo"}'
```

The response describes the new scope, with `"status":"active"`. The same request without the `Authorization` header returns `401`. Stop the service with Ctrl+C and delete `~/cce-demo` when you finish.

`/readyz` covers the database and its schema, not the model. Until you configure an inference adapter, analysis requests return `503 inference_not_configured`.

### What is available over HTTP

| Operation | HTTP | Python |
|---|---|---|
| Scopes, clients, API keys and diagnostics | Yes | Yes |
| Profiles, categories and sensitive types | Yes | Yes |
| Text analysis (`POST /v1/scopes/{scope_id}/analyze-text`) | Yes | Yes |
| File upload and download; text and document analysis jobs | Yes, with storage and a worker configured | Yes |
| **Text protection and restoration** | **No** | Yes |
| **DOCX and PDF protection and restoration** | **No** | Yes, with a worker |

To protect content from an application that is not written in Python, you need a small Python host of your own. Routes, headers and errors are described in [Public API](docs/public-api.md) and [Jobs and files](docs/jobs-files-and-lifecycle.md#15-http).

### Beyond a local run

- **Docker Compose and PostgreSQL:** [`deploy/service/`](deploy/service/README.md) has a reference image, built from a verified wheel, and a Compose file with PostgreSQL. It is a starting point without TLS, replicas or backups. The test matrix covers PostgreSQL 15 to 18.
- **Workers:** documents are processed by a separate worker. `cawbase-content-engine worker` runs analysis jobs; [`examples/worker_host.py`](examples/worker_host.py) also runs DOCX and PDF protection jobs.
- **llama-server:** set `CAWBASE_CONTENT_ENGINE_INFERENCE_ADAPTER=llama_server` and the endpoint variables listed in [Installation and operations](docs/installation-and-operations.md#19-a09-2--configuración-del-adaptador-llama-server-implementado). See [Inference model and hardware](#inference-model-and-hardware) for the reference model and what it needs; [Inference deployment](docs/inference-deployment.md) covers hosting it on AWS or on your own hardware.
- **Operations:** migrations, upgrades, backups and recovery are in the [operator guide](docs/operator-guide.md).

## Use it with Claude Code

You can ask [Claude Code](https://code.claude.com/docs) to run and explain the local example. Start it in the clone, where it also reads this repository's [CLAUDE.md](CLAUDE.md), and paste:

```text
Run the local demo of this repository and explain it to me. Use only synthetic data and do not
change any tracked file.

1. Run `uv sync --python 3.13` and `uv run python examples/protection_host.py`.
2. Show me the output and explain each line: what was redacted, what was pseudonymized, what was
   restored, and why the last two operations were refused.
3. Point me to the lines in examples/protection_host.py where the text is protected, where it would
   be sent to a model, and where the reply is restored.
4. Tell me which part is simulated and what I would need to use a real model.
```

That is the whole integration today: Claude Code working on the source code. This repository has no plugin, MCP server or hook, and **it does not intercept what Claude Code reads or sends**. Anything you paste into a session, and any file Claude opens, reaches the model unprotected.

Protection happens only where your code applies it. Call `protect_text` first, send only the protected text to Claude or any other model, and call `restore_text` on the reply.

## Status and limits

- **Tested:** the engine has automated tests on SQLite and PostgreSQL, run by [CI](https://github.com/rhherrera/cawbase-content-engine/actions/workflows/ci.yml). They use simulated detection.
- **Run on a real GPU:** Qwen3.6-27B Q8_0 on an AWS `g6e.2xlarge`, through `llama-server` and the engine's adapter. See [GPU validation](#gpu-validation).
- **Detection quality is below target.** On short Spanish text the model missed three acceptance thresholds, including the one for high-sensitivity data. See [Model quality](#model-quality).
- **Not measured:** detection quality in English, or on DOCX and PDF files, and the on-premise configuration.
- **DOCX and PDF protection accepts only simulated analyses in this version.** With a real model those jobs fail with `analysis_provenance_unsupported`. Text protection does not have this restriction.
- **Protection is only as complete as detection.** "No findings" does not mean "no sensitive data". This is not anonymization and does not by itself make you compliant with any regulation.
- **The API may still change** before a stable release. Migrations only go forward, so back up the database before upgrading.

## Documentation

This README is in English. **The detailed documentation is in Spanish**; identifiers, commands and code are in English.

| Topic | Documents |
|---|---|
| Design | [Architecture](docs/architecture.md) · [Public API](docs/public-api.md) · [Security and isolation](docs/security-and-isolation.md) · [Persistence and migrations](docs/persistence-and-migrations.md) |
| Operation | [Installation and operations](docs/installation-and-operations.md) · [Operator guide](docs/operator-guide.md) · [HTTP service reference](deploy/service/README.md) |
| Analysis | [Profiles and catalog](docs/profiles-and-catalog.md) · [Inference and analysis](docs/inference-and-analysis.md) · [llama-server adapter](docs/inference-adapter.md) |
| Protection | [Text](docs/text-protection.md) · [DOCX](docs/docx-protection.md) · [PDF](docs/pdf-protection.md) |
| Documents and jobs | [Document processing](docs/document-processing.md) · [Jobs, files and lifecycle](docs/jobs-files-and-lifecycle.md) |
| Model hosting | [Inference deployment](docs/inference-deployment.md) · [AWS validation](docs/a09-1-aws-validation-automation.md) · [Evaluation plan](docs/a09-2-evaluation-plan.md) |
| Development | [Development guide](docs/development.md) · [Changelog](CHANGELOG.md) |

<details>
<summary><b>Project history: specification, decisions and evidence for each feature</b></summary>

The reports record what was tested, where, and what was left out when each feature was delivered.

| Feature | Version | Records |
|---|---|---|
| A01 Product foundation | `0.1.0` | [Specification](docs/features/A01-base-del-producto-instalacion-independiente.md) · [Decisions](docs/decisions/A01-decisions.md) · [Report](docs/a01-implementation-report.md) |
| A02 Profiles, categories and sensitive types | `0.2.0` | [Specification](docs/features/A02-perfiles-categorias-y-tipos-sensibles.md) · [Decisions](docs/decisions/A02-decisions.md) · [Report](docs/a02-implementation-report.md) |
| A03 Inference contract and simulated analysis | `0.3.0` | [Specification](docs/features/A03-contrato-de-inferencia-y-analisis-con-mock.md) · [Decisions](docs/decisions/A03-decisions.md) · [Report](docs/a03-implementation-report.md) |
| A04 Document feasibility study | — | [Specification](docs/features/A04-viabilidad-y-contrato-de-documentos.md) · [Decisions](docs/decisions/A04-decisions.md) · [Report](docs/a04-feasibility-report.md) |
| A05 Jobs, files and lifecycle | `0.4.0` | [Specification](docs/features/A05-trabajos-archivos-y-ciclo-de-vida.md) · [Decisions](docs/decisions/A05-decisions.md) · [Report](docs/a05-implementation-report.md) |
| A06 Text protection and restoration | `0.5.0` | [Specification](docs/features/A06-proteccion-y-restauracion-de-texto.md) · [Decisions](docs/decisions/A06-decisions.md) · [Report](docs/a06-implementation-report.md) |
| A07 DOCX protection and restoration | `0.6.0` | [Specification](docs/features/A07-proteccion-y-restauracion-docx.md) · [Decisions](docs/decisions/A07-decisions.md) · [Report](docs/a07-implementation-report.md) |
| A08 PDF protection and restoration | `0.7.0` | [Specification](docs/features/A08-proteccion-y-restauracion-pdf.md) · [Decisions](docs/decisions/A08-decisions.md) · [Report](docs/a08-implementation-report.md) · [Corpus protocol](docs/a08-pdf-corpus-protocol.md) · [Feasibility](docs/a08-feasibility-report.md) · [Stage 2B protocol](docs/a08-stage2b-protocol.md) · [Stage 2B report](docs/a08-stage2b-report.md) |
| A09-1 Inference deployment (validated on a GPU) | — | [Specification](docs/features/A09-1-despliegue-de-inferencia-y-operacion.md) · [Decisions](docs/decisions/A09-decisions.md) · [Report](docs/a09-1-implementation-report.md) |
| A09-2 Real inference adapter (evaluated; thresholds not met) | — | [Specification](docs/features/A09-2-adaptador-de-inferencia-y-evaluacion.md) · [Decisions](docs/decisions/A09-decisions.md) · [Report](docs/a09-2-implementation-report.md) |
| A10 Independent distribution (candidate) | `0.8.0rc1` | [Specification](docs/features/A10-distribucion-y-despliegue-independiente.md) · [Decisions](docs/decisions/A10-decisions.md) · [Report](docs/a10-implementation-report.md) |

</details>

## Contributing, security and license

**Contributing.** Read [CONTRIBUTING.md](CONTRIBUTING.md) for the process, the checks to run and the project rules. New features start with a reviewed contract before any code.

**Vulnerabilities.** Follow [SECURITY.md](SECURITY.md) and never publish exploitable details in an issue or pull request. GitHub private vulnerability reporting is not enabled on this repository yet. Until it is, open an issue *without details* asking for a private channel.

**License.** The code is licensed under the [Apache License 2.0](LICENSE). The package also includes a subset of the Noto Sans Condensed font under the [SIL Open Font License 1.1](src/cawbase_content_engine/documents/data/OFL.txt), so its license expression is `Apache-2.0 AND OFL-1.1`. Keep [NOTICE](NOTICE) when you redistribute it. Dependencies, llama.cpp and model weights have their own licenses: see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
