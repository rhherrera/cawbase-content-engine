#!/usr/bin/env bash
# Does the installed llama-server see a CUDA device? Needs the runtime only: bootstrap.sh runs it before downloading
# the weights, under the restrictions of the service unit. Without a device `-ngl all` does not fail: llama.cpp loads
# the model in host memory and serves it from the CPU. (`--list-devices` exits 0 also when it lists none.)
#
#   check-gpu.sh      # prints the CUDA devices; exit 1 and the reason when there is none
set -uo pipefail
ENV_FILE=${CCE_SERVER_ENV:-/etc/cce-inference/server.env}
# shellcheck disable=SC1090
[ -r "$ENV_FILE" ] && . "$ENV_FILE"
RT=${CCE_RUNTIME_DIR:-/opt/cce-inference/runtime}
export LD_LIBRARY_PATH="$RT/current:$RT/cudart${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
out=$("${CCE_LLAMA_SERVER_BIN:-$RT/current/llama-server}" --list-devices 2>&1); rc=$?
if [ "$rc" = 0 ] && grep -E '^ *CUDA[0-9]+: ' <<< "$out"; then exit 0; fi
echo "llama-server sees no CUDA device (exit $rc): $(tail -c 600 <<< "$out")"
ldd "$RT/current/libggml-cuda.so" 2>&1 | grep 'not found'
ls -l /dev/nvidia* 2>&1 | head -n 12
exit 1
