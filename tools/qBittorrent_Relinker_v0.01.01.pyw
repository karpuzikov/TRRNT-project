"""Bulk relinker for a local qBittorrent 5.x instance. Windows GUI with PySide6."""
import http.client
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

VERSION = "0.01.01"
RED = {"error", "missingFiles"}
STATE = Path(os.getenv("APPDATA") or Path.home()) / "qBittorrentRelinker"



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
        body = urlencode(fields)
        headers = dict(self.headers, **{"Content-Type": "application/x-www-form-urlencoded"})
        self.conn.request("POST", "/api/v2/" + endpoint, body, headers)
        reply = self.conn.getresponse()
        data = reply.read().decode("utf-8", "replace")
        cookie = reply.getheader("Set-Cookie")
        if cookie:
            self.headers["Cookie"] = cookie.split(";", 1)[0]
        if reply.status in (401, 403):
            raise ValueError("Access denied. Enter the qBittorrent Web UI credentials and check its access settings.")
        if reply.status not in (200, 204):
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
    best = None
    for base in candidates:
        gap = size_gap(base, files)
        if gap is None:
            continue
        if best is not None:
            return None, "Multiple matching locations"
        best = base, gap
    if best is None:
        return None, "No matching location within 1%"
    base, (diff, total) = best
    return base, f"Matched ({100 * diff / max(total, 1):.2f}% size gap)"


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
        self.run_button.clicked.connect(self.start)
        self.controls.append(self.run_button)
        bar.addWidget(self.run_button)
        bar.addStretch()
        self.table = Q.QTreeWidget()
        self.table.setColumnCount(3)
        self.table.setHeaderLabels(["Torrent", "Status", "New save folder"])
        self.table.setRootIsDecorated(False)
        self.table.setUniformRowHeights(True)
        self.table.setAlternatingRowColors(True)
        self.table.setColumnWidth(0, 300)
        self.table.setColumnWidth(1, 240)
        layout.addWidget(self.table)
        self.status = Q.QLabel("Matches within 1% are relinked and queued for a hash recheck.")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.timer = QtCore.QTimer(self)
        self.timer.timeout.connect(self.poll)
        self.timer.start(80)

    def closeEvent(self, event):
        if self.busy:
            self.status.setText("Wait for the current operation to finish before closing.")
            event.ignore()
        else:
            event.accept()

    def start(self):
        if self.busy:
            return
        self.items.clear()
        self.table.clear()
        cfg = dict(port=self.port.text(), user=self.user.text())
        self.busy = True
        for c in self.controls:
            c.setEnabled(False)
        self.status.setText("Connecting to qBittorrent...")
        threading.Thread(target=self.work, args=(cfg, self.pwd.text()), daemon=True).start()

    def emit(self, kind, *args):
        self.events.put((kind, args))

    def work(self, cfg, password):
        client = None
        try:
            STATE.mkdir(parents=True, exist_ok=True)
            (STATE / "settings.json").write_text(json.dumps(cfg), encoding="utf-8")
            client = Client(cfg["port"], cfg["user"], password)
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
                target, reason = locate(files, hits)
                if target and old_payload(t, files, target):
                    target, reason = None, "Files remain at old location"
                if target and t.get("download_path") and Path(t["download_path"]) != target and t.get("progress", 0) < 1:
                    target, reason = None, "Separate incomplete folder"
                if target:
                    plan[t["hash"]] = (t, files, target)
            except OSError as exc:
                target, reason = None, f"File access error: {exc.strerror}"
            self.emit("row", t, reason, target)
        self.emit("status", f"{len(dead)} errored or missing-files torrents. {len(plan)} ready. Scan access errors: {errors}.")

        return plan, errors

    def relink(self, client, plan, errors):
        count = 0
        interrupted = False
        log_path = STATE / "relink-history.jsonl"
        with log_path.open("a", encoding="utf-8", buffering=1) as log:
            for i, (h, (original, files, target)) in enumerate(plan.items(), 1):
                self.emit("status", f"Relinking {i} of {len(plan)}: {original['name']}")
                stage = "Before update"
                try:
                    rows = client.rows("info", hashes=h)
                    if not rows or rows[0]["state"] not in RED:
                        raise ValueError("Torrent state changed; scan again")
                    t = rows[0]
                    if any(t.get(k) != original.get(k) for k in ("save_path", "download_path", "auto_tmm")):
                        raise ValueError("Settings changed; scan again")
                    if manifest(client.rows("files", hash=h)) != files or size_gap(target, files) is None or old_payload(t, files, target):
                        raise ValueError("Files changed; scan again")
                    log.write(json.dumps(dict(time=time.time(), hash=h, name=t["name"], old=t["save_path"],
                                               new=str(target), auto_tmm=t.get("auto_tmm"), stage="planned")) + "\n")
                    client.call("torrents/stop", hashes=h)
                    stage = "After stop"
                    for _ in range(60):
                        info = client.rows("info", hashes=h)
                        if info and info[0]["state"] in {"stoppedDL", "stoppedUP", "pausedDL", "pausedUP", "missingFiles", "error"}:
                            break
                        time.sleep(0.25)
                    else:
                        raise ValueError("Stop not confirmed")
                    if Path(t["save_path"]) != target:
                        stage = "Location request"
                        client.call("torrents/setLocation", hashes=h, location=str(target))
                        for _ in range(60):
                            info = client.rows("info", hashes=h)
                            if info and Path(info[0]["save_path"]) == target and info[0]["state"] != "moving":
                                break
                            time.sleep(0.25)
                        else:
                            raise ValueError("Location unconfirmed; inspect qBittorrent")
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

    def poll(self):
        for _ in range(500):
            try:
                kind, args = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "row":
                t, reason, target = args
                values = (t["name"], reason, str(target or ""))
                item = self.items.get(t["hash"])
                if item is None:
                    item = Q.QTreeWidgetItem(self.table)
                    self.items[t["hash"]] = item
                for column, value in enumerate(values):
                    item.setText(column, value)
                    item.setToolTip(column, value)
            elif kind in ("status", "error"):
                self.status.setText(args[0])
            elif kind == "done":
                self.busy = False
                for c in self.controls:
                    c.setEnabled(True)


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
