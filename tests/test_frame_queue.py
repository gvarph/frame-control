"""The trusted CI worker, with a disposable queue, device directory and transport."""
import sandbox  # noqa: F401
import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'automation'))
import frame_queue as queue
import frame_probe as probe


@unittest.skipUnless(sys.platform.startswith('linux'), 'Linux CI worker')
class Queue(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.check = self.root / 'sample.py'
        self.check.write_text('print("ok")')
        paths = patch.object(queue, 'CHECKS', self.root)
        paths.start()
        self.addCleanup(paths.stop)

    def cli(self, *args, code=0):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            self.assertEqual(queue.main(['--state-dir', str(self.root), *args]), code)
        return json.loads(stdout.getvalue())

    def add(self, ref='build-1'):
        return self.cli('enqueue', 'sample', '--issue', '31', '--ref', ref)['id']

    def test_reopen_deduplicate_and_retry_until_available(self):
        first = self.add()
        self.assertEqual(self.add(), first)
        second = self.add('build-2')
        with patch.object(queue, 'dispatch', side_effect=[
                ('queued', 'offline'), ('queued', 'busy'), ('passed', 'ok'), ('failed', 'bad')]) as run:
            for reason in ('offline', 'busy'):
                self.assertEqual(self.cli('tick')['detail'], reason)
                self.cli('result', str(first), code=2)
            self.assertEqual(self.cli('tick')['id'], first)
            self.assertEqual(self.add(), first)
            self.assertEqual(self.cli('result', str(first))['issue'], 31)
            self.assertEqual(self.cli('tick')['id'], second)
            self.cli('result', str(second), code=1)
            self.assertIsNone(self.cli('tick'))
            self.assertEqual(run.call_count, 4)

    def test_crash_recovery_and_no_overlapping_worker(self):
        job = self.add()
        def interrupted(*args):
            self.assertIsNone(self.cli('tick'))
            self.assertEqual(self.cli('result', str(job), code=2)['state'], 'running')
            raise InterruptedError
        with patch.object(queue, 'dispatch', interrupted), self.assertRaises(InterruptedError):
            self.cli('tick')
        with patch.object(queue, 'dispatch', return_value=('passed', 'ok')):
            self.assertEqual(self.cli('tick')['id'], job)
            self.assertEqual(self.cli('result', str(job))['attempts'], 2)

    def test_cancellation_and_changed_probe_do_not_run(self):
        job = self.add()
        self.cli('cancel', str(job))
        self.assertEqual(self.cli('result', str(job), code=1)['state'], 'cancelled')
        self.add('other')
        self.check.write_text('raise SystemExit(0)')
        with patch.object(queue, 'dispatch') as run:
            self.assertEqual(self.cli('tick')['state'], 'failed')
            run.assert_not_called()
        for name in ('../sample', 'foo;bar', '/bin/sh', 'missing'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                queue.source(name)


class Device(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.lock = Path(tmp.name) / 'frame-test.lock'

    def test_foreign_lock_never_read_or_released(self):
        self.lock.mkdir()
        (self.lock / 'owner').write_text('other')
        with patch.object(probe, 'ready') as preflight:
            self.assertEqual(probe.run(self.lock, '', '')[0], 'queued')
            preflight.assert_not_called()
        self.assertEqual((self.lock / 'owner').read_text(), 'other')

    def test_release_on_failure_and_never_certify_lost_lock(self):
        with patch.object(probe, 'ready', return_value=True):
            self.assertEqual(probe.run(self.lock, '', 'raise SystemExit(1)')[0], 'failed')
            self.assertFalse(self.lock.exists())
            code = f'open({str(self.lock / "owner")!r}, "w").write("other"); print("ok")'
            self.assertEqual(probe.run(self.lock, '', code)[0], 'failed')
        self.assertEqual((self.lock / 'owner').read_text(), 'other')

    def test_in_use_unknown_and_low_battery_defer(self):
        for changes in ({'activity': 1}, {'activity': None}, {'battery': []}, {'battery': [19]},
                        {'proximity': []}, {'proximity': [0, 11]}, {'proximity': [True]}):
            data = dict(activity=3, battery=[75], proximity=[2.5])
            data.update(changes)
            with self.subTest(changes=changes):
                self.assertEqual(probe.run(self.lock, f'print({json.dumps(data)!r})', 'raise AssertionError')[0], 'queued')
                self.assertFalse(self.lock.exists())

    def test_steamvr_reaper_is_exempt_but_games_and_unknowns_are_busy(self):
        proc = self.lock.parent / 'proc'
        pid = proc / '123'
        pid.mkdir(parents=True)
        (pid / 'comm').write_text('reaper\n')
        for app, busy in [('250820', False), ('1009850', False), ('620', True), ('', True)]:
            (pid / 'cmdline').write_bytes(f'reaper\0SteamLaunch\0AppId={app}\0--\0'.encode())
            self.assertEqual(probe.game_running(proc), busy)

    def test_state_change_during_a_check_defers_the_result(self):
        with patch.object(probe, 'ready', side_effect=[True, False]):
            self.assertEqual(probe.run(self.lock, '', 'print("ok")')[0], 'queued')
        self.assertFalse(self.lock.exists())

    def test_timeout_and_ssh_refusal_wait_but_bad_reply_never_passes(self):
        for reply, state in [(subprocess.TimeoutExpired('ssh', 75), 'queued'),
                             (subprocess.CompletedProcess([], 255), 'queued'),
                             (subprocess.CompletedProcess([], 0, 'garbage'), 'failed'),
                             (subprocess.CompletedProcess([], 0, '{"passed":1,"ok":1}'), 'failed')]:
            with patch.object(queue.subprocess, 'run', side_effect=[reply]):
                self.assertEqual(queue.dispatch('', '')[0], state)

    def test_status_check_uses_the_app_and_omits_private_fields(self):
        sample = {'os': {'build': '123'}, 'services': {'steamvr': True}, 'memory': {'free': 1},
                  'disk': {'home': {'free': 1}}, 'battery': {'percent': 90, 'status': 'Full'},
                  'games': [{'name': 'secret'}], 'ip': 'private'}
        def status(*, basic):
            self.assertTrue(basic)
            return sample
        code = queue.source('status')
        compile(code, '<status>', 'exec')
        self.assertIn('vrcmd', queue.smoke_preflight())
        output = io.StringIO()
        check = (queue.CHECKS / 'status.py').read_text()
        with patch.object(Path, 'read_text', return_value='BUILD_ID=123'), contextlib.redirect_stdout(output):
            exec(check, {'api': {'status': status}})
            self.assertEqual(output.getvalue(), 'SteamOS 123, battery 90% (Full)\n')
            sample['os']['build'] = 'different'
            with self.assertRaises(SystemExit):
                exec(check, {'api': {'status': status}})

    def test_real_transport_program_with_fake_headset(self):
        def local(args, **kwargs):
            self.assertIn('StrictHostKeyChecking=yes', args)
            self.assertEqual(args[-1], 'python3 -I -')
            kwargs['input'] = (kwargs['input'].replace('/tmp/frame-test.lock', str(self.lock))
                               .replace("Path('/proc')", f'Path({str(self.lock.parent)!r})'))
            return run([sys.executable, '-I', '-'], **kwargs)
        run = subprocess.run
        with patch.object(queue.subprocess, 'run', local):
            self.assertEqual(queue.dispatch('print("ok")', 'print(\'{"activity":3,"battery":[70],"proximity":[0]}\')'),
                             ('passed', 'ok'))
        self.assertFalse(self.lock.exists())
