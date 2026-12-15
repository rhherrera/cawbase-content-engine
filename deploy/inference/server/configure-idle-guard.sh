#!/usr/bin/env bash
# Configure the instance idle guard of an AWS host (idle-guard.sh, run by cce-inference-idle-guard.timer). Called by
# aws/bootstrap.sh after the inference server is started (EnableIdleGuard -> --enable-idle-guard); as root, safe to
# re-run, also to switch an existing host between the two modes:
#
#   configure-idle-guard.sh --enable true|false --idle-min MINUTES
#
# true (the default of the template and of bootstrap.sh): write the idle limit, install the guard units, enable and
#   start the timer; it runs the guard every 5 minutes and is started again at every boot.
# false: the units are installed (same files in both modes) but the timer is disabled and stopped, and a guard run in
#   progress is stopped: nothing on the host powers it off for inactivity, after a reboot either. The idle limit is
#   still written (GuardIdleMinutes stays a valid parameter) and has no effect. Disabling is for an operator or an
#   external orchestrator that manages the instance's lifecycle and its cost itself; the inference server, the
#   AWS-side watchdog (EventBridge Scheduler) and the controller's own idle rule are not touched by this script.
#
# A value other than true/false, or a non-numeric limit, is rejected before any change. Any systemctl failure fails
# the script (no error is ignored), and the result is checked at the end with is-enabled / is-active. Paths can be
# moved for tests: CCE_CONFIG_DIR (/etc/cce-inference), CCE_SYSTEMD_DIR (/etc/systemd/system).
set -euo pipefail

ENABLE=""; IDLE_MIN=""
while [ $# -gt 0 ]; do
  case "$1" in
    --enable) ENABLE=${2-}; shift $(( $# > 1 ? 2 : 1 )) ;;
    --idle-min) IDLE_MIN=${2-}; shift $(( $# > 1 ? 2 : 1 )) ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done
case "$ENABLE" in true|false) ;; *) echo "bad --enable" >&2; exit 2 ;; esac
case "$IDLE_MIN" in ''|*[!0-9]*) echo "bad --idle-min" >&2; exit 2 ;; esac

UNITS=$(cd "$(dirname "$0")" && pwd)
CONF=${CCE_CONFIG_DIR:-/etc/cce-inference}
DEST=${CCE_SYSTEMD_DIR:-/etc/systemd/system}
T=cce-inference-idle-guard.timer
S=cce-inference-idle-guard.service

echo "CCE_GUARD_IDLE_MIN=$IDLE_MIN" > "$CONF/idle-guard.env"
install -m 0644 "$UNITS/$S" "$DEST/$S"
install -m 0644 "$UNITS/$T" "$DEST/$T"
systemctl daemon-reload
if [ "$ENABLE" = true ]; then
  systemctl enable --now "$T"
  systemctl is-enabled --quiet "$T" && systemctl is-active --quiet "$T" || { echo "idle guard not enabled" >&2; exit 1; }
  echo "idle guard enabled ($IDLE_MIN min)"
else
  systemctl disable --now "$T"
  systemctl stop "$S"
  if systemctl is-enabled --quiet "$T" || systemctl is-active --quiet "$T" || systemctl is-active --quiet "$S"; then
    echo "idle guard not disabled" >&2; exit 1
  fi
  echo "idle guard disabled"
fi
