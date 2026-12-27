#!/bin/sh
# Run from a trusted checkout on the Linux computer paired with the Frame.
set -eu
cd "$(dirname "$0")/.."
dest="$HOME/.local/share/frame-queue"
units="$HOME/.config/systemd/user"
umask 077
mkdir -p "$units" "$HOME/.local/bin" "$HOME/.local/state/frame-queue" \
  "$dest/automation/frame_checks" "$dest/tests/smoke" "$dest/ui"
install -m 700 automation/frame_queue.py "$dest/automation/"
install -m 600 automation/frame_probe.py automation/frame_idle.py "$dest/automation/"
# Track only files shipped by this installer. Operator checks share the directory.
checks="$dest/automation/frame_checks"
manifest="$dest/managed-checks"
if [ -f "$manifest" ]; then
  while IFS= read -r name; do
    case "$name" in */*|.*|'') exit 1 ;; esac
    if [ ! -f "automation/frame_checks/$name" ]; then
      rm -f -- "$checks/$name"
    fi
  done < "$manifest"
fi
: > "$manifest.new"
for check in automation/frame_checks/*.py; do
  [ -f "$check" ] || continue
  name=${check##*/}
  if [ -e "$checks/$name" ] && ! grep -Fxq -- "$name" "$manifest" 2>/dev/null; then
    # The first installer shipped only status.py without a manifest.
    if [ -f "$manifest" ] || [ "$name" != status.py ]; then
      echo "Refusing to replace operator check $name" >&2
      exit 1
    fi
  fi
  install -m 600 "$check" "$checks/"
  printf '%s\n' "$name" >> "$manifest.new"
done
mv "$manifest.new" "$manifest"
install -m 600 tests/smoke/frame_smoke.py "$dest/tests/smoke/"
install -m 600 ui/frame_status.py ui/frame_steam.py "$dest/ui/"
ln -sfn "$dest/automation/frame_queue.py" "$HOME/.local/bin/frame-queue"
first=1
[ ! -f "$units/frame-queue.timer" ] || first=0
install -m 600 automation/systemd/frame-queue.* "$units/"
systemctl --user daemon-reload
if [ "$first" = 1 ]; then systemctl --user enable --now frame-queue.timer; fi
