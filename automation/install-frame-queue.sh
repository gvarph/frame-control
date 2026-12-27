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
install -m 600 automation/frame_probe.py "$dest/automation/"
install -m 600 automation/frame_checks/*.py "$dest/automation/frame_checks/"
install -m 600 tests/smoke/frame_smoke.py "$dest/tests/smoke/"
install -m 600 ui/frame_status.py "$dest/ui/"
ln -sfn "$dest/automation/frame_queue.py" "$HOME/.local/bin/frame-queue"
install -m 600 automation/systemd/frame-queue.* "$units/"
systemctl --user daemon-reload
systemctl --user enable --now frame-queue.timer
