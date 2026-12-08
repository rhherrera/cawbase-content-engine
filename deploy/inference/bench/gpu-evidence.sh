#!/usr/bin/env bash
# Run on the GPU host (through Run Command, as root): what the validators need to judge where the weights are. Every
# output is bounded, because Run Command returns at most 24000 characters and `-lv 4` logs more than that per load.
#
#   gpu-evidence.sh loads       # only the lines gpu_offload() of gpu-validation.py reads, of every load of this boot
#   gpu-evidence.sh log         # the server log of this boot without model metadata, requests and generation progress
#                               # (a line every 3 s that pushed out where the reasoning of a request ended): start and end
#   gpu-evidence.sh diagnostic  # nvidia-smi, GPU processes, device nodes, service, server command, runtime, devices
#
# No mode prints credentials: run-server.sh keeps the API key line out of the log and it is dropped here again; the
# server command only has the path of the key file. Overrides for tests: CCE_SERVER_LOG_CMD, CCE_NVIDIA_SMI.
set -uo pipefail
export LC_ALL=C
HERE=$(cd "$(dirname "$0")/.." && pwd)
SMI=${CCE_NVIDIA_SMI:-nvidia-smi}
MAX=20000
tmp=$(mktemp) && trap 'rm -f "$tmp"' EXIT

server_log() {  # $1: grep option (-aE keep, -avE drop), $2: pattern
  bash -c "${CCE_SERVER_LOG_CMD:-journalctl -u cce-inference -b --no-pager -o short-iso}" \
    | grep -aviE 'api_keys:|authorization:|bearer ' | grep "$1" -- "$2" | cut -c1-400 > "$tmp"
  [ "${PIPESTATUS[0]}" = 0 ] || { echo "the server log could not be read" >&2; exit 1; }
}
limit() { if command -v timeout > /dev/null; then timeout "$@"; else shift; "$@"; fi; }
section() { echo "=== $1"; shift; "$@" 2>&1 | head -c 4000; echo; }
as_server() { if id cce-inference > /dev/null 2>&1; then runuser -u cce-inference -- "$@"; else "$@"; fi; }

case ${1:-} in
  loads)
    server_log -aE "verbosity = [0-9]|load_model: loading model |load_tensors: offloaded |model buffer size = |: model loaded"
    head -c "$MAX" "$tmp" ;;
  log)
    server_log -avE 'llama_model_loader: - |print_info: |: done request: |n_gen = .* tg_3s = '
    if [ "$(wc -c < "$tmp")" -le "$MAX" ]; then cat "$tmp"; else
      head -c 13000 "$tmp"; printf '\n[... cut by gpu-evidence.sh ...]\n'; tail -c 6500 "$tmp"
    fi ;;
  diagnostic)
    section "nvidia-smi" limit 20 "$SMI"
    section "GPU processes" limit 20 "$SMI" --query-compute-apps=pid,process_name,used_gpu_memory --format=csv
    section "device nodes" bash -c 'ls -l /dev/nvidia*'
    section "service" systemctl show cce-inference -p ActiveState -p NRestarts -p ExecMainStatus
    section "server command" "$HERE/server/run-server.sh" --print-command
    section "runtime" cat /opt/cce-inference/runtime/runtime.json
    section "devices llama-server sees" as_server bash -c "$(declare -f limit); limit 60 '$HERE/server/check-gpu.sh'" ;;
  *) echo "usage: gpu-evidence.sh loads|log|diagnostic" >&2; exit 2 ;;
esac
