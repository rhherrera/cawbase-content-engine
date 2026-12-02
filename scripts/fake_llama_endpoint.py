"""SIMULATED llama-server endpoint for the A10 Compose smoke (scripts/compose_smoke.sh). Never a model.

    python fake_llama_endpoint.py --host 0.0.0.0 --port 8080 --api-key-file /run/secrets/inference_api_key

Serves the subset of the OpenAI-compatible contract the adapter uses (tests/a09_2_fake_server.py, which must sit next
to this file) with a scripted "model" that reports fixed, evidently fictitious values when present in the text.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from a09_2_fake_server import FakeLlamaServer, literal_model  # noqa: E402

VALUES = {"Ana Ejemplo": "personal_data", "ana.ejemplo@example.test": "personal_data", "EjemploNoReal-123": "password"}


async def main(args: argparse.Namespace, key: str) -> None:
    server = FakeLlamaServer(model=literal_model(VALUES), alias=args.alias, api_key=key, host=args.host, port=args.port)
    await server.start()
    print(f"simulated llama-server listening on {args.host}:{args.port} (alias {args.alias})", flush=True)
    await asyncio.Event().wait()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--alias", default="qwen3.6-27b-q8_0")
    ap.add_argument("--api-key-file", required=True)
    ns = ap.parse_args()
    asyncio.run(main(ns, Path(ns.api_key_file).read_text(encoding="utf-8").strip()))
