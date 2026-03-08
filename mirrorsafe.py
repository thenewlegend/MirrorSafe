import sys
import os
import shutil
import json
import logging
from pathlib import Path
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed
import threading
import math

import psutil

from PySide6.QtCore import Qt, QThread, Signal, QTimer, QPropertyAnimation, QEasingCurve
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QPushButton, QLineEdit, QFileDialog, QListWidget,
    QProgressBar, QMessageBox, QCheckBox, QFrame, QSpinBox,
    QSystemTrayIcon, QMenu
)

from PySide6.QtGui import QIcon, QAction, QGuiApplication
from PySide6.QtWidgets import QGraphicsDropShadowEffect
from appdirs import user_config_dir

APP_NAME = "MirrorSafe"

CONFIG_DIR = Path(user_config_dir(APP_NAME, APP_NAME))
CONFIG_DIR.mkdir(parents=True, exist_ok=True)

CONFIG_FILE = CONFIG_DIR / "config.json"
MANIFEST_FILE = CONFIG_DIR / "manifest.json"
LOG_FILE = CONFIG_DIR / "mirrorsafe.log"

# Operational constants
CHUNK_SIZE = 4 * 1024 * 1024       # 4 MB chunk reads for faster interruption
EMIT_THRESHOLD = 256 * 1024        # emit progress after this many bytes changed (256 KB)
MAX_WORKERS = 4                    # number of concurrent workers

logger = logging.getLogger("mirrorsafe")
logger.setLevel(logging.DEBUG)

fh = logging.FileHandler(LOG_FILE, encoding="utf-8")
fh.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
logger.addHandler(fh)


def resource_path(relative):
    try:
        base = sys._MEIPASS
    except Exception:
        base = os.path.abspath(".")
    return os.path.join(base, relative)


def log_line(text: str) -> str:
    logger.info(text)
    return f"{datetime.now().strftime('%H:%M:%S')}  {text}"


def load_json(path: Path) -> dict:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def save_json(path: Path, data: dict):
    try:
        path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except Exception as e:
        logger.exception("Failed to save json: %s", e)


def list_external_drives():
    drives = []
    for p in psutil.disk_partitions(all=False):
        if "removable" in p.opts.lower() or "usb" in p.opts.lower():
            drives.append(p.mountpoint)
    return list(set(drives))


def human_readable(n: int) -> str:
    # simple human readable formatting
    if n < 1024:
        return f"{n} B"
    for unit in ("KB", "MB", "GB", "TB"):
        n /= 1024.0
        if n < 1024.0:
            return f"{n:.2f} {unit}"
    return f"{n:.2f} PB"


class GlassCard(QFrame):

    def __init__(self):
        super().__init__()

        self.setStyleSheet("""
        QFrame{
        background:rgba(255,255,255,0.75);
        border-radius:16px;
        border:1px solid rgba(0,0,0,0.05);
        }
        """)

        shadow = QGraphicsDropShadowEffect()
        shadow.setBlurRadius(20)
        shadow.setOffset(0, 4)
        self.setGraphicsEffect(shadow)


class Toast(QWidget):

    def __init__(self, text, timeout=2000, parent=None):

        super().__init__(parent)

        self.setWindowFlags(
            Qt.Tool |
            Qt.FramelessWindowHint |
            Qt.WindowStaysOnTopHint
        )

        self.setAttribute(Qt.WA_TranslucentBackground)

        layout = QVBoxLayout()
        self.setLayout(layout)

        label = QLabel(text)
        label.setStyleSheet("""
        QLabel{
            color:white;
            padding:12px 18px;
            font-size:13px;
            background:rgba(30,30,30,220);
            border-radius:8px;
        }
        """)

        layout.addWidget(label)

        self.adjustSize()

        screen = QGuiApplication.primaryScreen().availableGeometry()

        x = screen.right() - self.width() - 20
        y = screen.bottom() - self.height() - 40

        self.move(x, y)

        self.setWindowOpacity(0)

        self.fade_in = QPropertyAnimation(self, b"windowOpacity")
        self.fade_in.setDuration(250)
        self.fade_in.setStartValue(0)
        self.fade_in.setEndValue(1)
        self.fade_in.setEasingCurve(QEasingCurve.OutCubic)

        self.fade_out = QPropertyAnimation(self, b"windowOpacity")
        self.fade_out.setDuration(250)
        self.fade_out.setStartValue(1)
        self.fade_out.setEndValue(0)
        self.fade_out.setEasingCurve(QEasingCurve.InCubic)

        self.fade_out.finished.connect(self.close)

        self.show()
        self.fade_in.start()

        QTimer.singleShot(timeout, self.start_fade_out)

    def start_fade_out(self):
        self.fade_out.start()


class CopyWorker(QThread):

    progress = Signal(int)   # percent 0-100
    status = Signal(str)     # status text
    log = Signal(str)        # log lines
    done = Signal()          # finished

    def __init__(self, src: str, dst: str, incremental: bool, mirror: bool):
        super().__init__()

        self.src = src
        self.dst = dst
        self.incremental = incremental
        self.mirror = mirror
        self.cancelled = False

        self.manifest = load_json(MANIFEST_FILE) or {}

        # counters and locks for shared state
        self.total_bytes = 0
        self.copied_bytes = 0
        self._bytes_lock = threading.Lock()

        # local state
        self._last_emit_at = 0

    def stop(self):
        # called from main thread to request stop
        self.cancelled = True
        self.status.emit("Stop requested — attempting to cancel quickly...")

    def _emit_progress_if_needed(self):
        # compute percent and emit (throttle by EMIT_THRESHOLD)
        with self._bytes_lock:
            pct = int(self.copied_bytes * 100 / self.total_bytes) if self.total_bytes > 0 else 100
            # Emit percent always, but do not spam too often from many threads
            self.progress.emit(pct)
            self.status.emit(f"Copying {human_readable(self.copied_bytes)} of {human_readable(self.total_bytes)} ({pct}%)")

    def run(self):

        try:
            self.status.emit("Scanning source tree...")
            self.log.emit(log_line("Scan started"))
            files = []
            src_files_set = set()

            # Build list of candidate files and compute total bytes we will actually copy
            for root, dirs, fs in os.walk(self.src):
                for f in fs:
                    src_file = os.path.join(root, f)
                    rel = os.path.relpath(src_file, self.src)
                    dst_file = os.path.join(self.dst, rel)

                    src_files_set.add(rel)

                    try:
                        s_st = os.stat(src_file)
                    except Exception:
                        continue

                    # incremental logic: if enabled and destination exists and appears up-to-date => skip
                    if self.incremental and os.path.exists(dst_file):
                        try:
                            d_st = os.stat(dst_file)
                            if s_st.st_size == d_st.st_size and int(s_st.st_mtime) <= int(d_st.st_mtime):
                                # mark as already present for future runs
                                self.manifest[rel] = True
                                continue
                        except Exception:
                            pass

                    size = s_st.st_size
                    files.append((src_file, dst_file, rel, size))

            # compute total bytes to copy
            self.total_bytes = sum(size for (_, _, _, size) in files)
            self.copied_bytes = 0

            if self.total_bytes == 0:
                self.progress.emit(100)
                self.log.emit(log_line("No files to backup"))
                self.status.emit("No files to copy")
                # Save manifest changes from incremental skipping
                save_json(MANIFEST_FILE, self.manifest)
                self.done.emit()
                return

            # Inform user and start copy
            self.status.emit(f"Starting copy: {human_readable(self.total_bytes)} to copy across {len(files)} files")
            self.log.emit(log_line(f"Copy started: {human_readable(self.total_bytes)}"))

            # Threaded copy function using chunking so we can cancel quickly
            def copy_one(args):
                src_file, dst_file, rel, size = args

                if self.cancelled:
                    return "cancelled"

                # ensure destination dir exists
                dst_dir = os.path.dirname(dst_file)
                try:
                    os.makedirs(dst_dir, exist_ok=True)
                except Exception as e:
                    self.log.emit(log_line(f"Failed to create dir {dst_dir}: {e}"))
                    return "error"

                temp_dst = dst_file + ".part"

                try:
                    with open(src_file, "rb") as fr, open(temp_dst, "wb") as fw:
                        read = fr.read
                        write = fw.write
                        bytes_written_for_file = 0
                        while True:
                            if self.cancelled:
                                # abort quickly
                                raise KeyboardInterrupt("Cancelled")
                            chunk = read(CHUNK_SIZE)
                            if not chunk:
                                break
                            write(chunk)
                            # update global counter
                            with self._bytes_lock:
                                self.copied_bytes += len(chunk)
                                bytes_written_for_file += len(chunk)
                            # throttle progress emission slightly
                            if (self.copied_bytes - self._last_emit_at) >= EMIT_THRESHOLD:
                                self._last_emit_at = self.copied_bytes
                                self._emit_progress_if_needed()
                    # copy metadata (permissions, timestamps)
                    try:
                        shutil.copystat(src_file, temp_dst)
                    except Exception:
                        pass
                    # atomic move into place
                    try:
                        os.replace(temp_dst, dst_file)
                    except Exception:
                        # last-resort: try shutil.move
                        try:
                            shutil.move(temp_dst, dst_file)
                        except Exception as e:
                            self.log.emit(log_line(f"Failed to move {temp_dst} -> {dst_file}: {e}"))
                            return "error"

                    # mark manifest entry
                    self.manifest[rel] = True

                    # log copied file (but avoid over-logging chunk events)
                    self.log.emit(log_line(f"Copied {rel} ({human_readable(size)})"))
                    # flush manifest periodically at file completion
                    save_json(MANIFEST_FILE, self.manifest)
                    # emit progress at file completion
                    self._emit_progress_if_needed()
                    return dst_file
                except KeyboardInterrupt:
                    # cancellation path: cleanup temp file
                    try:
                        if os.path.exists(temp_dst):
                            os.remove(temp_dst)
                    except Exception:
                        pass
                    return "cancelled"
                except Exception as e:
                    # cleanup temp file on error
                    try:
                        if os.path.exists(temp_dst):
                            os.remove(temp_dst)
                    except Exception:
                        pass
                    self.log.emit(log_line(f"Error copying {src_file}: {e}"))
                    return "error"

            # Use ThreadPoolExecutor to parallelize file copies
            with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
                futures = [executor.submit(copy_one, f) for f in files]

                for future in as_completed(futures):
                    if self.cancelled:
                        # attempt fast cancellation: futures will check cancelled flag between chunks
                        self.log.emit(log_line("Cancellation detected — stopping workers"))
                        break

                    res = future.result()
                    if res == "cancelled":
                        # worker observed cancellation
                        self.log.emit(log_line("Copy cancelled by user"))
                        break
                    if res == "error":
                        # an error happened; continue to allow other files to proceed
                        continue
                    # normal completion of one file already handled in copy_one (manifest and log)

            # If cancelled, ensure we do not leave stale progress. Save manifest partial state.
            if self.cancelled:
                save_json(MANIFEST_FILE, self.manifest)
                self.status.emit("Cancelled")
                self.log.emit(log_line("Backup cancelled by user"))
                # emit final progress based on bytes written so far
                self.progress.emit(int(self.copied_bytes * 100 / self.total_bytes) if self.total_bytes > 0 else 0)
                return

            # Mirror logic: remove files from destination that are no longer in source
            if self.mirror:
                self.status.emit("Mirror cleanup: removing files not in source...")
                self.log.emit(log_line("Mirror cleanup started"))
                for root, dirs, fs in os.walk(self.dst):
                    for f in fs:
                        dst_file = os.path.join(root, f)
                        rel = os.path.relpath(dst_file, self.dst)
                        if rel not in src_files_set:
                            try:
                                os.remove(dst_file)
                                self.log.emit(log_line(f"Deleted {dst_file}"))
                            except Exception:
                                self.log.emit(log_line(f"Failed to delete {dst_file}"))
                    if self.cancelled:
                        self.log.emit(log_line("Cancelled during mirror cleanup"))
                        break

            # Completed successfully
            save_json(MANIFEST_FILE, self.manifest)
            self.status.emit("Completed")
            self.progress.emit(100)
            self.log.emit(log_line("Backup completed"))
            self.done.emit()

        except Exception as e:
            self.log.emit(log_line(f"Unexpected worker error: {e}"))
            save_json(MANIFEST_FILE, self.manifest)
            self.status.emit("Error")
            self.done.emit()


class MirrorSafe(QMainWindow):

    def __init__(self):

        super().__init__()

        self._quitting = False

        self.retry_wait = False
        self.retry_seconds = 10

        self.setWindowTitle("MirrorSafe")

        cfg = load_json(CONFIG_FILE)

        self.src = cfg.get("src", "")
        self.dst = cfg.get("dst", "")

        self.next_backup_seconds = cfg.get("interval", 60) * 60

        root = QWidget()
        self.setCentralWidget(root)

        layout = QVBoxLayout()
        root.setLayout(layout)

        header = QLabel("MirrorSafe")
        header.setStyleSheet("font-size:20px;font-weight:600")
        layout.addWidget(header)

        row = QHBoxLayout()

        src_card = GlassCard()
        src_layout = QVBoxLayout()

        self.src_edit = QLineEdit(self.src)
        src_btn = QPushButton("Browse")
        src_btn.clicked.connect(self.pick_src)

        src_layout.addWidget(QLabel("Source"))
        src_layout.addWidget(self.src_edit)
        src_layout.addWidget(src_btn)

        src_card.setLayout(src_layout)

        dst_card = GlassCard()
        dst_layout = QVBoxLayout()

        self.dst_edit = QLineEdit(self.dst)
        dst_btn = QPushButton("Browse")
        dst_btn.clicked.connect(self.pick_dst)

        dst_layout.addWidget(QLabel("Destination"))
        dst_layout.addWidget(self.dst_edit)
        dst_layout.addWidget(dst_btn)

        dst_card.setLayout(dst_layout)

        row.addWidget(src_card)
        row.addWidget(dst_card)

        layout.addLayout(row)

        options = GlassCard()
        opt_layout = QHBoxLayout()

        self.incremental = QCheckBox("Incremental")
        self.mirror = QCheckBox("Mirror mode")
        self.open_after = QCheckBox("Open destination after backup")
        self.auto_drive = QCheckBox("Auto backup on drive plug")
        self.enable_schedule = QCheckBox("Enable scheduled backup")

        self.incremental.setChecked(cfg.get("incremental", False))
        self.mirror.setChecked(cfg.get("mirror", False))
        self.open_after.setChecked(cfg.get("open_after", False))

        self.enable_schedule.setChecked(cfg.get("enable_schedule", False))

        self.interval = QSpinBox()
        self.interval.setMinimum(1)
        self.interval.setMaximum(1440)
        self.interval.setValue(cfg.get("interval", 60))

        self.interval.valueChanged.connect(self.interval_changed)

        opt_layout.addWidget(self.incremental)
        opt_layout.addWidget(self.mirror)
        opt_layout.addWidget(self.open_after)
        # opt_layout.addWidget(self.auto_drive)
        opt_layout.addWidget(self.enable_schedule)
        opt_layout.addWidget(QLabel("Interval(min)"))
        opt_layout.addWidget(self.interval)

        self.start_btn = QPushButton("Start")
        self.stop_btn = QPushButton("Stop")

        self.start_btn.clicked.connect(self.run_backup)
        self.stop_btn.clicked.connect(self.stop_all)

        opt_layout.addStretch()
        opt_layout.addWidget(self.start_btn)
        opt_layout.addWidget(self.stop_btn)

        options.setLayout(opt_layout)
        layout.addWidget(options)

        prog = GlassCard()
        prog_layout = QVBoxLayout()

        self.status = QLabel("Idle")
        self.progress = QProgressBar()
        self.countdown = QLabel("")

        prog_layout.addWidget(self.status)
        prog_layout.addWidget(self.progress)
        prog_layout.addWidget(self.countdown)

        prog.setLayout(prog_layout)
        layout.addWidget(prog)

        log_card = GlassCard()
        log_layout = QVBoxLayout()

        self.log = QListWidget()

        log_layout.addWidget(QLabel("Activity"))
        log_layout.addWidget(self.log)

        log_card.setLayout(log_layout)
        layout.addWidget(log_card)

        self.tray = QSystemTrayIcon(self)
        self.tray.setIcon(QIcon(resource_path("mirrorsafe.ico")))

        tray_menu = QMenu()

        open_action = QAction("Open MirrorSafe", self)
        quit_action = QAction("Exit", self)

        open_action.triggered.connect(self.showNormal)
        quit_action.triggered.connect(self.quit_app)

        tray_menu.addAction(open_action)
        tray_menu.addAction(quit_action)

        self.tray.setContextMenu(tray_menu)
        self.tray.show()

        self.scheduler = QTimer()
        self.scheduler.timeout.connect(self.scheduler_tick)
        self.scheduler.start(1000)

    def notify(self, text, timeout=2000):
        self.toast = Toast(text, timeout, self)

    def scheduler_tick(self):

        if self.retry_wait:

            if not hasattr(self, "worker") or not self.worker.isRunning():
                self.retry_wait = False
                self.run_backup()
                return

            self.retry_seconds -= 1
            self.status.setText(f"System waiting to retry ({self.retry_seconds}s)")
            if self.retry_seconds <= 0:
                self.retry_seconds = 10
            return

        if not self.enable_schedule.isChecked():
            self.countdown.setText("")
            return

        if hasattr(self, "worker") and self.worker.isRunning():
            return

        self.next_backup_seconds -= 1

        m = self.next_backup_seconds // 60
        s = self.next_backup_seconds % 60

        self.countdown.setText(f"Next backup in {m:02}:{s:02}")

        if self.next_backup_seconds <= 0:
            self.run_backup()
            self.next_backup_seconds = self.interval.value() * 60

    def interval_changed(self):
        self.next_backup_seconds = self.interval.value() * 60

    def run_backup(self):

        if hasattr(self, "worker") and self.worker.isRunning():
            # already running: request a retry later
            self.retry_wait = True
            self.retry_seconds = 10
            self.status.setText(f"Backup already running — will retry in {self.retry_seconds}s")
            self.log.addItem(log_line("Attempted to start while a backup is running; scheduling retry"))
            return

        src = self.src_edit.text()
        dst = self.dst_edit.text()
        self.progress.setValue(0)

        if not os.path.isdir(src):
            QMessageBox.warning(self, "MirrorSafe", "Invalid source")
            return

        if not os.path.isdir(dst):
            # attempt to create destination directory if it doesn't exist
            try:
                os.makedirs(dst, exist_ok=True)
            except Exception:
                QMessageBox.warning(self, "MirrorSafe", "Invalid destination")
                return

        # Start worker and wire signals
        self.worker = CopyWorker(src, dst, self.incremental.isChecked(), self.mirror.isChecked())

        # Connect signals
        self.worker.progress.connect(self.progress.setValue)
        self.worker.log.connect(self.append_log)
        self.worker.done.connect(self.finished)
        # status signal displays more informative text (bytes copied etc.)
        self.worker.status.connect(self.status.setText)

        # Inform the user and log
        self.status.setText("Starting backup — scanning files...")
        self.log.addItem(log_line("User initiated backup"))
        self.notify("Backup started", 1500)

        self.worker.start()

    def stop_all(self):

        self.status.setText("Stopping...")
        self.enable_schedule.setChecked(False)

        if hasattr(self, "worker") and self.worker.isRunning():
            self.worker.stop()
            # give the worker thread a moment (it will stop quickly due to chunking)
            self.log.addItem(log_line("Stop requested by user"))
            self.notify("Stopping backup...", 1000)
        else:
            # nothing running
            self.status.setText("Idle")
            self.progress.setValue(0)
            self.log.addItem(log_line("Stop requested but no worker running"))

    def finished(self):

        # Called when worker emits done()
        # If worker is cancelled it will not emit done(); cancellation is handled inside worker
        self.status.setText("Backup finished")
        self.log.addItem(log_line("Backup finished"))

        if self.open_after.isChecked():
            if os.path.isdir(self.dst_edit.text()):
                try:
                    # Windows-specific; ok to keep original behavior
                    os.startfile(self.dst_edit.text())
                except Exception:
                    pass

        self.next_backup_seconds = self.interval.value() * 60
        self.notify("Backup completed", 2000)

    def append_log(self, text):
        self.log.addItem(text)
        self.log.scrollToBottom()

    def pick_src(self):
        start = self.src_edit.text() if os.path.isdir(self.src_edit.text()) else ""
        path = QFileDialog.getExistingDirectory(self, "Source", start)
        if path:
            self.src_edit.setText(path)

    def pick_dst(self):
        start = self.dst_edit.text() if os.path.isdir(self.dst_edit.text()) else ""
        path = QFileDialog.getExistingDirectory(self, "Destination", start)
        if path:
            self.dst_edit.setText(path)

    def quit_app(self):

        self._quitting = True

        settings = {
            "src": self.src_edit.text(),
            "dst": self.dst_edit.text(),
            "interval": self.interval.value(),
            "incremental": self.incremental.isChecked(),
            "mirror": self.mirror.isChecked(),
            "open_after": self.open_after.isChecked(),
            "auto_drive": self.auto_drive.isChecked(),
            "enable_schedule": self.enable_schedule.isChecked()
        }

        save_json(CONFIG_FILE, settings)

        if hasattr(self, "worker") and self.worker.isRunning():
            self.worker.stop()
            # wait briefly for thread to exit; chunking should allow near-instant stop
            try:
                self.worker.wait(3000)
            except Exception:
                pass

        QApplication.quit()

    def closeEvent(self, event):

        if self._quitting:
            event.accept()
            return

        event.ignore()
        self.hide()
        self.notify("MirrorSafe minimized to tray", 2000)


def main():

    app = QApplication(sys.argv)
    app.setWindowIcon(QIcon(resource_path("mirrorsafe.ico")))

    win = MirrorSafe()
    win.show()

    sys.exit(app.exec())


if __name__ == "__main__":
    main()