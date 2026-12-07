#!/usr/bin/env bash
# A10 Compose smoke (local Docker; NOT GitHub Actions): builds the reference image FROM THE CANDIDATE WHEEL, starts
# deploy/service/compose.yaml (PostgreSQL + engine) with a SIMULATED llama-server endpoint, and checks: build, start,
# migration before listening, liveness/readiness, authentication, an authenticated analysis through the real
# llama-server adapter, the engine staying ready while the endpoint is down, no secrets in the logs, and stop.
#
#   bash scripts/compose_smoke.sh dist/release/0.8.0rc1/artifacts/cawbase_content_engine-0.8.0rc1-py3-none-any.whl OUT_DIR
#
# Everything it creates is disposable and removed at the end (project cce-a10-smoke, its volume and the image).
# The inference endpoint is simulated: engineering evidence only, never model quality.
set -euo pipefail

WHEEL=$(cd "$(dirname "$1")" && pwd)/$(basename "$1")
OUT=${2:?usage: compose_smoke.sh WHEEL OUT_DIR}
ROOT=$(cd "$(dirname "$0")/.." && pwd)
PROJECT=cce-a10-smoke
VERSION=$(basename "$WHEEL" | sed -E 's/^cawbase_content_engine-([^-]+)-.*/\1/')
TAG="cawbase-content-engine:${VERSION}-smoke"
SHA=$(shasum -a 256 "$WHEEL" | cut -d' ' -f1)
WORK=$(mktemp -d)
mkdir -p "$OUT"
export CCE_IMAGE=$TAG CCE_INFERENCE_URL=http://fake-llama:8080 CCE_SECRETS_DIR=$WORK/secrets
CCE_HTTP_PORT=$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1])')
export CCE_HTTP_PORT
COMPOSE=(docker compose -p "$PROJECT" -f "$ROOT/deploy/service/compose.yaml" -f "$WORK/smoke.override.yaml")

cleanup() {
  "${COMPOSE[@]}" down -v --remove-orphans >/dev/null 2>&1 || true
  docker image rm "$TAG" >/dev/null 2>&1 || true
  rm -rf "$WORK"
}
trap cleanup EXIT

umask 077
mkdir -p "$WORK/secrets"
PW=$(python3 -c 'import secrets; print(secrets.token_hex(16))')
printf '%s' "$PW" > "$WORK/secrets/postgres_password"
printf 'postgresql+asyncpg://cce:%s@postgres:5432/cce' "$PW" > "$WORK/secrets/engine_database_url"
python3 -c 'import secrets; print(secrets.token_hex(24), end="")' > "$WORK/secrets/inference_api_key"
chmod 0644 "$WORK/secrets/"*   # the engine runs as uid 10001; disposable synthetic secrets only
cat > "$WORK/smoke.override.yaml" <<YAML
services:
  fake-llama:
    image: python:3.13-slim-bookworm
    command: ["python", "/opt/fake/fake_llama_endpoint.py", "--host", "0.0.0.0", "--port", "8080",
              "--api-key-file", "/run/secrets/inference_api_key"]
    volumes:
      - $ROOT/scripts/fake_llama_endpoint.py:/opt/fake/fake_llama_endpoint.py:ro
      - $ROOT/tests/a09_2_fake_server.py:/opt/fake/a09_2_fake_server.py:ro
    secrets: [inference_api_key]
  engine:
    depends_on:
      fake-llama:
        condition: service_started
YAML

t0=$(date +%s)
docker build -q -f "$ROOT/deploy/service/Dockerfile" --build-arg "WHEEL=$(basename "$WHEEL")" \
  --build-arg "WHEEL_SHA256=$SHA" -t "$TAG" "$(dirname "$WHEEL")" >/dev/null
t_build=$(( $(date +%s) - t0 ))
# a wrong hash must stop the build
if docker build -q -f "$ROOT/deploy/service/Dockerfile" --build-arg "WHEEL=$(basename "$WHEEL")" \
  --build-arg "WHEEL_SHA256=$(printf '0%.0s' {1..64})" -t "${TAG}-bad" "$(dirname "$WHEEL")" >/dev/null 2>&1; then
  echo "FAIL: build accepted a wrong WHEEL_SHA256" >&2; docker image rm "${TAG}-bad" >/dev/null 2>&1; exit 1
fi
image_version=$(docker run --rm --entrypoint cawbase-content-engine "$TAG" version)
image_id=$(docker image inspect "$TAG" --format '{{.Id}}')
base_digest=$(docker image inspect python:3.13-slim-bookworm --format '{{index .RepoDigests 0}}' 2>/dev/null || echo unknown)

t0=$(date +%s)
"${COMPOSE[@]}" up -d --wait --wait-timeout 240 >/dev/null
t_up=$(( $(date +%s) - t0 ))

python3 - "$CCE_HTTP_PORT" "$WORK" "$OUT/compose-smoke-http.json" "${COMPOSE[@]}" <<'PY'
import json, subprocess, sys, urllib.request, urllib.error
port, work, out, compose = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4:]
base = f"http://127.0.0.1:{port}"
def call(method, path, body=None, key=None, headers=None):
    h = {"Content-Type": "application/json", **(headers or {})}
    if key: h["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(base + path, method=method, headers=h, data=None if body is None else json.dumps(body).encode())
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, json.loads(r.read() or b"null"), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"null"), dict(e.headers)
res = {}
res["livez"] = call("GET", "/livez")[0]
res["readyz"] = call("GET", "/readyz")[0]
boot = subprocess.run([*compose, "exec", "-T", "engine", "cawbase-content-engine", "bootstrap-admin"], capture_output=True, text=True, check=True)
admin = boot.stdout.strip()
res["bootstrap_admin"] = bool(admin.startswith("cce1."))
assert call("POST", "/v1/admin/scopes", {"scope_id": "demo", "display_name": "Demo"}, admin)[0] == 201
st, client, _ = call("POST", "/v1/admin/clients", {"name": "smoke-host", "display_name": "Smoke host"}, admin)
assert st == 201, (st, client)
perms = ["profiles:read", "profiles:write", "analysis:execute"]
st, issued, _ = call("POST", f"/v1/admin/clients/{client['client_id']}/api-keys",
                     {"label": "smoke", "grants": {"admin": [], "scopes": [{"scope_id": "demo", "permissions": perms}]}},
                     admin, {"Idempotency-Key": str(__import__("uuid").uuid4())})
assert st == 201, (st, issued)
key = issued["secret"]
p = "/v1/scopes/demo"
assert call("POST", p + "/profiles", {"profile_id": "general", "display_name": "General", "initial_catalog": "empty"}, key)[0] == 201
assert call("POST", p + "/profiles/general/sensitive-types", {"type_id": "personal_data", "name": "Personal data", "definition": "Detects personal data."}, key)[0] == 201
st, prof, _ = call("GET", p + "/profiles/general", None, key)
assert call("POST", p + "/profiles/general/publish", {"expected_draft_revision": prof["draft_revision"]}, key)[0] == 201
st, d, hd = call("GET", p + "/default-profile", None, key)
etag = {k.lower(): v for k, v in hd.items()}["etag"]
assert call("PUT", p + "/default-profile", {"profile_id": "general"}, key, {"If-Match": etag})[0] == 200
text = "Contactar a Ana Ejemplo (ana.ejemplo@example.test) hoy."
res["unauthenticated"] = call("POST", p + "/analyze-text", {"text": text})[0]
st, body, _ = call("POST", p + "/analyze-text", {"text": text}, key)
res["analysis_status"] = st
res["analysis_provenance_kind"] = body.get("provenance", {}).get("kind") if isinstance(body, dict) else None
res["analysis_simulated_flag"] = body.get("provenance", {}).get("simulated") if isinstance(body, dict) else None
res["analysis_findings"] = len(body.get("detection", {}).get("findings", [])) if st == 200 else None
subprocess.run([*compose, "stop", "fake-llama"], capture_output=True, check=True)
st, body, _ = call("POST", p + "/analyze-text", {"text": text}, key)
res["endpoint_down_analysis"] = [st, body["error"]["code"]]
res["endpoint_down_readyz"] = call("GET", "/readyz")[0]
logs = subprocess.run([*compose, "logs", "--no-color", "engine"], capture_output=True, text=True).stdout
secrets = [open(f"{work}/secrets/{n}").read() for n in ("postgres_password", "inference_api_key")]
res["secrets_in_logs"] = any(s and s in logs for s in secrets + [admin, key])
res["text_in_logs"] = "Ana Ejemplo" in logs
res["migrated_before_listening"] = logs.find("migration_finished") != -1 and logs.find("migration_finished") < logs.find("Uvicorn running") if "Uvicorn running" in logs else logs.find("migration_finished") != -1
ok = (res["livez"] == 200 and res["readyz"] == 200 and res["bootstrap_admin"] and res["unauthenticated"] == 401
      and res["analysis_status"] == 200 and res["analysis_provenance_kind"] == "model" and res["analysis_findings"] == 2
      and res["endpoint_down_analysis"] == [503, "inference_unavailable"] and res["endpoint_down_readyz"] == 200
      and not res["secrets_in_logs"] and not res["text_in_logs"])
res["passed"] = ok
json.dump(res, open(out, "w"), indent=1)
print(json.dumps(res))
sys.exit(0 if ok else 1)
PY

t0=$(date +%s)
"${COMPOSE[@]}" stop -t 30 engine >/dev/null
t_stop=$(( $(date +%s) - t0 ))
exit_code=$(docker inspect "$("${COMPOSE[@]}" ps -a -q engine)" --format '{{.State.ExitCode}}')
cat > "$OUT/compose-smoke.json" <<JSON
{"wheel": "$(basename "$WHEEL")", "wheel_sha256": "$SHA", "image_version": "$image_version", "image_id": "$image_id",
 "python_base": "$base_digest", "build_s": $t_build, "up_wait_s": $t_up, "stop_s": $t_stop,
 "engine_exit_code_after_stop": $exit_code, "wrong_hash_build_rejected": true,
 "docker": "$(docker version --format '{{.Server.Version}}')", "compose": "$(docker compose version --short)"}
JSON
cat "$OUT/compose-smoke.json"
[ "$image_version" = "$VERSION" ] && [ "$exit_code" = 0 ]
