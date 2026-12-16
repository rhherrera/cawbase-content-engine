#!/usr/bin/env bash
# Instance-side backstop (AWS only): power the host off if the inference server has done no work for
# CCE_GUARD_IDLE_MIN minutes (default 120, deliberately longer than the controller's 60-minute rule plus the
# readiness limit). It protects against a dead controller leaving the GPU on. Activity = a change in the server's
# token counters or a request in progress; /health probes never decode, so they never count. With the instance's
# shutdown behaviour set to "stop", poweroff stops (not terminates) the instance; the controller then sees it
# stopped and reconciles.
#
# Run by cce-inference-idle-guard.timer every 5 minutes (when EnableIdleGuard is true, the default; see
# configure-idle-guard.sh). State: /var/lib/cce-inference/idle-guard.state
#
# The API key (first line of CCE_API_KEY_FILE, without a trailing CR) reaches curl on its standard input
# (--header @-), written by the printf builtin: it is never a process argument, an exported variable, a file or a
# line of a shell trace (read_metrics turns off xtrace and allexport; it runs in $(...), so the change stays there),
# even if the environment already exported a variable named key or nul: bash keeps that export attribute on a local
# of the same name, so read_metrics removes it (export -n) before reading the key.
# A key with a control character (CR, LF, tab, ESC, DEL), which could add headers, is not sent, nor a key file with a
# NUL byte anywhere (read drops NULs, which would silently turn it into another key; `read -d ''` detects one): the
# metrics are then unread, as with a missing key. curl does not follow redirects (no -L) and keeps its 5 s limit.
#
# Boot identity (Q-A09-12): /proc/sys/kernel/random/boot_id, a random id the kernel draws at every boot, tells a
# reboot apart; the boot time (where idle time starts after a reboot with no metrics) is btime of /proc/stat, whole
# seconds kept by the kernel. The former `date +%s` minus the truncated /proc/uptime alternated by one second within
# one boot, and every change looked like a reboot, which counted as activity. btime alone is not the identity: it
# moves when the wall clock is stepped (NTP). A state of the former version (no last_boot_id) belongs to an unknown
# boot: it is reset and the idle time counts from now, which can only delay a poweroff, never bring one forward. If
# either source is unreadable or malformed the guard exits 1 before reading metrics, without touching the state and
# without powering off (paths overridable for tests: CCE_GUARD_PROC_STAT, CCE_GUARD_BOOT_ID).
set -euo pipefail

IDLE_MIN=${CCE_GUARD_IDLE_MIN:-120}
URL=${CCE_GUARD_METRICS_URL:-http://127.0.0.1:8080/metrics}
STATE=${CCE_GUARD_STATE:-/var/lib/cce-inference/idle-guard.state}
KEY_FILE=${CCE_API_KEY_FILE:-/etc/cce-inference/api-key}
NOW=$(date +%s)
BOOT=$(awk '$1 == "btime" {print $2}' "${CCE_GUARD_PROC_STAT:-/proc/stat}" 2>/dev/null) || BOOT=""
BOOT_ID=""
read -r BOOT_ID 2>/dev/null < "${CCE_GUARD_BOOT_ID:-/proc/sys/kernel/random/boot_id}" || BOOT_ID=""
if ! [[ $NOW =~ ^[0-9]+$ && $BOOT =~ ^[0-9]+$ && $BOOT_ID =~ ^[0-9a-f-]{36}$ ]]; then
  echo "idle-guard: boot time or boot id unreadable; nothing done" >&2
  exit 1
fi

read_metrics() {
  set +xa
  local LC_ALL=C key="" nul=""
  export -n key nul
  IFS= read -r -d '' key 2>/dev/null < "$KEY_FILE" && nul=1
  key=""
  { IFS= read -r key || [ -n "$key" ]; } 2>/dev/null < "$KEY_FILE" || return 0
  key=${key%$'\r'}
  if [ -n "$nul" ] || [ -z "$key" ] || [[ $key == *[[:cntrl:]]* ]]; then
    echo "idle-guard: API key file unusable; metrics not read" >&2
    return 0
  fi
  printf 'Authorization: Bearer %s\n' "$key" | curl -fsS -m 5 -H @- "$URL" 2>/dev/null
}

metrics=""
if [ -s "$KEY_FILE" ]; then
  metrics=$(read_metrics || true)
fi
sig=$(printf '%s\n' "$metrics" | grep -E '^llamacpp:(tokens_predicted_total|prompt_tokens_total) ' | sort | tr '\n' ' ' || true)
busy=$(printf '%s\n' "$metrics" | awk '/^llamacpp:requests_(processing|deferred) /{s+=$2} END{print s+0}')

last_sig=""; last_change=$BOOT; last_boot_id=$BOOT_ID
if [ -f "$STATE" ]; then
  last_boot_id=""
  # shellcheck disable=SC1090
  . "$STATE"
fi
if [ "$last_boot_id" != "$BOOT_ID" ]; then  # new boot: reset
  last_sig=""; last_change=$BOOT
  [ -n "$last_boot_id" ] || last_change=$NOW
fi
if [ "$busy" != "0" ] || { [ -n "$sig" ] && [ "$sig" != "$last_sig" ]; }; then
  last_change=$NOW
fi
mkdir -p "$(dirname "$STATE")"
printf 'last_sig=%q\nlast_change=%q\nlast_boot=%q\nlast_boot_id=%q\n' "$sig" "$last_change" "$BOOT" "$BOOT_ID" > "$STATE"

idle=$(( (NOW - last_change) / 60 ))
echo "idle-guard: idle=${idle}min limit=${IDLE_MIN}min busy=$busy"
if [ "$idle" -ge "$IDLE_MIN" ]; then
  echo "idle-guard: no inference activity for ${idle} min; powering off" >&2
  if [ "${CCE_GUARD_DRY_RUN:-0}" = 1 ]; then echo "DRY RUN: poweroff"; exit 0; fi
  systemctl poweroff
fi
