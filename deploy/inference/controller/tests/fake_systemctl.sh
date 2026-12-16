#!/usr/bin/env bash
# Simulated systemctl for the idle guard configuration tests (no systemd, no root, nothing installed on the host).
# Unit files live in $CCE_SYSTEMD_DIR; "loaded" (at the last daemon-reload), "enabled" and "active" are marker files
# under $FAKE_SYSTEMD_STATE; every call is appended to $FAKE_SYSTEMD_STATE/calls. Like systemctl: enable/disable need
# the unit file, start/stop need a loaded unit, is-enabled exits 1 and is-active 3 when not.
#   FAKE_SYSTEMCTL_FAIL=<verb>   that verb fails (exit 1), as a real systemctl error
#   FAKE_SYSTEMCTL_NOOP=<verb>   that verb exits 0 without doing anything (a lying systemctl)
#   FAKE_SYSTEMCTL_ANSWER="<verb> <unit> <exit> [<state>]"   that query of that unit prints <state> and exits <exit>;
#                                without <state> it prints nothing on stdout and an error on stderr (no bus, a
#                                failed query)
#   FAKE_SYSTEMCTL_ROOT=<dir>    enable/disable/is-enabled go to the real systemctl at FAKE_SYSTEMCTL_REAL with
#                                --root=<dir>: offline, it reads the unit files and writes the [Install] symlinks
#                                that a boot follows
set -euo pipefail
S=${FAKE_SYSTEMD_STATE:?}
mkdir -p "$S/loaded" "$S/enabled" "$S/active"
echo "$*" >> "$S/calls"
quiet=0; now=0; args=()
for a in "$@"; do
  case "$a" in --quiet|-q) quiet=1 ;; --now) now=1 ;; *) args+=("$a") ;; esac
done
verb=${args[0]}; unit=${args[1]:-}
if [ "${FAKE_SYSTEMCTL_FAIL:-}" = "$verb" ]; then echo "Failed to $verb $unit: simulated failure" >&2; exit 1; fi
if [ "${FAKE_SYSTEMCTL_NOOP:-}" = "$verb" ]; then exit 0; fi
say() { [ "$quiet" = 1 ] || echo "$1"; }
if [ -n "${FAKE_SYSTEMCTL_ANSWER:-}" ]; then
  read -r a_verb a_unit a_rc a_out <<< "$FAKE_SYSTEMCTL_ANSWER"
  if [ "$a_verb" = "$verb" ] && [ "$a_unit" = "$unit" ]; then
    if [ -n "${a_out:-}" ]; then say "$a_out"; else echo "Failed to connect to bus: simulated" >&2; fi
    exit "$a_rc"
  fi
fi
need_file() { [ -e "$CCE_SYSTEMD_DIR/$unit" ] || { echo "Failed to $verb unit: Unit file $unit does not exist." >&2; exit 1; }; }
need_loaded() { [ -e "$S/loaded/$unit" ] || { echo "Failed to $verb $unit: Unit $unit not loaded." >&2; exit 5; }; }
real() { "${FAKE_SYSTEMCTL_REAL:?}" --root="$FAKE_SYSTEMCTL_ROOT" "$@"; }
case "$verb" in
  daemon-reload)
    rm -f "$S/loaded/"*
    for f in "$CCE_SYSTEMD_DIR"/*; do if [ -f "$f" ]; then touch "$S/loaded/$(basename "$f")"; fi; done ;;
  enable)
    need_file
    if [ -n "${FAKE_SYSTEMCTL_ROOT:-}" ]; then real enable "$unit" 2>/dev/null; else touch "$S/enabled/$unit"; fi
    if [ "$now" = 1 ]; then need_loaded; touch "$S/active/$unit"; fi ;;
  disable)
    need_file
    if [ -n "${FAKE_SYSTEMCTL_ROOT:-}" ]; then real disable "$unit" 2>/dev/null; else rm -f "$S/enabled/$unit"; fi
    if [ "$now" = 1 ]; then rm -f "$S/active/$unit"; fi ;;
  start | restart) need_loaded; touch "$S/active/$unit" ;;
  stop) need_loaded; rm -f "$S/active/$unit" ;;
  is-enabled)
    if [ -n "${FAKE_SYSTEMCTL_ROOT:-}" ]; then
      if real is-enabled --quiet "$unit"; then say enabled; exit 0; fi
    elif [ -e "$S/enabled/$unit" ]; then say enabled; exit 0; fi
    say disabled; exit 1 ;;
  is-active) if [ -e "$S/active/$unit" ]; then say active; exit 0; fi; say inactive; exit 3 ;;
  *) echo "fake systemctl: unsupported '$verb'" >&2; exit 64 ;;
esac
