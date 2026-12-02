"""Bulk relinker for a local qBittorrent 5.x instance. Windows GUI with PySide6."""
import http.client
import base64
import hashlib
import uuid
from ctypes import wintypes
import json
import os
import queue
import re
import stat
import threading
import time
from collections import defaultdict
from pathlib import Path, PureWindowsPath
from urllib.parse import urlencode
import ctypes
import subprocess
import sys


def load_qt():
    try:
        from PySide6 import QtCore, QtWidgets
    except ModuleNotFoundError as exc:
        if exc.name != "PySide6":
            raise
        answer = ctypes.windll.user32.MessageBoxW(
            None, "Install PySide6 for this Python and open the relinker?",
            "qBittorrent Relinker", 0x24)
        if answer != 6:
            sys.exit()
        subprocess.run([sys.executable, "-m", "pip", "install", "PySide6"],
                       creationflags=subprocess.CREATE_NO_WINDOW, check=True)
        from PySide6 import QtCore, QtWidgets
    return QtCore, QtWidgets


try:
    QtCore, Q = load_qt()
except Exception as exc:
    ctypes.windll.user32.MessageBoxW(None, str(exc), "Unable to open qBittorrent Relinker", 0x10)
    raise

from PySide6.QtGui import QColor

VERSION = "0.01.07"
RED = {"error", "missingFiles"}
STATE = Path(os.getenv("APPDATA") or Path.home()) / "qBittorrentRelinker"
STAGING = STATE / "imports"
STOPPED = {"stoppedDL", "stoppedUP", "pausedDL", "pausedUP", "missingFiles", "error"}


class Blob(ctypes.Structure):
    _fields_ = [("length", wintypes.DWORD), ("data", ctypes.c_void_p)]


def protect(data, decrypt=False):
    buf = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.addressof(buf))
    result = Blob()
    crypt = ctypes.windll.crypt32
    fn = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    if not fn(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(result.data, result.length)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(result.data))


def torrent_ids(data):
    # Hash the original bencoded info dictionary, preserving its exact bytes.
    def string(pos):
        colon = data.index(b":", pos, pos + 22)
        length = data[pos:colon]
        if not length.isdigit():
            raise ValueError("Invalid string length")
        end = colon + 1 + int(length)
        if end > len(data):
            raise ValueError("Truncated torrent")
        return colon + 1, end

    def skip(pos, depth=0):
        if depth > 100:
            raise ValueError("Torrent metadata nested too deeply")
        kind = data[pos:pos + 1]
        if kind in (b"d", b"l"):
            pos += 1
            while data[pos:pos + 1] != b"e":
                if kind == b"d":
                    _, pos = string(pos)
                pos = skip(pos, depth + 1)
            return pos + 1
        if kind == b"i":
            end = data.index(b"e", pos + 1)
            int(data[pos + 1:end])
            return end + 1
        return string(pos)[1]

    if not data.startswith(b"d"):
        raise ValueError("Invalid torrent metadata")
    pos = 1
    while data[pos:pos + 1] != b"e":
        start, end = string(pos)
        pos = skip(end)
        if data[start:end] == b"info" and data[end:end + 1] == b"d":
            info = memoryview(data)[end:pos]
            v2 = hashlib.sha256(info).hexdigest()
            return (hashlib.sha1(info).hexdigest(), v2, v2[:40])
    raise ValueError("Missing torrent info")



class Client:
    def __init__(self, port, username, password):
        self.conn = http.client.HTTPConnection("127.0.0.1", int(port), timeout=20)
        self.headers = {"Referer": f"http://127.0.0.1:{int(port)}/"}
        try:
            if username or password:
                result = self.call("auth/login", username=username, password=password)
                if result.strip() not in ("", "Ok."):
                    raise ValueError("Login failed. Check your Web UI username and password.")
            version = self.call("app/version").strip()
            if not re.match(r"^v?5\.", version):
                raise ValueError("This tool requires qBittorrent 5.x.")
        except Exception:
            self.conn.close()
            raise

    def call(self, endpoint, **fields):
        return self.request(endpoint, urlencode(fields), "application/x-www-form-urlencoded")

    def add_stopped(self, data, stage):
        boundary = uuid.uuid4().hex
        fields = dict(stopped="true", paused="true", autoTMM="false", useDownloadPath="false",
                      savepath=str(stage), contentLayout="Original", skip_checking="false")
        parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
                 for k, v in fields.items()]
        parts.extend([f'--{boundary}\r\nContent-Disposition: form-data; name="torrents"; filename="import.torrent"\r\nContent-Type: application/x-bittorrent\r\n\r\n'.encode(),
                      data, f"\r\n--{boundary}--\r\n".encode()])
        result = self.request("torrents/add", b"".join(parts), "multipart/form-data; boundary=" + boundary)
        if result.strip() == "Fails.":
            raise ValueError("qBittorrent rejected this torrent")

    def request(self, endpoint, body, content_type):
        headers = dict(self.headers, **{"Content-Type": content_type})
        self.conn.request("POST", "/api/v2/" + endpoint, body, headers)
        reply = self.conn.getresponse()
        data = reply.read().decode("utf-8", "replace")
        cookie = reply.getheader("Set-Cookie")
        if cookie:
            self.headers["Cookie"] = cookie.split(";", 1)[0]
        if reply.status in (401, 403):
            raise ValueError("Access denied. Enter the qBittorrent Web UI credentials and check its access settings.")
        if not 200 <= reply.status < 300:
            raise RuntimeError(f"{endpoint}: HTTP {reply.status} {data[:150]}")
        return data

    def rows(self, endpoint, **fields):
        return json.loads(self.call("torrents/" + endpoint, **fields))


def manifest(rows):
    files = []
    for row in rows:
        name = PureWindowsPath(row["name"])
        if (name.anchor or not name.parts or ".." in name.parts
                or any(":" in part or part.endswith((" ", ".")) for part in name.parts)):
            raise ValueError("Unsupported file path")
        files.append((Path(*name.parts), int(row["size"]), row["priority"] != 0))
    return files


# Compare only the files selected in qBittorrent. Sum absolute differences so
# an oversized file cannot compensate for a missing or undersized one.
MAX_GAP_PERCENT = 1


def local_drives():
    roots = set()
    mask = ctypes.windll.kernel32.GetLogicalDrives()
    for n in range(26):
        if mask & (1 << n):
            roots.add(Path(chr(65 + n) + ":/"))
    if hasattr(os, "listvolumes"):
        for volume in os.listvolumes():
            try:
                mounts = [Path(m) for m in os.listmounts(volume)]
            except OSError:
                continue
            if mounts and not roots.intersection(mounts):
                roots.add(min(mounts, key=lambda p: len(p.parts)))
    drives = [p for p in sorted(roots) if ctypes.windll.kernel32.GetDriveTypeW(str(p).rstrip("\\\\") + "\\\\") in (2, 3)]
    if not drives:
        raise OSError("Windows reported no connected local drives.")
    return drives


def index_files(roots, needed, status):
    hits = defaultdict(set)
    errors = 0
    last_update = 0
    for root in roots:
        pending = [root]
        while pending:
            parent = pending.pop()
            if time.monotonic() - last_update >= 0.25:
                status(f"Searching {parent}")
                last_update = time.monotonic()
            try:
                with os.scandir(parent) as entries:
                    for entry in entries:
                        try:
                            is_dir = entry.is_dir(follow_symlinks=False)
                            key = (entry.name.casefold(), is_dir)
                            if is_dir:
                                if entry.name == STAGING.name and parent == STAGING.parent:
                                    continue
                                if entry.stat(follow_symlinks=False).st_file_attributes & 0x400:
                                    continue
                                pending.append(Path(entry.path))
                            if key in needed and (is_dir or entry.is_file(follow_symlinks=False)):
                                hits[key].add(parent)
                        except OSError:
                            errors += 1
            except OSError:
                errors += 1
    return hits, errors


def size_gap(base, files):
    gap = total = found = 0
    for rel, size, wanted in files:
        if not wanted:
            continue
        total += size
        p = base / rel
        try:
            info = p.stat()
        except (FileNotFoundError, NotADirectoryError):
            gap += size
            continue
        if not stat.S_ISREG(info.st_mode):
            return None
        gap += abs(info.st_size - size)
        found += 1
    return (gap, total) if found and gap * 100 <= total * MAX_GAP_PERCENT else None


def search_keys(files):
    return {(p.parts[0].casefold(), len(p.parts) > 1) for p, _, wanted in files if wanted}


def locate(files, hits):
    candidates = set()
    for key in search_keys(files):
        candidates.update(hits.get(key, ()))
    matches = []
    for base in candidates:
        gap = size_gap(base, files)
        if gap is None:
            continue
        matches.append((base, gap))
    matches.sort(key=lambda m: (m[1][0], m[0]))
    if len(matches) > 1:
        return None, "Multiple matching locations", matches
    if not matches:
        return None, "No matching location within 1%", []
    base, (diff, total) = matches[0]
    return base, f"Matched ({100 * diff / max(total, 1):.2f}% size gap)", []


def old_payload(torrent, files, target):
    for key in ("save_path", "download_path"):
        if not torrent.get(key):
            continue
        base = Path(torrent[key])
        if not base.is_absolute():
            return True
        if base == target:
            continue
        for rel, _, _ in files:
            for p in (base / rel, base / (str(rel) + ".!qB"), base / rel.parent / ".unwanted" / rel.name):
                try:
                    p.lstat()
                except FileNotFoundError:
                    continue
                return True
        if (base / ("." + torrent["hash"] + ".parts")).exists():
            return True
    return False


class App(Q.QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"qBittorrent Relinker v{VERSION}")
        self.resize(920, 540)
        self.events = queue.Queue()
        self.busy = False
        self.items = {}
        self.choices = {}
        try:
            cfg = json.loads((STATE / "settings.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cfg = {}
        layout = Q.QVBoxLayout(self)
        connection = Q.QHBoxLayout()
        layout.addLayout(connection)
        self.port = Q.QLineEdit(str(cfg.get("port", "8080")))
        self.port.setMaximumWidth(70)
        self.user = Q.QLineEdit(cfg.get("user", ""))
        self.pwd = Q.QLineEdit()
        self.pwd.setEchoMode(Q.QLineEdit.EchoMode.Password)
        try:
            if cfg.get("secret"):
                self.pwd.setText(protect(base64.b64decode(cfg["secret"]), decrypt=True).decode())
        except (ValueError, OSError):
            pass
        self.controls = [self.port, self.user, self.pwd]
        for name, field in zip(("Local port", "Username", "Password"), self.controls):
            label = Q.QLabel(name)
            label.setBuddy(field)
            field.setAccessibleName(name)
            connection.addWidget(label)
            connection.addWidget(field)
        bar = Q.QHBoxLayout()
        layout.addLayout(bar)
        self.run_button = Q.QPushButton("Scan all drives and relink")
        self.run_button.clicked.connect(lambda: self.start())
        self.controls.append(self.run_button)
        bar.addWidget(self.run_button)
        importer = Q.QPushButton("Import .torrent folder...")
        importer.clicked.connect(self.choose_import)
        self.controls.append(importer)
        bar.addWidget(importer)
        bar.addStretch()
        filters = Q.QHBoxLayout()
        layout.addLayout(filters)
        self.search = Q.QLineEdit()
        self.search.setPlaceholderText("Search results")
        self.status_filter = Q.QComboBox()
        self.status_filter.addItems(["All statuses", "Waiting", "Matched", "Recheck requested",
                                     "No match", "Removed", "Multiple matches", "Needs attention"])
        self.status_filter.setAccessibleName("Filter by result status")
        self.path_filter = Q.QLineEdit()
        self.path_filter.setPlaceholderText("Filter by drive or folder")
        for field in (self.search, self.path_filter):
            field.setAccessibleName(field.placeholderText())
            field.setClearButtonEnabled(True)
        filters.addWidget(self.search, 2)
        filters.addWidget(self.status_filter)
        filters.addWidget(self.path_filter, 1)
        self.count = Q.QLabel("0 / 0")
        self.count.setToolTip("Visible results / total results")
        filters.addWidget(self.count)
        self.visible_count = 0
        self.search.textChanged.connect(self.filter_all)
        self.path_filter.textChanged.connect(self.filter_all)
        self.status_filter.currentIndexChanged.connect(self.status_changed)
        self.table = Q.QTreeWidget()
        self.views = Q.QTabBar()
        self.views.setExpanding(False)
        self.views.addTab("Choose a folder (0)")
        self.views.addTab("Other results (0)")
        self.views.currentChanged.connect(self.view_changed)
        layout.addWidget(self.views)
        self.table.setHeaderHidden(True)
        self.table.setRootIsDecorated(False)
        self.table.setIndentation(0)
        self.table.setItemsExpandable(False)
        self.table.setExpandsOnDoubleClick(False)
        self.table.installEventFilter(self)
        self.table.setContextMenuPolicy(QtCore.Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self.copy_menu)
        self.table.viewport().installEventFilter(self)
        layout.addWidget(self.table)
        self.status = Q.QLabel("Matches within 1% are relinked and queued for a hash recheck.")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.timer = QtCore.QTimer(self)
        self.timer.timeout.connect(self.poll)
        self.timer.start(80)

    def eventFilter(self, obj, event):
        if obj is self.table and event.type() == QtCore.QEvent.Type.KeyPress:
            if (event.key() == QtCore.Qt.Key.Key_C
                    and event.modifiers() == QtCore.Qt.KeyboardModifier.ControlModifier):
                self.copy_name(self.table.currentItem())
                return True
        if event.type() == QtCore.QEvent.Type.Resize and obj is self.table.viewport():
            for strip in self.choices.values():
                self.arrange_paths(strip)
        return super().eventFilter(obj, event)

    def copy_name(self, item):
        if item:
            item = item.parent() or item
            Q.QApplication.clipboard().setText(item.data(0, QtCore.Qt.ItemDataRole.UserRole + 1))

    def copy_menu(self, pos):
        item = self.table.itemAt(pos)
        if item:
            menu = Q.QMenu(self)
            menu.addAction("Copy torrent name", lambda: self.copy_name(item))
            menu.exec(self.table.viewport().mapToGlobal(pos))

    def arrange_paths(self, strip):
        grid = strip.layout()
        width = max(60, self.table.viewport().width() - 12)
        while grid.count():
            line = grid.takeAt(0).layout()
            while line.count():
                line.takeAt(0)
        used = height = 0
        for button in strip.buttons:
            path = button.accessibleName()
            metrics = button.fontMetrics()
            label = metrics.elidedText(path, QtCore.Qt.TextElideMode.ElideMiddle, max(1, width - 24))
            button.setText(label.replace("&", "&&"))
            size = min(width, metrics.horizontalAdvance(label) + 24)
            button.setFixedWidth(size)
            if not used or used + 6 + size > width:
                line = Q.QHBoxLayout()
                line.setSpacing(6)
                line.setAlignment(QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter)
                grid.addLayout(line)
                height += button.height() + 2
                used = 0
            line.addWidget(button)
            used += size + 6
        strip.item.setSizeHint(0, QtCore.QSize(1, height + 2))

    def closeEvent(self, event):
        if self.busy:
            self.status.setText("Wait for the current operation to finish before closing.")
            event.ignore()
        else:
            event.accept()

    def choose_import(self):
        folder = Q.QFileDialog.getExistingDirectory(self, "Folder containing .torrent files")
        if folder:
            self.start(Path(folder))

    def start(self, folder=None, selection=None):
        if self.busy:
            return
        if selection is None:
            self.items.clear()
            self.choices.clear()
            self.table.clear()
            self.views.setTabText(0, "Choose a folder (0)")
            self.views.setTabText(1, "Other results (0)")
            self.visible_count = 0
            self.count.setText("0 / 0")
            self.scan_port = self.port.text()
        elif self.port.text() != self.scan_port:
            self.status.setText("Restore the scanned port or start a new scan.")
            return
        cfg = dict(port=self.port.text(), user=self.user.text())
        self.busy = True
        for c in self.controls:
            c.setEnabled(False)
        for button in self.choices.values():
            button.setEnabled(False)
        self.status.setText("Connecting to qBittorrent...")
        threading.Thread(target=self.work, args=(cfg, self.pwd.text(), folder, selection), daemon=True).start()

    def emit(self, kind, *args):
        self.events.put((kind, args))

    def work(self, cfg, password, folder, selection=None):
        client = None
        try:
            STATE.mkdir(parents=True, exist_ok=True)
            client = Client(cfg["port"], cfg["user"], password)
            if password:
                cfg["secret"] = base64.b64encode(protect(password.encode())).decode("ascii")
            tmp = STATE / (uuid.uuid4().hex + ".tmp")
            tmp.write_text(json.dumps(cfg), encoding="utf-8")
            tmp.replace(STATE / "settings.json")
            if selection is not None:
                torrent, files, target, imported = selection
                self.relink(client, {torrent["hash"]: (torrent, files, target)}, 0, imported)
                return
            if folder is not None:
                self.import_folder(client, folder)
                return
            plan, errors = self.scan(client)
            if plan:
                # The drive search can outlast the Web UI's keep-alive timeout.
                client.conn.close()
                self.relink(client, plan, errors)
        except Exception as exc:
            self.emit("error", str(exc))
        finally:
            if client:
                client.conn.close()
            self.emit("done")

    def import_folder(self, client, folder):
        paths = sorted(folder.rglob("*.torrent"))
        existing = {t["hash"].lower(): t for t in client.rows("info")}
        groups = []
        seen = set()
        skipped = removed = linked = attention = 0
        for i, path in enumerate(paths, 1):
            self.emit("status", f"Importing {i} of {len(paths)}: {path.name}")
            try:
                data = path.read_bytes()
                ids = torrent_ids(data)
                stage = STAGING / ids[1]
                t = next((existing[h] for h in ids if h in existing), None)
                if ids[1] in seen or (t and Path(t["save_path"]) != stage):
                    skipped += 1
                    continue
                if not t:
                    client.add_stopped(data, stage)
                for _ in range(60):
                    rows = client.rows("info", hashes="|".join(ids))
                    if rows and Path(rows[0]["save_path"]) != stage:
                        break
                    if rows and rows[0]["state"] in STOPPED:
                        break
                    time.sleep(0.25)
                else:
                    raise ValueError("Stopped import unconfirmed; retry the folder")
                t = rows[0]
                if Path(t["save_path"]) != stage or t.get("auto_tmm"):
                    skipped += 1
                    continue
                files = manifest(client.rows("files", hash=t["hash"]))
                if not search_keys(files):
                    raise ValueError("No selected files in torrent")
                seen.add(ids[1])
                groups.append((t, files))
                self.emit("row", t, "Waiting for drive scan", None)
            except (ValueError, RuntimeError, OSError) as exc:
                if isinstance(exc, (ConnectionError, TimeoutError)) or str(exc).startswith("Access denied"):
                    raise
                attention += 1
                self.emit("row", dict(name=path.name, hash=str(path)), str(exc), None)

        needed = {key for _, files in groups for key in search_keys(files)}
        hits, errors = index_files(local_drives(), needed, lambda s: self.emit("status", s)) if needed else ({}, 0)
        client.conn.close()
        plan = {}
        for t, files in groups:
            h = t["hash"]
            target = None
            try:
                target, reason, matches = locate(files, hits)
                if matches:
                    self.emit("row", t, reason, None, (files, matches, True))
                    attention += 1
                    continue
                if target:
                    plan[h] = (t, files, target)
                elif reason == "No matching location within 1%":
                    current = client.rows("info", hashes=h)
                    if (len(current) != 1 or current[0]["save_path"] != t["save_path"]
                            or current[0]["state"] not in STOPPED or current[0].get("auto_tmm")
                            or manifest(client.rows("files", hash=h)) != files):
                        raise ValueError("Import changed during scan; kept")
                    client.call("torrents/delete", hashes=h, deleteFiles="false")
                    for _ in range(40):
                        if not client.rows("info", hashes=h):
                            break
                        time.sleep(0.25)
                    else:
                        raise ValueError("Removal unconfirmed")
                    removed += 1
                    reason = "No match on scanned drives; removed"
            except (ValueError, OSError, RuntimeError) as exc:
                reason = str(exc)
            if not target and reason != "No match on scanned drives; removed":
                attention += 1
            self.emit("row", t, reason, target)
        if plan:
            linked = self.relink(client, plan, errors, imported=True)
        self.emit("status", f"{len(paths)} torrent files. {skipped} duplicates skipped. "
                  f"{linked} rechecks requested. {removed} unmatched removed. "
                  f"{attention + len(plan) - linked} need attention. Scan access errors: {errors}.")

    def scan(self, client):
        dead = [t for t in client.rows("info") if t["state"] in RED]
        needed = set()
        groups = []
        for i, t in enumerate(dead, 1):
            if i % 20 == 1:
                self.emit("status", f"Reading torrent {i} of {len(dead)}")
            try:
                files = manifest(client.rows("files", hash=t["hash"]))
                needed.update(search_keys(files))
                groups.append((t, files))
            except ValueError as exc:
                self.emit("row", t, str(exc), None)
        hits, errors = index_files(local_drives(), needed, lambda s: self.emit("status", s)) if needed else ({}, 0)
        plan = {}
        for t, files in groups:
            try:
                target, reason, matches = locate(files, hits)
                if matches:
                    self.emit("row", t, reason, None, (files, matches, False))
                    continue
                if target and old_payload(t, files, target):
                    target, reason = None, "Files remain at old location"
                if target:
                    plan[t["hash"]] = (t, files, target)
            except OSError as exc:
                target, reason = None, f"File access error: {exc.strerror}"
            self.emit("row", t, reason, target)
        self.emit("status", f"{len(dead)} errored or missing-files torrents. {len(plan)} ready. Scan access errors: {errors}.")

        return plan, errors

    def relink(self, client, plan, errors, imported=False):
        count = 0
        interrupted = False
        log_path = STATE / "relink-history.jsonl"
        with log_path.open("a", encoding="utf-8", buffering=1) as log:
            for i, (h, (original, files, target)) in enumerate(plan.items(), 1):
                self.emit("status", f"Relinking {i} of {len(plan)}: {original['name']}")
                stage = "Before update"
                try:
                    rows = client.rows("info", hashes=h)
                    if not rows or rows[0]["state"] not in (STOPPED if imported else RED):
                        raise ValueError("Torrent state changed; scan again")
                    t = rows[0]
                    if any(t.get(k) != original.get(k) for k in ("save_path", "download_path", "auto_tmm")):
                        raise ValueError("Settings changed; scan again")
                    separate = (t.get("download_path") and Path(t["download_path"]) != target
                                and (imported or t.get("progress", 0) < 1))
                    if manifest(client.rows("files", hash=h)) != files or size_gap(target, files) is None:
                        raise ValueError("Files changed; scan again")
                    if old_payload(t, files, target):
                        raise ValueError("Files remain at old location")
                    log.write(json.dumps(dict(time=time.time(), hash=h, name=t["name"], old=t["save_path"],
                                               new=str(target), old_download=t.get("download_path"),
                                               auto_tmm=t.get("auto_tmm"), stage="planned")) + "\n")
                    client.call("torrents/stop", hashes=h)
                    stage = "After stop"
                    for _ in range(60):
                        info = client.rows("info", hashes=h)
                        if info and info[0]["state"] in {"stoppedDL", "stoppedUP", "pausedDL", "pausedUP", "missingFiles", "error"}:
                            break
                        time.sleep(0.25)
                    else:
                        raise ValueError("Stop not confirmed")
                    if Path(t["save_path"]) != target or (separate and t.get("auto_tmm")):
                        stage = "Location request"
                        client.call("torrents/setLocation", hashes=h, location=str(target))
                        for _ in range(60):
                            info = client.rows("info", hashes=h)
                            if (info and Path(info[0]["save_path"]) == target and info[0]["state"] != "moving"
                                    and (not separate or not info[0].get("auto_tmm"))):
                                break
                            time.sleep(0.25)
                        else:
                            raise ValueError("Location unconfirmed; inspect qBittorrent")
                    if separate:
                        stage = "Updating incomplete folder"
                        client.call("torrents/setDownloadPath", id=h, path=str(target))
                        for _ in range(60):
                            info = client.rows("info", hashes=h)
                            if (info and Path(info[0]["download_path"]) == target
                                    and Path(info[0]["save_path"]) == target and info[0]["state"] != "moving"):
                                break
                            time.sleep(0.25)
                        else:
                            raise ValueError("Path change unconfirmed; inspect qBittorrent")
                    stage = "Recheck request"
                    client.call("torrents/recheck", hashes=h)
                    result = "Recheck requested"
                    count += 1
                except Exception as exc:
                    result = f"{stage}: {exc}"
                    interrupted = isinstance(exc, (ConnectionError, TimeoutError, http.client.HTTPException)) or str(exc).startswith("Access denied.")
                self.emit("row", original, result, target)
                log.write(json.dumps(dict(time=time.time(), hash=h, result=result)) + "\n")
                if interrupted:
                    break
        suffix = "Connection interrupted. Reconnect and scan again." if interrupted else "Check progress in qBittorrent before resuming."
        self.emit("status", f"Rechecks requested: {count} of {len(plan)}. Search access errors: {errors}. {suffix}")
        if len(plan) == 1:
            self.emit("status", f"{original['name']}  |  {result}  |  {target}")
        return count

    def filter_item(self, item):
        paths, group, searchable = item.data(0, QtCore.Qt.ItemDataRole.UserRole)
        query = self.search.text().casefold().strip().replace("/", "\\")
        path = self.path_filter.text().casefold().strip().replace("/", "\\")
        visible = ((self.views.currentIndex() == 0) == (group == "Multiple matches")
                   and query in searchable and any(path in p for p in paths)
                   and (self.status_filter.currentIndex() == 0 or self.status_filter.currentText() == group))
        item.setHidden(not visible)
        return int(visible)

    def status_changed(self):
        if self.status_filter.currentIndex():
            self.views.setCurrentIndex(0 if self.status_filter.currentText() == "Multiple matches" else 1)
        self.filter_all()

    def view_changed(self):
        if self.status_filter.currentIndex() and ((self.views.currentIndex() == 0)
                != (self.status_filter.currentText() == "Multiple matches")):
            self.status_filter.setCurrentIndex(0)
        self.filter_all()

    def filter_all(self):
        self.visible_count = sum(self.filter_item(item) for item in self.items.values())
        self.stripe_rows()
        self.count.setText(f"{self.visible_count} / {len(self.items)}")

    def stripe_rows(self):
        index = 0
        for h, item in self.items.items():
            if item.isHidden():
                continue
            color = QColor(("#22262d", "#2c3038")[index % 2])
            index += 1
            if item.background(0).color() != color:
                item.setBackground(0, color)
            strip = self.choices.get(h)
            if strip and strip.item.background(0).color() != color:
                strip.item.setBackground(0, color)

    def poll(self):
        changed = False
        for _ in range(500):
            try:
                kind, args = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "row":
                t, reason, target, *choices = args
                item = self.items.get(t["hash"])
                if item is None:
                    item = Q.QTreeWidgetItem(self.table)
                    self.items[t["hash"]] = item
                else:
                    self.visible_count -= int(not item.isHidden())
                paths = [str(v) for v in (target, t.get("save_path"), t.get("download_path"),
                                          t.get("content_path")) if v]
                if choices:
                    files, matches, imported = choices[0]
                    strip = Q.QWidget()
                    strip.buttons = []
                    strip.item = Q.QTreeWidgetItem(item)
                    grid = Q.QVBoxLayout(strip)
                    grid.setContentsMargins(4, 2, 4, 2)
                    grid.setSpacing(2)
                    strip.setStyleSheet("QWidget { background: transparent; } QPushButton { background: #323842; padding: 0px 5px; } QPushButton:hover { background: #414b59; }")
                    for base, (diff, total) in matches:
                        paths.append(str(base))
                        gap = "exact size" if diff == 0 else f"{diff:,} bytes difference ({100 * diff / max(total, 1):.2f}%)"
                        button = Q.QPushButton(strip)
                        button.setFixedHeight(button.fontMetrics().height() + 4)
                        button.setAccessibleName(str(base))
                        button.setToolTip(f"{base}\n{gap}")
                        button.clicked.connect(lambda checked=False, s=(t, files, base, imported): self.start(selection=s))
                        strip.buttons.append(button)
                    strip.setEnabled(not self.busy)
                    self.table.setItemWidget(strip.item, 0, strip)
                    item.setExpanded(True)
                    self.choices[t["hash"]] = strip
                    self.arrange_paths(strip)
                elif t["hash"] in self.choices and reason == "Recheck requested":
                    strip = self.choices.pop(t["hash"])
                    self.table.removeItemWidget(strip.item, 0)
                    item.removeChild(strip.item)
                elif t["hash"] in self.choices:
                    paths.extend(b.accessibleName() for b in self.choices[t["hash"]].buttons)
                detail = "" if reason == "Multiple matching locations" else reason
                if target and t["hash"] not in self.choices:
                    detail += f"   |   {target}"
                item.setData(0, QtCore.Qt.ItemDataRole.UserRole + 1, t["name"])
                item.setText(0, t["name"] + ("    |    " + detail if detail else ""))
                item.setTextAlignment(0, QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter)
                item.setToolTip(0, "\n".join(dict.fromkeys([t["name"], reason, *paths])))
                if t["hash"] in self.choices:
                    group = "Multiple matches"
                elif reason.startswith("Matched ("):
                    group = "Matched"
                else:
                    group = {"Waiting for drive scan": "Waiting", "Recheck requested": "Recheck requested",
                             "Multiple matching locations": "Multiple matches",
                             "No matching location within 1%": "No match",
                             "No match on scanned drives; removed": "Removed"}.get(reason, "Needs attention")
                paths = [p.casefold().replace("/", "\\") for p in paths] or [""]
                searchable = "\n".join([t["name"], reason, t["hash"], *paths]).casefold().replace("/", "\\")
                item.setData(0, QtCore.Qt.ItemDataRole.UserRole, (paths, group, searchable))
                self.visible_count += self.filter_item(item)
                changed = True
            elif kind in ("status", "error"):
                self.status.setText(args[0])
            elif kind == "done":
                self.busy = False
                if self.items and not self.choices and self.views.currentIndex() == 0:
                    self.views.setCurrentIndex(1)
                for c in self.controls:
                    c.setEnabled(True)
                for button in self.choices.values():
                    button.setEnabled(True)
        if changed:
            self.stripe_rows()
            self.views.setTabText(0, f"Choose a folder ({len(self.choices)})")
            self.views.setTabText(1, f"Other results ({len(self.items) - len(self.choices)})")
            self.count.setText(f"{self.visible_count} / {len(self.items)}")


def main():
    app = Q.QApplication(sys.argv)
    app.setStyle("Fusion")
    app.setStyleSheet("""
        QWidget { background: #1b1e23; color: #e8eaf0; }
        QLineEdit, QTreeWidget { background: #22262d; alternate-background-color: #292e36; }
        QPushButton, QHeaderView::section {
            background: #323842; padding: 5px 9px; border: 1px solid #464e59;
        }
        QPushButton:hover { background: #3f4855; }
        QPushButton:disabled { color: #898f99; }
    """)
    w = App()
    w.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
