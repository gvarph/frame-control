"""Imported APK updates with a synthetic headset and a local F-Droid index."""
import sandbox  # noqa: F401
import contextlib
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from test_frame_existing import make_synthetic_headset, snapshot_tree, apk_fixtures
import frame_android
import frame_existing
import frame_import_update
import frame_host
import server
from apk_sources import fdroid


@unittest.skipIf(os.name == 'nt', 'POSIX headset filesystem')
class ImportedUpdate(unittest.TestCase):
    package = 'org.external.vrgame'

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.hs = make_synthetic_headset(self.root / 'device')
        self.home = self.hs['home']
        self.folder = self.home / 'Applications/Android' / self.package
        self.apk = self.folder / 'app.apk'
        self.old = self.apk.read_bytes()
        self.new = self.root / 'new.apk'
        manifest = apk_fixtures.manifest(self.package, 0x7f010000, 0x7f010001, 29, version_code=211)
        self.new.write_bytes(apk_fixtures.apk({'AndroidManifest.xml': manifest}))
        versions = {str(code): dict(
            manifest=dict(versionCode=code, versionName=str(code), signer={'sha256': ['a' * 64]}),
            file=dict(name=f'/{code}.apk', sha256=hashlib.sha256(data).hexdigest()))
            for code, data in [(210, self.old), (211, self.new.read_bytes())]}
        raw = self.root / 'index.json'
        raw.write_text(json.dumps({'packages': {self.package: {'versions': versions}}}))
        apps = fdroid._reduce(raw, {'id': 'fdroid', 'url': 'https://example.invalid/'})
        self.records = apps[self.package]['versions']
        self.account = '111111'
        self.device = 'unit-a'
        self.before_publish = lambda stream: None
        self.addCleanup(frame_import_update.clear_plans)
        self.addCleanup(frame_existing.clear_scans)
        self.patch(mock.patch.dict(os.environ, FRAME_CONTROL_DATA_DIR=str(self.root / 'data')))
        self.patch(mock.patch.object(server, 'ensure_master'))
        self.patch(mock.patch.object(server, '_active_device_id', side_effect=lambda: self.device))
        self.patch(mock.patch.object(frame_android, 'ssh_route', return_value=contextlib.nullcontext(('unit-a', []))))
        self.patch(mock.patch.object(frame_host, 'run_ssh', side_effect=self.transport))
        self.patch(mock.patch.object(frame_host, 'cache_dir', side_effect=lambda *p: self.root.joinpath('cache', *p)))
        self.index = self.patch(mock.patch.object(fdroid, '_load', return_value=(apps, fdroid.FDROID_PIN)))
        self.download = self.patch(mock.patch.object(fdroid, '_fetch', side_effect=self.fetch))
        scan = server.imported_action({'action': 'scan'})
        self.item = next(c for c in scan['candidates'] if c.get('package') == self.package)
        server.imported_action(dict(action='import', scan_token=scan['scan_token'], ids=[self.item['id']]))
        self.request = dict(id=self.item['id'], headset_id=scan['target']['headset_id'])

    def patch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def fetch(self, url, path, maximum, auth=None):
        self.assertEqual(url, 'https://f-droid.org/repo/211.apk')
        self.assertIsNone(auth)
        Path(path).write_bytes(self.new.read_bytes())

    def transport(self, argv, **kwargs):
        self.assertEqual(argv[:-1], ['ssh', 'unit-a'])
        args = shlex.split(argv[-1])
        self.assertEqual(args[0], 'python3')
        if '-c' in args:
            script = args[args.index('-c') + 1]
            if kwargs.get('stdin') != subprocess.DEVNULL:
                self.before_publish(kwargs['stdin'])
        else:
            script = kwargs.pop('input')
        cef = dict(running=True, active_account=self.account, running_appids=[], shortcuts=[])
        script = script.replace('"/etc/machine-id"', repr(str(self.hs['etc'] / 'machine-id')))
        script = script.replace('cef = _cef_probe()', f'cef = {cef!r}')
        env = dict(os.environ, HOME=str(self.home), PATH=str(self.hs['bin']) + os.pathsep + os.environ['PATH'])
        return subprocess.run([sys.executable, '-I', '-c', script], env=env, **kwargs)

    def check(self):
        return server.imported_action(dict(self.request, action='check-update'))

    def apply(self, plan):
        return server.imported_action(dict(self.request, action='apply-update', token=plan['token']))

    def test_explicit_update_keeps_original_reference_launcher_and_data(self):
        before = snapshot_tree(self.home)
        plan = self.check()
        self.assertEqual((plan['current'], plan['available']), (210, 211))
        self.download.assert_not_called()
        self.assertEqual(before, snapshot_tree(self.home))
        saved = frame_existing._store_path().read_bytes()
        self.apply(plan)
        self.download.assert_called_once()
        self.assertEqual(saved, frame_existing._store_path().read_bytes())
        self.assertEqual(self.apk.read_bytes(), self.new.read_bytes())
        self.assertEqual(next(self.folder.glob('app.apk.*.bak')).read_bytes(), self.old)
        after = snapshot_tree(self.home)
        self.assertEqual([k for k in before if after.get(k) != before[k]], [str(self.apk.relative_to(self.home))])
        self.assertEqual(len(after), len(before) + 1)
        self.assertNotIn('token', self.check())
        with self.assertRaises(server.Failure):
            self.apply(plan)

    def test_unverified_ambiguous_or_disabled_source_never_downloads(self):
        before = snapshot_tree(self.home)
        latest, old = self.records
        for records in ([], [latest], [latest, old, latest], [latest, dict(old, sha256='b' * 64)],
                        [dict(latest, signer=None), old], [dict(latest, signer='b' * 64), old]):
            self.records[:] = records
            with self.subTest(records=records), self.assertRaises(server.Failure):
                self.check()
        self.index.reset_mock()
        with mock.patch('apk_sources.search.resolve', return_value=(fdroid, {'builtin': True, 'enabled': False})):
            with self.assertRaises(server.Failure):
                self.check()
        self.index.assert_not_called()
        self.download.assert_not_called()
        self.assertEqual(before, snapshot_tree(self.home))

    def test_account_device_and_headset_switch_block_download(self):
        plan = self.check()
        self.device = 'unit-b'
        with self.assertRaises(server.Failure):
            self.apply(plan)
        self.device = 'unit-a'
        plan = self.check()
        self.account = '222222'
        with self.assertRaises(server.Failure):
            self.apply(plan)
        self.account = '111111'
        plan = self.check()
        (self.hs['etc'] / 'machine-id').write_text('different-unit')
        with self.assertRaises(server.Failure):
            self.apply(plan)
        self.download.assert_not_called()
        self.assertEqual(self.apk.read_bytes(), self.old)

    def test_changed_offer_or_multiple_apks_block_download(self):
        plan = self.check()
        self.records[0]['sha256'] = 'b' * 64
        with self.assertRaises(server.Failure):
            self.apply(plan)
        (self.folder / 'second.apk').write_bytes(self.old)
        with self.assertRaises(server.Failure):
            self.check()
        self.download.assert_not_called()

    def test_other_account_link_and_symlink_block_check_before_network(self):
        other = self.hs['acct1_vdf'].parents[2] / '222222/config/shortcuts.vdf'
        other.parent.mkdir(parents=True)
        other.write_bytes(self.hs['acct1_vdf'].read_bytes())
        with self.assertRaisesRegex(server.Failure, 'another Steam account'):
            self.check()
        other.unlink()
        original = self.folder / 'outside'
        self.apk.rename(original)
        self.apk.symlink_to(original)
        with self.assertRaises(server.Failure):
            self.check()
        self.index.assert_not_called()
        self.assertEqual(original.read_bytes(), self.old)

    def test_unlinked_folder_stays_unlinked(self):
        self.hs['acct1_vdf'].unlink()
        scan = server.imported_action({'action': 'scan'})
        item = next(c for c in scan['candidates'] if c.get('package') == self.package)
        self.assertEqual(item['kind'], 'android_unlinked')
        server.imported_action(dict(action='import', scan_token=scan['scan_token'], ids=[item['id']]))
        self.request['id'] = item['id']
        self.apply(self.check())
        self.assertFalse(self.hs['acct1_vdf'].exists())
        self.assertEqual(self.apk.read_bytes(), self.new.read_bytes())

    def test_truncated_transfer_and_late_account_switch_leave_no_partial_files(self):
        before = snapshot_tree(self.home)
        for change in (lambda stream: stream.seek(10), lambda stream: setattr(self, 'account', '222222')):
            self.before_publish = change
            plan = self.check()
            with self.assertRaises(server.Failure):
                self.apply(plan)
            self.assertEqual(before, snapshot_tree(self.home))

    def test_last_moment_target_swap_preserves_user_file(self):
        self.before_publish = lambda stream: self.apk.write_bytes(b'replaced outside the app')
        with self.assertRaises(server.Failure):
            self.apply(self.check())
        self.assertEqual(self.apk.read_bytes(), b'replaced outside the app')
        self.assertFalse(list(self.folder.glob('*.bak')))

    def test_wrong_manifest_or_download_hash_leaves_original(self):
        self.new.write_bytes(self.old)
        with self.assertRaisesRegex(server.Failure, 'SHA-256'):
            self.apply(self.check())
        self.records[0]['sha256'] = hashlib.sha256(self.old).hexdigest()
        with self.assertRaisesRegex(server.Failure, "Can't verify"):
            self.apply(self.check())
        self.assertEqual(self.apk.read_bytes(), self.old)
