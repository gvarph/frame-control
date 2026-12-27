"""Sent over one SSH connection. Own the shared lock for the whole read-only check."""
import json
import math
from pathlib import Path
import secrets
import signal
import subprocess
import sys


def game_running(proc=Path('/proc')):
    # SteamVR itself runs under reaper. Ignore only its two known app IDs.
    for path in proc.glob('[0-9]*/comm'):
        try:
            if path.read_bytes().strip() == b'reaper':
                args = path.with_name('cmdline').read_bytes().split(b'\0')
                if (len(args) < 3 or args[1] != b'SteamLaunch' or
                        args[2] not in (b'AppId=250820', b'AppId=1009850')):
                    return True
        except (FileNotFoundError, ProcessLookupError):
            continue  # The process exited while we were looking.
    return False


def ready(preflight):
    sample = subprocess.run([sys.executable, '-I', '-'], input=preflight, text=True,
                            capture_output=True, timeout=12, check=True)
    data = json.loads(sample.stdout)
    if not isinstance(data, dict):
        return False
    proximity = data.get('proximity')
    battery = data.get('battery')
    if not (data.get('activity') == 3 and isinstance(proximity, list) and proximity and
            all(type(x) in (int, float) and math.isfinite(x) and 0 <= x <= 10 for x in proximity) and
            isinstance(battery, list) and battery and all(type(x) is int and 20 <= x <= 100 for x in battery)):
        return False
    return not game_running()


def run(lock, preflight, check):
    token = 'frame-queue-' + secrets.token_hex(16)
    owner = lock / 'owner'
    try:
        lock.mkdir(mode=0o700)
    except FileExistsError:
        return 'queued', 'headset locked'
    try:
        owner.write_text(token)
    except OSError:
        lock.rmdir()
        raise
    try:
        outcome = measure(preflight, check)
    finally:
        owned = owner.read_text() == token
        if owned:
            owner.unlink()
            lock.rmdir()
    return outcome if owned else ('failed', 'lock ownership changed')


def measure(preflight, check):
    try:
        if not ready(preflight):
            return 'queued', 'waiting for standby, no game, unworn and charged'
        try:
            result = subprocess.run([sys.executable, '-I', '-'], input=check, text=True,
                                    capture_output=True, timeout=25)
        except subprocess.TimeoutExpired:
            return 'failed', 'check timed out'
        if not ready(preflight):
            return 'queued', 'headset state changed'
    except (OSError, ValueError, subprocess.SubprocessError):
        return 'queued', 'headset state unavailable'
    if result.returncode:
        return 'failed', f'check exited {result.returncode}'
    return 'passed', result.stdout.strip()[:512]


def main(preflight, check):
    # A dropped connection must not strand the lock. All child calls are bounded.
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    if Path('/usr/local/lib/fakeframe/fakeframe_state.py').exists():
        result = 'failed', 'simulated device'
    else:
        result = run(Path('/tmp/frame-test.lock'), preflight, check)
    print(json.dumps(result))
