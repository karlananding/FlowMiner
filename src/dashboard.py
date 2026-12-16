"""FlowMiner native desktop dashboard (PySide6).

    python src/dashboard.py                 # open
    python src/dashboard.py --analyze-now   # open and analyze the past 14 days
    python src/dashboard.py --auto-analyze  # weekly run; records the ISO week on success
"""
from __future__ import annotations

import argparse
import html
import os
import sys
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from PySide6.QtCore import QObject, Qt, QThread, QTimer, Signal, Slot
from PySide6.QtGui import QFont, QGuiApplication
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QButtonGroup, QDialog, QFileDialog, QFrame, QGridLayout,
    QHBoxLayout, QHeaderView, QLabel, QLineEdit, QListWidget, QMainWindow, QMessageBox,
    QPlainTextEdit, QProgressBar, QPushButton, QSplitter, QTableWidget, QTableWidgetItem,
    QTabWidget, QTextBrowser, QVBoxLayout, QWidget,
)

import analyzer
import appconfig
import codegen
import singleton
from db import Database

ACCENT = "#2563eb"
QSS = f"""
* {{ font-family: 'Segoe UI'; font-size: 10pt; color: #0f172a; }}
QMainWindow, QWidget#root {{ background: #f8fafc; }}
QTabWidget::pane {{ border: none; }}
QTabBar::tab {{ padding: 8px 18px; margin-right: 4px; border: none; background: transparent; color: #64748b; }}
QTabBar::tab:selected {{ color: {ACCENT}; border-bottom: 2px solid {ACCENT}; font-weight: 600; }}
QFrame#card {{ background: white; border: 1px solid #e2e8f0; border-radius: 10px; }}
QLabel#kpiValue {{ font-size: 20pt; font-weight: 600; }}
QLabel#kpiLabel {{ color: #64748b; font-size: 9pt; }}
QLabel#title {{ font-size: 16pt; font-weight: 600; }}
QLabel#muted {{ color: #64748b; }}
QPushButton {{ background: white; border: 1px solid #cbd5e1; border-radius: 6px; padding: 6px 14px; }}
QPushButton:hover {{ border-color: {ACCENT}; }}
QPushButton:disabled {{ color: #94a3b8; }}
QPushButton#primary {{ background: {ACCENT}; color: white; border: 1px solid {ACCENT}; font-weight: 600; }}
QPushButton#primary:hover {{ background: #1d4ed8; }}
QPushButton#seg {{ border-radius: 0; padding: 5px 14px; }}
QPushButton#seg:checked {{ background: #eff6ff; color: {ACCENT}; border-color: {ACCENT}; font-weight: 600; }}
QTableWidget {{ background: white; border: 1px solid #e2e8f0; border-radius: 10px; gridline-color: #f1f5f9;
               selection-background-color: #eff6ff; selection-color: #0f172a; }}
QHeaderView::section {{ background: #f8fafc; border: none; border-bottom: 1px solid #e2e8f0; padding: 6px;
                        color: #475569; font-weight: 600; }}
QTextBrowser, QPlainTextEdit, QLineEdit, QListWidget {{ background: white; border: 1px solid #e2e8f0; border-radius: 8px; padding: 6px; }}
QTableWidget::item {{ padding: 4px; border: none; }}
QTableWidget::item:selected {{ background: #eff6ff; }}
QTableWidget:focus {{ outline: none; }}
QSplitter::handle {{ background: transparent; width: 10px; }}
QScrollBar:vertical {{ background: transparent; width: 10px; margin: 2px; }}
QScrollBar::handle:vertical {{ background: #cbd5e1; border-radius: 4px; min-height: 30px; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
QProgressBar {{ border: none; background: #e2e8f0; height: 4px; border-radius: 2px; }}
QProgressBar::chunk {{ background: {ACCENT}; border-radius: 2px; }}
"""


# ============================================================== worker
class Worker(QObject):
    progress = Signal(str)
    done = Signal(object)
    failed = Signal(str)

    def __init__(self, fn: Callable[..., Any], *args, **kwargs):
        super().__init__()
        self.fn, self.args, self.kwargs = fn, args, kwargs

    def run(self) -> None:
        try:
            if "progress" in self.kwargs:
                self.kwargs["progress"] = self.progress.emit
            self.done.emit(self.fn(*self.args, **self.kwargs))
        except Exception as e:  # surfaced in the UI
            traceback.print_exc()
            self.failed.emit(str(e) or type(e).__name__)


class _Bridge(QObject):
    """Lives in the GUI thread so worker signals are delivered there (queued)."""

    def __init__(self, cb: Callable[[Any], None], parent: QObject):
        super().__init__(parent)
        self.cb = cb

    @Slot(object)
    def call(self, value) -> None:
        self.cb(value)


def run_in_thread(owner: QObject, fn, *args, on_done=None, on_fail=None, on_progress=None, **kwargs) -> QThread:
    thread = QThread(owner)
    worker = Worker(fn, *args, **kwargs)
    worker.moveToThread(thread)
    thread.started.connect(worker.run)
    bridges = []
    for sig, cb in ((worker.progress, on_progress), (worker.done, on_done), (worker.failed, on_fail)):
        if cb:
            b = _Bridge(cb, owner)
            sig.connect(b.call)
            bridges.append(b)
    thread._bridges = bridges
    worker.done.connect(thread.quit)
    worker.failed.connect(thread.quit)
    thread.finished.connect(worker.deleteLater)
    thread._worker = worker  # keep alive
    thread.start()
    return thread


# ============================================================ widgets
class KpiCard(QFrame):
    def __init__(self, label: str):
        super().__init__()
        self.setObjectName("card")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 12, 16, 12)
        self.value = QLabel("–")
        self.value.setObjectName("kpiValue")
        cap = QLabel(label)
        cap.setObjectName("kpiLabel")
        lay.addWidget(self.value)
        lay.addWidget(cap)

    def set(self, text: str) -> None:
        self.value.setText(text)


class CodeDialog(QDialog):
    def __init__(self, parent, gen: codegen.GeneratedCode, workflow_name: str):
        super().__init__(parent)
        self.gen = gen
        self.setWindowTitle(f"Generated code – {workflow_name}")
        self.resize(900, 680)
        lay = QVBoxLayout(self)
        check = {True: " · syntax check passed" + (" (auto-repaired)" if gen.repaired else ""),
                 False: " · WARNING: syntax check failed, review before running", None: ""}[gen.syntax_ok]
        info = QLabel(f"{gen.language} · {gen.filename} · generated by {gen.model}{check}")
        info.setObjectName("muted")
        lay.addWidget(info)
        self.editor = QPlainTextEdit(gen.code)
        self.editor.setFont(QFont("Cascadia Mono", 10))
        self.editor.setLineWrapMode(QPlainTextEdit.NoWrap)
        lay.addWidget(self.editor, 1)
        row = QHBoxLayout()
        row.addStretch()
        copy_btn = QPushButton("Copy to Clipboard")
        copy_btn.clicked.connect(self._copy)
        save_btn = QPushButton("Save Script to Disk")
        save_btn.setObjectName("primary")
        save_btn.clicked.connect(self._save)
        row.addWidget(copy_btn)
        row.addWidget(save_btn)
        lay.addLayout(row)

    def _copy(self) -> None:
        QGuiApplication.clipboard().setText(self.editor.toPlainText())
        self.setWindowTitle(self.windowTitle().split(" (")[0] + " (copied)")

    def _save(self) -> None:
        default = str(appconfig.scripts_out_dir() / self.gen.filename)
        path, _ = QFileDialog.getSaveFileName(self, "Save script", default)
        if path:
            Path(path).write_text(self.editor.toPlainText(), encoding="utf-8")
            QMessageBox.information(self, "Saved", f"Saved to\n{path}")


# ========================================================= main window
class MainWindow(QMainWindow):
    def __init__(self, auto_analyze: bool = False, analyze_now: bool = False):
        super().__init__()
        self.setWindowTitle(singleton.WINDOW_TITLE)
        self.resize(1280, 820)
        self.report: dict | None = None
        self.filter = "All"
        self.auto_analyze = auto_analyze
        self._threads: list[QThread] = []

        root = QWidget()
        root.setObjectName("root")
        self.setCentralWidget(root)
        outer = QVBoxLayout(root)
        outer.setContentsMargins(20, 16, 20, 16)
        self.tabs = QTabWidget()
        outer.addWidget(self.tabs)
        self.tabs.addTab(self._build_insights(), "Insights")
        self.tabs.addTab(self._build_settings(), "Settings")

        self.load_latest()
        self.refresh_kpis()
        singleton.take_request()  # drop anything stale from before this instance existed
        self._req_timer = QTimer(self)
        self._req_timer.timeout.connect(self._poll_requests)
        self._req_timer.start(700)
        if auto_analyze or analyze_now:
            self.start_analysis()

    # ---------------------------------------------------------- insights
    def _build_insights(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 12, 0, 0)
        lay.setSpacing(12)

        head = QHBoxLayout()
        titles = QVBoxLayout()
        t = QLabel("Your recurring workflows")
        t.setObjectName("title")
        self.subtitle = QLabel("No report yet. Click Analyze Now.")
        self.subtitle.setObjectName("muted")
        titles.addWidget(t)
        titles.addWidget(self.subtitle)
        head.addLayout(titles, 1)
        open_btn = QPushButton("Open Reports Folder")
        open_btn.clicked.connect(lambda: os.startfile(appconfig.reports_dir()))
        self.analyze_btn = QPushButton("Analyze Now (Past 14 Days)")
        self.analyze_btn.setObjectName("primary")
        self.analyze_btn.clicked.connect(self.start_analysis)
        head.addWidget(open_btn)
        head.addWidget(self.analyze_btn)
        lay.addLayout(head)

        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(4)
        self.progress.hide()
        self.status = QLabel("")
        self.status.setObjectName("muted")
        lay.addWidget(self.progress)
        lay.addWidget(self.status)

        grid = QGridLayout()
        grid.setSpacing(12)
        self.kpi_hours = KpiCard("14-Day Logged Hours")
        self.kpi_apps = KpiCard("Active Apps Tracked")
        self.kpi_flows = KpiCard("Recurring Workflows Found")
        self.kpi_saved = KpiCard("Est. Weekly Time Reclaimable")
        for i, c in enumerate((self.kpi_hours, self.kpi_apps, self.kpi_flows, self.kpi_saved)):
            grid.addWidget(c, 0, i)
        lay.addLayout(grid)

        seg = QHBoxLayout()
        seg.setSpacing(0)
        self.seg_group = QButtonGroup(self)
        for name in ("All", "Full Automation", "Half Automation"):
            b = QPushButton(name)
            b.setObjectName("seg")
            b.setCheckable(True)
            b.setChecked(name == "All")
            b.clicked.connect(lambda _=False, n=name: self.set_filter(n))
            self.seg_group.addButton(b)
            seg.addWidget(b)
        seg.addStretch()
        lay.addLayout(seg)

        split = QSplitter(Qt.Horizontal)
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["#", "Workflow", "Automation", "Frequency (14d)", "Saves / wk"])
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setShowGrid(False)
        self.table.setFocusPolicy(Qt.NoFocus)
        self.table.setAlternatingRowColors(False)
        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(1, QHeaderView.Stretch)
        for c in (2, 3, 4):
            hh.setSectionResizeMode(c, QHeaderView.ResizeToContents)
        self.table.itemSelectionChanged.connect(self.show_detail)
        split.addWidget(self.table)

        detail = QFrame()
        detail.setObjectName("card")
        dl = QVBoxLayout(detail)
        self.detail = QTextBrowser()
        self.detail.setOpenExternalLinks(True)
        self.detail.setStyleSheet("border: none;")
        self.detail.setHtml("<p style='color:#64748b'>Select a workflow to see the observed chain, "
                            "why it fits Full or Half automation, and recent tool reviews.</p>")
        self.gen_btn = QPushButton("Generate Ready-to-Run Code")
        self.gen_btn.setObjectName("primary")
        self.gen_btn.setEnabled(False)
        self.gen_btn.clicked.connect(self.generate_code)
        dl.addWidget(self.detail, 1)
        dl.addWidget(self.gen_btn)
        split.addWidget(detail)
        split.setSizes([700, 520])
        lay.addWidget(split, 1)
        return w

    def set_status(self, text: str, busy: bool = False) -> None:
        self.status.setText(text)
        self.progress.setVisible(busy)

    def refresh_kpis(self) -> None:
        try:
            with Database() as db:
                s = db.stats()
        except Exception:
            s = {"logged_hours": 0, "active_apps": 0}
        self.kpi_hours.set(f"{s['logged_hours']:.1f} h")
        self.kpi_apps.set(str(s["active_apps"]))
        wfs = (self.report or {}).get("workflows", [])
        self.kpi_flows.set(str(len(wfs)) if self.report else "–")
        mins = sum(int(w.get("weekly_time_saved_mins") or 0) for w in wfs)
        self.kpi_saved.set(f"{mins // 60} h {mins % 60} m" if self.report else "–")

    def load_latest(self) -> None:
        path = analyzer.latest_report_path()
        self.report = analyzer.load_report(path)
        if self.report:
            self.subtitle.setText(
                f"{self.report.get('iso_week', '')} · {self.report.get('model', '')} · "
                f"generated {self.report.get('generated_at', '')} · {path.name}")
        self.populate()

    def set_filter(self, name: str) -> None:
        self.filter = name
        self.populate()

    def _filtered(self) -> list[dict]:
        wfs = (self.report or {}).get("workflows", [])
        if self.filter == "Full Automation":
            return [w for w in wfs if w.get("automation_level", "").startswith("Full")]
        if self.filter == "Half Automation":
            return [w for w in wfs if w.get("automation_level", "").startswith("Half")]
        return wfs

    def populate(self) -> None:
        rows = self._filtered()
        self.table.setRowCount(len(rows))
        for r, w in enumerate(rows):
            level = w.get("automation_level", "")
            vals = [str(w.get("priority_rank", r + 1)), w.get("workflow_name", ""),
                    "Full" if level.startswith("Full") else "Half (HITL)",
                    w.get("frequency_14d", ""), f"{w.get('weekly_time_saved_mins', 0)} min"]
            for c, v in enumerate(vals):
                item = QTableWidgetItem(v)
                item.setData(Qt.UserRole, w)
                if c == 2:
                    item.setForeground(Qt.darkGreen if level.startswith("Full") else Qt.darkYellow)
                self.table.setItem(r, c, item)
            self.table.setRowHeight(r, 34)
        self.gen_btn.setEnabled(False)

    def current_workflow(self) -> dict | None:
        items = self.table.selectedItems()
        return items[0].data(Qt.UserRole) if items else None

    def show_detail(self) -> None:
        w = self.current_workflow()
        if not w:
            return
        e = html.escape
        steps = "".join(f"<li>{e(s)}</li>" for s in w.get("observed_pattern", []))
        tools = ""
        for t in w.get("recommended_tools", []):
            src = t.get("source_url")
            link = f" · <a style='color:{ACCENT}' href='{e(src)}'>source</a>" if src else ""
            tools += (f"<li><b>{e(t.get('name', ''))}</b> <span style='color:#64748b'>({e(t.get('cost', ''))})</span>"
                      f"{link}<br>{e(t.get('why', ''))}"
                      f"<br><i style='color:#475569'>{e(t.get('recent_review_insight', ''))}</i></li>")
        color = "#15803d" if w.get("automation_level", "").startswith("Full") else "#b45309"
        self.detail.setHtml(f"""
            <h2 style='margin:0'>{e(w.get('workflow_name', ''))}</h2>
            <p style='color:#64748b'>{e(w.get('frequency_14d', ''))} · saves ~{w.get('weekly_time_saved_mins', 0)} min/week</p>
            <h3>Observed chain</h3><ol>{steps}</ol>
            <h3 style='color:{color}'>{e(w.get('automation_level', ''))}</h3>
            <p>{e(w.get('automation_rationale', ''))}</p>
            <h3>Recommended tools (30-day review check)</h3><ul>{tools}</ul>
            <h3>Implementation</h3><p>{e(w.get('implementation_summary', ''))}</p>""")
        self.gen_btn.setEnabled(True)

    # ---------------------------------------------------------- actions
    # ------------------------------------------------- single instance
    def _poll_requests(self) -> None:
        """Handle requests handed over by a second dashboard launch or the tray."""
        action = singleton.take_request()
        if not action:
            return
        self.bring_to_front()
        if action == "auto-analyze":
            self.auto_analyze = True  # mark the week when the (running or new) analysis finishes
        if action in ("auto-analyze", "analyze-now"):
            self.tabs.setCurrentIndex(0)
            if self.analysis_running:
                self.set_status(self.status.text() or "Analysis already running…", busy=True)
            else:
                self.start_analysis()

    def bring_to_front(self) -> None:
        if self.isMinimized():
            self.showNormal()
        self.show()
        self.raise_()
        self.activateWindow()

    @property
    def analysis_running(self) -> bool:
        return not self.analyze_btn.isEnabled()

    def start_analysis(self) -> None:
        if not appconfig.get_api_key():
            self.set_status("Add your GEMINI_API_KEY in Settings to run the analysis.")
            self.tabs.setCurrentIndex(1)
            return
        self.analyze_btn.setEnabled(False)
        self.set_status("Starting analysis…", busy=True)
        self._threads.append(run_in_thread(
            self, analyzer.run_analysis, progress=None,
            model_override=appconfig.load_config().get("model_override") or None,
            on_progress=lambda m: self.set_status(m, busy=True),
            on_done=self._analysis_done, on_fail=self._analysis_failed))

    def _analysis_done(self, result) -> None:
        path, report = result
        if self.auto_analyze:
            week = analyzer.mark_weekly_done()
            self.auto_analyze = False
            self.set_status(f"Weekly analysis for {week} complete.")
        else:
            self.set_status(f"Analysis complete: {path.name}")
        self.analyze_btn.setEnabled(True)
        self.load_latest()
        self.refresh_kpis()
        self.model_label.setText(report.get("model", ""))

    def _analysis_failed(self, msg: str) -> None:
        self.analyze_btn.setEnabled(True)
        self.set_status(f"Analysis failed: {msg}")

    def generate_code(self) -> None:
        w = self.current_workflow()
        if not w:
            return
        if not appconfig.get_api_key():
            self.tabs.setCurrentIndex(1)
            return
        self.gen_btn.setEnabled(False)
        self.set_status(f"Generating code for “{w.get('workflow_name')}”…", busy=True)
        model = (appconfig.load_config().get("model_override") or (self.report or {}).get("model")) or None

        def done(gen):
            self.gen_btn.setEnabled(True)
            self.set_status(f"Code ready ({gen.filename}).")
            CodeDialog(self, gen, w.get("workflow_name", "")).exec()

        def fail(msg):
            self.gen_btn.setEnabled(True)
            self.set_status(f"Code generation failed: {msg}")

        self._threads.append(run_in_thread(self, codegen.generate_code, w, model, on_done=done, on_fail=fail))

    # ---------------------------------------------------------- settings
    def _build_settings(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 12, 0, 0)
        lay.setSpacing(14)
        cfg = appconfig.load_config()

        def section(title: str, note: str = "") -> QVBoxLayout:
            card = QFrame()
            card.setObjectName("card")
            v = QVBoxLayout(card)
            v.setContentsMargins(16, 12, 16, 12)
            h = QLabel(f"<b>{title}</b>")
            v.addWidget(h)
            if note:
                n = QLabel(note)
                n.setObjectName("muted")
                n.setWordWrap(True)
                v.addWidget(n)
            lay.addWidget(card)
            return v

        # API key
        v = section("Gemini API key", f"Stored only in {appconfig.env_path()} (git-ignored).")
        row = QHBoxLayout()
        self.key_edit = QLineEdit(appconfig.get_api_key())
        self.key_edit.setEchoMode(QLineEdit.Password)
        self.key_edit.setPlaceholderText("GEMINI_API_KEY")
        show = QPushButton("Show")
        show.setCheckable(True)
        show.toggled.connect(lambda on: self.key_edit.setEchoMode(QLineEdit.Normal if on else QLineEdit.Password))
        save_key = QPushButton("Save")
        save_key.setObjectName("primary")
        save_key.clicked.connect(self._save_key)
        row.addWidget(self.key_edit, 1)
        row.addWidget(show)
        row.addWidget(save_key)
        v.addLayout(row)

        # model
        v = section("Reasoning model", "Auto-selects the highest-reasoning model your API key can use at analysis "
                    "time: gemini-4 carbon (thinking: high) > neon > hydrogen / newest gemini-*-pro "
                    f"(fallback {appconfig.DEFAULT_FALLBACK_MODEL}). Set an override to pin one.")
        row = QHBoxLayout()
        row.addWidget(QLabel("Auto-selected:"))
        self.model_label = QLabel((self.report or {}).get("model", "not detected yet"))
        self.model_label.setStyleSheet("font-weight:600")
        detect = QPushButton("Detect best model")
        detect.clicked.connect(self._detect_model)
        row.addWidget(self.model_label)
        row.addStretch()
        row.addWidget(detect)
        v.addLayout(row)
        row = QHBoxLayout()
        self.override_edit = QLineEdit(cfg.get("model_override", ""))
        self.override_edit.setPlaceholderText("Override, e.g. gemini-2.5-pro (leave empty for auto)")
        save_ov = QPushButton("Save override")
        save_ov.clicked.connect(self._save_override)
        row.addWidget(self.override_edit, 1)
        row.addWidget(save_ov)
        v.addLayout(row)

        bottom = QHBoxLayout()
        # blacklist
        card = QFrame()
        card.setObjectName("card")
        bv = QVBoxLayout(card)
        bv.addWidget(QLabel("<b>Game / app blacklist</b>"))
        n = QLabel("All logging pauses while any of these processes runs. One .exe name per line.")
        n.setObjectName("muted")
        n.setWordWrap(True)
        bv.addWidget(n)
        self.blacklist_edit = QPlainTextEdit("\n".join(appconfig.load_blacklist()))
        bv.addWidget(self.blacklist_edit, 1)
        sb = QPushButton("Save blacklist")
        sb.clicked.connect(self._save_blacklist)
        bv.addWidget(sb, alignment=Qt.AlignRight)
        bottom.addWidget(card, 1)
        # folders
        card = QFrame()
        card.setObjectName("card")
        fv = QVBoxLayout(card)
        fv.addWidget(QLabel("<b>Tracked folders</b>"))
        n = QLabel("File create / rename / move events. Restart the daemon (tray > Exit, then relaunch) to apply.")
        n.setObjectName("muted")
        n.setWordWrap(True)
        fv.addWidget(n)
        self.folder_list = QListWidget()
        self.folder_list.addItems(cfg.get("tracked_folders", []))
        fv.addWidget(self.folder_list, 1)
        fr = QHBoxLayout()
        add = QPushButton("Add…")
        add.clicked.connect(self._add_folder)
        rem = QPushButton("Remove")
        rem.clicked.connect(lambda: [self.folder_list.takeItem(self.folder_list.row(i))
                                     for i in self.folder_list.selectedItems()])
        savef = QPushButton("Save folders")
        savef.clicked.connect(self._save_folders)
        fr.addWidget(add)
        fr.addWidget(rem)
        fr.addStretch()
        fr.addWidget(savef)
        fv.addLayout(fr)
        bottom.addWidget(card, 1)
        lay.addLayout(bottom, 1)

        self.settings_status = QLabel("")
        self.settings_status.setObjectName("muted")
        lay.addWidget(self.settings_status)
        return w

    def _save_key(self) -> None:
        appconfig.set_api_key(self.key_edit.text())
        self.settings_status.setText("API key saved to .env")

    def _save_override(self) -> None:
        cfg = appconfig.load_config()
        cfg["model_override"] = self.override_edit.text().strip()
        appconfig.save_config(cfg)
        self.settings_status.setText("Model override saved." if cfg["model_override"] else "Using auto-selection.")

    def _detect_model(self) -> None:
        if not appconfig.get_api_key():
            self.settings_status.setText("Save an API key first.")
            return
        self.model_label.setText("detecting…")
        self._threads.append(run_in_thread(
            self, lambda: analyzer.select_model(analyzer.make_client(), override=""),
            on_done=self.model_label.setText,
            on_fail=lambda m: self.model_label.setText(f"error: {m}")))

    def _save_blacklist(self) -> None:
        appconfig.save_blacklist(self.blacklist_edit.toPlainText().splitlines())
        self.blacklist_edit.setPlainText("\n".join(appconfig.load_blacklist()))
        self.settings_status.setText("Blacklist saved (the daemon reloads it within 30 s).")

    def _add_folder(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "Track folder", str(Path.home()))
        if d:
            self.folder_list.addItem(str(Path(d)))

    def _save_folders(self) -> None:
        cfg = appconfig.load_config()
        cfg["tracked_folders"] = [self.folder_list.item(i).text() for i in range(self.folder_list.count())]
        appconfig.save_config(cfg)
        self.settings_status.setText("Tracked folders saved. Restart the daemon to apply.")


def main() -> None:
    ap = argparse.ArgumentParser(description="FlowMiner dashboard")
    ap.add_argument("--auto-analyze", action="store_true", help="weekly run (records the ISO week)")
    ap.add_argument("--analyze-now", action="store_true", help="analyze the past 14 days on open")
    args = ap.parse_args()
    appconfig.data_dir()  # creates FLOWMINER_HOME\data if it does not exist yet
    os.chdir(appconfig.home())

    # Single instance: hand the request to the running window, focus it, exit.
    mutex = singleton.Mutex()
    if mutex.already_running:
        singleton.post_request(singleton.action_from_args(args.auto_analyze, args.analyze_now))
        singleton.allow_foreground_for_others()
        singleton.wait_and_focus()
        sys.exit(0)

    app = QApplication(sys.argv)
    app.setApplicationName("FlowMiner")
    app.setStyleSheet(QSS)
    win = MainWindow(auto_analyze=args.auto_analyze, analyze_now=args.analyze_now)
    win.show()
    code = app.exec()
    mutex.release()
    sys.exit(code)


if __name__ == "__main__":
    main()
