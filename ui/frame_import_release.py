"""Update an imported native app in place from its publisher's install manifest.

The manifest is the one behind "Install with Frame Control" links (docs/web-install.md).
check() reads it and the installed version, and changes nothing. apply() takes the token
check() returned, downloads the file it named and replaces the app's folder on the Frame.
See docs/import-existing.md. Python stdlib only, 3.9 compatible.
"""
import json
import os
import posixpath
import re
import secrets
import shlex
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlsplit

import frame_android
import frame_existing as existing
import frame_titles
import frame_webinstall
from frame_existing import ConflictError, FrameError, NotFoundError

TMP_PREFIX = "frame-import-update-"  # then the server's PID, for server.sweep_tmp
PLAN_TTL = 600
MAX_PLANS = 8
CHANGED = "The app, its launcher or the headset changed. Refresh status and check again."
RELEASE_TAG = re.compile(r"/releases/download/([^/]+)/")
VERSION = re.compile(r"v?(\d{1,9})\.(\d{1,9})(?:\.(\d{1,9}))?(?:-([0-9A-Za-z.-]{1,64}))?(?:\+[0-9A-Za-z.-]{1,64})?", re.ASCII)

_plans = {}
_lock = threading.Lock()


def clear_plans():
    with _lock:
        _plans.clear()


def version_key(text):
    """Semantic version order, or None. 1.0.0 is newer than its betas, beta.10 than beta.9."""
    m = VERSION.fullmatch(text.strip()) if isinstance(text, str) else None
    if not m:
        return None
    pre = [(0, int(p), "") if p.isdigit() else (1, 0, p) for p in m[4].split(".")] if m[4] else []
    return int(m[1]), int(m[2]), int(m[3] or 0), not pre, pre


def manifest_url(link):
    """The manifest's https URL, from itself or from a frame-control://install?manifest= link."""
    link = link.strip() if isinstance(link, str) else ""
    try:
        u = urlsplit(link)
        if u.scheme.lower() == "frame-control":
            query = parse_qs(u.query)
            link = query["manifest"][0] if u.netloc == "install" and list(query) == ["manifest"] else ""
    except ValueError:
        link = ""
    if not link:
        raise FrameError("Paste the app's install link. It starts with frame-control://install?manifest= or https://")
    return link


# Runs on the Frame. Paths come from the reconciled import, never from the manifest or the page.
_REMOTE = r'''
import ctypes, fcntl, filecmp, glob, hashlib, json, os, posixpath, shutil, stat, sys, tempfile, zipfile

HOME = os.path.realpath(os.path.expanduser("~"))
ROOT = os.path.join(HOME, root)
CHANGED = "The app or headset changed. Refresh status and check again."

def require(ok, message=CHANGED):
    if not ok:
        sys.exit(message)

def check_app():
    with open("/etc/machine-id") as f:
        mid = f.read().strip()
    require(hashlib.sha256(("frame-control-headset:" + mid).encode()).hexdigest()[:16] == headset)
    require(os.path.realpath(ROOT) == ROOT and os.path.isdir(ROOT) and not os.path.ismount(ROOT))
    st = os.lstat(ROOT)
    require(st.st_uid == os.getuid())
    launcher = os.path.join(ROOT, exe)
    require(os.path.isfile(launcher) and not os.path.islink(launcher))
    return [st.st_dev, st.st_ino]

def is_running():
    for pid in filter(str.isdigit, os.listdir("/proc")):
        for name in ("exe", "cwd"):
            try:
                path = os.readlink("/proc/%s/%s" % (pid, name))
            except OSError:
                continue
            if (path + "/").startswith(ROOT + "/"):
                return True
    return False

def installed_version():
    try:
        with open(os.path.join(ROOT, "VERSION"), encoding="utf-8") as f:
            return f.read(200).strip()
    except (OSError, ValueError):
        return ""

def installed_files():
    """Everything in the folder, by relative path: enough to notice a change."""
    found, device = {}, os.lstat(ROOT).st_dev
    def fail(error):
        raise error
    for folder, dirs, files in os.walk(ROOT, onerror=fail):
        for name in dirs + files:
            path = os.path.join(folder, name)
            st = os.lstat(path)
            require(st.st_dev == device, "Another drive is connected inside the app's folder. Use the app's own installer.")
            found[os.path.relpath(path, ROOT)] = (st.st_mode, st.st_size, st.st_mtime_ns, st.st_ino)
    return found

def package(z):
    """{relative path: entry} for the files, without the ZIP's single top folder."""
    entries, total = {}, 0
    infos = z.infolist()
    require(len(infos) <= max_entries, "The download has too many files.")
    for info in infos:
        name, kind = info.filename, stat.S_IFMT(info.external_attr >> 16)
        path = posixpath.normpath(name)
        require(not name.startswith("/") and "\\" not in name and path.split("/")[0] != ".."
                and kind in (0, stat.S_IFREG, stat.S_IFDIR), "The download has a link or an unsafe path in it.")
        if info.is_dir() or path == ".":
            continue
        require(path not in entries, "The download has the same file twice.")
        entries[path] = info
        total += info.file_size
    require(total <= max_unpacked, "The download is too large when unpacked.")
    tops = {p.split("/")[0] for p in entries}
    if len(tops) == 1 and all("/" in p for p in entries):
        entries = {p.split("/", 1)[1]: i for p, i in entries.items()}
    for path in entries:
        parts = path.split("/")
        require(not any("/".join(parts[:n]) in entries for n in range(1, len(parts))),
                "The download has a file and a folder with the same name.")
    require(exe in entries, "The download is laid out differently from the installed app. Use the app's own installer.")
    return entries, total

def unpack(z, entries, dest):
    for path, info in entries.items():
        target = os.path.join(dest, path)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with z.open(info) as src, open(target, "xb") as out:
            shutil.copyfileobj(src, out, 1 << 20)
        mode = (info.external_attr >> 16) & 0o777
        os.chmod(target, (mode or 0o644) | 0o600 | (0o111 if path == exe else 0))

def keep_added(entries, before, dest):
    """Copy what the new version doesn't have, so saves or settings in the folder aren't lost."""
    folders = {"/".join(p.split("/")[:n]) for p in entries for n in range(1, p.count("/") + 1)}
    for path, (mode, *_rest) in before.items():
        parts = path.split("/")
        if path in entries or path in folders or any("/".join(parts[:n]) in entries for n in range(1, len(parts))):
            continue
        source, target = os.path.join(ROOT, path), os.path.join(dest, path)
        if stat.S_ISDIR(mode):
            os.makedirs(target, exist_ok=True)
        elif stat.S_ISLNK(mode) or stat.S_ISREG(mode):
            os.makedirs(os.path.dirname(target), exist_ok=True)
            shutil.copy2(source, target, follow_symlinks=False)

def exchange(a, b):
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.renameat2(-100, os.fsencode(a), -100, os.fsencode(b), 2):  # AT_FDCWD, RENAME_EXCHANGE
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))

def update():
    archive_path = os.path.join(HOME, archive)
    parent, name = os.path.split(ROOT)
    staged, old = None, False
    lock = os.open(ROOT, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        require(check_app() == stamp)
        require(not is_running(), "The app is running. Close it, then check again.")
        digest = hashlib.sha256()
        with open(archive_path, "rb") as f:
            for block in iter(lambda: f.read(1 << 20), b""):
                digest.update(block)
        require(digest.hexdigest() == sha256, "The download was damaged on the way to the headset. Try again.")
        with zipfile.ZipFile(archive_path) as z:
            entries, size = package(z)
            now, new = set(os.listdir(ROOT)), {p.split("/")[0] for p in entries}
            require(len(now - new) <= len(now & new),
                    "The app's folder holds other files too. Use the app's own installer.")
            before = installed_files()
            size += sum(s for p, (m, s, *_r) in before.items() if stat.S_ISREG(m) and p not in entries)
            require(shutil.disk_usage(parent).free > size + size // 20 + (256 << 20),
                    "Not enough free space on the Frame. Free some up, then check again.")
            for left in glob.glob(os.path.join(glob.escape(parent), "." + glob.escape(name) + ".frame-update-*")):
                shutil.rmtree(left, ignore_errors=True)
            staged = tempfile.mkdtemp(prefix="." + name + ".frame-update-", dir=parent)
            unpack(z, entries, staged)
        if all(p in before and stat.S_ISREG(before[p][0])
               and filecmp.cmp(os.path.join(ROOT, p), os.path.join(staged, p), shallow=False) for p in entries):
            return "same"
        keep_added(entries, before, staged)
        os.chmod(staged, stat.S_IMODE(os.lstat(ROOT).st_mode))
        os.sync()
        require(check_app() == stamp and installed_files() == before)
        require(not is_running(), "The app is running. Close it, then check again.")
        backup = ROOT + backup_suffix
        require(not os.path.lexists(backup) or (os.path.isdir(backup) and not os.path.islink(backup)))
        exchange(staged, ROOT)
        old = True
        # The new version is in place. Trouble with the backup mustn't look like a failed update.
        try:
            if os.path.lexists(backup):
                shutil.rmtree(backup)
            os.rename(staged, backup)
        except OSError:
            return "updated-no-backup"
        return "updated"
    finally:
        if staged and not old:
            shutil.rmtree(staged, ignore_errors=True)
        os.close(lock)

try:
    if archive:
        print(json.dumps({"result": update()}))
    else:
        print(json.dumps({"stamp": check_app(), "version": installed_version()}))
except BlockingIOError:
    sys.exit("This app is already being updated.")
except (OSError, zipfile.BadZipFile, RuntimeError, NotImplementedError) as e:
    sys.exit("Couldn't finish: " + (getattr(e, "strerror", None) or type(e).__name__) + ". Refresh status before you try again.")
'''
BACKUP_SUFFIX = ".frame-control-backup"


def _remote(app, archive=None, sha256=None, stamp=None, timeout=60):
    params = dict(headset=app["headset"], root=app["root"], exe=app["exe"], archive=archive, sha256=sha256,
                  stamp=stamp, backup_suffix=BACKUP_SUFFIX, max_entries=frame_titles.MAX_ENTRIES,
                  max_unpacked=frame_titles.MAX_UNPACKED)
    script = "".join(f"{key} = {value!r}\n" for key, value in params.items()) + _REMOTE
    try:
        return json.loads(frame_android.ssh("python3 -", input=script, timeout=timeout).strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise FrameError("The Frame's answer couldn't be read. Refresh status before you try again.") from None


def _live(item_id, device_id):
    """The import as it is on the connected Frame now, and that Frame's ID."""
    probe = existing.probe_frame()
    headset = existing._valid_headset_id(probe.get("headset_id"))
    saved = existing.saved_items_for(headset_id=headset, device_id=device_id)
    item = next((x for x in existing.reconcile_items(saved, probe) if x["id"] == item_id), None)
    if not item:
        raise NotFoundError("That imported app is not registered for this Frame.")
    if not headset or not item.get("update"):
        raise ConflictError("Frame Control can't update this app. Use the app's own installer.")
    return item, headset


def _app(item, headset, exe):
    """Where the app is, given the program's path in the publisher's ZIP."""
    parts = exe.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise FrameError("This install link doesn't say which program to run. Use the app's own installer.")
    inner = "/".join(parts[1:] or parts)  # without the ZIP's top folder
    target = item["launcher"]["target"][2:]  # "~/..."
    root = target[:-len(inner) - 1] if target.endswith("/" + inner) else ""
    if not root:
        raise FrameError("This install link is for a different app, or the app isn't in a folder of its own.")
    return {"headset": headset, "root": root, "exe": inner}


def check(item_id, link=None, device_id=None):
    """Compare the installed app with the publisher's latest release. Changes nothing on the Frame."""
    item, headset = _live(item_id, device_id)
    given = manifest_url(link) if link else None
    source = given or item["update"]["link"]
    if not source:
        raise FrameError("Paste the app's install link first.")
    try:
        release = frame_webinstall.plan(manifest=source)
    except frame_webinstall.WebInstallError as e:
        raise FrameError(str(e)) from e
    if not release["file"].lower().endswith(".zip") or not release["sha256"] or not release["exe"]:
        raise FrameError("This install link can't be used for updates. It needs a ZIP, its SHA-256 and the program to run.")
    app = _app(item, headset, release["exe"])
    found = _remote(app)
    if given:
        existing.save_update_link(item_id, given, headset, device_id)
    tag = RELEASE_TAG.search(urlsplit(release["url"]).path)
    available = release["version"] or (tag[1] if tag else "")
    new, current = version_key(available), version_key(found["version"])
    shown = {"name": item["name"], "current": found["version"][:64] if current else None,
             "available": available[:64] if new else None}
    if new and current and new <= current:
        same = "is up to date" if new == current else f"is newer than the publisher's latest release, {shown['available']}"
        return {**shown, "message": f"{item['name']} {shown['current']} {same}"}
    token = secrets.token_urlsafe(18)
    with _lock:
        while len(_plans) >= MAX_PLANS:
            _plans.pop(next(iter(_plans)))
        _plans[token] = {"created": time.monotonic(), "id": item_id, "device_id": device_id, "app": app,
                         "stamp": found["stamp"], "release": release, "target": item["launcher"]["target"],
                         "available": shown["available"]}
    return {**shown, "token": token, "folder": "~/" + app["root"], "backup": "~/" + app["root"] + BACKUP_SUFFIX,
            "host": release["host"], "size": release["size"],
            "message": f"{item['name']} {shown['available'] or 'update'} is available"}


def take(token, item_id):
    """The checked plan, once: the page can only install what it showed."""
    with _lock:
        plan = _plans.get(token) if isinstance(token, str) else None
        if not plan or plan["id"] != item_id or time.monotonic() - plan["created"] > PLAN_TTL:
            raise ConflictError("That check has expired. Check for updates again.")
        return _plans.pop(token)


def apply(plan, device_id=None, report=lambda stage, percent=None: None):
    app, release = plan["app"], plan["release"]

    def live():
        item, headset = _live(plan["id"], device_id)
        if device_id != plan["device_id"] or headset != app["headset"] or item["launcher"]["target"] != plan["target"]:
            raise ConflictError(CHANGED)
        if item.get("running"):
            raise ConflictError("The app is running. Close it, then check again.")
        return item

    name = live()["name"]
    archive = f".cache/frame-control-update-{secrets.token_hex(8)}.zip"
    with tempfile.TemporaryDirectory(prefix=f"{TMP_PREFIX}{os.getpid()}-") as tmp:
        report("Downloading", 0)
        try:
            path = frame_webinstall.download(
                release, tmp, progress=lambda done, total: report("Downloading", 100 * done / total if total else None))
        except frame_webinstall.WebInstallError as e:
            raise FrameError(str(e)) from e
        live()  # the download can take minutes
        report("Copying to the Frame")
        frame_android.ssh("mkdir -p ~/.cache")
        try:
            frame_android._copy(path, archive)
            report("Installing")
            result = _remote(app, archive, release["sha256"], plan["stamp"], timeout=1800)["result"]
        finally:
            try:
                frame_android.ssh("rm -f ~/" + shlex.quote(archive), timeout=30)
            except FrameError:
                pass  # the result above matters more than a leftover in ~/.cache
    if result == "same":
        return {"message": f"{name} already has this version. Nothing changed."}
    kept = (f"The previous version is in {posixpath.basename(app['root'])}{BACKUP_SUFFIX}, next to it."
            if result == "updated" else "The previous version couldn't be kept as a backup.")
    return {"message": f"Updated {name}{' to ' + plan['available'] if plan['available'] else ''}. {kept}"}
