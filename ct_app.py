#!/usr/bin/env python3
"""
CT Transfer — macOS desktop client for ct.point.py.

    pip install -r requirements.txt
    python3 ct_app.py
"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
from urllib.parse import urlparse

from PySide6.QtCore import QObject, QRectF, QRunnable, Qt, QThreadPool, QTimer, Signal
from PySide6.QtGui import QAction, QColor, QKeySequence, QPainter, QPainterPath, QPalette
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QDialog, QDialogButtonBox, QFileDialog,
    QFormLayout, QFrame, QHBoxLayout, QHeaderView, QInputDialog, QLabel, QLineEdit,
    QMainWindow, QMessageBox, QPushButton, QScrollArea, QSizePolicy, QSpinBox, QStyle,
    QToolBar, QToolButton, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget, QComboBox,
)

from ct_config import APP_NAME, AppSettings, KeyStore, config_dir
from ct_engine import PointClient, PointError, RemoteFile, Status, TransferManager

GREEN, BLUE, ORANGE, RED = QColor("#30d158"), QColor("#0a84ff"), QColor("#ff9f0a"), QColor("#ff453a")


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def human_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} PB"


def human_eta(sec) -> str:
    if sec is None:
        return ""
    sec = int(sec)
    if sec < 60:
        return f"{sec}s left"
    if sec < 3600:
        return f"{sec // 60}m {sec % 60:02d}s left"
    return f"{sec // 3600}h {sec % 3600 // 60:02d}m left"


def reveal_in_finder(path: str):
    if sys.platform == "darwin":
        if os.path.exists(path):
            subprocess.Popen(["open", "-R", path])
        else:
            subprocess.Popen(["open", os.path.dirname(path)])
    else:
        subprocess.Popen(["xdg-open", os.path.dirname(path)])


class _Signals(QObject):
    done = Signal(object)
    failed = Signal(str)
    progress = Signal(object)


class _Task(QRunnable):
    def __init__(self, fn, with_progress: bool):
        super().__init__()
        self.fn, self.with_progress = fn, with_progress
        self.signals = _Signals()

    def run(self):
        try:
            r = self.fn(self.signals.progress.emit) if self.with_progress else self.fn()
            self.signals.done.emit(r)
        except Exception as e:  # noqa: BLE001 — surfaced in the UI
            self.signals.failed.emit(str(e))


_running_tasks: set = set()


def run_bg(fn, on_done=None, on_fail=None, on_progress=None):
    """Run fn in a thread pool; callbacks fire on the GUI thread."""
    task = _Task(fn, on_progress is not None)
    _running_tasks.add(task)

    def cleanup(*_):
        _running_tasks.discard(task)

    if on_done:
        task.signals.done.connect(on_done)
    if on_fail:
        task.signals.failed.connect(on_fail)
    if on_progress:
        task.signals.progress.connect(on_progress)
    task.signals.done.connect(cleanup)
    task.signals.failed.connect(cleanup)
    QThreadPool.globalInstance().start(task)


def secondary_color(widget: QWidget) -> str:
    return widget.palette().color(QPalette.ColorRole.PlaceholderText).name()


# --------------------------------------------------------------------------- #
# Segmented progress bar: one segment per 64 MB part
# --------------------------------------------------------------------------- #
class PartsBar(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumHeight(12)
        self.setMaximumHeight(12)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.parts: list = []
        self.status = Status.PAUSED

    def set_data(self, parts, status):
        if parts != self.parts or status != self.status:
            self.parts, self.status = parts, status
            self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        clip = QPainterPath()
        clip.addRoundedRect(r, r.height() / 2, r.height() / 2)
        p.setClipPath(clip)

        track = self.palette().color(QPalette.ColorRole.Mid)
        track.setAlpha(70)
        p.fillRect(r, track)

        color = {Status.COMPLETED: GREEN, Status.FAILED: RED, Status.PAUSED: ORANGE,
                 Status.PAUSING: ORANGE}.get(self.status, BLUE)
        verified_color = GREEN if self.status != Status.FAILED else RED
        active_color = QColor(color).lighter(125)

        parts = self.parts or ([(1, 1, True, False)] if self.status == Status.COMPLETED else [])
        total = sum(pt[0] for pt in parts) or 1
        x, w = r.left(), r.width()
        gap = 2.0 if parts and w / len(parts) > 8 else 0.0
        sep = self.palette().color(QPalette.ColorRole.Base)
        for i, (length, done, verified, active) in enumerate(parts):
            seg = w * length / total
            frac = done / length if length else 1.0
            c = verified_color if verified else (active_color if active else color)
            p.fillRect(QRectF(x, r.top(), seg * frac, r.height()), c)
            if gap and i:
                p.fillRect(QRectF(x - gap / 2, r.top(), gap, r.height()), sep)
            x += seg
        p.end()


# --------------------------------------------------------------------------- #
# One row in the downloads list
# --------------------------------------------------------------------------- #
class TransferRow(QFrame):
    clicked = Signal(str)
    action = Signal(str, str)   # (transfer id, action)

    def __init__(self, tid: str, parent=None):
        super().__init__(parent)
        self.tid = tid
        self.setObjectName("transferRow")
        self.setProperty("selected", False)
        style = self.style()

        icon = QLabel()
        icon.setPixmap(style.standardIcon(QStyle.StandardPixmap.SP_FileIcon).pixmap(32, 32))
        icon.setFixedWidth(36)

        self.name = QLabel()
        f = self.name.font()
        f.setPointSize(f.pointSize() + 1)
        f.setBold(True)
        self.name.setFont(f)
        self.name.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
        self.percent = QLabel()
        self.percent.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.bar = PartsBar()
        self.info = QLabel()
        self.info.setStyleSheet(f"color: {secondary_color(self)};")

        top = QHBoxLayout()
        top.setSpacing(8)
        top.addWidget(self.name, 1)
        top.addWidget(self.percent)
        mid = QVBoxLayout()
        mid.setSpacing(5)
        mid.addLayout(top)
        mid.addWidget(self.bar)
        mid.addWidget(self.info)

        def tool(pixmap, tip, act):
            b = QToolButton()
            b.setIcon(style.standardIcon(pixmap))
            b.setToolTip(tip)
            b.setAutoRaise(True)
            b.clicked.connect(lambda: self.action.emit(self.tid, act))
            return b

        self.toggle = tool(QStyle.StandardPixmap.SP_MediaPause, "Pause", "toggle")
        self.restart_btn = tool(QStyle.StandardPixmap.SP_BrowserReload, "Restart from scratch", "restart")
        self.reveal_btn = tool(QStyle.StandardPixmap.SP_DirOpenIcon, "Show in Finder", "reveal")
        self.remove_btn = tool(QStyle.StandardPixmap.SP_DialogCloseButton, "Remove from list", "remove")

        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 10, 8, 10)
        lay.setSpacing(10)
        lay.addWidget(icon)
        lay.addLayout(mid, 1)
        for b in (self.toggle, self.restart_btn, self.reveal_btn, self.remove_btn):
            lay.addWidget(b)
        self._toggle_state = None

    def set_selected(self, sel: bool):
        if self.property("selected") != sel:
            self.setProperty("selected", sel)
            self.style().unpolish(self)
            self.style().polish(self)

    def mousePressEvent(self, e):
        self.clicked.emit(self.tid)
        super().mousePressEvent(e)

    def mouseDoubleClickEvent(self, e):
        self.action.emit(self.tid, "reveal")

    def update_from(self, s: dict):
        self.name.setText(s["name"])
        self.setToolTip(f"{s['server_url']}{'' if s['remote_path'].startswith('/') else '/'}"
                        f"{s['remote_path']}\n→ {s['local_path']}")
        size, done, st = s["size"], s["done"], s["status"]
        pct = 100.0 if size == 0 else done * 100.0 / size
        self.percent.setText(f"{pct:.1f}%" if st != Status.COMPLETED else "✓")
        self.bar.set_data(s["parts"], st)

        sizes = f"{human_size(done)} of {human_size(size)}"
        if st == Status.RUNNING:
            bits = [sizes, f"{human_size(s['speed'])}/s"]
            if s["eta"] is not None:
                bits.append(human_eta(s["eta"]))
            if s["active_parts"]:
                bits.append(f"parts {', '.join(str(i + 1) for i in s['active_parts'])} of {s['total_parts']}")
            text = "  •  ".join(bits)
        elif st == Status.QUEUED:
            text = f"Waiting…  •  {sizes}"
        elif st == Status.PAUSING:
            text = f"Pausing…  •  {sizes}"
        elif st == Status.PAUSED:
            text = f"Paused  •  {sizes}"
        elif st == Status.COMPLETED:
            text = f"Completed  •  {human_size(size)}  •  all {s['total_parts']} parts verified"
        else:
            text = f"Failed: {s['error']}"
        self.info.setText(text)
        self.info.setStyleSheet(f"color: {RED.name() if st == Status.FAILED else secondary_color(self)};")

        running = st in (Status.RUNNING, Status.QUEUED, Status.PAUSING)
        if self._toggle_state != running:
            self._toggle_state = running
            pm = QStyle.StandardPixmap.SP_MediaPause if running else QStyle.StandardPixmap.SP_MediaPlay
            self.toggle.setIcon(self.style().standardIcon(pm))
            self.toggle.setToolTip("Pause" if running else "Start / Resume")
        self.toggle.setEnabled(st != Status.COMPLETED)


# --------------------------------------------------------------------------- #
# Dialogs
# --------------------------------------------------------------------------- #
class ConnectDialog(QDialog):
    def __init__(self, parent, settings: AppSettings, keystore: KeyStore, session_keys: dict):
        super().__init__(parent)
        self.setWindowTitle("Connect to ct.point server")
        self.setMinimumWidth(480)
        self.settings, self.keystore, self.session_keys = settings, keystore, session_keys

        self.url = QComboBox()
        self.url.setEditable(True)
        self.url.addItems(settings.servers)
        self.url.setCurrentText(settings.last_server or "http://")
        self.url.currentTextChanged.connect(self._load_key)
        self.key = QLineEdit()
        self.key.setEchoMode(QLineEdit.EchoMode.Password)
        self.key.setPlaceholderText("Base64 AES key (same as --key on the server)")
        show = QCheckBox("Show")
        show.toggled.connect(lambda on: self.key.setEchoMode(
            QLineEdit.EchoMode.Normal if on else QLineEdit.EchoMode.Password))
        key_row = QHBoxLayout()
        key_row.addWidget(self.key, 1)
        key_row.addWidget(show)
        self.remember = QCheckBox("Remember key in Keychain" if sys.platform == "darwin" else "Remember key")
        self.remember.setChecked(True)
        self.result = QLabel()
        self.result.setWordWrap(True)

        form = QFormLayout()
        form.addRow("Server URL:", self.url)
        form.addRow("Key:", key_row)
        form.addRow("", self.remember)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Connect")
        self.test_btn = buttons.addButton("Test", QDialogButtonBox.ButtonRole.ActionRole)
        self.forget_btn = buttons.addButton("Forget Key", QDialogButtonBox.ButtonRole.ResetRole)
        self.test_btn.clicked.connect(self._test)
        self.forget_btn.clicked.connect(self._forget)
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)

        lay = QVBoxLayout(self)
        lay.addLayout(form)
        lay.addWidget(self.result)
        lay.addWidget(buttons)
        self._load_key(self.url.currentText())

    def _norm_url(self) -> str:
        # same normalisation PointClient applies, so keys/transfers match by URL
        raw = self.url.currentText().strip().rstrip("/")
        u = urlparse(raw)
        return f"{u.scheme}://{u.netloc}{u.path.rstrip('/')}" if u.scheme and u.netloc else raw

    def _load_key(self, url):
        url = url.strip().rstrip("/")
        key = self.session_keys.get(url) or (self.keystore.get(url) if url.startswith("http") else None)
        self.key.setText(key or "")

    def _client(self) -> PointClient | None:
        try:
            return PointClient(self._norm_url(), self.key.text())
        except ValueError as e:
            self._show(str(e), False)
            return None

    def _show(self, text, ok):
        self.result.setText(("✅ " if ok else "⚠️ ") + text)

    def _test(self):
        c = self._client()
        if not c:
            return
        self._show("Testing…", True)
        self.test_btn.setEnabled(False)

        def done(msg):
            self.test_btn.setEnabled(True)
            self._show(msg, True)

        def fail(msg):
            self.test_btn.setEnabled(True)
            self._show(msg, False)

        run_bg(c.test, done, fail)

    def _forget(self):
        url = self._norm_url()
        self.keystore.delete(url)
        self.session_keys.pop(url, None)
        self.key.clear()
        self._show("Saved key removed for this server", True)

    def _accept(self):
        try:
            url = PointClient(self._norm_url(), self.key.text()).server_url
        except ValueError as e:
            self._show(str(e), False)
            return
        key = self.key.text().strip()
        self.session_keys[url] = key
        if self.remember.isChecked():
            try:
                self.keystore.set(url, key)
            except Exception as e:  # noqa: BLE001
                QMessageBox.warning(self, APP_NAME, f"Couldn't save the key: {e}\nIt will be kept for this session only.")
        if url not in self.settings.servers:
            self.settings.servers.append(url)
        self.settings.last_server = url
        self.settings.save()
        self.accept()


class SettingsDialog(QDialog):
    def __init__(self, parent, settings: AppSettings):
        super().__init__(parent)
        self.setWindowTitle("Settings")
        self.setMinimumWidth(460)
        self.settings = settings

        self.folder = QLineEdit(settings.download_dir)
        browse = QPushButton("Choose…")
        browse.clicked.connect(self._choose)
        row = QHBoxLayout()
        row.addWidget(self.folder, 1)
        row.addWidget(browse)
        self.threads = QSpinBox()
        self.threads.setRange(1, 32)
        self.threads.setValue(settings.threads)
        self.max_active = QSpinBox()
        self.max_active.setRange(1, 10)
        self.max_active.setValue(settings.max_active)
        self.verify = QCheckBox("Verify every part with the server's SHA-256 (recommended)")
        self.verify.setChecked(settings.verify)
        self.auto_resume = QCheckBox("Resume unfinished downloads when the app starts")
        self.auto_resume.setChecked(settings.auto_resume)

        form = QFormLayout()
        form.addRow("Download folder:", row)
        form.addRow("Parallel parts per file:", self.threads)
        form.addRow("Files at the same time:", self.max_active)
        form.addRow("", self.verify)
        form.addRow("", self.auto_resume)
        note = QLabel("Thread changes apply to downloads started or resumed afterwards.")
        note.setStyleSheet(f"color: {secondary_color(self)};")

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        lay = QVBoxLayout(self)
        lay.addLayout(form)
        lay.addWidget(note)
        lay.addWidget(buttons)

    def _choose(self):
        d = QFileDialog.getExistingDirectory(self, "Download folder", self.folder.text())
        if d:
            self.folder.setText(d)

    def _accept(self):
        s = self.settings
        s.download_dir = self.folder.text().strip() or s.download_dir
        s.threads, s.max_active = self.threads.value(), self.max_active.value()
        s.verify, s.auto_resume = self.verify.isChecked(), self.auto_resume.isChecked()
        s.save()
        self.accept()


class BrowseDialog(QDialog):
    """Lists the files ct.point.py shares (it has no list endpoint, so we probe indexes)."""

    def __init__(self, parent: "MainWindow", client: PointClient):
        super().__init__(parent)
        self.main, self.client = parent, client
        self.setWindowTitle(f"Files on {client.server_url}")
        self.resize(760, 480)
        self._cancel = threading.Event()

        self.filter = QLineEdit()
        self.filter.setPlaceholderText("Filter by name…")
        self.filter.textChanged.connect(self._apply_filter)
        self.refresh_btn = QPushButton("Refresh")
        self.refresh_btn.clicked.connect(self.load)
        top = QHBoxLayout()
        top.addWidget(self.filter, 1)
        top.addWidget(self.refresh_btn)

        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["#", "Name", "Size", "Parts", "Status"])
        self.tree.setRootIsDecorated(False)
        self.tree.setAlternatingRowColors(True)
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.tree.setSortingEnabled(True)
        self.tree.sortByColumn(0, Qt.SortOrder.AscendingOrder)
        h = self.tree.header()
        h.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        for col in (0, 2, 3, 4):
            h.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        self.tree.itemDoubleClicked.connect(lambda *_: self._download())
        self.tree.itemSelectionChanged.connect(self._sel_changed)

        self.dest = QLabel()
        change = QPushButton("Change…")
        change.clicked.connect(self._change_dest)
        self.status = QLabel()
        self.status.setStyleSheet(f"color: {secondary_color(self)};")
        dest_row = QHBoxLayout()
        dest_row.addWidget(QLabel("Save to:"))
        dest_row.addWidget(self.dest, 1)
        dest_row.addWidget(change)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        self.dl_btn = buttons.addButton("Download", QDialogButtonBox.ButtonRole.AcceptRole)
        self.dl_btn.setDefault(True)
        self.dl_btn.setEnabled(False)
        self.dl_btn.clicked.connect(self._download)
        buttons.rejected.connect(self.reject)

        lay = QVBoxLayout(self)
        lay.addLayout(top)
        lay.addWidget(self.tree, 1)
        lay.addLayout(dest_row)
        lay.addWidget(self.status)
        lay.addWidget(buttons)
        self.folder = parent.settings.download_dir
        self.dest.setText(self.folder)
        self.load()

    def done(self, r):
        self._cancel.set()
        super().done(r)

    def load(self):
        self._cancel.set()
        self._cancel = threading.Event()
        cancel = self._cancel
        self.tree.clear()
        self.refresh_btn.setEnabled(False)
        self.status.setText("Loading file list…")

        def work(progress):
            return self.client.list_files(on_item=progress, cancel=cancel)

        def item(rf: RemoteFile):
            if not cancel.is_set():
                self._add_item(rf)
                self.status.setText(f"Loading… {self.tree.topLevelItemCount()} files")

        def done(items):
            if cancel.is_set():
                return
            self.refresh_btn.setEnabled(True)
            total = sum(i.size for i in items)
            self.status.setText(f"{len(items)} files, {human_size(total)} in total")

        def fail(msg):
            if cancel.is_set():
                return
            self.refresh_btn.setEnabled(True)
            self.status.setText(f"⚠️ {msg}")

        run_bg(work, done, fail, item)

    def _add_item(self, rf: RemoteFile):
        it = _SortItem()
        it.setText(0, str(rf.index))
        it.setData(0, Qt.ItemDataRole.UserRole, rf)
        it.setData(0, Qt.ItemDataRole.UserRole + 1, rf.index)
        it.setText(1, rf.name if not rf.error else f"(unavailable) {rf.error}")
        it.setToolTip(1, rf.path or rf.error)
        it.setText(2, human_size(rf.size))
        it.setData(2, Qt.ItemDataRole.UserRole + 1, rf.size)
        it.setText(3, str(len(rf.parts)))
        it.setData(3, Qt.ItemDataRole.UserRole + 1, len(rf.parts))
        it.setTextAlignment(2, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        it.setTextAlignment(3, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        t = self.main.manager.find(self.client.server_url, rf.path) if rf.path else None
        if t:
            it.setText(4, "Downloaded" if t.status == Status.COMPLETED else "In list")
        elif rf.path and os.path.exists(os.path.join(self.folder, os.path.basename(rf.path))):
            it.setText(4, "Exists locally")
        if rf.error:
            it.setFlags(it.flags() & ~Qt.ItemFlag.ItemIsSelectable)
        self.tree.addTopLevelItem(it)
        self._apply_filter_item(it)

    def _apply_filter(self):
        for i in range(self.tree.topLevelItemCount()):
            self._apply_filter_item(self.tree.topLevelItem(i))

    def _apply_filter_item(self, it):
        q = self.filter.text().strip().lower()
        it.setHidden(bool(q) and q not in it.text(1).lower())

    def _sel_changed(self):
        sel = [i for i in self.tree.selectedItems() if not i.isHidden()]
        self.dl_btn.setEnabled(bool(sel))
        if sel:
            total = sum(i.data(0, Qt.ItemDataRole.UserRole).size for i in sel)
            self.dl_btn.setText(f"Download {len(sel)} ({human_size(total)})" if len(sel) > 1 else "Download")

    def _change_dest(self):
        d = QFileDialog.getExistingDirectory(self, "Save to", self.folder)
        if d:
            self.folder = d
            self.dest.setText(d)

    def _download(self):
        files = [i.data(0, Qt.ItemDataRole.UserRole) for i in self.tree.selectedItems() if not i.isHidden()]
        files = [f for f in files if not f.error]
        if files:
            self.main.add_remote_files(files, self.client.server_url, self.folder)
            self.accept()


class _SortItem(QTreeWidgetItem):
    def __lt__(self, other):
        col = self.treeWidget().sortColumn()
        a = self.data(col, Qt.ItemDataRole.UserRole + 1)
        b = other.data(col, Qt.ItemDataRole.UserRole + 1)
        if a is not None and b is not None:
            return a < b
        return self.text(col).lower() < other.text(col).lower()


# --------------------------------------------------------------------------- #
# Main window
# --------------------------------------------------------------------------- #
class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(APP_NAME)
        self.resize(900, 600)
        self.setUnifiedTitleAndToolBarOnMac(True)

        self.settings = AppSettings.load()
        self.keystore = KeyStore()
        self.session_keys: dict = {}
        self.manager = TransferManager(os.path.join(config_dir(), "transfers.json"),
                                       self._client_for, self.settings)
        self.manager.load()
        self.rows: dict = {}
        self.selected: str | None = None

        self._build_actions()
        self._build_ui()

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(250)
        self.ping_timer = QTimer(self)
        self.ping_timer.timeout.connect(self._ping)
        self.ping_timer.start(20000)
        self.refresh()
        self._ping()

    # -- clients / keys ----------------------------------------------------- #
    def _key_for(self, url: str) -> str | None:
        if url not in self.session_keys:
            k = self.keystore.get(url)
            if k:
                self.session_keys[url] = k
        return self.session_keys.get(url)

    def _client_for(self, url: str) -> PointClient:
        key = self._key_for(url)
        if not key:
            raise PointError(f"No key for {url} — use Connect… to enter it")
        return PointClient(url, key)

    def _current_client(self, interactive=True) -> PointClient | None:
        url = self.settings.last_server
        if url and self._key_for(url):
            try:
                return self._client_for(url)
            except (PointError, ValueError):
                pass
        if interactive and self.connect_dialog():
            return self._client_for(self.settings.last_server)
        return None

    # -- UI construction ---------------------------------------------------- #
    def _act(self, text, pixmap, slot, shortcut=None, tip=None):
        a = QAction(self.style().standardIcon(pixmap), text, self)
        a.triggered.connect(slot)
        if shortcut:
            a.setShortcut(QKeySequence(shortcut))
        if tip:
            a.setToolTip(tip)
        return a

    def _build_actions(self):
        SP = QStyle.StandardPixmap
        self.a_connect = self._act("Connect", SP.SP_DriveNetIcon, self.connect_dialog, "Ctrl+K", "Server and key")
        self.a_browse = self._act("Browse", SP.SP_FileDialogContentsView, self.browse, "Ctrl+O",
                                  "Pick files from the server")
        self.a_add_path = self._act("Add by Path…", SP.SP_FileDialogNewFolder, self.add_by_path, "Ctrl+Shift+O")
        self.a_start = self._act("Start", SP.SP_MediaPlay, lambda: self._on_selected("start"), "Ctrl+R")
        self.a_pause = self._act("Pause", SP.SP_MediaPause, lambda: self._on_selected("pause"), "Ctrl+.")
        self.a_restart = self._act("Restart", SP.SP_BrowserReload, lambda: self._on_selected("restart"),
                                   "Ctrl+Shift+R", "Discard progress and download again")
        self.a_remove = self._act("Remove", SP.SP_TrashIcon, lambda: self._on_selected("remove"), "Backspace")
        self.a_reveal = self._act("Show in Finder", SP.SP_DirOpenIcon, lambda: self._on_selected("reveal"),
                                  "Ctrl+Shift+F")
        self.a_start_all = self._act("Resume All", SP.SP_MediaSeekForward, self.manager.start_all, "Ctrl+Alt+R")
        self.a_pause_all = self._act("Pause All", SP.SP_MediaStop, self.manager.pause_all, "Ctrl+Alt+.")
        self.a_settings = self._act("Settings", SP.SP_FileDialogDetailedView, self.settings_dialog, "Ctrl+,")
        self.a_settings.setMenuRole(QAction.MenuRole.PreferencesRole)

        mb = self.menuBar()
        m = mb.addMenu("&File")
        for a in (self.a_connect, self.a_browse, self.a_add_path, None, self.a_settings):
            m.addSeparator() if a is None else m.addAction(a)
        m = mb.addMenu("&Transfers")
        for a in (self.a_start, self.a_pause, self.a_restart, None, self.a_start_all, self.a_pause_all,
                  None, self.a_reveal, self.a_remove):
            m.addSeparator() if a is None else m.addAction(a)

    def _build_ui(self):
        tb = QToolBar("Main")
        tb.setMovable(False)
        tb.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
        for a in (self.a_connect, self.a_browse, None, self.a_start, self.a_pause, self.a_restart,
                  self.a_remove, None, self.a_start_all, self.a_pause_all, None, self.a_settings):
            tb.addSeparator() if a is None else tb.addAction(a)
        self.addToolBar(tb)

        self.server_label = QLabel()
        self.server_label.setTextFormat(Qt.TextFormat.RichText)
        header = QHBoxLayout()
        header.setContentsMargins(16, 10, 16, 4)
        header.addWidget(self.server_label, 1)
        self.total_label = QLabel()
        self.total_label.setStyleSheet(f"color: {secondary_color(self)};")
        header.addWidget(self.total_label)

        self.list_host = QWidget()
        self.list_layout = QVBoxLayout(self.list_host)
        self.list_layout.setContentsMargins(16, 8, 16, 16)
        self.list_layout.setSpacing(8)
        self.list_layout.addStretch(1)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(self.list_host)

        self.empty = QWidget()
        el = QVBoxLayout(self.empty)
        el.addStretch(1)
        msg = QLabel("No downloads yet")
        f = msg.font()
        f.setPointSize(f.pointSize() + 6)
        msg.setFont(f)
        msg.setAlignment(Qt.AlignmentFlag.AlignCenter)
        sub = QLabel("Connect to your ct.point server and pick files to download.")
        sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        sub.setStyleSheet(f"color: {secondary_color(self)};")
        btn = QPushButton("Browse Server Files…")
        btn.clicked.connect(self.browse)
        brow = QHBoxLayout()
        brow.addStretch(1)
        brow.addWidget(btn)
        brow.addStretch(1)
        for w in (msg, sub):
            el.addWidget(w)
        el.addLayout(brow)
        el.addStretch(2)

        central = QWidget()
        cl = QVBoxLayout(central)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.setSpacing(0)
        cl.addLayout(header)
        cl.addWidget(scroll, 1)
        cl.addWidget(self.empty, 1)
        self.scroll = scroll
        self.setCentralWidget(central)

        self.setStyleSheet("""
            QFrame#transferRow {
                background: palette(base);
                border: 1px solid palette(midlight);
                border-radius: 10px;
            }
            QFrame#transferRow[selected="true"] {
                border: 2px solid palette(highlight);
            }
        """)
        self._server_state = "unknown"
        self._update_server_label()

    # -- server status ------------------------------------------------------ #
    def _update_server_label(self):
        url = self.settings.last_server
        if not url:
            self.server_label.setText("<span style='color:gray'>○</span> Not connected")
            return
        dot = {"ok": "<span style='color:#30d158'>●</span>",
               "down": "<span style='color:#ff453a'>●</span>"}.get(self._server_state,
                                                                    "<span style='color:gray'>○</span>")
        note = {"ok": "", "down": " — unreachable", "nokey": " — key needed"}.get(self._server_state, "")
        self.server_label.setText(f"{dot} <b>{url}</b>{note}")

    def _ping(self):
        url = self.settings.last_server
        if not url:
            return
        if not self._key_for(url):
            self._server_state = "nokey"
            self._update_server_label()
            return
        try:
            c = self._client_for(url)
        except (PointError, ValueError):
            return

        def done(ok):
            self._server_state = "ok" if ok else "down"
            self._update_server_label()

        def fail(_):
            self._server_state = "down"
            self._update_server_label()

        run_bg(c.ping, done, fail)

    # -- actions ------------------------------------------------------------ #
    def connect_dialog(self) -> bool:
        d = ConnectDialog(self, self.settings, self.keystore, self.session_keys)
        ok = bool(d.exec())
        if ok:
            self._server_state = "unknown"
            self._update_server_label()
            self._ping()
        return ok

    def settings_dialog(self):
        SettingsDialog(self, self.settings).exec()

    def browse(self):
        c = self._current_client()
        if c:
            BrowseDialog(self, c).exec()

    def add_by_path(self):
        c = self._current_client()
        if not c:
            return
        path, ok = QInputDialog.getText(self, "Add by Path",
                                        "Absolute path of the file on the server:")
        if not ok or not path.strip():
            return
        self.statusBar().showMessage("Requesting file map…")

        def done(rf):
            self.statusBar().clearMessage()
            self.add_remote_files([rf], c.server_url, self.settings.download_dir)

        def fail(msg):
            self.statusBar().clearMessage()
            QMessageBox.warning(self, APP_NAME, f"Couldn't add the file:\n{msg}")

        run_bg(lambda: c.initiate(path=path.strip()), done, fail)

    def add_remote_files(self, files, server_url: str, folder: str):
        for rf in files:
            existing = self.manager.find(server_url, rf.path)
            if existing:
                if existing.status != Status.COMPLETED:
                    self.manager.start(existing)
                self.selected = existing.id
                continue
            mode = "resume"
            local = os.path.join(folder, os.path.basename(rf.path.replace("\\", "/")))
            if os.path.exists(local):
                box = QMessageBox(self)
                box.setIcon(QMessageBox.Icon.Question)
                box.setText(f"“{os.path.basename(local)}” already exists in {folder}.")
                box.setInformativeText("Resume checks each part against the server and only downloads "
                                       "what is missing or different.")
                b_resume = box.addButton("Resume", QMessageBox.ButtonRole.AcceptRole)
                b_replace = box.addButton("Replace", QMessageBox.ButtonRole.DestructiveRole)
                b_both = box.addButton("Keep Both", QMessageBox.ButtonRole.ActionRole)
                box.addButton("Skip", QMessageBox.ButtonRole.RejectRole)
                box.setDefaultButton(b_resume)
                box.exec()
                clicked = box.clickedButton()
                if clicked is b_resume:
                    mode = "resume"
                elif clicked is b_replace:
                    mode = "replace"
                elif clicked is b_both:
                    mode = "rename"
                else:
                    continue
            try:
                t = self.manager.add(rf, server_url, folder, existing=mode)
                self.selected = t.id
            except OSError as e:
                QMessageBox.warning(self, APP_NAME, f"Couldn't add {rf.name}:\n{e}")
        self.refresh()

    def _on_selected(self, action: str):
        if self.selected:
            self.row_action(self.selected, action)

    def row_action(self, tid: str, action: str):
        t = self.manager.get(tid)
        if not t:
            return
        if action == "toggle":
            action = "pause" if t.status in (Status.RUNNING, Status.QUEUED, Status.PAUSING) else "start"
        if action == "start":
            if not self._key_for(t.server_url):
                QMessageBox.information(self, APP_NAME, f"Enter the key for {t.server_url} first.")
                if not self.connect_dialog():
                    return
            self.manager.start(t)
        elif action == "pause":
            self.manager.pause(t)
        elif action == "restart":
            if t.done_bytes and QMessageBox.question(
                    self, APP_NAME, f"Discard progress of “{t.name}” and download it again from scratch?"
            ) != QMessageBox.StandardButton.Yes:
                return
            self.manager.restart(t)
        elif action == "reveal":
            reveal_in_finder(t.local_path)
        elif action == "remove":
            box = QMessageBox(self)
            box.setText(f"Remove “{t.name}” from the list?")
            cb = QCheckBox("Also delete the downloaded file")
            cb.setChecked(t.status != Status.COMPLETED and t.done_bytes == 0)
            box.setCheckBox(cb)
            b_remove = box.addButton("Remove", QMessageBox.ButtonRole.AcceptRole)
            box.addButton(QMessageBox.StandardButton.Cancel)
            box.setDefaultButton(b_remove)
            box.exec()
            if box.clickedButton() is not b_remove:
                return
            self.manager.remove(t, delete_file=cb.isChecked())
        self.refresh()

    def select(self, tid: str):
        self.selected = tid
        for rid, row in self.rows.items():
            row.set_selected(rid == tid)
        self._update_actions()

    # -- refresh loop ------------------------------------------------------- #
    def refresh(self):
        self.manager.tick()
        ids = [t.id for t in self.manager.transfers]

        for rid in list(self.rows):
            if rid not in ids:
                row = self.rows.pop(rid)
                self.list_layout.removeWidget(row)
                row.deleteLater()
                if self.selected == rid:
                    self.selected = None
        for pos, t in enumerate(self.manager.transfers):
            row = self.rows.get(t.id)
            if row is None:
                row = TransferRow(t.id)
                row.clicked.connect(self.select)
                row.action.connect(self.row_action)
                self.rows[t.id] = row
                self.list_layout.insertWidget(pos, row)
            row.update_from(t.snapshot())
            row.set_selected(t.id == self.selected)

        has = bool(ids)
        self.scroll.setVisible(has)
        self.empty.setVisible(not has)

        active = [t for t in self.manager.transfers if t.status == Status.RUNNING]
        speed = sum(t.speed for t in active)
        done = sum(1 for t in self.manager.transfers if t.status == Status.COMPLETED)
        self.total_label.setText(
            (f"↓ {human_size(speed)}/s  •  " if active else "") +
            (f"{len(active)} active  •  {done} of {len(ids)} done" if ids else ""))
        self._update_actions()

    def _update_actions(self):
        t = self.manager.get(self.selected) if self.selected else None
        st = t.status if t else None
        self.a_start.setEnabled(st in (Status.PAUSED, Status.FAILED))
        self.a_pause.setEnabled(st in (Status.RUNNING, Status.QUEUED))
        self.a_restart.setEnabled(t is not None and st != Status.PAUSING)
        self.a_remove.setEnabled(t is not None)
        self.a_reveal.setEnabled(t is not None)

    def closeEvent(self, e):
        self.timer.stop()
        self.manager.shutdown()
        self.settings.save()
        super().closeEvent(e)


def main():
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setApplicationDisplayName(APP_NAME)
    w = MainWindow()
    w.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
