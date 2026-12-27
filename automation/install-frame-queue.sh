#!/bin/sh
# Run from a trusted checkout on the Linux computer paired with the Frame.
set -eu
cd "$(dirname "$0")/.."
dest="$HOME/.local/share/frame-queue"
units="$HOME/.config/systemd/user"
state="$HOME/.local/state/frame-queue"
umask 077
mkdir -p "$units" "$HOME/.local/bin" "$state" "$HOME/.local/share"
exec 9>>"$state/worker.lock"
flock -n 9 || { echo 'Worker or installer busy. Retry when idle.' >&2; exit 1; }

# Validate the entire set before touching any installed files. The original
# installer shipped only status.py without a manifest.
checks="$dest/automation/frame_checks"
manifest="$dest/managed-checks"
for check in automation/frame_checks/*.py; do
  [ -f "$check" ] || continue
  name=${check##*/}
  if [ -e "$checks/$name" ] || [ -L "$checks/$name" ]; then
    if [ -f "$manifest" ]; then
      grep -Fxq -- "$name" "$manifest" && continue
    elif [ "$name" = status.py ]; then
      continue
    fi
    echo "Refusing to replace operator check $name" >&2
    exit 1
  fi
done

# Build beside the installation on the same filesystem. An interrupted copy
# cannot make a partially installed probe visible to enqueue or tick.
stage=$(mktemp -d "$dest.stage.XXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT
trap 'exit 1' HUP INT TERM
if [ -d "$dest" ]; then cp -a "$dest/." "$stage/"; fi
mkdir -p "$stage/automation/frame_checks" "$stage/tests/smoke" "$stage/ui"
install -m 700 automation/frame_queue.py "$stage/automation/"
install -m 600 automation/frame_probe.py automation/frame_idle.py "$stage/automation/"
install -m 600 tests/smoke/frame_smoke.py "$stage/tests/smoke/"
install -m 600 ui/frame_status.py ui/frame_steam.py "$stage/ui/"
checks="$stage/automation/frame_checks"
if [ -f "$manifest" ]; then
  while IFS= read -r name; do
    case "$name" in */*|.*|'') exit 1 ;; esac
    rm -f -- "$checks/$name"
  done < "$manifest"
else
  rm -f -- "$checks/status.py"
fi
: > "$stage/managed-checks"
for check in automation/frame_checks/*.py; do
  [ -f "$check" ] || continue
  install -m 600 "$check" "$checks/"
  printf '%s\n' "${check##*/}" >> "$stage/managed-checks"
done

# Linux renameat2 swaps nonempty directories atomically. Keep the old tree
# intact if the filesystem cannot exchange them.
python3 -I - "$stage" "$dest" <<'PY'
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

ln -sfn "$dest/automation/frame_queue.py" "$HOME/.local/bin/frame-queue"
first=1
[ ! -f "$units/frame-queue.timer" ] || first=0
install -m 600 automation/systemd/frame-queue.* "$units/"
systemctl --user daemon-reload
if [ "$first" = 1 ]; then systemctl --user enable --now frame-queue.timer; fi
