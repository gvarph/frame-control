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

stage=$(mktemp -d "$root/worker.stage.XXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT
trap 'exit 1' HUP INT TERM

# Keep the old worker's files in place until its entry point has switched.
# Hard links identify the exact managed files to retire across interrupted
# upgrades. Operator files never enter the staged tree.
migration="$stage/migration-pending"
if [ -d "$worker/migration-pending" ]; then
  cp -al "$worker/migration-pending" "$migration"
elif [ ! -d "$worker" ] && [ -f "$root/automation/frame_queue.py" ]; then
  mkdir "$migration"
  if [ -f "$root/managed-checks" ]; then
    cp "$root/managed-checks" "$stage/old-names"
  else
    # The first version shipped just status.py.
    echo status.py > "$stage/old-names"
  fi
  while IFS= read -r name; do
    case "$name" in */*|.*|'') exit 1 ;; esac
    if [ -f "$operators/$name" ] && [ ! -L "$operators/$name" ]; then
      ln "$operators/$name" "$migration/$name"
    fi
  done < "$stage/old-names"
  rm "$stage/old-names"
fi

validate() {
  for check in automation/frame_checks/*.py; do
    [ -f "$check" ] || continue
    name=${check##*/}
    if [ -e "$operators/$name" ] || [ -L "$operators/$name" ]; then
      if [ ! -L "$operators/$name" ] && [ "$operators/$name" -ef "$migration/$name" ]; then continue; fi
      echo "Refusing to replace operator check $name" >&2
      exit 1
    fi
  done
}
validate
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

# Publish all managed files together. The operator directory is never copied.
python3 -I - "$stage" "$worker" "$state" <<'PY'
import ctypes
import os
from pathlib import Path
import sqlite3
import sys

# Older workers did not clear the marker on manual recovery. An attempt
# since setup proves the worker ran even if the timer is now disabled.
state = Path(sys.argv[3])
pending = state / 'activation-pending'
database = state / 'jobs.sqlite'
if pending.exists() and database.is_file():
    db = sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)
    try:
        if db.execute("SELECT 1 FROM jobs WHERE attempts > 0 AND updated >= datetime(?, 'unixepoch') LIMIT 1",
                      (int(pending.stat().st_mtime),)).fetchone():
            pending.unlink()
    finally:
        db.close()

stage, dest = map(os.fsencode, sys.argv[1:3])
if not os.path.exists(dest):
    os.rename(stage, dest)
elif ctypes.CDLL(None, use_errno=True).renameat2(-100, stage, -100, dest, 2):  # AT_FDCWD, RENAME_EXCHANGE
    error = ctypes.get_errno()
    raise OSError(error, os.strerror(error))
PY

# Keep the original service entry point and any local systemd overrides.
ln -sfn ../worker/automation/frame_queue.py "$root/automation/frame_queue.py"
ln -sfn "$root/automation/frame_queue.py" "$HOME/.local/bin/frame-queue"
# The replacement defers ticks until retirement finishes, including on retry.
migration="$worker/migration-pending"
if [ -d "$migration" ]; then
  mkdir -p "$root/legacy"
  for file in "$migration"/*.py; do
    [ -f "$file" ] || continue
    name=${file##*/}
    if [ ! -L "$operators/$name" ] && [ "$operators/$name" -ef "$file" ]; then
      mv -T "$operators/$name" "$root/legacy/$name"
    fi
  done
  rm -rf -- "$migration"
fi

pending="$state/activation-pending"
if [ ! -e "$units/frame-queue.timer" ]; then touch "$pending"; fi
install -m 600 automation/systemd/frame-queue.* "$units/"
systemctl --user daemon-reload
if [ -f "$pending" ] && [ ! -e "$state/review-hold" ]; then
  systemctl --user enable --now frame-queue.timer
  rm -f "$pending"
fi
