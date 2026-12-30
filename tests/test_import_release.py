"""In-place updates of imported native apps: the real scripts against a synthetic Frame, no network."""
import sandbox  # noqa: F401
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
import zipfile

from test_frame_existing import build_shortcuts_vdf, make_synthetic_headset, snapshot_tree
import frame_android
import frame_existing
import frame_import_release as release
import frame_webinstall
import server

LINK = frame_existing.UPDATE_LINKS["frameplayerx.sh"]
OTHER = "https://apps.example.org/moon/frame-control.json"


def build(version, extra=(), top="frameplayerx/", exe="frameplayerx.sh"):
    out = io.BytesIO()
    files = {exe: "#!/bin/sh\necho " + version, "frameplayerx": "binary " + version,
             "lib/libavcodec.so": "codec " + version, "VERSION": version + "\n", **dict(extra)}
    with zipfile.ZipFile(out, "w") as z:
        for name, text in files.items():
            info = zipfile.ZipInfo(top + name)
            info.external_attr = (stat.S_IFREG | (0o755 if name in (exe, "frameplayerx") else 0o644)) << 16
            z.writestr(info, text)
    return out.getvalue()


class Versions(unittest.TestCase):
    def test_order(self):
        order = ["1.0.0-beta.2", "v1.0.0-beta.10", "1.0.0-rc", "v1.0.0", "1.0.1", "1.1", "1.10.0"]
        keys = [release.version_key(v) for v in order]
        self.assertEqual(keys, sorted(keys))
        self.assertEqual(release.version_key("1.1"), release.version_key("v1.1.0+build.5"))
        for bad in ("", None, "latest", "1", "1.0.0; rm", "2026-12-30"):
            self.assertIsNone(release.version_key(bad), bad)

    def test_links(self):
        wrapped = "frame-control://install?manifest=https%3A%2F%2Fapps.example.org%2Fmoon%2Fframe-control.json"
        self.assertEqual(release.manifest_url(f" {wrapped}\n"), OTHER)
        self.assertEqual(release.manifest_url(OTHER), OTHER)
        for bad in ("", None, "frame-control://install?url=https://a.example/x.zip", "frame-control://other?manifest=x"):
            with self.assertRaises(release.FrameError):
                release.manifest_url(bad)


@unittest.skipUnless(sys.platform == "linux", "the Frame's Linux file system calls")
class ImportedRelease(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.hs = make_synthetic_headset(self.root / "device")
        self.home = self.hs["home"]
        self.folder = self.home / "frameplayerx"
        self.install(build("1.0.0-beta.4"))
        (self.folder / "my-videos.txt").write_text("mine")
        (self.folder / "lib/plugin.link").symlink_to("libavcodec.so")
        self.shortcut(self.folder / "frameplayerx.sh")
        self.device, self.zip = "unit-a", build("1.0.0", {"lib/new.so": "new"})
        self.manifest = {}
        self.addCleanup(release.clear_plans)
        self.addCleanup(frame_existing.clear_scans)
        self.patch(mock.patch.dict(os.environ, FRAME_CONTROL_DATA_DIR=str(self.root / "data")))
        self.patch(mock.patch.object(server, "ensure_master"))
        self.patch(mock.patch.object(server, "LOCAL", False))
        self.patch(mock.patch.object(server, "_active_device_id", side_effect=lambda: self.device))
        self.patch(mock.patch.object(frame_android, "ssh", side_effect=self.ssh))
        self.patch(mock.patch.object(frame_android, "_copy", side_effect=self.copy))
        self.fetched = self.patch(mock.patch.object(frame_webinstall, "fetch_manifest", side_effect=self.fetch))
        self.download = self.patch(mock.patch.object(frame_webinstall, "download", side_effect=self.save))
        self.item = self.import_app("FramePlayerX")

    def patch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def install(self, data):
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            z.extractall(self.home)

    def shortcut(self, launcher, name="FramePlayerX", appid=3200000301):
        self.hs["acct1_vdf"].write_bytes(build_shortcuts_vdf(
            [{"appid": appid, "name": name, "exe": f'"{launcher}"', "start_dir": f'"{launcher.parent}"'}]))

    def import_app(self, name):
        scan = server.imported_action({"action": "scan"})
        item = next(c for c in scan["candidates"] if c["name"] == name)
        server.imported_action({"action": "import", "scan_token": scan["scan_token"], "ids": [item["id"]]})
        return item["id"]

    def ssh(self, cmd, input=None, timeout=120):
        if input:
            input = input.replace('"/etc/machine-id"', repr(str(self.hs["etc"] / "machine-id")))
            input = input.replace("cef = _cef_probe()", 'cef = {"running": True, "active_account": "111111", '
                                                        '"running_appids": [], "shortcuts": []}')
        env = dict(os.environ, HOME=str(self.home), PATH=str(self.hs["bin"]) + os.pathsep + os.environ["PATH"])
        p = subprocess.run(["sh", "-c", cmd], input=input, capture_output=True, text=True, env=env, cwd=self.home,
                           timeout=60, **({} if input else {"stdin": None}))
        if p.returncode:
            raise frame_android.FrameError((p.stderr or p.stdout).strip())
        return p.stdout

    def copy(self, src, dest, **_kw):
        shutil.copy(src, self.home / dest)

    def fetch(self, url, allow_local):
        version = self.manifest.get("tag", "v1.0.0")
        return frame_webinstall.parse_manifest({
            "schema": "frame-control.install/v1", "name": "FramePlayerX", **self.manifest.get("top", {}),
            "files": [{"url": f"https://github.com/o/r/releases/download/{version}/app-aarch64.zip",
                       "sha256": hashlib.sha256(self.zip).hexdigest(), "size": len(self.zip),
                       "exe": "frameplayerx/frameplayerx.sh", **self.manifest.get("file", {})}]})

    def save(self, plan, folder, progress=None, **_kw):
        path = Path(folder, plan["file"])
        path.write_bytes(self.zip)
        progress(1, 2)
        return str(path)

    def check(self, **body):
        return server.imported_action({"action": "check-release", "id": self.item, **body})

    def apply(self, found):
        return release.apply(release.take(found["token"], self.item), device_id=self.device)

    def refuses(self, pattern, call):
        """call fails with a message, and nothing on the Frame has changed."""
        before = snapshot_tree(self.home)
        with self.assertRaisesRegex((server.Failure, frame_android.FrameError), pattern):
            call()
        self.assertEqual(before, snapshot_tree(self.home))

    def test_update_keeps_shortcut_added_files_and_previous_version(self):
        old = snapshot_tree(self.folder)
        steam = self.hs["acct1_vdf"].read_bytes()
        before = snapshot_tree(self.home)
        found = self.check()
        self.assertEqual((found["current"], found["available"], found["folder"], found["host"]),
                         ("1.0.0-beta.4", "v1.0.0", "~/frameplayerx", "github.com"))
        self.fetched.assert_called_once_with(LINK, False)
        self.download.assert_not_called()
        self.assertEqual(before, snapshot_tree(self.home))

        self.assertIn("Updated FramePlayerX to v1.0.0", self.apply(found)["message"])
        self.assertEqual((self.folder / "VERSION").read_text(), "1.0.0\n")
        self.assertEqual((self.folder / "lib/new.so").read_text(), "new")
        self.assertEqual((self.folder / "my-videos.txt").read_text(), "mine")
        self.assertEqual(os.readlink(self.folder / "lib/plugin.link"), "libavcodec.so")
        self.assertTrue(os.access(self.folder / "frameplayerx.sh", os.X_OK))
        self.assertTrue(os.access(self.folder / "frameplayerx", os.X_OK))
        self.assertEqual(old, snapshot_tree(self.home / "frameplayerx.frame-control-backup"))
        self.assertEqual(steam, self.hs["acct1_vdf"].read_bytes())
        self.assertFalse(list(self.home.glob(".frameplayerx.frame-update-*")))
        self.assertFalse(list((self.home / ".cache").glob("*.zip")))
        # Same launcher, so the import is still valid, and there is nothing newer now.
        self.assertIn("is up to date", self.check()["message"])
        with self.assertRaises(frame_existing.ConflictError):
            self.apply(found)

        # The next update replaces that backup.
        self.zip, self.manifest = build("1.1.0"), {"tag": "v1.1.0"}
        self.apply(self.check())
        self.assertEqual((self.home / "frameplayerx.frame-control-backup/VERSION").read_text(), "1.0.0\n")
        self.assertEqual((self.folder / "my-videos.txt").read_text(), "mine")

    def test_never_offers_an_older_version(self):
        (self.folder / "VERSION").write_text("1.1.0-beta.4")
        found = self.check()
        self.assertNotIn("token", found)
        self.assertIn("newer than the publisher's latest release", found["message"])

    def test_unknown_installed_version_says_so_and_same_files_change_nothing(self):
        (self.folder / "VERSION").unlink()
        self.assertIsNone(self.check()["current"])
        self.zip = build("1.0.0-beta.4")
        (self.folder / "VERSION").write_text("1.0.0-beta.4\n")
        found = self.check()
        before = snapshot_tree(self.home)
        self.assertIn("Nothing changed", self.apply(found)["message"])
        self.assertEqual(before, snapshot_tree(self.home))

    def test_pasted_link_is_checked_then_remembered(self):
        moved = self.home / "Apps/moon"
        moved.parent.mkdir(exist_ok=True)
        self.folder.rename(moved)
        (moved / "frameplayerx.sh").rename(moved / "moon.sh")
        self.shortcut(moved / "moon.sh", "Moon", 3200000302)
        self.item = self.import_app("Moon")
        self.zip = build("1.0.0", exe="moon.sh")
        self.manifest = {"file": {"exe": "frameplayerx/moon.sh"}, "top": {"version": "1.0.0"}}
        listed = lambda: next(x for x in server.imported_action({"action": "refresh"})["items"] if x["id"] == self.item)
        self.refuses("Paste the app's install link", self.check)
        self.manifest["file"]["exe"] = "frameplayerx/other.sh"
        self.refuses("different app", lambda: self.check(link=OTHER))
        self.assertEqual(listed()["update"], {"link": "", "builtin": False})
        self.manifest["file"]["exe"] = "frameplayerx/moon.sh"
        self.check(link="frame-control://install?manifest=" + OTHER.replace(":", "%3A").replace("/", "%2F"))
        self.assertEqual(listed()["update"], {"link": OTHER, "builtin": False})
        self.assertEqual(self.check()["available"], "1.0.0")
        self.fetched.assert_called_with(OTHER, False)

    def test_manifest_must_name_a_zip_its_hash_and_the_program(self):
        for change in ({"sha256": None}, {"exe": None}, {"url": "https://apps.example.org/app.apk"}):
            self.manifest = {"file": change}
            self.refuses("can't be used for updates", self.check)

    def test_only_native_shortcuts_in_the_home_folder_can_update(self):
        rows = [({}, True), ({"kind": "flatpak"}, False), ({"status": "stale"}, False),
                ({"launcher": {"method": "steam_shortcut", "target": "/run/media/card/app/run.sh"}}, False),
                ({"launcher": {"method": "none"}}, False)]
        for change, expected in rows:
            item = {"kind": "shortcut", "status": "ready",
                    "launcher": {"method": "steam_shortcut", "target": "~/app/run.sh"}, **change}
            self.assertEqual(bool(frame_existing._update_source(item)), expected, change)

    def test_running_app_is_left_alone(self):
        found = self.check()
        app = subprocess.Popen(["sleep", "60"], cwd=self.folder)
        self.addCleanup(app.wait)
        self.addCleanup(app.kill)
        self.refuses("is running", lambda: self.apply(found))

    def test_changed_headset_device_or_folder_stops_before_the_swap(self):
        found = self.check()
        self.device = "unit-b"
        self.refuses("not registered|changed", lambda: self.apply(found))
        self.device = "unit-a"
        found = self.check()
        copy = self.home / "copy"
        shutil.copytree(self.folder, copy, symlinks=True)
        self.folder.rename(self.home / "moved")
        copy.rename(self.folder)
        self.refuses("changed", lambda: self.apply(found))
        found = self.check()
        (self.hs["etc"] / "machine-id").write_text("another-headset")
        self.refuses("not registered|changed", lambda: self.apply(found))
        self.assertLessEqual(self.download.call_count, 1)

    def test_bad_packages_leave_the_installed_app(self):
        def raw(*entries):
            out = io.BytesIO()
            with zipfile.ZipFile(out, "w") as z:
                for name, mode in (("frameplayerx/frameplayerx.sh", stat.S_IFREG | 0o755), *entries):
                    info = zipfile.ZipInfo(name)
                    info.external_attr = mode << 16
                    z.writestr(info, "x")
            return out.getvalue()
        cases = [("unsafe path", raw(("frameplayerx/../../evil", stat.S_IFREG | 0o644))),
                 ("unsafe path", raw(("/evil", stat.S_IFREG | 0o644))),
                 ("link or an unsafe", raw(("frameplayerx/lib", stat.S_IFLNK | 0o777))),
                 ("same name", raw(("frameplayerx/a", stat.S_IFREG | 0o644), ("frameplayerx/a/b", stat.S_IFREG | 0o644))),
                 ("laid out differently", build("1.0.0", top="frameplayerx/inner/")),
                 ("Couldn't finish", b"not a zip")]
        for pattern, data in cases:
            with self.subTest(pattern):
                self.zip = data
                self.refuses(pattern, lambda: self.apply(self.check()))

    def test_shared_folder_and_damaged_copy_are_refused(self):
        found = self.check()
        with mock.patch.object(frame_android, "_copy", side_effect=lambda s, d: (self.home / d).write_bytes(b"cut")):
            self.refuses("damaged", lambda: self.apply(found))
        for n in range(12):
            (self.folder / f"holiday{n}.mp4").write_text("video")
        self.refuses("holds other files", lambda: self.apply(self.check()))

    def test_change_during_the_update_and_failed_swap_restore_everything(self):
        real = release._REMOTE
        for pattern, old, new in (
                ("changed", "        os.sync()\n", '        open(os.path.join(ROOT, "save"), "w").close(); os.unlink(os.path.join(ROOT, "save")); '
                                                   'os.utime(os.path.join(ROOT, "VERSION"), (1, 1))\n'),
                ("Couldn't finish", "        exchange(staged, ROOT)\n", "        raise OSError(28, 'No space left on device')\n")):
            with self.subTest(pattern), mock.patch.object(release, "_REMOTE", real.replace(old, new)):
                self.assertNotEqual(release._REMOTE, real)
                self.refuses(pattern, lambda: self.apply(self.check()))
                self.assertFalse(list(self.home.glob(".frameplayerx.frame-update-*")))

    def test_background_job_reports_the_result(self):
        found = self.check()
        body = {"action": "apply-release", "id": self.item, "token": found["token"]}
        job = server.imported_action(body)["job"]
        for _ in range(200):
            state = server._jobs[job]
            if state.get("done"):
                break
            time.sleep(0.05)
        self.assertIsNone(state.get("error"))
        self.assertIn("Updated FramePlayerX", state["message"])
        with self.assertRaisesRegex(server.Failure, "expired"):
            server.imported_action(body)


if __name__ == "__main__":
    unittest.main()
