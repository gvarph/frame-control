"""Large desktop file copies use async background jobs with progress, cancellation, and atomic .part rename."""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import contextlib
import http.client
import io
import json
import os
import queue
import shlex
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
import server


def _wait_job(job_id, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        snap = server.job_status(f"id={job_id}")
        if snap["done"]:
            return snap
        time.sleep(0.02)
    raise AssertionError(f"job {job_id} did not finish within {timeout}s")


class FakeStreamProc:
    """Fake Popen for chunked SSH stdin streaming tests."""

    def __init__(self, argv, *, returncode=0, stderr_text="", on_write=None, fail_on_write=False,
                 stdin=None, stdout=None, stderr=None):
        self.argv = argv
        self._returncode = returncode
        self._stderr_text = stderr_text
        self._on_write = on_write
        self._fail_on_write = fail_on_write
        self._stderr = stderr
        self.terminated = False
        self.killed = False
        self.received = bytearray()
        self._done = threading.Event()
        self.returncode = None

        proc = self

        class _Stdin:
            def __init__(self):
                self.closed = False

            def write(self, data):
                if self.closed or proc.terminated or proc._fail_on_write:
                    raise BrokenPipeError("broken pipe")
                proc.received.extend(data)
                if proc._on_write:
                    proc._on_write(proc, data)
                return len(data)

            def close(self):
                if not self.closed:
                    self.closed = True
                    proc._finish()

        self.stdin = _Stdin()
        self.stdout = None

    def _finish(self):
        if self.returncode is None:
            if self._stderr is not None and self._stderr_text:
                self._stderr.write(self._stderr_text.encode("utf-8"))
                self._stderr.flush()
            self.returncode = -15 if self.terminated else self._returncode
            self._done.set()

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if not self._done.wait(timeout=timeout):
            raise subprocess.TimeoutExpired(self.argv, timeout)
        return self.returncode

    def terminate(self):
        self.terminated = True
        self._finish()

    def kill(self):
        self.killed = True
        self._finish()


def _descriptor_paths(fd_stat=os.fstat):
    """Model /dev/fd for fake rsync even where its entries have their own identity."""
    original_stat = Path.stat

    def stat(path, *args, **kwargs):
        if path.parent == Path("/dev/fd") and path.name.isdecimal():
            return fd_stat(int(path.name))
        return original_stat(path, *args, **kwargs)

    return mock.patch.object(Path, "stat", stat)


class FakeRsyncProc:
    """Fake Popen for rsync --info=progress2 streaming tests."""

    def __init__(self, argv, chunks, *, returncode=0, stderr_text="", stderr=None, gate=None):
        self.argv = argv
        self._returncode = returncode
        self._stderr_text = stderr_text
        self._stderr = stderr
        self._gate = gate
        self.terminated = False
        self.killed = False
        self.returncode = None
        self._done = threading.Event()
        r_fd, w_fd = os.pipe()
        self.stdout = os.fdopen(r_fd, "rb", buffering=0)
        self._w_fd = w_fd

        def produce():
            try:
                for chunk in chunks:
                    if self.terminated:
                        break
                    os.write(self._w_fd, chunk)
                    if self._gate is not None:
                        self._gate.wait(timeout=5)
                if self._stderr is not None and self._stderr_text:
                    self._stderr.write(self._stderr_text.encode("utf-8"))
                    self._stderr.flush()
            except OSError:
                pass
            finally:
                try:
                    os.close(self._w_fd)
                except OSError:
                    pass
                self.returncode = -15 if self.terminated else self._returncode
                self._done.set()

        threading.Thread(target=produce, daemon=True).start()

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if not self._done.wait(timeout=timeout):
            raise subprocess.TimeoutExpired(self.argv, timeout)
        return self.returncode

    def terminate(self):
        self.terminated = True
        if self._gate is not None:
            self._gate.set()

    def kill(self):
        self.killed = True
        self.terminated = True
        if self._gate is not None:
            self._gate.set()


_IDENTIFICATION_CLOSED = ("kex_exchange_identification: Connection closed by remote host\r\n"
                          "Connection closed by 192.0.2.1 port 22")
_HANDSHAKE_ERRORS = (
    _IDENTIFICATION_CLOSED,
    "Connection timed out during banner exchange",
    "kex_exchange_identification: read: Connection reset by peer",
)
_BANNER_REFUSED = "banner exchange: Connection to UNKNOWN port -1: Connection refused"
_WINDOWS_CONNECT_ERRORS = (
    *_HANDSHAKE_ERRORS,
    "ssh: connect to host 192.0.2.1 port 22: Unknown error",
    _BANNER_REFUSED,
)


class CheckedDownload(unittest.TestCase):
    """Use actual managed routes and the local job outbox, with no external clients."""

    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        folder = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(mock.patch.dict(os.environ, {
            "FRAME_CONTROL_APP": "1", "FRAME_CONTROL_SSH_DIR": str(folder),
            "FRAME_CONTROL_TELEMETRY": "1", "FRAME_CONTROL_POSTHOG_KEY": "phc_test", "DO_NOT_TRACK": "",
        }))
        self.tm = server.frame_telemetry
        stack.enter_context(mock.patch.multiple(self.tm, STATE=folder, SETTINGS=folder / "settings.json",
                                               OUTBOX=folder / "outbox", SENT=folder / "sent", _seen_errors={}))
        self.sink = stack.enter_context(mock.patch.object(self.tm, "post"))
        self.tm.update_settings({"usage": False, "noticeShown": True, "diagnostics": True})
        self.fd = server.frame_devices
        stack.enter_context(mock.patch.object(self.fd, "_keygen", return_value=None))
        stack.enter_context(mock.patch.object(server.frame_host, "make_private"))
        stack.enter_context(mock.patch.object(server, "ensure_master"))
        stack.enter_context(mock.patch.object(server, "frame_host", mock.Mock(wraps=server.frame_host, WINDOWS=False)))
        stack.enter_context(mock.patch.object(server, "_rsync_supports_progress2", return_value=True))
        self.which = stack.enter_context(mock.patch.object(server.shutil, "which", return_value=None))
        self.launch = stack.enter_context(mock.patch.object(subprocess, "Popen", side_effect=self.sender))
        self.commands = stack.enter_context(mock.patch.object(server.frame_host, "run_ssh", side_effect=self.command))
        stack.enter_context(_descriptor_paths())
        self.reg = self.fd.Registry(folder / "devices.json")
        device = self.reg.add_device("sample-a", hosts=["192.0.2.12"])
        self.did = device["id"]
        self.peer = self.fd.Registry(self.reg.path)
        self.trust("QUFBQQ==")
        self.link = server.frame_link.Link(self.reg, env_alias=None, mux_base=[], control=None,
                                           apply=lambda *a: None, explain=server.unreachable)
        self.link.routed_device = self.reg.get(self.did)
        self.route = ["ssh", "-o", "ControlPath=sample", *self.link.first_route(self.link.routed_device)]
        stack.enter_context(mock.patch.multiple(server, LINK=self.link, FRAME="sample-a", SSH=self.route))
        self.source = folder / "sample.bin"
        self.source.write_bytes(b"selected")
        self.snapshots = []
        self.sent = []

    def trust(self, blob):
        self.peer.trust_identity(self.did, dict(type="ssh-ed25519", blob=blob, fingerprint=self.fd.fingerprint(blob),
                                                host="192.0.2.12", user=self.fd.DEFAULT_USER, port=22))

    def snapshot(self, argv):
        path = Path(next(a.split("=", 1)[1].strip('"') for a in argv if a.startswith("UserKnownHostsFile=")))
        self.snapshots.append(path)
        return path.read_bytes()

    def command(self, argv, **kwargs):
        self.snapshot(argv)
        output = "yes" if "command -v" in argv[-1] else "sample.bin\n"
        return subprocess.CompletedProcess(argv, 0, output, "")

    def sender(self, argv, **kwargs):
        if argv[0] == "rsync":
            key = self.snapshot(shlex.split(argv[argv.index("-e") + 1]))
            fd, = kwargs["pass_fds"]
            self.assertEqual(Path(argv[-2]), Path(f"/dev/fd/{fd}"))
            self.sent.append((key, os.read(fd, 8)))
            return FakeRsyncProc(argv, [])
        key = self.snapshot(argv)
        return FakeStreamProc(argv, on_write=lambda proc, data: self.sent.append((key, data)))

    def copy(self):
        file = {"path": str(self.source), "size": 8, "modified": self.source.stat().st_mtime_ns // 1_000_000}
        token, = server.transfer_local({"action": "prepare", "files": [file]})["selections"]
        job = server.transfer_local({"action": "copy-local", "path": str(self.source), "selection": token})
        result = _wait_job(job["job"])
        self.assertFalse(any(path.exists() for path in self.snapshots))
        return result

    def replace_before(self, stages, stage):
        """Finish the other window's save just as this command takes its snapshot."""
        steps = iter(stages)
        read = self.reg.pin_snapshot

        def after_peer():
            if next(steps, None) == stage:
                self.trust("QkJCQg==")
            return read()

        return mock.patch.object(self.reg, "pin_snapshot", after_peer)

    def test_checked_copy_rechecks_the_selection_after_waiting_for_a_writer(self):
        for rsync, stage in ((False, "send"), (True, "send"), (True, "probe"), (True, "mkdir"),
                             (False, "publish"), (True, "publish")):
            with self.subTest(rsync=rsync, stage=stage):
                self.trust("QUFBQQ==")
                self.which.return_value = "rsync" if rsync else None
                self.sent.clear()
                self.snapshots.clear()
                stages = (["probe", "mkdir"] if rsync else []) + ["send", "publish"]
                with self.replace_before(stages, stage):
                    result = self.copy()
                self.assertEqual(len(self.sent), int(stage == "publish"), self.sent)
                self.assertEqual(len(self.snapshots), stages.index(stage))
                self.assertIn("choose the file again", result["error"])
                self.assertEqual(self.tm.flush(), 0)
                self.sink.assert_not_called()

    def test_checked_copy_rejects_another_device_even_with_the_same_key(self):
        other = self.peer.add_device("sample-b", hosts=["192.0.2.13"])
        self.fd.pin_key(other["id"], "ssh-ed25519", "QUFBQQ==")
        self.route[:] = ["ssh", *self.link.first_route(other)]
        result = self.copy()
        self.launch.assert_not_called()
        self.assertIn("choose the file again", result["error"] or "", result)
        self.commands.assert_not_called()
        self.assertEqual(self.tm.flush(), 0)

    def test_checked_copy_rechecks_the_routed_headset_after_waiting(self):
        other = self.peer.add_device("sample-b", hosts=["192.0.2.13"])
        read = self.reg.pin_snapshot

        def switched():
            self.link.routed_device = other
            return read()

        with mock.patch.object(self.reg, "pin_snapshot", switched):
            result = self.copy()
        self.launch.assert_not_called()
        self.assertIn("choose the file again", result["error"])
        self.assertEqual(self.tm.flush(), 0)

    def test_checked_copy_does_not_clean_up_on_a_replacement_or_hide_the_original_error(self):
        for rsync in (False, True):
            with self.subTest(rsync=rsync):
                self.trust("QUFBQQ==")
                self.which.return_value = "rsync" if rsync else None
                self.commands.reset_mock()
                self.tm._seen_errors.clear()
                stages = (["probe", "mkdir"] if rsync else []) + ["send", "cleanup"]

                def fail(argv, **kwargs):
                    args = dict(returncode=1, stderr=kwargs["stderr"], stderr_text="Input/output error")
                    return FakeRsyncProc(argv, [], **args) if rsync else FakeStreamProc(argv, **args)

                self.launch.side_effect = fail
                with self.replace_before(stages, "cleanup"):
                    result = self.copy()
                self.assertIn("Input/output error", result["error"])
                self.assertFalse(any(c.args[0][-1].startswith("rm ") for c in self.commands.call_args_list))
                self.assertEqual(self.tm.flush(), 1)
                self.assertIn("Input/output error", self.sink.call_args.args[0][0]["properties"]["$exception_message"])

    def test_windows_copy_rechecks_before_cleanup_and_retry(self):
        server.frame_host.WINDOWS = True
        for stage in ("cleanup", "retry"):
            with self.subTest(stage=stage):
                self.trust("QUFBQQ==")
                self.launch.reset_mock()
                self.commands.reset_mock()

                def dropped(argv, **kwargs):
                    return FakeStreamProc(argv, returncode=1, fail_on_write=True, stderr=kwargs["stderr"],
                                          stderr_text="client_loop: send disconnect: Connection reset")

                self.launch.side_effect = dropped
                with self.replace_before(["send", "cleanup", "retry"], stage):
                    result = self.copy()
                self.assertIn("choose the file again", result["error"])
                self.launch.assert_called_once()
                self.assertEqual(self.commands.call_count, int(stage == "retry"))
                self.assertEqual(self.tm.flush(), 0)

    def test_checked_copy_rechecks_the_open_file_and_path_after_waiting(self):
        for rsync in (False, True):
            for change in ("edit", "replace", "unchanged"):
                if change == "replace" and os.name == "nt":
                    continue  # Windows can deny replacement of an open file
                with self.subTest(rsync=rsync, change=change):
                    self.which.return_value = "rsync" if rsync else None
                    self.source.write_bytes(b"selected")
                    before = self.source.stat()
                    self.sent.clear()
                    self.launch.reset_mock()
                    stages = iter(["probe", "mkdir", "send"] if rsync else ["send"])
                    read = self.reg.pin_snapshot

                    def after_writer():
                        if next(stages, None) == "send":
                            self.peer.update_device(self.did, name="Renamed")
                            if change == "edit":
                                self.source.write_bytes(b"revised!")
                                os.utime(self.source, (100, 100))
                            elif change == "replace":
                                replacement = self.source.with_suffix(".new")
                                replacement.write_bytes(b"revised!")
                                replacement.replace(self.source)
                        return read()

                    with mock.patch.object(self.reg, "pin_snapshot", after_writer):
                        result = self.copy()
                    self.assertEqual(os.path.samestat(before, self.source.stat()), change != "replace")
                    if change == "unchanged":
                        self.assertEqual(result["message"], "Sent to ~/Downloads/sample.bin")
                        self.assertEqual([data for _, data in self.sent], [b"selected"])
                    else:
                        self.assertEqual(self.sent, [])
                        self.launch.assert_not_called()
                        self.assertIn("file changed", result["error"])
                    self.assertEqual(self.tm.flush(), 0)
                    self.sink.assert_not_called()

    def test_checked_copy_missing_key_stays_local(self):
        self.fd.known_hosts(self.did).unlink()
        for diagnostics in (True, False):
            for rsync in (False, True):
                with self.subTest(diagnostics=diagnostics, rsync=rsync):
                    self.sink.reset_mock()
                    self.tm._seen_errors.clear()
                    self.tm.update_settings({"diagnostics": diagnostics})
                    self.which.return_value = "rsync" if rsync else None
                    result = self.copy()
                    self.launch.assert_not_called()
                    self.commands.assert_not_called()
                    self.assertEqual(self.tm.flush(), 0)
                    self.sink.assert_not_called()
                    self.assertIn("choose the file again", result["error"])

    def test_checked_copy_sends_only_the_selected_file_and_releases_snapshots(self):
        for rsync in (False, True):
            with self.subTest(rsync=rsync):
                self.which.return_value = "rsync" if rsync else None
                self.sent.clear()
                self.assertEqual(self.copy()["message"], "Sent to ~/Downloads/sample.bin")
                self.assertEqual(self.sent, [(self.fd.known_hosts(self.did).read_bytes(), b"selected")])
                argv = self.launch.call_args.args[0]
                if rsync:
                    argv = shlex.split(argv[argv.index("-e") + 1])
                self.assertEqual(next(a for a in argv if a.startswith("ControlPath=")), "ControlPath=none")


class LargeTransfer(unittest.TestCase):
    def test_copy_waits_through_connect_timeouts_then_sends_once(self):
        self.check_copy_recovery("ssh: connect to host 192.0.2.1 port 22: Connection timed out",
                                 [0, 5, 15, 40, 70, 100, 101])

    def test_windows_connection_errors_wait_quietly_and_resume_on_reconnect(self):
        for reason in _WINDOWS_CONNECT_ERRORS:
            with self.subTest(reason):
                self.check_copy_recovery(reason, [0, 1])

    def test_windows_reconnect_checks_handle_change_time_even_when_path_reports_creation(self):
        for edit in (False, True):
            with self.subTest(edit=edit), tempfile.TemporaryDirectory() as tmp:
                source = Path(tmp) / "sample.bin"
                source.write_bytes(b"payload")
                info = source.stat()
                # CPython 3.12 on Windows can expose creation time as ctime by
                # name but the actual change time by handle, even before a retry.
                created = info.st_mtime_ns - 100
                fields = dict(st_dev=info.st_dev, st_ino=info.st_ino, st_size=info.st_size,
                              st_mode=info.st_mode, st_mtime_ns=info.st_mtime_ns,
                              st_file_attributes=0, st_birthtime_ns=created)
                named = SimpleNamespace(**fields, st_ctime_ns=created)
                changed = info.st_mtime_ns
                path_stat, fstat = Path.stat, os.fstat

                def by_name(path, *args, **kwargs):
                    return named if path == source else path_stat(path, *args, **kwargs)

                def by_handle(fd):
                    actual = fstat(fd)
                    if os.path.samestat(actual, info):
                        return SimpleNamespace(**fields, st_ctime_ns=changed)
                    return actual

                def reconnect(seconds):
                    nonlocal changed
                    if edit:
                        source.write_bytes(b"changed")
                        os.utime(source, ns=(info.st_atime_ns, info.st_mtime_ns))
                        changed += 100

                streams = []

                def launch(argv, **kw):
                    if not streams:
                        proc = FakeStreamProc(argv, returncode=255, fail_on_write=True, stderr=kw["stderr"],
                                              stderr_text=_BANNER_REFUSED)
                    else:
                        proc = FakeStreamProc(argv)
                    streams.append(proc)
                    return proc

                with mock.patch.dict(os.environ, {"FRAME_CONTROL_APP": "1"}), \
                        mock.patch.multiple(server, LINK=None, FRAME="sample-a"), \
                        mock.patch.object(server, "ensure_master"), \
                        mock.patch.object(server.frame_host, "WINDOWS", True), \
                        mock.patch.object(Path, "stat", by_name), mock.patch.object(os, "fstat", by_handle), \
                        mock.patch.object(server._CancelHandle, "wait", side_effect=reconnect) as wait, \
                        mock.patch.object(server.subprocess, "Popen", side_effect=launch) as send, \
                        mock.patch.object(server, "ssh", return_value="sample.bin\n") as commands:
                    file = {"path": str(source), "size": info.st_size, "modified": info.st_mtime_ns // 1_000_000}
                    selection, = server.transfer_local({"action": "prepare", "files": [file]})["selections"]
                    request = {"action": "copy-local", "path": str(source), "selection": selection}
                    result = _wait_job(server.transfer_local(request)["job"])
                if edit:
                    self.assertIn("changed", result["error"])
                    send.assert_called_once()
                    commands.assert_not_called()
                else:
                    self.assertIsNone(result["error"])
                    self.assertEqual(send.call_count, 2)
                    self.assertEqual(streams[1].received, b"payload")
                    commands.assert_called_once()
                wait.assert_called_once()

    def assert_pinned_rsync(self, argv, kwargs, source):
        self.assertEqual(argv[0], "rsync")
        fd, = kwargs["pass_fds"]
        self.assertEqual(Path(argv[-2]), Path(f"/dev/fd/{fd}"))
        self.assertTrue(os.path.samestat(os.fstat(fd), source.stat()))

    def test_desktop_copy_streams_selected_bytes_if_descriptor_path_identifies_another_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "sample.bin"
            source.write_bytes(b"selected")
            other = Path(tmp) / "other.bin"
            other.write_bytes(b"unrelated")
            descriptor = mock.Mock(return_value=other.stat())
            proc = FakeStreamProc([])
            with _descriptor_paths(descriptor), mock.patch.dict(os.environ, {"FRAME_CONTROL_APP": "1"}), \
                    mock.patch.multiple(server, LINK=None, FRAME="sample-a", SSH=["ssh"]), \
                    mock.patch.object(server.frame_host, "WINDOWS", False), \
                    mock.patch.object(server.shutil, "which", return_value="rsync"), \
                    mock.patch.object(server, "_rsync_supports_progress2", return_value=True), \
                    mock.patch.object(server, "ssh", side_effect=lambda cmd, **kw:
                                      "yes" if "command -v rsync" in cmd else "sample.bin\n") as commands, \
                    mock.patch.object(server.subprocess, "Popen", return_value=proc) as send:
                job = server.transfer_local({"action": "copy-local", "path": str(source)})["job"]
                result = _wait_job(job)
            self.assertIsNone(result["error"])
            descriptor.assert_called_once()
            send.assert_called_once()
            self.assertEqual(send.call_args.args[0][0], "ssh")
            self.assertNotIn("pass_fds", send.call_args.kwargs)
            self.assertEqual(proc.received, b"selected")
            self.assertEqual(sum("before_send" in c.kwargs for c in commands.call_args_list), 1)

    def test_rsync_identification_close_waits_quietly_then_saves_once(self):
        self.check_copy_recovery(_IDENTIFICATION_CLOSED, [0, 1], rsync=True)

    def check_copy_recovery(self, reason, expected_attempts, rsync=False):
        waits, attempts = [], []
        link = mock.Mock(gen=3)
        link.routed_device = {"addresses": [{"host": "192.0.2.1"}]}
        link.snapshot.return_value = {"phase": "failed"}

        def wait(seconds):
            waits.append(seconds)
            if len(waits) == 16:
                link.snapshot.return_value = {"phase": "failed", "retry_at": 123, "error": {"stage": "find"}}
            if len(waits) in (40, expected_attempts[-1]):
                link.snapshot.return_value = {"phase": "connected", "status_id": str(len(waits))}

        def launch(argv, **kw):
            attempts.append(len(waits))
            if rsync:
                self.assert_pinned_rsync(argv, kw, source)
                failed = len(attempts) < len(expected_attempts)
                trailer = "\nrsync: connection unexpectedly closed (0 bytes received so far) [sender]\n"
                return FakeRsyncProc(argv, [], returncode=255 if failed else 0, stderr=kw["stderr"],
                                     stderr_text=reason + trailer if failed else "")
            if len(attempts) < len(expected_attempts):
                return FakeStreamProc(argv, returncode=255, fail_on_write=True, stderr=kw["stderr"],
                                      stderr_text=reason + "\r\n")
            return FakeStreamProc(argv)

        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"FRAME_CONTROL_APP": "1"}), \
                _descriptor_paths(), mock.patch.object(server.frame_host, "WINDOWS", not rsync), \
                mock.patch.object(server.shutil, "which", return_value="rsync"), \
                mock.patch.object(server, "_rsync_supports_progress2", return_value=True), \
                mock.patch.multiple(server, LINK=link, FRAME="sample-a"), \
                mock.patch.object(server.subprocess, "Popen", side_effect=launch), \
                mock.patch.object(server, "ssh", side_effect=lambda cmd, **kw:
                                  "yes" if "command -v rsync" in cmd else "sample.bin\n") as commands, \
                mock.patch.object(server._CancelHandle, "wait", side_effect=wait), \
                mock.patch.object(server.frame_telemetry, "diagnostic") as diagnostic:
            source = Path(tmp) / "sample.bin"
            source.write_bytes(b"payload")
            job = server.transfer_local({"action": "copy-local", "path": str(source)})["job"]
            result = _wait_job(job)
        self.assertIsNone(result["error"])
        self.assertEqual(result["message"], "Sent to ~/Downloads/sample.bin")
        self.assertEqual(attempts, expected_attempts)
        self.assertEqual(sum("before_send" in c.kwargs for c in commands.call_args_list), 1)
        diagnostic.assert_not_called()

    def test_desktop_copy_does_not_replay_a_started_session(self):
        for rsync in (False, True):
            def launch(argv, **kw):
                if rsync:
                    self.assert_pinned_rsync(argv, kw, source)
                    # Actual progress rules out a pre-command failure, regardless of stderr.
                    return FakeRsyncProc(argv, [b"\r  4  50%\r"], returncode=255, stderr=kw["stderr"],
                                         stderr_text=_IDENTIFICATION_CLOSED)
                return FakeStreamProc(argv, returncode=255, stderr=kw["stderr"],
                                      stderr_text="client_loop: send disconnect: Connection reset")

            with self.subTest(rsync=rsync), tempfile.TemporaryDirectory() as tmp, \
                    mock.patch.dict(os.environ, {"FRAME_CONTROL_APP": "1"}), \
                    mock.patch.multiple(server, LINK=None, FRAME="sample-a"), \
                    _descriptor_paths(), mock.patch.object(server.frame_host, "WINDOWS", not rsync), \
                    mock.patch.object(server.shutil, "which", return_value="rsync"), \
                    mock.patch.object(server, "_rsync_supports_progress2", return_value=True), \
                    mock.patch.object(server, "ssh", return_value="yes") as commands, \
                    mock.patch.object(server._CancelHandle, "wait", side_effect=AssertionError("unexpected retry")), \
                    mock.patch.object(server.subprocess, "Popen", side_effect=launch) as send, \
                    mock.patch.object(server.frame_telemetry, "diagnostic") as diagnostic:
                source = Path(tmp) / "sample.bin"
                source.write_bytes(b"original")
                job = server.transfer_local({"action": "copy-local", "path": str(source)})["job"]
                self.assertIn("connection to the Frame dropped", _wait_job(job)["error"])
                send.assert_called_once()
                self.assertFalse(any("before_send" in c.kwargs for c in commands.call_args_list))
                diagnostic.assert_called_once()

    def test_handshake_failure_during_rsync_probe_waits_before_sending(self):
        for reason in _HANDSHAKE_ERRORS:
            failure = server.openssh_failure("ssh", subprocess.CompletedProcess([], 255, "", reason))
            with self.subTest(reason), tempfile.TemporaryDirectory() as tmp, \
                    mock.patch.dict(os.environ, {"FRAME_CONTROL_APP": "1"}), \
                    mock.patch.multiple(server, LINK=None, FRAME="sample-a"), \
                    mock.patch.object(server.frame_host, "WINDOWS", False), \
                    mock.patch.object(server.shutil, "which", return_value="rsync"), \
                    mock.patch.object(server, "_rsync_supports_progress2", return_value=True), \
                    mock.patch.object(server, "ssh", side_effect=[failure, "", "sample.bin\n"]) as ssh, \
                    mock.patch.object(server._CancelHandle, "wait") as wait, \
                    mock.patch.object(server.subprocess, "Popen", side_effect=lambda argv, **kw: FakeStreamProc(argv)) as send, \
                    mock.patch.object(server.frame_telemetry, "diagnostic") as diagnostic:
                source = Path(tmp) / "sample.bin"
                source.write_bytes(b"payload")
                job = server.transfer_local({"action": "copy-local", "path": str(source)})["job"]
                self.assertIsNone(_wait_job(job)["error"])
                wait.assert_called_once()
                self.assertEqual(sum("command -v rsync" in c.args[0] for c in ssh.call_args_list), 2)
                send.assert_called_once()
                self.assertEqual(sum("size mismatch" in c.args[0] for c in ssh.call_args_list), 1)
                diagnostic.assert_not_called()

    def test_copy_can_be_cancelled_while_out_of_reach(self):
        failure = server.frame_host.link_failure(server.Failure(
            "ssh: connect to host 192.0.2.1 port 22: Connection timed out"))
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"FRAME_CONTROL_APP": "1"}), \
                mock.patch.object(server, "LINK", None), \
                mock.patch.object(server, "push_file", side_effect=failure) as push, \
                mock.patch.object(server.frame_telemetry, "diagnostic") as diagnostic:
            source = Path(tmp) / "sample.bin"
            source.write_bytes(b"payload")
            job = server.transfer_local({"action": "copy-local", "path": str(source)})["job"]
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                state = server.job_status("id=" + job)
                if state.get("stage") or state["done"]:
                    break
                time.sleep(0.01)
            self.assertFalse(state["done"])
            self.assertIn("out of reach", state["stage"])
            recovered = server.server_ssh.active_transfers()["jobs"]
            self.assertIn({"job": job, "label": state["label"], "cancellable": True}, recovered)
            server.cancel_job({"job": job})
            self.assertTrue(_wait_job(job)["cancelled"])
            self.assertNotIn(job, [j["job"] for j in server.server_ssh.active_transfers()["jobs"]])
            push.assert_called_once()
            diagnostic.assert_not_called()

    def test_changed_source_during_remote_probe_never_reaches_either_transport(self):
        for remote, stage in (("", "probe"), ("yes", "probe"), ("yes", "mkdir")):
            with self.subTest(rsync=remote, stage=stage), tempfile.TemporaryDirectory() as tmp:
                source = Path(tmp) / "source.bin"
                source.write_bytes(b"original")
                other = source.with_name("other.bin")
                other.write_bytes(b"replaced")
                probes = []

                def ssh(cmd, **kw):
                    if "command -v rsync" in cmd:
                        probes.append(cmd)
                        if len(probes) == 1:
                            raise server.frame_host.link_failure(server.Failure(
                                "ssh: connect to host 192.0.2.1 port 22: Connection timed out"))
                        if stage == "probe":
                            other.replace(source)
                        return remote
                    if stage == "mkdir" and cmd.startswith("mkdir"):
                        source.write_bytes(b"modified")
                        os.utime(source, (100, 100))
                    return "source.bin\n"

                def launch(argv, **kw):
                    if argv[0] == "rsync":
                        return FakeRsyncProc(argv, [], stderr=kw["stderr"])
                    return FakeStreamProc(argv)

                with mock.patch.dict(os.environ, {"FRAME_CONTROL_APP": "1"}), \
                        mock.patch.multiple(server, LINK=None, FRAME="sample-a"), \
                        mock.patch.object(server.frame_host, "WINDOWS", False), \
                        mock.patch.object(server.shutil, "which", return_value="/usr/bin/rsync"), \
                        mock.patch.object(server, "_rsync_supports_progress2", return_value=True), \
                        mock.patch.object(server._CancelHandle, "wait"), \
                        mock.patch.object(server, "ssh", side_effect=ssh) as commands, \
                        mock.patch.object(server.subprocess, "Popen", side_effect=launch) as send:
                    job = server.transfer_local({"action": "copy-local", "path": str(source)})["job"]
                    result = _wait_job(job)
                    self.assertEqual(len(probes), 2)
                    send.assert_not_called()
                    self.assertIn("changed", result["error"])
                    self.assertFalse(any("size mismatch" in c.args[0] for c in commands.call_args_list))

    def test_dot_prefixed_title_can_be_inspected_but_never_copied_to_downloads(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"FRAME_CONTROL_APP": "1"}), \
                mock.patch.object(server, "LINK", None), mock.patch.object(server, "push_file") as send:
            path = Path(tmp) / ".NET Demo.zip"
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("start.sh", "#!/bin/sh\necho demo\n")
            info = path.stat()
            file = {"path": str(path), "size": info.st_size, "modified": info.st_mtime_ns // 1_000_000}
            selection, = server.transfer_local({"action": "prepare", "files": [file]})["selections"]
            self.assertIsInstance(selection, str)
            inspect = {"action": "inspect", "path": str(path), "selection": selection}
            staged = server.titles(inspect)
            try:
                self.assertEqual(staged["plan"]["source"], path.name)
            finally:
                server.titles({"action": "discard", "token": staged["token"]})
            with self.assertRaisesRegex(server.Failure, "visible name"):
                server.transfer_local(dict(inspect, action="copy-local"))
            replacement = path.with_name("replacement.zip")
            replacement.write_bytes(path.read_bytes())
            replacement.replace(path)
            with self.assertRaisesRegex(server.Failure, "changed"):
                server.titles(inspect)
            send.assert_not_called()

    def test_mixed_drop_keeps_valid_selections_around_a_hidden_file(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"FRAME_CONTROL_APP": "1"}), \
                mock.patch.object(server, "LINK", None), mock.patch.object(server, "ensure_master"), \
                mock.patch.object(server, "push_file", return_value="Sent") as send:
            paths = [Path(tmp) / name for name in ("video.bin", "._video.bin", "readme.txt")]
            for path in paths:
                path.write_bytes(b"original")
            files = [{"path": str(p), "size": 8, "modified": p.stat().st_mtime_ns // 1_000_000} for p in paths]
            batch = server.transfer_local({"action": "prepare", "files": files})
            first, hidden, last = batch["selections"]
            self.assertIn("visible name", hidden["error"])
            for path, selection in ((paths[0], first), (paths[2], last)):
                job = server.transfer_local({"action": "copy-local", "path": str(path), "selection": selection})["job"]
                self.assertIsNone(_wait_job(job)["error"])
            self.assertEqual([c.args[0].source for c in send.call_args_list], [paths[0], paths[2]])

    def test_queued_file_replacement_requires_reselection(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"FRAME_CONTROL_APP": "1"}), \
                mock.patch.object(server, "push_file") as send:
            paths = [Path(tmp) / name for name in ("first.bin", "second.bin")]
            for path in paths:
                path.write_bytes(b"original")
            files = [{"path": str(p), "size": 8, "modified": p.stat().st_mtime_ns // 1_000_000} for p in paths]
            for change in ({"size": 7}, {"modified": 0}):
                batch = server.transfer_local({"action": "prepare", "files": [dict(files[1], **change)]})
                self.assertIn("changed", batch["selections"][0]["error"])
            batch = server.transfer_local({"action": "prepare", "files": files})
            paths[0].replace(paths[1])  # same length and potentially the same timestamps
            with self.assertRaisesRegex(server.Failure, "changed"):
                server.transfer_local({"action": "copy-local", "path": str(paths[1]),
                                       "selection": batch["selections"][1]})
            send.assert_not_called()

    def check_name_lookup(self, route):
        fl = server.frame_link
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"FRAME_CONTROL_APP": "1", "FRAME_CONTROL_SSH_DIR": tmp}), \
                mock.patch.object(server.frame_host, "make_private"), \
                mock.patch.object(fl.frame_network, "current_network", return_value={"gateway": "192.0.2.1"}), \
                mock.patch.object(fl, "probe_address", return_value={"state": "unresolved", "detail": "offline"}), \
                mock.patch.object(fl, "ssh_g", return_value=("sample-a.local" if route == "ssh" else "sample-a",
                                                             22, None, False)):
            reg = fl.frame_devices.Registry(Path(tmp) / "devices.json")
            if route == "saved":
                device = reg.add_device("sample-a", hosts=["sample-a.local"])
                fl.frame_devices.pin_key(device["id"], "ssh-ed25519", "QUFBQQ==")
            link = fl.Link(reg, env_alias=None, mux_base=[], control=None, apply=lambda *args: None,
                           explain=server.unreachable)
            link.bare = lambda alias: fl.Link.bare("sample-a")
            link.connect(["start"])
            self.assertEqual(link.snapshot()["error"]["stage"], "find")
            self.assertTrue(link.snapshot()["retry_at"])  # even for an unconfigured default
            host = "sample-a" if route == "empty" else "sample-a.local"
            failure = server.openssh_failure("ssh", subprocess.CompletedProcess(
                ["ssh"], 255, "", f"ssh: Could not resolve hostname {host}: No such host is known."))
            source = Path(tmp) / "sample.bin"
            source.write_bytes(b"payload")

            def reconnect(seconds):
                link.publish(phase="connected", status_id="new")

            def check_copy():
                job = server.transfer_local({"action": "copy-local", "path": str(source)})["job"]
                result = _wait_job(job)
                if route == "empty":
                    self.assertIn("Set Up Connection", result["error"])
                    send.assert_called_once()
                    device = reg.add_device("sample-b", hosts=["192.0.2.2"])
                    switched = fl.devices_action(link, {"action": "use", "id": device["id"]}, None,
                                                 busy=lambda: server._work[0])
                    self.assertEqual(switched["active"], device["id"])
                else:
                    self.assertEqual(result["message"], "sent", result)
                    self.assertEqual(send.call_count, 2)
                    diagnostic.assert_not_called()

            def attempt(device):
                self.assertIsNone(link.snapshot()["retry_at"])
                check_copy()  # SSH resolution failed while Link.connect was probing again
                return True

            with mock.patch.object(server, "LINK", link), mock.patch.object(server, "ensure_master"), \
                    mock.patch.object(server._CancelHandle, "wait", side_effect=reconnect), \
                    mock.patch.object(server, "push_file", side_effect=[failure, "sent"]) as send, \
                    mock.patch.object(server.frame_telemetry, "diagnostic") as diagnostic:
                if route == "saved":
                    with mock.patch.object(link, "attempt", attempt):
                        link.connect(["retry"])
                else:
                    check_copy()

    def test_saved_name_waits_during_another_probe(self):
        self.check_name_lookup("saved")

    def test_configured_ssh_name_waits_after_failed_probe(self):
        self.check_name_lookup("ssh")

    def test_implicit_default_does_not_hold_the_headset_switch(self):
        self.check_name_lookup("empty")

    def test_saved_headset_retry_requires_the_key_from_selection(self):
        fl = server.frame_link
        fd = fl.frame_devices
        for reason in ("ssh: connect to host 192.0.2.1 port 22: Connection timed out",
                       "client_loop: send disconnect: Connection reset"):
            for original in (None, "QUFBQQ=="):
                with self.subTest(reason=reason, original=original), tempfile.TemporaryDirectory() as tmp, \
                        mock.patch.dict(os.environ, {"FRAME_CONTROL_APP": "1", "FRAME_CONTROL_SSH_DIR": tmp}), \
                        mock.patch.object(server.frame_host, "make_private"):
                    reg = fd.Registry(Path(tmp) / "devices.json")
                    device = reg.add_device("sample-a", hosts=["192.0.2.1"])
                    if original:
                        fd.pin_key(device["id"], "ssh-ed25519", original)
                    link = fl.Link(reg, env_alias=None, mux_base=[], control=None, apply=lambda *a: None,
                                   explain=server.unreachable)
                    link.routed_device = device
                    source = Path(tmp) / "sample.bin"
                    source.write_bytes(b"selected")
                    streams = []

                    def launch(argv, **kwargs):
                        if not streams:
                            fd.pin_key(device["id"], "ssh-ed25519", "QkJCQg==")
                            proc = FakeStreamProc(argv, returncode=255, fail_on_write=True,
                                                  stderr=kwargs["stderr"], stderr_text=reason)
                        else:
                            proc = FakeStreamProc(argv)
                        streams.append(proc)
                        return proc

                    def reconnect(seconds):
                        link.publish(phase="connected", status_id="new")

                    route = ["ssh", *link.first_route(device)]
                    with mock.patch.multiple(server, LINK=link, FRAME="sample-a", SSH=route), \
                            mock.patch.object(server, "frame_host", mock.Mock(wraps=server.frame_host, WINDOWS=True)), \
                            mock.patch.object(server, "ensure_master"), \
                            mock.patch.object(server._CancelHandle, "wait", side_effect=reconnect), \
                            mock.patch.object(server.subprocess, "Popen", side_effect=launch), \
                            mock.patch.object(server, "ssh", return_value="sample.bin\n") as commands:
                        job = server.transfer_local({"action": "copy-local", "path": str(source)})["job"]
                        result = _wait_job(job)
                    # No managed stream can start without a verified selection.
                    self.assertEqual(len(streams), int(bool(original)))
                    self.assertFalse(any(proc.received for proc in streams))
                    commands.assert_not_called()
                    self.assertIn("key", result["error"] or "", result)
                    self.assertIn("choose the file again", result["error"] or "", result)
                    self.assertEqual(server._work[0], 0)

    def test_queued_download_does_not_adopt_a_key_learned_after_selection(self):
        fd = server.frame_link.frame_devices
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"FRAME_CONTROL_APP": "1", "FRAME_CONTROL_SSH_DIR": tmp}), \
                mock.patch.object(server.frame_host, "make_private"), \
                mock.patch.object(server, "LINK", mock.Mock(gen=1, routed_device={"id": "sample-a"})), \
                mock.patch.object(server, "ensure_master"), mock.patch.object(server, "push_file") as send:
            source = Path(tmp) / "sample.bin"
            source.write_bytes(b"selected")
            file = {"path": str(source), "size": 8, "modified": source.stat().st_mtime_ns // 1_000_000}
            selection, = server.transfer_local({"action": "prepare", "files": [file]})["selections"]
            fd.pin_key("sample-a", "ssh-ed25519", "QUFBQQ==")
            with self.assertRaisesRegex(server.Failure, "choose the file again"):
                server.transfer_local({"action": "copy-local", "path": str(source), "selection": selection})
            send.assert_not_called()

    def test_waiting_copy_can_use_only_a_new_address_for_the_same_pinned_headset(self):
        fl = server.frame_link
        fd = fl.frame_devices
        old, new = "192.0.2.11", "192.0.2.12"
        for case in ("added", "unpinned", "key changed", "late key change", "login changed",
                     "switched", "install", "other headset", "wrong headset"):
            with self.subTest(case), tempfile.TemporaryDirectory() as tmp, \
                    mock.patch.dict(os.environ, {"FRAME_CONTROL_APP": "1", "FRAME_CONTROL_SSH_DIR": tmp}), \
                    mock.patch.object(fd, "_keygen", return_value=None), \
                    mock.patch.object(server.frame_host, "make_private"), \
                    mock.patch.object(fl.frame_network, "current_network", return_value={"gateway": "192.0.2.1"}), \
                    mock.patch.object(fl, "ssh_g", return_value=("sample-a", 22, None, False)), \
                    mock.patch.object(fl, "probe_address", return_value={"state": "timeout", "detail": "offline"}):
                reg = fd.Registry(Path(tmp) / "devices.json")
                did = reg.add_device("sample-a", hosts=[old])["id"]
                other = reg.add_device("sample-b", hosts=["192.0.2.21"])["id"]
                if case != "unpinned":
                    fd.pin_key(did, "ssh-ed25519", "QUFBQQ==")
                link = fl.Link(reg, env_alias=None, mux_base=[], control=None, apply=lambda *a: None,
                               explain=server.unreachable)
                link.work_lock, link.work = server._work_lock, lambda: server._work[0]
                link.connect(["start"])
                source = Path(tmp) / "sample.bin"
                source.write_bytes(b"original")
                failure = server.frame_host.link_failure(server.Failure(
                    f"ssh: connect to host {old} port 22: Connection timed out"))
                waits = []

                def ensure():
                    if case == "late key change" and waits:
                        fd.pin_key(did, "ssh-ed25519", "QkJCQg==")

                def wait(seconds):
                    waits.append(seconds)
                    if len(waits) == 1:
                        with self.assertRaises(server.Failure):
                            server.devices_post({"action": "use", "id": other})
                        server.devices_post({"action": "address-add", "host": new,
                                             "id": other if case == "other headset" else did})
                        if case == "key changed":
                            fd.pin_key(did, "ssh-ed25519", "QkJCQg==")
                        if case == "login changed":
                            reg.update_device(did, port=2222)
                        if case == "switched":
                            reg.set_active(other)  # another server changed the registry
                    if len(waits) > 2:
                        raise AssertionError("copy still waiting on the old address")
                    with mock.patch.object(link, "attempt", side_effect=lambda device:
                                           any(a["host"] == new for a in device["addresses"])):
                        link.connect(["retry"])
                    if case == "wrong headset" and len(waits) == 2:
                        link.publish(phase="failed", error={"stage": "identity", "hostkey": {"state": "changed"},
                                                           "message": "Check the headset's key on the Devices tab."})
                    if case == "other headset":
                        self.assertEqual(link.snapshot()["phase"], "failed")
                        link.publish(phase="connected", status_id="old address came back")

                with mock.patch.multiple(server, LINK=link, FRAME="sample-a", PRIVATE=False), \
                        mock.patch.object(server, "ensure_master", side_effect=ensure), \
                        mock.patch.object(server._CancelHandle, "wait", side_effect=wait), \
                        mock.patch.object(server, "push_file", side_effect=[failure, "sent"]) as send, \
                        mock.patch.object(server, "_work", [int(case == "install")]):
                    job = server.transfer_local({"action": "copy-local", "path": str(source)})["job"]
                    done = _wait_job(job)
                    if case in ("added", "other headset"):
                        self.assertEqual(done.get("message"), "sent", done)
                        self.assertEqual(send.call_count, 2)
                    else:
                        self.assertIn("choose the file again", done["error"] or "", done)
                        send.assert_called_once()
                    expected = [old, new] if case in ("added", "late key change", "wrong headset") else [old]
                    self.assertEqual([a["host"] for a in link.routed_device["addresses"]], expected)
                    self.assertEqual(server._work[0], int(case == "install"))

    def test_copy_rechecks_file_and_headset_before_retry(self):
        for change in ("file", "headset"):
            link = mock.Mock(gen=1)
            link.snapshot.return_value = {"phase": "failed"}
            failure = server.frame_host.link_failure(server.Failure(
                "ssh: connect to host 192.0.2.1 port 22: Connection timed out"))

            def change_target(seconds):
                if change == "file":
                    source.write_bytes(b"changed payload")
                else:
                    link.gen = 2
                link.snapshot.return_value = {"phase": "connected", "status_id": "new"}

            with self.subTest(change), tempfile.TemporaryDirectory() as tmp, \
                    mock.patch.dict(os.environ, {"FRAME_CONTROL_APP": "1"}), \
                    mock.patch.object(server, "LINK", link), \
                    mock.patch.object(server._CancelHandle, "wait", side_effect=change_target), \
                    mock.patch.object(server, "push_file", side_effect=failure) as push:
                source = Path(tmp) / "sample.bin"
                source.write_bytes(b"payload")
                job = server.transfer_local({"action": "copy-local", "path": str(source)})["job"]
                self.assertIn(change + " changed", _wait_job(job)["error"])
                push.assert_called_once()

    def test_copy_reports_real_errors_and_never_replays_publication(self):
        cases = [
            ("remote", "No space left on device", "No space left on device"),
            ("remote", "Permission denied", "Permission denied"),
            ("auth", "user@sample-a: Permission denied (publickey).", "didn't accept"),
            ("auth", "Host key verification failed.", "identity has changed"),
            ("session", "Connection closed by 192.0.2.1 port 22", "connection to the Frame dropped"),
            ("session", "Connection to 192.0.2.1 closed by remote host.", "connection to the Frame dropped"),
            ("saving", "ssh: connect to host 192.0.2.1 port 22: Connection timed out", "isn't answering"),
            ("saving", "ssh: Could not resolve hostname sample-a.local: No such host is known.", "Can't find"),
        ]
        for reason in _WINDOWS_CONNECT_ERRORS:
            expected = "connection to the Frame dropped" if reason.startswith("kex_exchange") else reason
            cases.extend([("remote", reason, expected), ("output", reason, expected), ("saving", reason, expected)])
        for stage, reason, expected in cases:
            def fail(path, *, report, cancel):
                if stage == "saving":
                    cancel.begin_publication()
                if stage == "remote":
                    raise server.Failure(reason)
                if stage == "output":
                    raise server.openssh_failure("ssh", subprocess.CompletedProcess([], 255, "remote output", reason))
                raise server.frame_host.link_failure(server.Failure(reason))

            with self.subTest(stage=stage, reason=reason), tempfile.TemporaryDirectory() as tmp, \
                    mock.patch.dict(os.environ, {"FRAME_CONTROL_APP": "1"}), \
                    mock.patch.object(server, "LINK", None), \
                    mock.patch.object(server, "push_file", side_effect=fail) as push, \
                    mock.patch.object(server._CancelHandle, "wait", side_effect=AssertionError("unexpected retry")), \
                    mock.patch.object(server.frame_telemetry, "diagnostic") as diagnostic:
                source = Path(tmp) / "sample.bin"
                source.write_bytes(b"payload")
                job = server.transfer_local({"action": "copy-local", "path": str(source)})["job"]
                result = _wait_job(job)
                self.assertIn(expected, result["error"])
                push.assert_called_once()
                diagnostic.assert_called_once()

    def test_desktop_http_copy_runs_as_async_job_and_stays_on_selected_headset(self):
        with tempfile.TemporaryDirectory() as tmp, server.LoopbackServer(("127.0.0.1", 0), server.Handler) as httpd:
            source = Path(tmp) / "usb-file.bin"
            source.write_bytes(b"a small stand-in for a large file")
            worker = threading.Thread(target=httpd.serve_forever, daemon=True)
            worker.start()
            link = mock.Mock()
            link.active_device.return_value = {"id": "frame-a"}
            body = json.dumps({"action": "copy-local", "path": str(source)})

            def request(method, path, payload=None, device=None):
                conn = http.client.HTTPConnection("127.0.0.1", httpd.server_port, timeout=5)
                try:
                    headers = {"X-Frame-UI": server.UI_KEY}
                    if device is not None:
                        headers["X-Frame-Device"] = device
                    if payload is not None:
                        headers["Content-Type"] = "application/json"
                    conn.request(method, path, payload, headers)
                    response = conn.getresponse()
                    return response.status, json.loads(response.read())
                finally:
                    conn.close()

            def fake_push(path, dest="Downloads/", *, report=None, cancel=None):
                report("Copying usb-file.bin", 50.0, bytes_sent=16, bytes_total=33)
                return f"Sent to ~/{dest}{path.source.name}"

            try:
                with mock.patch.dict(os.environ, {"FRAME_CONTROL_APP": "1"}), \
                     mock.patch.object(server, "LINK", link), \
                     mock.patch.object(server, "ensure_master"), \
                     mock.patch.object(server, "push_file", side_effect=fake_push) as push:
                    self.assertEqual(request("POST", "/api/transfer", body, device="frame-b")[0], 409)
                    push.assert_not_called()

                    selected_file = {"path": str(source), "size": source.stat().st_size,
                                     "modified": source.stat().st_mtime_ns // 1_000_000}
                    prepare = json.dumps({"action": "prepare", "files": [selected_file, None]})
                    status, batch = request("POST", "/api/transfer", prepare, device="frame-a")
                    self.assertEqual(status, 200, batch)
                    selection, skipped = batch["selections"]
                    self.assertIsNone(skipped)
                    body = json.dumps({"action": "copy-local", "path": str(source), "selection": selection})
                    status, started = request("POST", "/api/transfer", body, device="frame-a")
                    self.assertEqual(status, 200, started)
                    self.assertIn("job", started)
                    self.assertTrue(started.get("cancellable"))

                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline:
                        jstatus, snap = request("GET", f"/api/job?id={started['job']}")
                        self.assertEqual(jstatus, 200)
                        if snap["done"]:
                            break
                        time.sleep(0.02)
                    self.assertTrue(snap["done"])
                    self.assertIsNone(snap["error"])
                    self.assertEqual(snap["message"], "Sent to ~/Downloads/usb-file.bin")
                    push.assert_called_once()
                    self.assertEqual(push.call_args.args, (server.server_ssh.Download(source, selected=selection),))

                    push.side_effect = server.frame_host.link_failure(server.Failure(
                        "ssh: connect to host 192.0.2.1 port 22: Connection timed out"))
                    link.snapshot.return_value = {"phase": "failed"}
                    status, waiting = request("POST", "/api/transfer", body, device="frame-a")
                    self.assertEqual(status, 200, waiting)
                    status, active = request("GET", "/api/job/transfers")
                    self.assertEqual(status, 200, active)
                    self.assertEqual(active["jobs"], [{"job": waiting["job"], "label": "Copy usb-file.bin to ~/Downloads",
                                                      "cancellable": True}])
                    cancel = json.dumps({"job": active["jobs"][0]["job"]})
                    self.assertEqual(request("POST", "/api/job/cancel", cancel)[0], 200)
                    self.assertTrue(_wait_job(waiting["job"])["cancelled"])
                    self.assertEqual(request("GET", "/api/job/transfers"), (200, {"jobs": []}))
            finally:
                httpd.shutdown()
                worker.join(timeout=5)

    def test_27_gib_local_file_reaches_direct_copy_job(self):
        source = Path(os.path.abspath("large-file.bin"))
        size = 27 * 1024 ** 3
        info = SimpleNamespace(st_mode=stat.S_IFREG | 0o644, st_size=size, st_dev=1, st_ino=2, st_mtime_ns=3, st_ctime_ns=4)
        with mock.patch.dict(os.environ, {"FRAME_CONTROL_APP": "1"}), \
             mock.patch.object(Path, "stat", return_value=info), \
             mock.patch.object(server, "ensure_master"), \
             mock.patch.object(server, "push_file", return_value="Sent large-file.bin to ~/Downloads/") as push:
            started = server.transfer_local({"action": "copy-local", "path": str(source)})
            self.assertIn("job", started)
            self.assertTrue(started["cancellable"])
            done = _wait_job(started["job"])
        self.assertEqual(done["message"], "Sent large-file.bin to ~/Downloads/")
        push.assert_called_once()
        self.assertEqual(push.call_args.args, (server.server_ssh.Download(source, selected=f"1:2:{size}:3:4"),))

    def test_direct_copy_validates_desktop_file_before_ssh(self):
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.dict(os.environ, {"FRAME_CONTROL_APP": "1"}), \
             mock.patch.object(server, "push_file") as push:
            empty = Path(tmp) / "empty.bin"
            empty.touch()
            hidden = Path(tmp) / ".hidden"
            hidden.write_bytes(b"x")
            for path in ("relative.bin", str(Path(tmp) / "missing.bin"), tmp,
                         str(empty), str(hidden)):
                with self.subTest(path=path), self.assertRaises(server.Failure):
                    server.transfer_local({"action": "copy-local", "path": path})
            for bad_name in ("bad\nname.bin", "bad\rname.bin", "bad\x1bname.bin",
                             "bad\x07name.bin", "bad\x7fname.bin"):
                with self.subTest(bad_name=bad_name), self.assertRaises(server.Failure) as ctx:
                    server.transfer_local({"action": "copy-local", "path": os.path.join(tmp, bad_name)})
                self.assertEqual(ctx.exception.status, 400)
        push.assert_not_called()

    def test_ssh_stream_reports_progress_verifies_size_and_renames_atomically(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "movie sample.bin"
            payload = b"0123456789abcdef" * 40
            source.write_bytes(payload)
            procs = []
            progress = []

            def fake_popen(argv, **kw):
                p = FakeStreamProc(argv, stderr=kw.get("stderr"))
                procs.append(p)
                return p

            with mock.patch.object(server.frame_host, "WINDOWS", True), \
                 mock.patch.object(server, "ssh", return_value=source.name + "\n") as publish, \
                 mock.patch.object(server, "_PUSH_STREAM_CHUNK", 128), \
                 mock.patch.object(server.subprocess, "Popen", side_effect=fake_popen):
                msg = server.push_file(
                    source,
                    report=lambda stage, pct=None, **extra: progress.append((stage, pct, extra)),
                )
            self.assertEqual(msg, "Sent to ~/Downloads/movie sample.bin")
            self.assertEqual(len(procs), 1)
            self.assertEqual(bytes(procs[0].received), payload)
            remote_cmd = procs[0].argv[-1]
            self.assertIn("cat > \"$part\"", remote_cmd)
            self.assertIn(f"-eq {len(payload)}", remote_cmd)
            self.assertIn('|| { echo "Incomplete copy: size mismatch" >&2; exit 1; }', remote_cmd)
            self.assertNotIn("mv -f", remote_cmd)
            self.assertIn(source.name, publish.call_args.args[0])
            self.assertIn("trap 'rm -f -- \"$part\"' EXIT", remote_cmd)
            self.assertIn("trap 'exit 129' HUP; trap 'exit 130' INT; trap 'exit 143' TERM", remote_cmd)
            self.assertEqual(progress[0][1], 0.0)
            self.assertEqual(progress[-1][1], 100.0)
            self.assertEqual(progress[-1][2]["bytes_sent"], len(payload))
            self.assertEqual(progress[-1][2]["bytes_total"], len(payload))

    def test_windows_copy_retries_one_dropped_ssh_stream(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "file.bin"
            source.write_bytes(b"payload")
            attempts = []
            events = []
            link = mock.Mock(gen=3)
            link.lost.side_effect = lambda *a, **kw: events.append("lost")

            def fake_ensure():
                events.append("ensure_master")

            def fake_ssh(cmd, **kw):
                events.append(("ssh", cmd))
                return source.name + "\n" if 'size mismatch' in cmd else ""

            def fake_popen(argv, **kw):
                n = len(attempts)
                events.append(f"popen:{n}")
                p = FakeStreamProc(
                    argv,
                    returncode=1 if n == 0 else 0,
                    stderr_text=("client_loop: send disconnect: Connection reset\n" if n == 0 else ""),
                    fail_on_write=(n == 0),
                    stderr=kw.get("stderr"),
                )
                attempts.append(p)
                return p

            with mock.patch.object(server.frame_host, "WINDOWS", True), \
                 mock.patch.object(server, "LINK", link), \
                 mock.patch.object(server, "ensure_master", side_effect=fake_ensure), \
                 mock.patch.object(server, "ssh", side_effect=fake_ssh), \
                 mock.patch.object(server.subprocess, "Popen", side_effect=fake_popen):
                self.assertEqual(server.push_file(source), "Sent to ~/Downloads/file.bin")
        self.assertEqual(len(attempts), 2)
        self.assertEqual(bytes(attempts[1].received), b"payload")
        cleanup_idx = next(i for i, e in enumerate(events) if isinstance(e, tuple) and e[1].startswith("rm -f -- ") and ".part" in e[1])
        self.assertLess(events.index("ensure_master"), cleanup_idx)
        self.assertLess(cleanup_idx, events.index("popen:1"))

    def test_windows_stream_rechecks_selection_and_headset_after_disconnect(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "sample.bin"
            for change in ("headset", "link", "alias", "file", "cancel", "during retry"):
                source.write_bytes(b"original")
                link = mock.Mock(gen=3)
                cancel = server._CancelHandle(threading.Event(), threading.Lock())

                def reconnect():
                    if change == "headset":
                        link.gen += 1
                    elif change == "link":
                        server.LINK = mock.Mock(gen=3)
                    elif change == "alias":
                        server.FRAME = "sample-b"
                    elif change == "file":
                        source.write_bytes(b"modified")
                        os.utime(source, (100, 100))
                    elif change == "cancel":
                        cancel.trigger()

                def launch(argv, **kw):
                    if change == "during retry" and send.call_count == 2:
                        link.gen += 1
                        return FakeStreamProc(argv)
                    return FakeStreamProc(argv, returncode=1, stderr=kw["stderr"],
                                          stderr_text="client_loop: send disconnect: Connection reset")

                with self.subTest(change), mock.patch.multiple(server, LINK=link, FRAME="sample-a"), \
                        mock.patch.object(server.frame_host, "WINDOWS", True), \
                        mock.patch.object(server, "ensure_master", side_effect=reconnect), \
                        mock.patch.object(server, "ssh") as ssh, \
                        mock.patch.object(server.subprocess, "Popen", side_effect=launch) as send:
                    server_ssh = server.server_ssh
                    selected = server_ssh._selection(server_ssh._source_stat(source))
                    download = server_ssh.Download(source, selected=selected)
                    if change == "cancel":
                        with self.assertRaises(server.JobCancelled):
                            server.push_file(download, cancel=cancel)
                    else:
                        expected = "file changed" if change == "file" else "headset changed"
                        with self.assertRaisesRegex(server.Failure, expected):
                            server.push_file(download, cancel=cancel)
                    self.assertEqual(send.call_count, 2 if change == "during retry" else 1)
                    if change in ("file", "cancel", "during retry"):
                        ssh.assert_called_once()
                        self.assertTrue(ssh.call_args.args[0].startswith("rm -f -- "))
                    else:
                        ssh.assert_not_called()

    def test_windows_copy_does_not_retry_a_remote_file_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "file.bin"
            source.write_bytes(b"payload")
            attempts = []
            ssh_cmds = []

            def fake_popen(argv, **kw):
                p = FakeStreamProc(argv, returncode=1, stderr_text="cat: write error: No space left on device\n",
                                   stderr=kw.get("stderr"))
                attempts.append(p)
                return p

            with mock.patch.object(server.frame_host, "WINDOWS", True), \
                 mock.patch.object(server, "LINK", None), \
                 mock.patch.object(server, "ssh", side_effect=lambda cmd, **kw: ssh_cmds.append(cmd) or ""), \
                 mock.patch.object(server.subprocess, "Popen", side_effect=fake_popen), \
                 self.assertRaisesRegex(server.Failure, "No space left on device"):
                server.push_file(source)
        self.assertEqual(len(attempts), 1)
        self.assertTrue(any(cmd.startswith("rm -f -- ") and ".part" in cmd for cmd in ssh_cmds), ssh_cmds)

    def test_ssh_stream_link_drop_skips_remote_part_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "file.bin"
            source.write_bytes(b"payload")
            ssh_cmds = []

            def fake_popen(argv, **kw):
                return FakeStreamProc(argv, returncode=255,
                                      stderr_text="ssh: connect to host frame port 22: Connection timed out\n",
                                      fail_on_write=True, stderr=kw.get("stderr"))

            with mock.patch.object(server.frame_host, "WINDOWS", True), \
                 mock.patch.object(server, "LINK", None), \
                 mock.patch.object(server, "ssh", side_effect=lambda cmd, **kw: ssh_cmds.append(cmd) or ""), \
                 mock.patch.object(server.subprocess, "Popen", side_effect=fake_popen), \
                 self.assertRaises(server.Failure):
                server.push_file(source)
        self.assertEqual(ssh_cmds, [])

    def test_large_copy_gets_more_than_one_hour_without_loading_file(self):
        self.assertGreater(server._push_timeout(27 * 1024 ** 3), 3600)
        self.assertLessEqual(server._push_timeout(500 * 1024 ** 3), 24 * 3600)

    def test_progress_regex_reads_rsync_3_4_and_3_5_lines(self):
        # rsync 3.5 (Ubuntu 26.04) appends B to the byte count even with --no-human-readable.
        for line, sent, pct in (("          2048 100%    2.00MB/s    0:00:00", "2048", "100"),
                                ("          1,024  50%", "1,024", "50"),
                                ("         16384B 100%    0B/s    0:00:00 (xfr#1, to-chk=0/1)", "16384", "100"),
                                ("          8192B  50%    0B/s", "8192", "50")):
            with self.subTest(line=line):
                m = server._RSYNC_PROGRESS.match(line)
                self.assertIsNotNone(m)
                self.assertEqual(m.group(1, 2), (sent, pct))

    def test_rsync_streams_progress2_and_renames_part_atomically(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "big clip.mp4"
            source.write_bytes(b"x" * 2048)
            progress = []
            ssh_cmds = []

            def fake_ssh(cmd, **kw):
                ssh_cmds.append(cmd)
                return "yes" if "command -v rsync" in cmd else source.name + "\n"

            def fake_popen(argv, **kw):
                self.assertIn("-aL", argv)
                self.assertIn("--info=progress2", argv)
                self.assertIn("--inplace", argv)
                chunks = [
                    b"\r          1024  50%    1.00MB/s    0:00:01  ",
                    b"\r          2048 100%    2.00MB/s    0:00:00 (xfr#1, to-chk=0/1)\n",
                ]
                return FakeRsyncProc(argv, chunks, stderr=kw.get("stderr"))

            with mock.patch.object(server.frame_host, "WINDOWS", False), \
                 mock.patch.object(server.shutil, "which", return_value="/usr/bin/rsync"), \
                 mock.patch.object(server, "_rsync_supports_progress2", return_value=True), \
                 mock.patch.object(server, "ssh", side_effect=fake_ssh), \
                 mock.patch.object(server.subprocess, "Popen", side_effect=fake_popen):
                msg = server.push_file(
                    source,
                    report=lambda stage, pct=None, **extra: progress.append((stage, pct, extra)),
                )
            self.assertEqual(msg, "Sent to ~/Downloads/big clip.mp4")
            self.assertTrue(any(cmd.startswith("mkdir -p -- ") for cmd in ssh_cmds))
            rename_cmds = [cmd for cmd in ssh_cmds if "size mismatch" in cmd and "big clip.mp4" in cmd]
            self.assertEqual(len(rename_cmds), 1, ssh_cmds)
            rename_cmd = rename_cmds[0]
            self.assertIn("test -f ", rename_cmd)
            self.assertIn("! test -L ", rename_cmd)
            self.assertIn("-eq 2048", rename_cmd)
            self.assertIn('|| { echo "Incomplete copy: size mismatch" >&2; exit 1; }', rename_cmd)
            self.assertTrue(any(p[1] == 50.0 and p[2]["bytes_sent"] == 1024 for p in progress), progress)
            self.assertEqual(progress[-1][1], 100.0)

    def test_rsync_drains_late_progress_before_publishing(self):
        # The process has exited, but the reader hasn't queued its last line yet.
        chunks = mock.Mock()
        chunks.get.side_effect = [queue.Empty, b"\r1024 100% 1.00MB/s\n", b""]
        chunks.get_nowait.side_effect = queue.Empty
        proc = mock.Mock(returncode=0)
        proc.poll.return_value = 0
        cancel = server._CancelHandle(threading.Event(), threading.Lock())
        progress = []

        def report(stage, pct, **extra):
            progress.append(pct)
            if 0 < pct < 100:
                cancel.trigger()

        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "data.bin"
            source.write_bytes(b"x" * 1024)
            with mock.patch.object(server.frame_host, "WINDOWS", False), \
                 mock.patch.object(server.shutil, "which", return_value="/usr/bin/rsync"), \
                 mock.patch.object(server, "_rsync_supports_progress2", return_value=True), \
                 mock.patch.object(server, "ssh", return_value="yes") as ssh, \
                 mock.patch.object(server.subprocess, "Popen", return_value=proc), \
                 mock.patch("server_ssh._pipe_reader", return_value=chunks):
                with self.assertRaises(server.JobCancelled):
                    server.push_file(source, report=report, cancel=cancel)
        self.assertEqual(progress, [0, 99.9])
        commands = [call.args[0] for call in ssh.call_args_list]
        self.assertTrue(any(cmd.startswith("rm -f -- ") and ".part" in cmd for cmd in commands))
        self.assertFalse(any("size mismatch" in cmd for cmd in commands))

    @unittest.skipIf(os.name == "nt", "POSIX /bin/sh")
    def test_rsync_rename_gate_rejects_symlink_and_size_mismatch_in_sh(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "clip.mp4"
            source.write_bytes(b"12345678")
            captured = []

            def fake_ssh(cmd, **kw):
                captured.append(cmd)
                return "yes" if "command -v rsync" in cmd else source.name + "\n"

            with mock.patch.object(server.frame_host, "WINDOWS", False), \
                 mock.patch.object(server.shutil, "which", return_value="/usr/bin/rsync"), \
                 mock.patch.object(server, "_rsync_supports_progress2", return_value=True), \
                 mock.patch.object(server, "ssh", side_effect=fake_ssh), \
                 mock.patch.object(server.subprocess, "Popen",
                                   side_effect=lambda argv, **kw: FakeRsyncProc(argv, [], stderr=kw.get("stderr"))):
                server.push_file(source)

            rename_cmd = next(cmd for cmd in captured if "size mismatch" in cmd)
            # Extract the relative .part path from `"$HOME"/<quoted>`
            part_rel = rename_cmd.split('"$HOME"/', 1)[1].split(" ", 1)[0].strip("'")

            with tempfile.TemporaryDirectory() as fake_home:
                downloads = Path(fake_home) / "Downloads"
                downloads.mkdir()
                part_path = Path(fake_home) / part_rel
                final_path = downloads / "clip.mp4"
                env = {**os.environ, "HOME": fake_home}

                # 1. Symlink with matching target size must be refused
                target = Path(fake_home) / "target.bin"
                target.write_bytes(b"12345678")
                os.symlink(target, part_path)
                r = subprocess.run(["/bin/sh", "-c", rename_cmd], env=env, capture_output=True, text=True)
                self.assertNotEqual(r.returncode, 0)
                self.assertIn("Incomplete copy: size mismatch", r.stderr)
                self.assertFalse(final_path.exists())
                part_path.unlink()

                # 2. Truncated regular file must be refused
                part_path.write_bytes(b"1234")
                r = subprocess.run(["/bin/sh", "-c", rename_cmd], env=env, capture_output=True, text=True)
                self.assertNotEqual(r.returncode, 0)
                self.assertIn("Incomplete copy: size mismatch", r.stderr)
                self.assertFalse(final_path.exists())
                part_path.unlink()

                # 3. Exact-size regular file succeeds and renames atomically
                part_path.write_bytes(b"12345678")
                r = subprocess.run(["/bin/sh", "-c", rename_cmd], env=env, capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertFalse(part_path.exists())
                self.assertEqual(final_path.read_bytes(), b"12345678")

    def test_cancel_race_after_completion_stays_completed_and_hooks_run_unlocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "done.bin"
            source.write_bytes(b"abcdef")
            ssh_cmds = []
            cancel = server._CancelHandle(threading.Event(), server._jobs_lock)

            def completed(cmd, **kw):
                ssh_cmds.append(cmd)
                cancel.trigger()
                return source.name + "\n"

            with mock.patch.object(server.frame_host, "WINDOWS", True), \
                 mock.patch.object(server, "ssh", side_effect=completed), \
                 mock.patch.object(server.subprocess, "Popen",
                                   side_effect=lambda argv, **kw: FakeStreamProc(argv, stderr=kw.get("stderr"))):
                msg = server.push_file(source, cancel=cancel)
            self.assertEqual(msg, "Sent to ~/Downloads/done.bin")
            self.assertEqual(len(ssh_cmds), 1)

        # _run_job treats a normal work() return as completed even if cancel raced after completion
        hook_state = {}
        started_work = threading.Event()
        release_work = threading.Event()

        def work(cancel_handle):
            def on_cancel():
                acquired = server._jobs_lock.acquire(blocking=False)
                if acquired:
                    server._jobs_lock.release()
                hook_state["lock_was_free"] = acquired
                hook_state["event_already_set"] = cancel_handle.is_set()
                release_work.set()

            cancel_handle.on_cancel(on_cancel)
            started_work.set()
            release_work.wait(timeout=5)
            return {"message": "Completed before cancel took effect"}

        started = server.start_job("Race job", work, cancellable=True)
        self.assertTrue(started_work.wait(timeout=5))
        server.cancel_job({"job": started["job"]})
        done = _wait_job(started["job"])
        self.assertTrue(hook_state.get("lock_was_free"), "cancel hooks must run outside _jobs_lock")
        self.assertTrue(hook_state.get("event_already_set"), "_event must be set before hooks run")
        self.assertTrue(done["done"])
        self.assertFalse(done.get("cancelled"))
        self.assertIsNone(done["error"])
        self.assertEqual(done["message"], "Completed before cancel took effect")

    def test_ssh_stream_stalled_pipe_times_out_via_timer_and_cleans_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "stall.bin"
            source.write_bytes(b"X" * 512)
            ssh_cmds = []
            procs = []

            class StalledProc(FakeStreamProc):
                def __init__(self, argv, **kw):
                    super().__init__(argv, **kw)
                    self._unblock = threading.Event()
                    orig_write = self.stdin.write

                    def blocking_write(data):
                        self._unblock.wait(timeout=5)
                        return orig_write(data)

                    self.stdin.write = blocking_write

                def terminate(self):
                    self.terminated = True
                    self._finish()
                    self._unblock.set()

                def kill(self):
                    self.killed = True
                    self._finish()
                    self._unblock.set()

            def fake_popen(argv, **kw):
                p = StalledProc(argv, stderr=kw.get("stderr"))
                procs.append(p)
                return p

            with mock.patch.object(server.frame_host, "WINDOWS", True), \
                 mock.patch.object(server, "_push_timeout", return_value=0.05), \
                 mock.patch.object(server, "ssh", side_effect=lambda cmd, **kw: ssh_cmds.append(cmd) or ""), \
                 mock.patch.object(server.subprocess, "Popen", side_effect=fake_popen), \
                 self.assertRaisesRegex(server.Failure, "timed out"):
                server.push_file(source)
            self.assertEqual(len(procs), 1)
            self.assertTrue(procs[0].terminated or procs[0].killed)
            self.assertTrue(any(cmd.startswith("rm -f -- ") and ".part" in cmd for cmd in ssh_cmds), ssh_cmds)

    def test_stop_proc_escalates_to_sigkill_when_terminate_ignored(self):
        killed = threading.Event()

        class StubbornProc:
            def __init__(self):
                self.terminated = False
                self.killed = False
                self.returncode = None

            def poll(self):
                return self.returncode

            def terminate(self):
                self.terminated = True

            def kill(self):
                self.killed = True
                self.returncode = -9
                killed.set()

        proc = StubbornProc()
        with mock.patch.object(server, "_STOP_KILL_GRACE", 0.02):
            timer = server._stop_proc(proc)
            self.assertTrue(proc.terminated)
            self.assertIsNotNone(timer)
            self.assertTrue(killed.wait(timeout=2), "_stop_proc should escalate to SIGKILL")
            self.assertTrue(proc.killed)

    def test_cancel_job_kills_streaming_transfer_and_cleans_remote_part(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "huge.bin"
            source.write_bytes(b"A" * 4096)
            started_writing = threading.Event()
            release = threading.Event()
            procs = []
            ssh_cmds = []

            def on_write(_proc, _data):
                started_writing.set()
                release.wait(timeout=5)

            def fake_popen(argv, **kw):
                p = FakeStreamProc(argv, on_write=on_write, stderr=kw.get("stderr"))
                procs.append(p)
                return p

            with mock.patch.dict(os.environ, {"FRAME_CONTROL_APP": "1"}), \
                 mock.patch.object(server.frame_host, "WINDOWS", True), \
                 mock.patch.object(server, "_PUSH_STREAM_CHUNK", 512), \
                 mock.patch.object(server, "ensure_master"), \
                 mock.patch.object(server, "ssh", side_effect=lambda cmd, **kw: ssh_cmds.append(cmd) or ""), \
                 mock.patch.object(server.subprocess, "Popen", side_effect=fake_popen):
                started = server.transfer_local({"action": "copy-local", "path": str(source)})
                self.assertTrue(started_writing.wait(timeout=5))
                cancelled = server.cancel_job({"job": started["job"]})
                release.set()
                self.assertTrue(cancelled["cancelled"])
                done = _wait_job(started["job"])

            self.assertTrue(done["done"])
            self.assertTrue(done["cancelled"])
            self.assertIsNone(done["error"])
            self.assertTrue(procs[0].terminated)
            self.assertTrue(any(cmd.startswith("rm -f -- ") and ".part" in cmd for cmd in ssh_cmds), ssh_cmds)

    def test_cancel_job_kills_rsync_and_cleans_remote_part(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "huge.bin"
            source.write_bytes(b"A" * 4096)
            gate = threading.Event()
            procs = []
            ssh_cmds = []
            seen_progress = threading.Event()

            def fake_ssh(cmd, **kw):
                ssh_cmds.append(cmd)
                return "yes" if "command -v rsync" in cmd else ""

            def fake_popen(argv, **kw):
                self.assert_pinned_rsync(argv, kw, source)
                p = FakeRsyncProc(argv, [b"\r          1024  25%    1.00MB/s    0:00:03  \r"],
                                  stderr=kw.get("stderr"), gate=gate)
                procs.append(p)
                return p

            def fake_push(path, dest="Downloads/", *, report=None, cancel=None):
                def wrapped_report(stage, pct=None, **extra):
                    if pct and pct >= 25:
                        seen_progress.set()
                    if report:
                        report(stage, pct, **extra)
                return orig_push(path, dest, report=wrapped_report, cancel=cancel)

            orig_push = server.push_file
            with mock.patch.dict(os.environ, {"FRAME_CONTROL_APP": "1"}), \
                 _descriptor_paths(), mock.patch.object(server.frame_host, "WINDOWS", False), \
                 mock.patch.object(server.shutil, "which", return_value="/usr/bin/rsync"), \
                 mock.patch.object(server, "_rsync_supports_progress2", return_value=True), \
                 mock.patch.object(server, "ensure_master"), \
                 mock.patch.object(server, "ssh", side_effect=fake_ssh), \
                 mock.patch.object(server.subprocess, "Popen", side_effect=fake_popen), \
                 mock.patch.object(server, "push_file", side_effect=fake_push):
                started = server.transfer_local({"action": "copy-local", "path": str(source)})
                self.assertTrue(seen_progress.wait(timeout=5))
                server.cancel_job({"job": started["job"]})
                done = _wait_job(started["job"])

            self.assertTrue(done["cancelled"])
            self.assertTrue(procs[0].terminated)
            self.assertTrue(any(cmd.startswith("rm -f -- ") and ".part" in cmd for cmd in ssh_cmds), ssh_cmds)
            self.assertFalse(any("size mismatch" in cmd for cmd in ssh_cmds), ssh_cmds)


if __name__ == "__main__":
    unittest.main()
