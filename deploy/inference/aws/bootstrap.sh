#!/usr/bin/env bash
# First-boot provisioning of the GPU host (run once by cloud-init user data, as root). Idempotent: safe to re-run.
#
#   bootstrap.sh --volume-id vol-... --region us-east-1 --api-key-param /cce/inference/api-key \
#                --model qwen3.6-27b-q8_0 [--profile reference-8k-1slot] [--guard-idle-min 120] \
#                [--enable-idle-guard true|false]
#
# 1. format (first time only) and mount the persistent weights EBS volume at /srv/cce-inference;
# 2. install the pinned llama.cpp runtime (SHA-256 verified) and check that it sees a CUDA device as the service will
#    (same user and restrictions): without one the bootstrap fails here, before downloading the weights;
# 3. install the selected GGUF (--model, an id of manifest.json; the template passes the manifest's AWS target) on
#    the weights volume (size and SHA-256 verified, atomic; skipped when already verified);
# 4. install server.env (model id, file and alias from the manifest) and the systemd unit (artifact check before every
#    start, then the server), and start the server;
# 5. configure the idle guard apart from the server (server/configure-idle-guard.sh): --enable-idle-guard true (the
#    default, also when the argument is absent, as in earlier invocations) enables and starts its timer; false leaves
#    it disabled and stopped (EnableIdleGuard of the template). Any other value is rejected before any change. Its
#    output is captured by an assignment, so that a failure of the configuration stops the bootstrap.
# Every phase writes a timestamp to /var/lib/cce-inference/bootstrap.log (evidence for boot timing).
set -euo pipefail

SRC=/opt/cce-inference/src
VOLUME_ID=""; REGION=""; KEY_PARAM=""; MODEL=""; PROFILE=reference-8k-1slot; GUARD_MIN=120; GUARD=true
while [ $# -gt 0 ]; do
  case "$1" in
    --volume-id) VOLUME_ID=$2; shift 2 ;;
    --region) REGION=$2; shift 2 ;;
    --api-key-param) KEY_PARAM=$2; shift 2 ;;
    --model) MODEL=$2; shift 2 ;;
    --profile) PROFILE=$2; shift 2 ;;
    --guard-idle-min) GUARD_MIN=$2; shift 2 ;;
    --enable-idle-guard) GUARD=$2; shift 2 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done
case "$GUARD" in true|false) ;; *) echo "bad --enable-idle-guard" >&2; exit 2 ;; esac
case "$GUARD_MIN" in ''|*[!0-9]*) echo "bad --guard-idle-min" >&2; exit 2 ;; esac
[ -n "$VOLUME_ID" ] && [ -n "$REGION" ] && [ -n "$KEY_PARAM" ] && [ -n "$MODEL" ] || { echo "missing arguments" >&2; exit 2; }
[ -f "$SRC/server/profiles/$PROFILE.env" ] || { echo "unknown profile $PROFILE" >&2; exit 2; }

mkdir -p /var/lib/cce-inference
LOG=/var/lib/cce-inference/bootstrap.log
mark() { echo "$(date -u +%Y-%m-%dT%H:%M:%S.%3NZ) $*" | tee -a "$LOG"; }
mark "bootstrap start"
# the selected model must be pinned in the manifest (file, alias, size, SHA-256); fail before touching anything
MODEL_FILE=$("$SRC/server/install-model.sh" --model "$MODEL" --field file)
MODEL_ALIAS=$("$SRC/server/install-model.sh" --model "$MODEL" --field alias)
mark "model selected: $MODEL ($MODEL_FILE, alias $MODEL_ALIAS)"

# 1. weights volume (NVMe name derived from the EBS volume id)
DEV=/dev/disk/by-id/nvme-Amazon_Elastic_Block_Store_${VOLUME_ID/-/}
for _ in $(seq 1 150); do [ -e "$DEV" ] && break; sleep 2; done
[ -e "$DEV" ] || { mark "weights volume $VOLUME_ID not attached"; exit 1; }
if ! blkid "$DEV" >/dev/null 2>&1; then
  mkfs.ext4 -q -m 0 -L cce-weights "$DEV"  # data volume: no blocks reserved for root
  mark "weights volume formatted"
fi
UUID=$(blkid -s UUID -o value "$DEV")
mkdir -p /srv/cce-inference
grep -q "$UUID" /etc/fstab || echo "UUID=$UUID /srv/cce-inference ext4 defaults,nofail,noatime 0 2" >> /etc/fstab
mountpoint -q /srv/cce-inference || mount /srv/cce-inference
mark "weights volume mounted"

id cce-inference >/dev/null 2>&1 || useradd --system --home /var/lib/cce-inference --shell /usr/sbin/nologin cce-inference
mkdir -p /srv/cce-inference/models /etc/cce-inference
chown -R cce-inference:cce-inference /srv/cce-inference /etc/cce-inference
chmod 0750 /etc/cce-inference

# 2. runtime (the release needs the OpenMP runtime; the DLAMI driver provides libcuda)
if ! ldconfig -p | grep -q libgomp.so.1; then
  DEBIAN_FRONTEND=noninteractive apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq libgomp1
fi
"$SRC/server/install-runtime.sh" --prefix /opt/cce-inference
mark "runtime installed"
if ! gpu=$(systemd-run --quiet --wait --pipe --collect -p User=cce-inference -p Group=cce-inference \
  -p NoNewPrivileges=true -p ProtectSystem=strict -p ProtectHome=true -p PrivateTmp=true -p RuntimeMaxSec=180 \
  "$SRC/server/check-gpu.sh" 2>&1); then
  mark "CUDA not available, weights not downloaded: $(tr '\n' ' ' <<< "$gpu" | head -c 1500)"
  exit 1
fi
mark "CUDA available: $(tr -s '\n ' ' ' <<< "$gpu")"

# 3. model (download once to the persistent volume; later boots only re-verify quickly)
if ! "$SRC/server/install-model.sh" --model "$MODEL" --dir /srv/cce-inference/models --verify --quick >/dev/null 2>&1; then
  sudo -u cce-inference "$SRC/server/install-model.sh" --model "$MODEL" --dir /srv/cce-inference/models
fi
mark "model installed and verified"

# 4. inference server
cat > /etc/cce-inference/server.env <<EOF
CCE_RUNTIME_DIR=/opt/cce-inference/runtime
CCE_MODEL_ID=$MODEL
CCE_MODEL_PATH=/srv/cce-inference/models/$MODEL_FILE
CCE_MODEL_ALIAS=$MODEL_ALIAS
CCE_PROFILE=$SRC/server/profiles/$PROFILE.env
CCE_HOST=0.0.0.0
CCE_PORT=8080
CCE_API_KEY_FILE=/etc/cce-inference/api-key
CCE_API_KEY_SSM_PARAM=$KEY_PARAM
CCE_AWS_REGION=$REGION
EOF
chown cce-inference:cce-inference /etc/cce-inference/server.env
"$SRC/server/run-server.sh" --check  # the unit runs the same check before every start
install -m 0644 "$SRC/server/cce-inference.service" /etc/systemd/system/cce-inference.service
systemctl daemon-reload
systemctl enable cce-inference.service
systemctl restart cce-inference.service
# 5. idle guard
guard=$("$SRC/server/configure-idle-guard.sh" --enable "$GUARD" --idle-min "$GUARD_MIN")
mark "$guard"
"$SRC/bench/host-facts.sh" > /var/lib/cce-inference/host-facts.json 2>/dev/null || true
mark "units installed; server started"
