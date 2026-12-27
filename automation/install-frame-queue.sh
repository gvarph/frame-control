#!/bin/sh
# Run from a trusted checkout on the Linux computer paired with the Frame.
set -eu
cd "$(dirname "$0")/.."
root="$HOME/.local/share/frame-queue"
worker="$root/worker"
operators="$root/automation/frame_checks"
units="$HOME/.config/systemd/user"
state="$HOME/.local/state/frame-queue"
umask 077
mkdir -p "$units" "$HOME/.local/bin" "$state" "$operators"
exec 9>>"$state/worker.lock"
flock -n 9 || { echo 'Worker or installer busy. Retry when idle.' >&2; exit 1; }

# The old mixed directory stays put. Only the old installer-owned files
# migrate out of it. The first version shipped just status.py.
legacy_names() {
  if [ -f "$root/managed-checks" ]; then
    cat "$root/managed-checks"
  elif [ -f "$root/automation/frame_queue.py" ]; then
    echo status.py
  fi
}
validate() {
  for check in automation/frame_checks/*.py; do
    [ -f "$check" ] || continue
    name=${check##*/}
    if [ -e "$operators/$name" ] || [ -L "$operators/$name" ]; then
      if [ ! -d "$worker" ] && legacy_names | grep -Fxq -- "$name"; then continue; fi
      echo "Refusing to replace operator check $name" >&2
      exit 1
    fi
  done
}
validate
stage=$(mktemp -d "$root/worker.stage.XXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT
trap 'exit 1' HUP INT TERM
mkdir -p "$stage/automation/frame_checks" "$stage/tests/smoke" "$stage/ui"
install -m 700 automation/frame_queue.py "$stage/automation/"
install -m 600 automation/frame_probe.py automation/frame_idle.py "$stage/automation/"
install -m 600 tests/smoke/frame_smoke.py "$stage/tests/smoke/"
install -m 600 ui/frame_status.py ui/frame_steam.py "$stage/ui/"
for check in automation/frame_checks/*.py; do
  [ -f "$check" ] || continue
  install -m 600 "$check" "$stage/automation/frame_checks/"
done
ln -s ../automation/frame_checks "$stage/operator-checks"

# Recheck after staging. The worker also rejects ambiguous names on every read.
validate
if [ ! -d "$worker" ]; then
  legacy_names | while IFS= read -r name; do
    case "$name" in */*|.*|'') exit 1 ;; esac
    if [ -f "$operators/$name" ]; then
      mkdir -p "$root/legacy"
      mv -T "$operators/$name" "$root/legacy/$name"
    fi
  done
fi

# Publish all managed files together. The operator directory is never copied.
python3 -I - "$stage" "$worker" <<'PY'
import ctypes
import os
import sys

stage, dest = map(os.fsencode, sys.argv[1:])
if not os.path.exists(dest):
    os.rename(stage, dest)
elif ctypes.CDLL(None, use_errno=True).renameat2(-100, stage, -100, dest, 2):  # AT_FDCWD, RENAME_EXCHANGE
    error = ctypes.get_errno()
    raise OSError(error, os.strerror(error))
PY

# Keep the original service entry point and any local systemd overrides.
ln -sfn ../worker/automation/frame_queue.py "$root/automation/frame_queue.py"
ln -sfn "$root/automation/frame_queue.py" "$HOME/.local/bin/frame-queue"
pending="$state/activation-pending"
if [ ! -e "$units/frame-queue.timer" ]; then touch "$pending"; fi
install -m 600 automation/systemd/frame-queue.* "$units/"
systemctl --user daemon-reload
if [ -f "$pending" ] && [ ! -e "$state/review-hold" ]; then
  systemctl --user enable --now frame-queue.timer
  rm -f "$pending"
fi
