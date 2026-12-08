"""PosPro main panel: a guided workflow in three phases (see STEPS below and the user guide).

    Prepare   1 Data          rover files, time range, ephemeris
              2 Installation  vehicle, IMU model, lever arms, antenna check, output point
              3 Base          files or downloads, positions (PPP, CSRS-PPP, entered)
    Process   4 Processing    coupling mode, constellations, constraints, run
              5 Quality       summary, findings, map colouring, plots
              6 Calibration   antenna lever arms solved from the data
    Finish    7 Review        anomalies, Trajectory editor, decisions
              8 Export        SBET/SMRMSG, text files, map layers

Styled like the Mobile Mapper dashboard (ui/theme.py).
"""
import copy
import datetime
import json
import os
import time

import numpy as np

from qgis.core import Qgis, QgsApplication, QgsCoordinateReferenceSystem, QgsProject
from qgis.PyQt.QtCore import QDateTime, QSettings, Qt, QTimer, pyqtSignal
from qgis.PyQt.QtGui import QColor
from qgis.PyQt.QtWidgets import (QAbstractItemView, QButtonGroup, QCheckBox, QComboBox, QDateTimeEdit,
                                 QDialog, QDialogButtonBox, QDoubleSpinBox, QFileDialog, QFormLayout,
                                 QFrame, QGridLayout, QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
                                 QListWidget, QListWidgetItem, QMessageBox, QPlainTextEdit, QProgressBar,
                                 QPushButton, QRadioButton, QScrollArea, QStackedWidget, QTableWidget, QTableWidgetItem,
                                 QVBoxLayout, QWidget)

from ..core import csrs, engine, geo, pipeline, products, results, rinex
from ..core.project import FRAMES, IMU_PRESETS, PROJECT_SUFFIX, Project
from . import maplayers, theme
from .tasks import WorkTask
from dcs_core.header import PluginHeader
from dcs_core.window import PluginWindow

from .widgets import VEHICLE_PRESETS, Card, CoverageView, Section, StepButton, Toast, VehicleView
from . import antennacheck
from .marinepages import PAGES as MARINE_PAGES
from .plots import Donut


def _hint(text):
    l = QLabel(text)
    l.setObjectName("ppHint")
    l.setWordWrap(True)
    return l


def _title(text):
    l = QLabel(text)
    l.setObjectName("ppTitle")
    return l


def _dspin(lo, hi, dec, step, suffix="", val=0.0):
    s = QDoubleSpinBox()
    s.setRange(lo, hi)
    s.setDecimals(dec)
    s.setSingleStep(step)
    if suffix:
        s.setSuffix(suffix)
    s.setValue(val)
    s.setKeyboardTracking(False)
    return s


def _proc_dir(parent, name):
    """A project's processing folder beside its .dcsproj (DCS Core 1.18.0 layout)."""
    try:
        from dcs_core.project import is_processing_dir
    except ImportError:
        return False
    return is_processing_dir(parent, name)


def find_captures(job_folder, max_depth=5):
    """Mapper captures in a job folder: {"lines": survey line .clraw files, "nav": mapper 2.10 navigation
    recordings (.clraw), "anpp": Certus logs (.anpp), used only where there is no .clraw}. The Processing
    folder, the mapper's processed/ folders and the ephemeris side files are skipped."""
    from dcs_core import clraw as dclraw
    clr, anpp = [], []
    base = os.path.abspath(job_folder)
    for root, dirs, fs in os.walk(base):
        depth = root[len(base):].count(os.sep)
        dirs[:] = [x for x in dirs if x.lower() not in ("processing", "processed") and not x.startswith(".")
                   and depth < max_depth and not _proc_dir(root, x)]
        for f in fs:
            low = f.lower()
            if low.endswith(".clraw"):
                clr.append(os.path.join(root, f))
            elif low.endswith(".anpp") and "ephemeris" not in low:
                anpp.append(os.path.join(root, f))
    lines, nav = dclraw.split_navigation(clr)
    by_name = lambda x: (os.path.dirname(x), os.path.basename(x))      # noqa: E731 - a recording's files in order
    return {"lines": sorted(lines, key=by_name), "nav": sorted(nav, key=by_name),
            "anpp": [] if clr else sorted(anpp, key=by_name)}


def _scroll(widget):
    sa = QScrollArea()
    sa.setWidgetResizable(True)
    sa.setFrameShape(QFrame.Shape.NoFrame)
    sa.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    widget.setMinimumWidth(0)
    sa.setWidget(widget)
    return sa


def _qdt_to_gps(q):
    d, tm = q.date(), q.time()
    t = datetime.datetime(d.year(), d.month(), d.day(), tm.hour(), tm.minute(), tm.second())
    return geo.utc_to_gps(t)


# ===========================================================================

def _utc_qdt(unix_s):
    """A UTC QDateTime (QTimeZone: Qt.TimeSpec is deprecated from Qt 6.7)."""
    try:
        from qgis.PyQt.QtCore import QTimeZone
        return QDateTime.fromSecsSinceEpoch(int(unix_s), QTimeZone.utc())
    except (ImportError, AttributeError, TypeError):
        return QDateTime.fromSecsSinceEpoch(int(unix_s), Qt.TimeSpec.UTC)


def _edit_utc(w):
    try:
        from qgis.PyQt.QtCore import QTimeZone
        if hasattr(w, "setTimeZone"):           # Qt 6.7+
            w.setTimeZone(QTimeZone.utc())
            return
    except ImportError:
        pass
    w.setTimeSpec(Qt.TimeSpec.UTC)

class Page(QWidget):
    changed = pyqtSignal()

    def __init__(self, dock):
        super().__init__()
        self.dock = dock

    @property
    def project(self):
        return self.dock.project

    def refresh(self):
        pass

    def state(self):
        return "todo", ""


# ---------------------------------------------------------------------------
class DataPage(Page):
    def __init__(self, dock):
        super().__init__(dock)
        v = QVBoxLayout(self)
        v.addWidget(_title("Rover data"))
        v.addWidget(_hint("Add the Certus log (.anpp) or the mapper capture (.clraw). Split files of one "
                          "capture can be added together; they are read in name order."))
        self.files = QListWidget()
        self.files.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.files.setMinimumHeight(54)
        self.files.setMaximumHeight(90)
        v.addWidget(self.files)
        row = QHBoxLayout()
        b_add = QPushButton("Add files\u2026")
        b_rm = QPushButton("Remove")
        self.b_read = QPushButton("Read files")
        self.b_read.setObjectName("ppPrimary")
        row.addWidget(b_add)
        row.addWidget(b_rm)
        row.addStretch(1)
        row.addWidget(self.b_read)
        v.addLayout(row)
        b_add.clicked.connect(self.add_files)
        b_rm.clicked.connect(self.remove_files)
        self.b_read.clicked.connect(lambda: self.dock.run_extract(force=True))

        self.summary = QGroupBox("What the files contain")
        self.form = QFormLayout(self.summary)
        self.form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        v.addWidget(self.summary)

        tg = QGroupBox("Time range to process (UTC)")
        tl = QGridLayout(tg)
        self.t0 = QDateTimeEdit()
        self.t1 = QDateTimeEdit()
        for w in (self.t0, self.t1):
            w.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
            _edit_utc(w)
            w.setCalendarPopup(True)
            w.editingFinished.connect(self.store_times)
        b_all = QPushButton("Whole capture")
        b_all.clicked.connect(self.whole)
        tl.addWidget(QLabel("Start"), 0, 0)
        tl.addWidget(self.t0, 0, 1)
        tl.addWidget(QLabel("End"), 1, 0)
        tl.addWidget(self.t1, 1, 1)
        tl.addWidget(b_all, 0, 2, 2, 1)
        v.addWidget(tg)

        ng = QGroupBox("Satellite ephemeris")
        nl = QVBoxLayout(ng)
        self.auto_nav = QCheckBox("Download broadcast ephemeris")
        self.auto_nav.toggled.connect(self.store_nav)
        nl.addWidget(self.auto_nav)
        nl.addWidget(_hint("All constellations, from the IGS (internet). The Certus records GPS ephemeris "
                           "only; without internet add a navigation file from your base."))
        self.navs = QListWidget()
        self.navs.setMaximumHeight(70)
        nl.addWidget(self.navs)
        r2 = QHBoxLayout()
        b_nav = QPushButton("Add navigation file\u2026")
        b_navrm = QPushButton("Remove")
        b_nav.clicked.connect(self.add_nav)
        b_navrm.clicked.connect(self.remove_nav)
        r2.addWidget(b_nav)
        r2.addWidget(b_navrm)
        r2.addStretch(1)
        nl.addLayout(r2)
        self.cov = CoverageView()
        cw = QWidget()
        cl = QVBoxLayout(cw)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.addWidget(self.cov)
        cl.addWidget(_hint("Mint: good. Amber: degraded (IMU samples missing, fewer than 5 satellites). "
                           "Red: no data. Dashed lines: the processing span. Hover for times."))
        v.addWidget(Section("Data coverage", cw, expanded=True))
        v.addWidget(ng)
        v.addStretch(1)

    # ------------------------------------------------------------------
    def add_files(self):
        last = QSettings().value("PosPro/last_dir", "")
        if self.project and self.project.dcs:
            last = self.project.dcs.job_folder
        fs, _ = QFileDialog.getOpenFileNames(self, "Rover files", last,
                                             "Certus / mapper (*.anpp *.clraw *.clraw.partial);;All files (*)")
        if not fs:
            return
        QSettings().setValue("PosPro/last_dir", os.path.dirname(fs[0]))
        from ..core import marine
        from dcs_core import clraw as dclraw
        son = [f for f in fs if f.lower().endswith(".clraw") and dclraw.is_sonar(f)]
        if son:
            if self.project.dcs is None:
                theme.msg_warn(self, "PosPro", "These are sonar recordings (made by RemixPro from SonarView). Marine "
                                               "jobs need a DCS project: create one with New project in the project "
                                               "box, then add them.")
                return
            marine.adopt_sonar_files(self.project, son)
            fs = [f for f in fs if f not in son]
            if not fs:
                self.dock.toast("%d sonar recording file(s) added: this is a marine job" % len(son))
                self.dock.set_project(self.project)     # the marine pages, with the recordings
                return
        cur = self.project.cfg["rover"]["files"]
        for f in fs:
            if f not in cur:
                cur.append(f)
        self.project.cfg["rover"]["time_start"] = self.project.cfg["rover"]["time_end"] = None
        self.dock.save()
        self.refresh()
        self.dock.run_extract()

    def remove_files(self):
        sel = {i.data(Qt.ItemDataRole.UserRole) for i in self.files.selectedItems()}
        self.project.cfg["rover"]["files"] = [f for f in self.project.cfg["rover"]["files"] if f not in sel]
        self.dock.save()
        self.refresh()

    def add_nav(self):
        fs, _ = QFileDialog.getOpenFileNames(self, "RINEX navigation files", QSettings().value("PosPro/last_dir", ""),
                                             "RINEX navigation (*.rnx *.nav *.*n *.*g *.*p *.gz);;All files (*)")
        for f in fs:
            if f not in self.project.cfg["nav_files"]:
                self.project.cfg["nav_files"].append(f)
        self.dock.save()
        self.refresh()

    def remove_nav(self):
        sel = {i.data(Qt.ItemDataRole.UserRole) for i in self.navs.selectedItems()}
        self.project.cfg["nav_files"] = [f for f in self.project.cfg["nav_files"] if f not in sel]
        self.dock.save()
        self.refresh()

    def store_nav(self, on):
        self.project.cfg["auto_ephemeris"] = bool(on)
        self.dock.save()

    def store_times(self):
        span = self.project.capture_span()
        if not span:
            return
        a, b = _qdt_to_gps(self.t0.dateTime()), _qdt_to_gps(self.t1.dateTime())
        if b <= a:
            return
        t0, t1 = span
        self.project.cfg["rover"]["time_start"] = a if a > t0 + 0.5 else None
        self.project.cfg["rover"]["time_end"] = b if b < t1 - 0.5 else None
        self.dock.save()
        self.dock.update_steps()

    def whole(self):
        self.project.cfg["rover"]["time_start"] = self.project.cfg["rover"]["time_end"] = None
        self.dock.save()
        self.refresh()

    # ------------------------------------------------------------------
    def refresh(self):
        p = self.project
        self.files.clear()
        self.navs.clear()
        self.dock.show_coverage(self.cov, bases=False)
        if not p:
            return
        for f in p.cfg["rover"]["files"]:
            it = QListWidgetItem(os.path.basename(f))
            it.setData(Qt.ItemDataRole.UserRole, f)
            it.setToolTip(f)
            if not os.path.exists(f):
                it.setForeground(QColor(theme.RED))
                it.setToolTip("File not found")
            self.files.addItem(it)
        for f in p.cfg["nav_files"]:
            it = QListWidgetItem(os.path.basename(f))
            it.setData(Qt.ItemDataRole.UserRole, f)
            it.setToolTip(f)
            self.navs.addItem(it)
        self.auto_nav.blockSignals(True)
        self.auto_nav.setChecked(bool(p.cfg.get("auto_ephemeris", True)))
        self.auto_nav.blockSignals(False)
        while self.form.rowCount():
            self.form.removeRow(0)
        ex = p.cfg["rover"].get("extract") or {}
        if not ex:
            self.form.addRow(QLabel("Not read yet."))
            return

        def row(k, v, warn=False):
            l = QLabel(v)
            l.setWordWrap(True)
            l.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            if warn:
                l.setStyleSheet("color: #c47a00;")
            self.form.addRow(k, l)

        try:
            span = p.capture_span()
            if not span:
                raise ValueError("no time span")
            t0, t1 = span
            u0, u1 = geo.gps_to_utc(t0), geo.gps_to_utc(t1)
            row("Recording", "%s  to  %s UTC  (%s)%s" % (
                u0.strftime("%Y-%m-%d %H:%M:%S"), u1.strftime("%H:%M:%S"), geo.fmt_duration(t1 - t0),
                "" if p.capture_span_source() == "imu" else ";  from the real-time solution (no raw IMU)"))
            for w, g in ((self.t0, p.cfg["rover"].get("time_start") or t0), (self.t1, p.cfg["rover"].get("time_end") or t1)):
                w.blockSignals(True)
                ut = geo.gps_to_utc(g)
                q = _utc_qdt(int(geo.unix_from_utc(ut)))
                w.setMinimumDateTime(_utc_qdt(int(geo.unix_from_utc(u0))))
                w.setMaximumDateTime(_utc_qdt(int(geo.unix_from_utc(u1)) + 1))
                w.setDateTime(q)
                w.blockSignals(False)
        except (KeyError, ValueError):
            pass
        row("IMU (packet 28)", "%s samples at %.0f Hz; %s gaps" % (ex.get("imu_samples"), float(ex.get("imu_rate_hz", 0)),
                                                                 ex.get("imu_gaps", "0")),
            warn=int(ex.get("imu_gaps", "0") or 0) > 0)
        miss = float(ex.get("imu_missing_pct", "0") or 0)
        if miss >= 2.0:
            row("", "%.0f%% of the IMU data is missing (longest hole %.1f s). The recording lost Certus data: "
                    "inertial processing bridges each hole on the IMU's last motion, so results are poorer "
                    "than the data allow. Check the Certus link on the mapper." % (
                        miss, float(ex.get("imu_longest_gap_s", "0") or 0)), True)
        if int(ex.get("imu_before_time_valid", "0") or 0):
            row("", "%s IMU samples before GNSS time was valid were skipped" % ex.get("imu_before_time_valid"))
        if int(ex.get("imu_pairing_lag", "0") or 0):
            row("", "IMU time stamps were shifted %s sample(s) to match packet 20" % ex.get("imu_pairing_lag"), True)
        if "obs0_epochs" in ex:
            iv = float(ex.get("obs0_interval_s", 0) or 0)
            whole = abs(round(iv * 8) - iv * 8) < 1e-6 and iv > 0 and (1.0 / iv) % 1 < 1e-6
            row("GNSS (packet 60)", "%s epochs every %.3f s, %s satellites on average" % (
                ex.get("obs0_epochs"), iv, ex.get("obs0_mean_sats")))
            row("Signals", ex.get("obs0_signals", "").replace(" ", ", "))
            if iv and not whole:
                row("", "Epochs are not on whole seconds (%.0f ms). Base data are interpolated to the rover "
                        "epochs; set the Certus to 125 ms (GPS+GLONASS+Galileo) for whole-second epochs." % (iv * 1000), True)
            if "R" not in ex.get("obs0_signals", ""):
                row("", "GLONASS is off on the Certus. Turning it on adds satellites for fixing under trees.", True)
        else:
            row("GNSS (packet 60)", "none \u2013 raw observations were not recorded", True)
        row("Ephemeris (packet 61)", "%s GPS ephemerides" % ex.get("gps_ephemerides", "0"))
        if int(ex.get("crc_errors", "0") or 0):
            row("Checksum errors", ex.get("crc_errors"), True)
        hw = p.cfg["rover"].get("hardware")
        if hw:
            row("Mapper hardware", "hardware.json found in the capture (offsets can be used on the Installation page)")

    def state(self):
        p = self.project
        if not p or not p.cfg["rover"]["files"]:
            return "todo", "add rover files"
        ex = p.cfg["rover"].get("extract") or {}
        if not ex:
            return "todo", "not read yet"
        span = p.capture_span()
        dur = geo.fmt_duration(span[1] - span[0]) if span else ""
        if "obs0_epochs" not in ex:
            if p.cfg["processing"].get("mode") == "rt" and span:
                return "done", dur + " (real-time)"       # the real-time mode needs no raw GNSS
            return "error", "no raw GNSS"
        return "done", dur


# ---------------------------------------------------------------------------
def scan_base(files, name, frame):
    """The base entry for RINEX files (header and observation coverage). Runs in a background task."""
    info = rinex.header_info(files[0], scan_body=True)
    ent = {"name": name or info.get("marker") or os.path.basename(files[0])[:8], "files": files,
           "approx_xyz": info.get("approx_xyz"), "antenna": (info.get("antenna") or "").strip(),
           "delta_hen": list(info.get("delta_hen") or (0, 0, 0)), "interval": info.get("interval"),
           "first": info["first"].isoformat() if info.get("first") else None,
           "last": info["last"].isoformat() if info.get("last") else None,
           "pos_source": "rinex", "xyz": list(info["approx_xyz"]) if info.get("approx_xyz") else None,
           "frame": frame, "epoch": "",
           "coverage": info.get("segments") or [], "low_sats": info.get("low_sats") or []}
    for f in files[1:]:
        try:
            more = rinex.header_info(f, scan_body=True)
            ent["coverage"] += more.get("segments") or []
            ent["low_sats"] += more.get("low_sats") or []
            if more.get("last"):
                ent["last"] = max(ent["last"] or "", more["last"].isoformat())
        except Exception:       # noqa: BLE001
            pass
    if info.get("hatanaka"):
        ent["hatanaka"] = True
    return ent


class BasePage(Page):
    COLS = ["Base", "Distance", "Interval", "Covers", "Position from"]

    def __init__(self, dock):
        super().__init__(dock)
        v = QVBoxLayout(self)
        v.addWidget(_title("Base stations"))
        v.addWidget(_hint("Tight coupling uses one base station. Pick the nearest one that covers the whole "
                          "drive (green ring: 20 km, amber 40 km, red 60 km on the map)."))
        self.table = QTableWidget(0, len(self.COLS))
        self.table.setHorizontalHeaderLabels([c.upper() for c in self.COLS])
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setMinimumHeight(110)
        self.table.itemSelectionChanged.connect(self.show_selected)
        v.addWidget(self.table)
        row = QHBoxLayout()
        b_add = QPushButton("Add RINEX\u2026")
        b_dl = QPushButton("Download\u2026")
        b_dl.setToolTip("Map of the reference stations around the drive (NOAA CORS, IGS, NRCan, commercial RTK "
                        "networks, GEODNET): click one, choose the rate, download its RINEX and the precise orbits.")
        b_dl.clicked.connect(self.open_finder)
        b_rm = QPushButton("Remove")
        self.b_use = QPushButton("Use this base")
        row.addWidget(b_add)
        row.addWidget(b_dl)
        row.addWidget(b_rm)
        row.addStretch(1)
        row.addWidget(self.b_use)
        v.addLayout(row)
        b_add.clicked.connect(self.add_rinex)
        b_rm.clicked.connect(self.remove)
        self.b_use.clicked.connect(self.use_selected)

        self.edit = QGroupBox("Position of the selected base (marker)")
        g = QFormLayout(self.edit)
        self.src = QComboBox()
        for k, label in (("rinex", "RINEX header (approximate)"), ("manual", "Entered / published"),
                         ("ppp", "Built-in PPP"), ("csrs", "NRCan CSRS-PPP")):
            self.src.addItem(label, k)
        self.lat = QLineEdit()
        self.lon = QLineEdit()
        self.hgt = QLineEdit()
        for w, ph in ((self.lat, "decimal degrees"), (self.lon, "decimal degrees"),
                      (self.hgt, "ellipsoidal, m")):
            w.setPlaceholderText(ph)
        self.frame = QComboBox()
        for k, f in FRAMES.items():
            self.frame.addItem(f["label"], k)
        self.epoch = QLineEdit()
        self.epoch.setPlaceholderText("e.g. 1997.0")
        self.ant = QLineEdit()
        self.ant.setPlaceholderText("from RINEX")
        self.anth = _dspin(-10, 100, 4, 0.001, " m")
        g.addRow("Source", self.src)
        g.addRow("Latitude", self.lat)
        g.addRow("Longitude", self.lon)
        g.addRow("Height", self.hgt)
        g.addRow("Frame", self.frame)
        g.addRow("Epoch", self.epoch)
        g.addRow("Antenna type", self.ant)
        g.addRow("ARP height", self.anth)
        b_save = QPushButton("Save position")
        b_save.clicked.connect(self.save_position)
        g.addRow("", b_save)
        v.addWidget(self.edit)

        pg = QGroupBox("Compute the base position")
        pl = QVBoxLayout(pg)
        self.b_ppp = QPushButton("Built-in PPP")
        self.b_ppp.setToolTip("Static PPP with IGS precise orbits and clocks (downloaded). Gives ITRF2020 at the "
                              "observation date, transformed to NAD83(CSRS) at the same date.")
        self.b_csrs = QPushButton("Send to NRCan CSRS-PPP")
        self.email = QLineEdit()
        self.email.setPlaceholderText("CSRS-PPP user name (e-mail)")
        self.csrs_epoch = QComboBox()
        for label, val in (("New Brunswick (1997.0)", "1997-01-01"),
                           ("Federal (2010.0)", "2010-01-01"), ("Observation date", "CURR")):
            self.csrs_epoch.addItem(label, val)
        pl.addWidget(self.b_ppp)
        pl.addWidget(_hint("Precise orbits from the IGS; cached for offline use. Needs \u2265 2 h of base data "
                           "for cm level; reported at the observation date (no velocity applied)."))
        ff = QFormLayout()
        ff.addRow("E-mail", self.email)
        ff.addRow("NAD83(CSRS) epoch", self.csrs_epoch)
        pl.addLayout(ff)
        pl.addWidget(self.b_csrs)
        self.ppp_out = QLabel("")
        self.ppp_out.setWordWrap(True)
        self.ppp_out.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        pl.addWidget(self.ppp_out)
        self.b_ppp.clicked.connect(self.run_ppp)
        self.b_csrs.clicked.connect(self.run_csrs)
        self.cov = CoverageView()
        cw = QWidget()
        cl = QVBoxLayout(cw)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.addWidget(self.cov)
        cl.addWidget(_hint("Each base must cover the whole drive (red = no base data over the rover's time)."))
        v.addWidget(Section("Data coverage", cw, expanded=True))
        v.addWidget(pg)
        v.addStretch(1)

    # ------------------------------------------------------------------
    def selected(self):
        rows = self.table.selectionModel().selectedRows() if self.table.selectionModel() else []
        if not rows:
            return None
        bid = self.table.item(rows[0].row(), 0).data(Qt.ItemDataRole.UserRole)
        return self.project.base(bid)

    def add_base_file(self, files, name=None, then=None):
        """Scan the base files in the background (a 1 s daily RINEX takes a while), then add the base."""
        frame = self.project.cfg["frame"]["name"]

        def work(ctx):
            return scan_base(files, name, frame)

        def done(ok, res):
            if not ok:
                theme.msg_warn(self, "PosPro", "Cannot read %s:\n%s" % (files[0], res))
                return
            b = self.add_base_entry(res)
            if then is not None:
                then(b)
        self.dock.start_task("Reading base files", work, done)

    def add_base_entry(self, ent):
        b = self.project.add_base(ent)
        self.dock.save()
        self.refresh()
        self.dock.refresh_map_bases()
        return b

    def add_rinex(self):
        fs, _ = QFileDialog.getOpenFileNames(self, "Base station RINEX observation files",
                                             QSettings().value("PosPro/last_dir", ""),
                                             "RINEX observations (*.obs *.rnx *.crx *.*o *.*d *.gz);;All files (*)")
        if not fs:
            return
        self.add_base_file(fs)

    def _span_days(self):
        span = self.project.rover_span()
        if not span:
            theme.msg_info(self, "PosPro", "Read the rover files first (Data page).")
            return None
        return products.days_between(span[0], span[1])

    def open_finder(self):
        from .basefinder import BaseFinder
        p = self.project
        days = self._span_days()
        if not days:
            return
        xyz = p.approx_xyz()
        if not xyz:
            theme.msg_info(self, "PosPro", "Read the rover files first (Data page).")
            return
        llh = geo.ecef2llh(*xyz)
        rows = results.load_rt(os.path.join(p.work_dir, "extract", "rt.bin"), 2.0) or []
        track = [(r[1], r[2]) for r in rows]
        if not track and self.dock._marine:            # the boat's track: the recordings' autopilot positions
            for rec in self.dock.marine_recordings():
                if isinstance(rec, Exception):
                    continue
                P = rec.vehicle()["pos"]
                step = max(1, len(P) // 2000)
                track += [(float(a), float(b)) for a, b in zip(P["lat"][::step], P["lon"][::step])]
        if track:
            llh = (sum(t[0] for t in track) / len(track), sum(t[1] for t in track) / len(track), llh[2])
        dlg = BaseFinder(self, p, days, llh, track)
        dlg.exec()
        dlg.deleteLater()           # its own map canvas and basemap go with it
        if dlg.result:
            files, st = dlg.result
            where = dlg.saved_to or os.path.dirname(files[0])

            def added(b):
                if st is not None and b is not None and st.extra.get("xyz_published"):
                    b["note"] = "published position available from %s" % st.network
                    self.dock.save()
                self.dock.toast("%s added as a base \u2013 %d file%s saved to %s" % (
                    st.sid if st else "Station", len(files), "" if len(files) == 1 else "s", where))
                self.dock.log("info", "base files saved to %s" % where)
            self.add_base_file(files, st.sid[:4].upper() if st else None, then=added)

    def remove(self):
        b = self.selected()
        if b:
            self.project.remove_base(b["id"])
            self.dock.save()
            self.refresh()
            self.dock.refresh_map_bases()

    def use_selected(self):
        b = self.selected()
        if b:
            self.project.cfg["base_selected"] = b["id"]
            self.dock.save()
            self.refresh()
            self.dock.refresh_map_bases()

    def show_selected(self):
        b = self.selected()
        self.edit.setEnabled(b is not None)
        if not b:
            return
        i = self.src.findData(b.get("pos_source", "rinex"))
        self.src.setCurrentIndex(max(0, i))
        xyz = b.get("xyz")
        if xyz:
            lat, lon, h = geo.ecef2llh(*xyz)
            self.lat.setText("%.9f" % lat)
            self.lon.setText("%.9f" % lon)
            self.hgt.setText("%.4f" % h)
        else:
            self.lat.clear(); self.lon.clear(); self.hgt.clear()
        self.frame.setCurrentIndex(max(0, self.frame.findData(b.get("frame") or "NAD83(CSRS)")))
        self.epoch.setText(str(b.get("epoch") or ""))
        self.ant.setText(b.get("antenna", ""))
        self.anth.setValue(float((b.get("delta_hen") or [0])[0]))
        msg = []
        if b.get("ppp"):
            q = b["ppp"]
            msg.append("Built-in PPP (%s, %.1f h, %s): \u03c3 %.3f / %.3f / %.3f m" % (
                q.get("when", ""), q.get("duration_h", 0), ", ".join(q.get("products", [])), *q.get("sd", [0, 0, 0])))
        if b.get("csrs"):
            c = b["csrs"]
            msg.append("CSRS-PPP %s epoch %s" % (c.get("frame"), c.get("epoch")))
        if b.get("hatanaka"):
            msg.append("Compact RINEX: decompressed automatically.")
        self.ppp_out.setText("\n".join(msg))

    def save_position(self):
        b = self.selected()
        if not b:
            return
        try:
            lat, lon, h = float(self.lat.text()), float(self.lon.text()), float(self.hgt.text())
            if not (-90 <= lat <= 90 and -180 <= lon <= 180 and -500 < h < 9000):
                raise ValueError
        except ValueError:
            theme.msg_warn(self, "PosPro", "Enter latitude, longitude (decimal degrees) and ellipsoidal height.")
            return
        b["xyz"] = list(geo.llh2ecef(lat, lon, h))
        b["pos_source"] = self.src.currentData()
        b["frame"] = self.frame.currentData()
        b["epoch"] = self.epoch.text().strip()
        b["antenna"] = self.ant.text().strip()
        dh = list(b.get("delta_hen") or [0, 0, 0])
        dh[0] = self.anth.value()
        b["delta_hen"] = dh
        self.project.cfg["frame"] = {"name": b["frame"], "epoch": b["epoch"]}
        self.dock.save()
        self.refresh()
        self.dock.refresh_map_bases()

    def run_ppp(self):
        b = self.selected() or self.project.base()
        if not b:
            return

        def work(ctx):
            return pipeline.ppp_base(self.project, b, ctx)

        def done(ok, res):
            if not ok:
                theme.msg_warn(self, "PosPro", "PPP failed:\n%s" % res)
                return
            b["ppp"] = res
            xyz = res["itrf_xyz"]
            if (b.get("frame") or self.project.cfg["frame"]["name"]) == "NAD83(CSRS)":
                xyz = geo.itrf_to_nad83csrs(xyz, res["epoch"])
                b["epoch"] = "%.3f" % res["epoch"]
                b["frame"] = "NAD83(CSRS)"
            else:
                b["frame"] = "ITRF2020"
                b["epoch"] = "%.3f" % res["epoch"]
            b["xyz"] = list(xyz)
            b["pos_source"] = "ppp"
            self.project.cfg["frame"] = {"name": b["frame"], "epoch": b["epoch"]}
            self.dock.save()
            self.refresh()
            self.dock.refresh_map_bases()
            self.dock.log("info", "Base %s from PPP: %s at epoch %s (velocity not applied)." % (
                b.get("name"), b["frame"], b["epoch"]))
        self.dock.start_task("PPP of base %s" % b.get("name", ""), work, done)

    def run_csrs(self):
        b = self.selected() or self.project.base()
        if not b:
            return
        email = self.email.text().strip()
        self.project.cfg["csrs"]["email"] = email
        epoch = self.csrs_epoch.currentData()
        self.project.cfg["csrs"]["epoch"] = epoch
        self.dock.save()

        def work(ctx):
            obs = pipeline.base_obs_file(self.project, b, ctx)
            return csrs.submit(obs, email, "NAD83", epoch, log=lambda m: ctx.log("info", m),
                               is_cancelled=ctx.cancelled)

        def done(ok, res):
            if not ok:
                theme.msg_warn(self, "PosPro", "CSRS-PPP failed:\n%s" % res)
                return
            summ, zpath = res
            systems = summ["systems"]
            key = next((k for k in systems if "NAD83" in k.upper()), next(iter(systems)))
            s = systems[key]
            b["xyz"] = s["xyz"]
            b["pos_source"] = "csrs"
            b["frame"] = "NAD83(CSRS)" if "NAD83" in key.upper() else "ITRF2020"
            dec = csrs.epoch_to_decimal(s.get("epoch"))
            b["epoch"] = ("%.1f" % dec) if dec else s.get("epoch", "")
            b["csrs"] = {"frame": key, "epoch": s.get("epoch"), "sigma95": s.get("sigma95"), "zip": zpath}
            self.project.cfg["frame"] = {"name": b["frame"], "epoch": b["epoch"]}
            self.dock.save()
            self.refresh()
            self.dock.refresh_map_bases()
        self.dock.start_task("CSRS-PPP for %s" % b.get("name", ""), work, done)

    # ------------------------------------------------------------------
    def refresh(self):
        p = self.project
        self.table.setRowCount(0)
        self.dock.show_coverage(self.cov, bases=True)
        if not p:
            return
        self.email.setText(p.cfg["csrs"].get("email", ""))
        i = self.csrs_epoch.findData(p.cfg["csrs"].get("epoch", "1997-01-01"))
        self.csrs_epoch.setCurrentIndex(max(0, i))
        rover = p.approx_xyz()
        span = p.rover_span()
        src_label = {"rinex": "RINEX header", "manual": "entered", "ppp": "built-in PPP", "csrs": "CSRS-PPP"}
        sel_row = 0
        for r, b in enumerate(p.cfg["bases"]):
            self.table.insertRow(r)
            name = b.get("name", "")
            if b.get("id") == p.cfg.get("base_selected"):
                name = "\u2605 " + name
                sel_row = r
            it = QTableWidgetItem(name)
            it.setData(Qt.ItemDataRole.UserRole, b.get("id"))
            self.table.setItem(r, 0, it)
            xyz = b.get("xyz") or b.get("approx_xyz")
            d = geo.distance_m(xyz, rover) / 1000.0 if (xyz and rover) else None
            di = QTableWidgetItem("%.1f km" % d if d is not None else "?")
            if d is not None:
                di.setForeground(QColor(theme.GREEN if d <= 20 else theme.AMBER if d <= 40 else theme.RED))
            self.table.setItem(r, 1, di)
            self.table.setItem(r, 2, QTableWidgetItem("%g s" % b["interval"] if b.get("interval") else "?"))
            cov = "?"
            if span and b.get("first") and b.get("last"):
                try:
                    # RINEX epochs are GPS time
                    f = (datetime.datetime.fromisoformat(b["first"]) - geo.GPS_EPOCH).total_seconds()
                    l = (datetime.datetime.fromisoformat(b["last"]) - geo.GPS_EPOCH).total_seconds()
                    c = max(0.0, min(span[1], l) - max(span[0], f)) / max(1.0, span[1] - span[0])
                    cov = "%.0f%%" % (100 * c)
                except ValueError:
                    pass
            self.table.setItem(r, 3, QTableWidgetItem(cov))
            pos = src_label.get(b.get("pos_source", ""), b.get("pos_source", ""))
            if b.get("frame"):
                pos += " \u2013 %s %s" % (b.get("frame"), b.get("epoch") or "")
            self.table.setItem(r, 4, QTableWidgetItem(pos))
        if p.cfg["bases"]:
            self.table.selectRow(sel_row)
        self.show_selected()

    def state(self):
        p = self.project
        if not p:
            return "todo", ""
        if p.cfg["processing"].get("positioning") == "ppp":
            return "done", "not needed (PPP)"
        if p.cfg["processing"].get("mode") == "rt":
            return "done", "not needed (real-time)"
        b = p.base()
        if not b:
            return "todo", "add a base station"
        if b.get("pos_source", "rinex") == "rinex":
            return "warn", "%s: approximate position" % b.get("name", "")
        return "done", "%s (%s)" % (b.get("name", ""), b.get("pos_source"))


# ---------------------------------------------------------------------------
class InstallPage(Page):
    """Laid out as the mapper's Settings > Hardware: mounting drawing,
    positioning and motion (Certus, GPS1, GPS2), survey sensor, vehicle."""

    AXES = ("Forward (m)", "Starboard (m)", "Down (m)")

    def __init__(self, dock):
        super().__init__(dock)
        self._loading = True
        v = QVBoxLayout(self)
        v.addWidget(_title("Installation"))
        v.addWidget(_hint("Offsets in metres from the Certus reference point in the vehicle frame: Forward +, "
                          "Starboard +, Down + \u2013 the same frame and values as the mapper's Settings > Hardware. "
                          "They are filled from the capture when the rover files are read."))

        # ---- mounting drawing ----
        dw = QWidget()
        dl = QVBoxLayout(dw)
        dl.setContentsMargins(0, 0, 0, 0)
        f = QFormLayout()
        self.vtype = QComboBox()
        for k, o in VEHICLE_PRESETS.items():
            self.vtype.addItem(o["label"], k)
        self.vtype.currentIndexChanged.connect(self.store)
        f.addRow("Vehicle", self.vtype)
        dl.addLayout(f)
        self.view = VehicleView()
        dl.addWidget(self.view)
        v.addWidget(Section("Mounting drawing", dw, expanded=True))

        # ---- positioning and motion ----
        pw = QWidget()
        pl = QVBoxLayout(pw)
        pl.setContentsMargins(0, 0, 0, 0)
        f = QFormLayout()
        self.imu = QComboBox()
        for k, dd in IMU_PRESETS.items():
            self.imu.addItem(dd["label"], k)
        self.imu.currentIndexChanged.connect(self.store)
        f.addRow("Positioning motion sensor", self.imu)
        self.angles = QLabel("\u2013")
        self.angles.setObjectName("ppVal")
        self.angles.setWordWrap(True)
        f.addRow("Mounting angles", self.angles)
        pl.addLayout(f)
        pl.addWidget(_hint("Roll + starboard down, pitch + bow up, heading + clockwise. The Certus applies its "
                           "alignment itself, so its output is already in the vehicle frame (shown for checking)."))
        self.rows, self.cmp = {}, {}
        pl.addLayout(self._offset_grid((("lever_antenna", "Primary GPS (GPS1)"),
                                        ("lever_antenna2", "Secondary GPS (GPS2)"))))
        self.use2 = QCheckBox("Use the secondary antenna in tight coupling")
        self.use2.setToolTip("The Certus records raw observations from both antennas. With both, heading stays "
                             "observable when parked or driving straight, and GNSS gaps are bridged better.")
        self.use2.toggled.connect(self.store)
        pl.addWidget(self.use2)
        mr = QHBoxLayout()
        self.b_meas2 = QPushButton("Measure GPS2 from the data")
        self.b_meas2.setToolTip("Carrier-phase baseline from GPS1 to GPS2 in the recorded observations, turned into "
                                "the vehicle frame with the Certus attitude and added to GPS1. Works parked or "
                                "driving; needs a few minutes with both antennas in the open. If the antennas may be "
                                "plugged in the wrong way round, use Check antennas first: the Certus heading used "
                                "here is turned 180\u00b0 by swapped antennas, which hides the swap.")
        self.b_meas2.clicked.connect(self.measure_gps2)
        mr.addWidget(self.b_meas2)
        self.b_antcheck = QPushButton("Check antennas")
        self.b_antcheck.setToolTip("Where were GPS1 and GPS2 really? Measures the GPS1\u2013GPS2 baseline while "
                                   "driving straight, using the direction of travel (not the Certus heading, which "
                                   "comes from the antennas), and compares it with the offsets here. Finds antennas "
                                   "plugged in the wrong way round.")
        self.b_antcheck.clicked.connect(lambda: antennacheck.run(self.dock, self))
        mr.addWidget(self.b_antcheck)
        mr.addStretch(1)
        pl.addLayout(mr)
        self.meas2 = _hint("")
        self.meas2.setVisible(False)
        pl.addWidget(self.meas2)
        v.addWidget(Section("Positioning and motion", pw, expanded=True))

        # ---- survey sensor / output point ----
        sw = QWidget()
        sl = QVBoxLayout(sw)
        sl.setContentsMargins(0, 0, 0, 0)
        f = QFormLayout()
        self.out_name = QLineEdit()
        self.out_name.setPlaceholderText("e.g. Lidar")
        self.out_name.editingFinished.connect(self.store)
        f.addRow("Name", self.out_name)
        sl.addLayout(f)
        sl.addLayout(self._offset_grid((("lever_output", "Sensor offsets"),)))
        sl.addWidget(_hint("The trajectory is exported at this point. Leave it at 0 to export at the Certus."))
        v.addWidget(Section("Survey sensor / output point", sw, expanded=True))

        # ---- vehicle ----
        vw = QWidget()
        vl = QVBoxLayout(vw)
        vl.setContentsMargins(0, 0, 0, 0)
        f = QFormLayout()
        self.toff = _dspin(-500, 500, 3, 0.5, " ms")
        self.toff.valueChanged.connect(self.store)
        f.addRow("IMU time offset", self.toff)
        vl.addLayout(f)
        vl.addLayout(self._offset_grid((("lever_nhc", "Rear axle centre"),)))
        vl.addWidget(_hint("The wheel constraints follow the vehicle chosen under Mounting drawing (the same Van, "
                           "Truck and Car as the mapper): the rear axle of a van or car may slide sideways at "
                           "0.10 m/s, of a truck at 0.15 m/s. For a platform without wheels, switch the "
                           "wheeled-vehicle constraint off on the Processing page."))
        vl.addWidget(_hint("The wheeled-vehicle constraint says the rear axle does not slide sideways or lift. "
                           "If the Certus is not above the axle, enter where the axle centre is: in a turn at "
                           "0.3 rad/s each metre of offset is 0.3 m/s of sideways speed at the Certus, three times "
                           "what the constraint allows. Measure it once per vehicle (tape to 5 cm is enough)."))
        v.addWidget(Section("Vehicle", vw, expanded=False))

        # ---- IMU mounting angles (vehicle against the IMU) ----
        mw = QWidget()
        ml = QVBoxLayout(mw)
        ml.setContentsMargins(0, 0, 0, 0)
        mf = QFormLayout()
        self.mount_p = _dspin(-45, 45, 3, 0.01, " \u00b0")
        self.mount_y = _dspin(-45, 45, 3, 0.01, " \u00b0")
        self.mount_mode = QComboBox()
        self.mount_mode.addItem("Estimate them from the drive, starting at these values", "estimate")
        self.mount_mode.addItem("Use these values as they are (do not estimate)", "fixed")
        for w_ in (self.mount_p, self.mount_y):
            w_.valueChanged.connect(self.store)
        self.mount_mode.currentIndexChanged.connect(self.store)
        mf.addRow("Pitch of the vehicle against the IMU", self.mount_p)
        mf.addRow("Yaw of the vehicle against the IMU", self.mount_y)
        mf.addRow("How processing uses them", self.mount_mode)
        ml.addLayout(mf)
        mr = QHBoxLayout()
        self.b_mount_last = QPushButton("Use the values from the last processing")
        self.b_mount_last.clicked.connect(self.use_last_mount)
        mr.addWidget(self.b_mount_last)
        mr.addStretch(1)
        ml.addLayout(mr)
        self.mount_last = _hint("")
        ml.addWidget(self.mount_last)
        ml.addWidget(_hint("The wheel constraints need to know which way the vehicle points in the IMU's frame. "
                           "If the Certus alignment set in the unit is a few degrees off the vehicle, every "
                           "processing estimates that offset again from the drive, and the forward and backward "
                           "passes can settle on different values (most often the yaw). Enter the offset here: "
                           "\u201cestimate, starting at these values\u201d lets it still adjust by about 1\u00b0; "
                           "\u201cuse as they are\u201d holds it fixed. Roll does not matter for the wheel "
                           "constraints. These angles belong to the captures recorded with the current Certus "
                           "alignment: once the alignment is corrected in the Certus, new captures need 0\u00b0."))
        v.addWidget(Section("IMU mounting correction", mw, expanded=True))

        br = QHBoxLayout()
        self.b_hw = QPushButton("Use offsets from the capture")
        self.b_hw.clicked.connect(lambda: self.use_hardware(ask=True))
        br.addWidget(self.b_hw)
        self.b_profile = QPushButton("System profile\u2026")
        self.b_profile.setToolTip("Save these checked offsets as the profile of the system that recorded the job, "
                                  "or use a saved profile for this job")
        self.b_profile.clicked.connect(self.open_profiles)
        br.addWidget(self.b_profile)
        br.addStretch(1)
        v.addLayout(br)
        self.src = _hint("")
        v.addWidget(self.src)
        v.addStretch(1)
        self._loading = False

    def _last_mount(self):
        r = (self.project.cfg.get("results") or {}).get("ins") if self.project else None
        return pipeline.mount_offset(r), r or {}

    def _show_last_mount(self):
        m, r = self._last_mount()
        self.b_mount_last.setEnabled(m is not None)
        if m is None:
            held = (self.project.cfg["installation"].get("mount_mode") == "fixed" and
                    bool(self.project.cfg.get("results")))
            self.mount_last.setText("The last processing held them at the values above." if held else
                                    "No estimate yet: process with the wheeled-vehicle constraint on (tight or "
                                    "loose coupling) to get one.")
            return
        per = []
        for name, res in sorted(r.items()):
            try:
                p_, y_ = [float(x) for x in str(res.get("vehicle_mount_offset_deg", "")).split(",")[:2]]
            except (TypeError, ValueError, AttributeError):
                continue
            per.append("%s %.2f\u00b0 / %.2f\u00b0" % (name.split()[0].lower(), p_, y_))
        self.mount_last.setText("Last processing: pitch %.2f \u00b1 %.2f\u00b0, yaw %.2f \u00b1 %.2f\u00b0%s"
                                % (m[0], m[2], m[1], m[3], (" (%s)" % ", ".join(per)) if per else ""))

    def use_last_mount(self):
        m, _r = self._last_mount()
        if m is None:
            return
        self.mount_p.setValue(round(m[0], 2))
        self.mount_y.setValue(round(m[1], 2))
        self.store()
        self.dock.toast("Pitch %.2f\u00b0, yaw %.2f\u00b0 set: process again to use them" % (m[0], m[1]))

    def _offset_grid(self, rows):
        grid = QGridLayout()
        grid.setHorizontalSpacing(8)
        for c, t in enumerate(self.AXES, start=1):
            l = QLabel(t.upper())
            l.setObjectName("ppKey")
            l.setAlignment(Qt.AlignmentFlag.AlignCenter)
            grid.addWidget(l, 0, c)
        r = 1
        for key, label in rows:
            kl = QLabel(label.upper())
            kl.setObjectName("ppKey")
            grid.addWidget(kl, r, 0)
            sp = []
            for c in range(3):
                s = _dspin(-50, 50, 3, 0.001, "")
                s.setMinimumWidth(70)
                s.valueChanged.connect(self.store)
                grid.addWidget(s, r, c + 1)
                sp.append(s)
            self.rows[key] = sp
            cl = QLabel("")
            cl.setObjectName("ppHint")
            cl.setWordWrap(True)
            cl.setVisible(False)
            grid.addWidget(cl, r + 1, 1, 1, 3)
            self.cmp[key] = cl
            r += 2
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(2, 1)
        grid.setColumnStretch(3, 1)
        return grid

    def refresh(self):
        p = self.project
        if not p:
            return
        self._loading = True
        inst = p.cfg["installation"]
        for k, sp in self.rows.items():
            for c in range(3):
                sp[c].setValue(float((inst.get(k) or [0, 0, 0])[c]))
        self.out_name.setText(inst.get("output_name", ""))
        self.toff.setValue(float(inst.get("time_offset_ms", 0)))
        self.use2.setChecked(bool(inst.get("use_antenna2", True)))
        md = inst.get("mount_deg") or [0.0, 0.0]
        self.mount_p.setValue(float(md[0]))
        self.mount_y.setValue(float(md[1]))
        self.mount_mode.setCurrentIndex(max(0, self.mount_mode.findData(inst.get("mount_mode", "estimate"))))
        self._show_last_mount()
        ex = p.cfg["rover"].get("extract") or {}
        self.use2.setEnabled(int(ex.get("obs1_epochs", 0) or 0) > 0 or not ex)
        veh = p.cfg["vehicle"]
        self.vtype.setCurrentIndex(max(0, self.vtype.findData(veh.get("type", "van"))))
        self.imu.setCurrentIndex(max(0, self.imu.findData(p.cfg["imu"].get("preset", "certus_evo"))))
        cap = pipeline.capture_offsets(p)
        self.b_hw.setVisible(bool(cap["source"]))
        self.src.setText(("Offsets from: %s" % inst["source"]) if inst.get("source") else
                         "Offsets entered by hand.")
        self._loading = False
        self.draw()

    def store(self, *_):
        if self._loading or not self.project:
            return
        inst = self.project.cfg["installation"]
        for k, sp in self.rows.items():
            inst[k] = [s.value() for s in sp]
        inst["output_name"] = self.out_name.text().strip() or "Output point"
        inst["time_offset_ms"] = self.toff.value()
        inst["use_antenna2"] = self.use2.isChecked()
        inst["mount_deg"] = [round(self.mount_p.value(), 3), round(self.mount_y.value(), 3)]
        inst["mount_mode"] = self.mount_mode.currentData()
        veh = self.project.cfg["vehicle"]
        if self.vtype.currentData() != veh.get("type"):
            veh["type"] = self.vtype.currentData()
            veh["outline"] = {}
        self.project.cfg["imu"]["preset"] = self.imu.currentData()
        self.dock.save()
        self.draw()
        self.dock.update_steps()

    def _compare(self, key, entered, ref, what):
        lab = self.cmp[key]
        if ref is None:
            lab.setVisible(False)
            return
        dmax = max(abs(a - b) for a, b in zip(entered, ref))
        ok = dmax < 0.01
        lab.setText("%s: %.3f, %.3f, %.3f m  %s" % (what, ref[0], ref[1], ref[2],
                    "\u2713 matches" if ok else "\u2260 differs by %.0f mm" % (dmax * 1000)))
        lab.setStyleSheet("color: %s;" % (theme.GREEN if ok else theme.AMBER))
        lab.setVisible(True)

    def draw(self):
        p = self.project
        inst = p.cfg["installation"]
        veh = p.cfg["vehicle"]
        outline = dict(VEHICLE_PRESETS.get(veh.get("type") or "van", VEHICLE_PRESETS["van"]))
        outline.update(veh.get("outline") or {})
        pts = {"gps1": tuple(inst["lever_antenna"]) + ("GPS1",)}
        if any(inst.get("lever_antenna2") or [0, 0, 0]):
            pts["gps2"] = tuple(inst["lever_antenna2"]) + ("GPS2",)
        if any(inst["lever_output"]):
            pts["output"] = tuple(inst["lever_output"]) + (inst.get("output_name") or "Output",)
        if any(inst["lever_nhc"]):
            pts["axle"] = tuple(inst["lever_nhc"]) + ("Axle",)
        self.view.set_points(pts, outline)
        cap = pipeline.capture_offsets(p)
        self._compare("lever_antenna", inst["lever_antenna"], cap["certus_antenna"], "Certus reports")
        hw = p.cfg["rover"].get("hardware") or {}
        if cap["certus_antenna2"] is not None:
            self._compare("lever_antenna2", inst["lever_antenna2"], cap["certus_antenna2"], "Certus reports")
        elif hw:
            self._compare("lever_antenna2", inst["lever_antenna2"], cap["antenna2"], "Mapper capture")
        elif cap["certus_dual"] == "automatic":
            ex = p.cfg["rover"].get("extract") or {}
            lab = self.cmp["lever_antenna2"]
            lab.setText("Certus dual antenna: automatic (%s) \u2013 the Certus works the offset out itself, so it "
                        "has no GPS2 offset to read. Use \u201cMeasure GPS2 from the data\u201d."
                        % ex.get("certus_dual_orientation", "?"))
            lab.setStyleSheet("color: %s;" % theme.DIM)
            lab.setVisible(True)
        else:
            self.cmp["lever_antenna2"].setVisible(False)
        self._compare("lever_output", inst["lever_output"], cap["lidar"] if hw else None, "Mapper Lidar offset")
        self._compare("lever_nhc", inst["lever_nhc"], cap["axle"], "Mapper rear axle")
        al = cap["alignment"]
        self.angles.setText("Roll %.2f\u00b0 \u00b7 Pitch %.2f\u00b0 \u00b7 Heading %.2f\u00b0" % tuple(al)
                            if al else "not in the capture")

    def measure_gps2(self):
        p = self.project
        if not p:
            return
        if not any(abs(x) > 1e-6 for x in p.cfg["installation"]["lever_antenna"]):
            theme.msg_info(self, "PosPro", "Enter (or read from the capture) the GPS1 offset first; GPS2 is "
                                           "measured from it.")
            return
        work_p = self.dock._work_copy()

        def work(ctx):
            return pipeline.measure_antenna2(work_p, ctx)

        def done(ok, res):
            if not ok:
                theme.msg_warn(self, "PosPro", "GPS2 could not be measured:\n\n%s" % str(res).splitlines()[0])
                return
            v, sd = res["value"], res["sd"]
            cur = p.cfg["installation"]["lever_antenna2"]
            diff = max(abs(a - b) for a, b in zip(v, cur)) if any(cur) else None
            self.meas2.setText("Measured GPS2: %.3f, %.3f, %.3f m (\u00b1 %.3f, %.3f, %.3f), antennas %.3f m apart, "
                               "%d fixed epochs (%.0f%%)%s" % (tuple(v) + tuple(sd) + (
                                   res["length"], res["epochs"], res["fixed_pct"],
                                   "" if diff is None else "; differs from the entered value by %.0f mm" % (diff * 1000))))
            self.meas2.setVisible(True)
            r = theme.msg_question(self, "PosPro", "GPS2 measured from the data:\n\n"
                                   "Forward %.3f m, Starboard %.3f m, Down %.3f m\n"
                                   "(\u00b1 %.3f, %.3f, %.3f m; antennas %.3f m apart)\n\nUse these values?"
                                   % (tuple(v) + tuple(sd) + (res["length"],)))
            if r == QMessageBox.StandardButton.Yes:
                p.cfg["installation"]["lever_antenna2"] = v
                src = p.cfg["installation"].get("source") or ""
                if "GPS2 measured" not in src:
                    p.cfg["installation"]["source"] = (src + " + " if src else "") + "GPS2 measured from the data"
                self.dock.save()
                self.refresh()
        self.dock.start_task("Measuring GPS2", work, done)

    def use_hardware(self, ask=False, quiet=False):
        """Fill the installation from the capture. Returns the list of what
        was set."""
        p = self.project
        cap = pipeline.capture_offsets(p)
        inst = p.cfg["installation"]
        msg = []
        if cap["antenna"] is not None:
            inst["lever_antenna"] = cap["antenna"]
            msg.append("GPS1 %.3f, %.3f, %.3f" % tuple(cap["antenna"]))
        if cap["antenna2"] is not None:
            inst["lever_antenna2"] = cap["antenna2"]
            msg.append("GPS2 %.3f, %.3f, %.3f" % tuple(cap["antenna2"]))
        if cap["lidar"] is not None and any(cap["lidar"]):
            inst["lever_output"] = cap["lidar"]
            inst["output_name"] = "Lidar"
            msg.append("Lidar %.3f, %.3f, %.3f" % tuple(cap["lidar"]))
        if cap["axle"] is not None:
            inst["lever_nhc"] = cap["axle"]
            msg.append("rear axle %.3f, %.3f, %.3f" % tuple(cap["axle"]))
        veh = cap["vehicle"] or {}
        if veh.get("type") in VEHICLE_PRESETS:
            p.cfg["vehicle"]["type"] = veh["type"]
            p.cfg["vehicle"]["outline"] = {k: v for k, v in veh.items() if k.endswith("_m")}
        if not msg:
            if ask:
                theme.msg_info(self, "PosPro", "The capture holds no offsets (no mapper hardware.json and no "
                                               "Certus installation packet). Enter them by hand.")
            return []
        inst["source"] = cap["source"]
        self.dock.save()
        self.refresh()
        if not quiet:
            theme.msg_info(self, "PosPro", "Offsets set from %s:\n\n%s" % (cap["source"], "\n".join(msg)))
        return msg

    # -------------------------------------------------------------- system profiles
    PROFILE_SECTIONS = ("antennas", "rear_axle", "imu", "vehicle")

    def profile_current(self):
        """This job's values in system-profile form (the Lidar section is the capture's, for comparison)."""
        p = self.project
        inst = p.cfg["installation"]
        ant = {"gnss1_m": [round(float(x), 4) for x in inst["lever_antenna"]],
               "gnss2_m": [round(float(x), 4) for x in inst["lever_antenna2"]]}
        ac = getattr(self.dock, "antenna_check", None)
        if ac and ac.get("verdict"):
            ant["note"] = "Check antennas: %s" % {"ok": "as installed", "swapped": "swapped",
                                                  "unclear": "not conclusive"}.get(ac["verdict"], ac["verdict"])
        veh = p.cfg["vehicle"]
        cur = {"antennas": ant,
               "rear_axle": {"axle_m": [round(float(x), 4) for x in inst["lever_nhc"]]},
               "imu": {"preset": p.cfg["imu"].get("preset", "certus_evo"),
                       "custom": dict(p.cfg["imu"].get("custom") or {})},
               "vehicle": {"type": veh.get("type", "van"), "length": veh.get("length"), "width": veh.get("width"),
                           "outline": dict(veh.get("outline") or {})}}
        hw = p.cfg["rover"].get("hardware") or {}
        cap = pipeline.capture_offsets(p)
        mnt = hw.get("lidar_mount_navaq_deg")
        if cap["lidar"] is not None or isinstance(mnt, dict):
            cur["lidar"] = {"lever_m": cap["lidar"],
                            "mount_deg": [float(mnt.get(k, 0) or 0) for k in ("roll", "pitch", "heading")]
                            if isinstance(mnt, dict) else None}
        return cur

    def apply_profile(self, secs, prof):
        """Put a profile's sections into this job (from the System profiles window or the question)."""
        p = self.project
        inst = p.cfg["installation"]
        got = []
        a = secs.get("antennas") or {}
        if a.get("gnss1_m"):
            inst["lever_antenna"] = [float(x) for x in a["gnss1_m"]]
            got.append("GPS1")
        if a.get("gnss2_m"):
            inst["lever_antenna2"] = [float(x) for x in a["gnss2_m"]]
            got.append("GPS2")
        r = secs.get("rear_axle") or {}
        if r.get("axle_m"):
            inst["lever_nhc"] = [float(x) for x in r["axle_m"]]
            got.append("rear axle")
        im = secs.get("imu") or {}
        if im.get("preset") in IMU_PRESETS:
            p.cfg["imu"]["preset"] = im["preset"]
            if im.get("custom"):
                p.cfg["imu"]["custom"] = dict(im["custom"])
            got.append("IMU")
        ve = secs.get("vehicle") or {}
        if ve.get("type") in VEHICLE_PRESETS:
            p.cfg["vehicle"]["type"] = ve["type"]
            for k in ("length", "width"):
                if ve.get(k):
                    p.cfg["vehicle"][k] = ve[k]
            if ve.get("outline"):
                p.cfg["vehicle"]["outline"] = dict(ve["outline"])
            got.append("vehicle")
        if got:
            inst["source"] = "system profile %s" % prof["name"]
            self.dock.log("info", "system profile %s used: %s" % (prof["name"], ", ".join(got)))
            self.dock.save()
            self.refresh()
            self.dock.update_steps()
        return got

    def open_profiles(self):
        from dcs_core import profiles_ui
        p = self.project
        if not p:
            return
        profiles_ui.open_dialog(self, "PosPro", p.cfg["rover"].get("system") or {}, self.profile_current(),
                                self.PROFILE_SECTIONS, self.apply_profile, pipeline.plugin_version())

    def suggest_profile(self):
        """After the rover files are read: offer the saved profile of the system that recorded the job."""
        from dcs_core import profiles_ui
        p = self.project
        ident = p.cfg["rover"].get("system") or {}
        if not ident:
            return
        ans, rec = profiles_ui.suggest(self, "PosPro", ident, self.profile_current(), self.PROFILE_SECTIONS,
                                       self.apply_profile, p.cfg.get("profiles_asked"))
        if rec != p.cfg.get("profiles_asked"):
            p.cfg["profiles_asked"] = rec
            self.dock.save()
        if ans == "open":
            self.open_profiles()

    def state(self):
        p = self.project
        if not p:
            return "todo", ""
        la = p.cfg["installation"]["lever_antenna"]
        if not any(abs(v) > 1e-6 for v in la):
            return "warn", "antenna offset is zero"
        return "done", "antenna %.2f, %.2f, %.2f m" % tuple(la)


# ---------------------------------------------------------------------------
class ProcessPage(Page):
    def __init__(self, dock):
        super().__init__(dock)
        v = QVBoxLayout(self)
        v.addWidget(_title("Processing"))
        mg = QGroupBox("Method")
        ml = QVBoxLayout(mg)
        self.mode = QButtonGroup(self)
        for k, label, tip in (("tc", "Tightly coupled (recommended)",
                               "Raw carrier phase and code from rover and base go straight into the inertial filter. "
                               "Keeps fixing with fewer than 4 satellites and repairs cycle slips with the IMU."),
                              ("lc", "Loosely coupled",
                               "GNSS positions (RTKLIB) are computed first and then blended with the IMU. "
                               "Needed for PPP without a base."),
                              ("gnss", "GNSS only (no IMU)", "RTKLIB kinematic solution for comparison."),
                              ("rt", "Real-time solution (no base station)",
                               "The Certus's own real-time trajectory, cleaned in Trajectory Review. For when there is "
                               "no base station or RTK was used in the field.")):
            rb = QRadioButton(label)
            rb.setProperty("key", k)
            rb.setToolTip(tip)
            self.mode.addButton(rb)
            ml.addWidget(rb)
        self.pos = QComboBox()
        self.pos.addItem("Differential (base station, PPK)", "ppk")
        self.pos.addItem("Precise point positioning (no base)", "ppp")
        self.passes = QComboBox()
        self.passes.addItem("Forward and backward, combined", "both")
        self.passes.addItem("Forward only (quick check)", "forward")
        f = QFormLayout()
        f.addRow("Positioning", self.pos)
        f.addRow("Passes", self.passes)
        ml.addLayout(f)
        v.addWidget(mg)
        self._mg, self._mform = mg, f
        # a marine job (the survey boat): where the boat's position comes from and how its heading is made
        self.boat = QGroupBox("Boat")
        bf = QFormLayout(self.boat)
        self.b_pos = QComboBox()
        from .marinepages import POSITION_CHOICES
        for k, label in POSITION_CHOICES:
            self.b_pos.addItem(label, k)
        self.b_cog = _dspin(0.0, 5.0, 1, 0.1, " m/s")
        self.b_cog.setToolTip("Heading = course over ground above this speed, the autopilot's compass below it")
        bf.addRow("Position", self.b_pos)
        bf.addRow("Course over ground above", self.b_cog)
        v.addWidget(self.boat)
        self.boat.setVisible(False)
        self.b_pos.currentIndexChanged.connect(self.store_boat)
        self.b_cog.valueChanged.connect(self.store_boat)

        gg = QGroupBox("GNSS")
        gl = QGridLayout(gg)
        self.sys = {}
        for c, (k, label) in enumerate((("G", "GPS"), ("R", "GLONASS"), ("E", "Galileo"), ("C", "BeiDou"), ("J", "QZSS"))):
            cb = QCheckBox(label)
            self.sys[k] = cb
            gl.addWidget(cb, c // 3, c % 3)
        self.elmask = _dspin(0, 45, 0, 1, "\u00b0")
        self.ratio = _dspin(1.5, 10, 1, 0.1)
        self.ar = QCheckBox("Fix integer ambiguities")
        self.nf = QComboBox()
        self.nf.addItem("Dual frequency", 2)
        self.nf.addItem("L1 only", 1)
        self.atm = QComboBox()
        self.atm.addItem("Automatic (long baselines)", "auto")
        self.atm.addItem("Always estimate", "on")
        self.atm.addItem("Off (short baselines)", "off")
        self.atm.setToolTip("Estimates the difference in ionosphere (per satellite) and troposphere between rover "
                            "and base. Automatic turns it on beyond 10 km or 150 m height difference, where it "
                            "keeps ambiguities fixable.")
        self.snr = QCheckBox("Weight by signal strength")
        self.snr.setToolTip("Weak signals (trees, buildings, multipath) count less than strong ones.")
        f4 = QFormLayout()
        f4.addRow("Elevation mask", self.elmask)
        f4.addRow("Ratio test", self.ratio)
        f4.addRow(self.ar)
        f4.addRow("Frequencies", self.nf)
        f4.addRow("Atmosphere", self.atm)
        f4.addRow(self.snr)
        gl.addLayout(f4, 2, 0, 1, 3)
        v.addWidget(gg)

        self._gg = gg
        ig = QGroupBox("Inertial")
        il = QGridLayout(ig)
        self.nhc = QCheckBox("Wheeled vehicle constraint")
        self.nhc.setToolTip("The vehicle does not slide sideways or jump: keeps the solution tight in GNSS gaps.")
        self.zupt = QCheckBox("Zero velocity when parked")
        self.rate = QComboBox()
        for label, hz in (("IMU rate (200 Hz)", 0), ("100 Hz", 100), ("50 Hz", 50), ("20 Hz", 20), ("10 Hz", 10)):
            self.rate.addItem(label, hz)
        il.addWidget(self.nhc, 0, 0, 1, 2)
        il.addWidget(self.zupt, 1, 0, 1, 2)
        il.addWidget(QLabel("Trajectory rate"), 2, 0)
        il.addWidget(self.rate, 2, 1)
        v.addWidget(ig)
        self._ig = ig

        adv = QWidget()
        al = QFormLayout(adv)
        self.align = QComboBox()
        self.align.addItem("Automatic (real-time attitude, else from motion)", 0)
        self.align.addItem("Real-time attitude from packet 20", 1)
        self.align.addItem("From motion (GNSS course, drive straight)", 2)
        self.align_speed = _dspin(1, 30, 1, 0.5, " m/s")
        self.gate = _dspin(2, 100, 1, 1)
        self.basedt = _dspin(1, 300, 0, 5, " s")
        self.extra = QPlainTextEdit()
        self.extra.setPlaceholderText("expert settings, one per line: key = value\n(engine keys or RTKLIB pos1-/pos2-/stats- keys)")
        self.extra.setMaximumHeight(70)
        al.addRow("Alignment", self.align)
        al.addRow("Alignment speed", self.align_speed)
        al.addRow("Outlier gate (\u03c7\u00b2)", self.gate)
        al.addRow("Max base gap", self.basedt)
        al.addRow("Expert", self.extra)
        self._adv = Section("Advanced", adv)
        v.addWidget(self._adv)

        self.b_run = QPushButton("Process")
        self.b_run.setObjectName("ppPrimary")
        self.b_run.setMinimumHeight(36)
        self.b_run.clicked.connect(self.dock.run_processing)
        v.addWidget(self.b_run)
        v.addStretch(1)
        for w in [self.pos, self.passes, self.nf, self.rate, self.align, self.atm]:
            w.currentIndexChanged.connect(self.store)
        for w in [self.elmask, self.ratio, self.align_speed, self.gate, self.basedt]:
            w.valueChanged.connect(self.store)
        for w in list(self.sys.values()) + [self.ar, self.nhc, self.zupt, self.snr]:
            w.toggled.connect(self.store)
        self.mode.buttonClicked.connect(self.store)
        self._extra_timer = QTimer(self)          # saved when typing pauses, not on every key
        self._extra_timer.setSingleShot(True)
        self._extra_timer.timeout.connect(self.store)
        self.extra.textChanged.connect(lambda *_: self._extra_timer.start(400))
        self._loading = False

    def _marine_layout(self, on):
        """Marine job: GNSS only (the boat has no IMU in the processing), PPK, the boat's position and heading;
        the same GNSS settings and Process button as mobile mapping."""
        for b in self.mode.buttons():
            b.setVisible(not on or b.property("key") == "gnss")
        if hasattr(self._mform, "setRowVisible"):          # Qt 6.4+
            self._mform.setRowVisible(0, not on)
        else:
            self.pos.setEnabled(not on)
        self._ig.setVisible(not on)
        self._adv.setVisible(not on)
        self.boat.setVisible(on)

    def store_boat(self, *_):
        if self._loading or not self.project:
            return
        m = self.project.cfg.setdefault("marine", {})
        m["position"] = self.b_pos.currentData()
        m["cog_min_speed"] = self.b_cog.value()
        self.dock.save()
        self.dock.update_steps()

    def refresh(self):
        p = self.project
        if not p:
            return
        self._loading = True
        self._marine_layout(self.dock._marine)
        if self.dock._marine:
            from ..core import marine
            o = marine.options(p)
            self.b_pos.setCurrentIndex(max(0, self.b_pos.findData(o["position"])))
            self.b_cog.setValue(float(o["cog_min_speed"]))
            p.cfg["processing"]["mode"] = "gnss"
            p.cfg["processing"]["positioning"] = "ppk"
        c = p.cfg["processing"]
        for b in self.mode.buttons():
            b.setChecked(b.property("key") == c.get("mode", "tc"))
        self.pos.setCurrentIndex(max(0, self.pos.findData(c.get("positioning", "ppk"))))
        self.passes.setCurrentIndex(max(0, self.passes.findData(c.get("passes", "both"))))
        for k, cb in self.sys.items():
            cb.setChecked(k in c.get("systems", "GREJ"))
        self.elmask.setValue(float(c.get("elmask", 12)))
        self.ratio.setValue(float(c.get("ar_ratio", 3)))
        self.ar.setChecked(bool(c.get("ar", True)))
        self.nf.setCurrentIndex(max(0, self.nf.findData(int(c.get("frequencies", 2)))))
        self.atm.setCurrentIndex(max(0, self.atm.findData(c.get("atmosphere", "auto"))))
        self.snr.setChecked(bool(c.get("snr_weighting", True)))
        self.nhc.setChecked(bool(c.get("nhc", True)))
        self.zupt.setChecked(bool(c.get("zupt", True)))
        self.rate.setCurrentIndex(max(0, self.rate.findData(int(c.get("output_rate_hz", 0) or 0))))
        self.align.setCurrentIndex(max(0, self.align.findData(int(c.get("align_mode", 0)))))
        self.align_speed.setValue(float(c.get("align_speed", 4)))
        self.gate.setValue(float(c.get("gate_chi2", 9)))
        self.basedt.setValue(float(c.get("base_max_dt", 60)))
        self.extra.setPlainText("\n".join("%s = %s" % kv for kv in (c.get("advanced") or {}).items()))
        self._loading = False
        self.dock.update_steps()

    def store(self, *_):
        if self._loading or not self.project:
            return
        c = self.project.cfg["processing"]
        for b in self.mode.buttons():
            if b.isChecked():
                c["mode"] = b.property("key")
        c["positioning"] = self.pos.currentData()
        c["passes"] = self.passes.currentData()
        c["systems"] = "".join(k for k, cb in self.sys.items() if cb.isChecked()) or "G"
        c["elmask"] = self.elmask.value()
        c["ar_ratio"] = self.ratio.value()
        c["ar"] = self.ar.isChecked()
        c["frequencies"] = self.nf.currentData()
        c["atmosphere"] = self.atm.currentData()
        c["snr_weighting"] = self.snr.isChecked()
        c["nhc"] = self.nhc.isChecked()
        c["zupt"] = self.zupt.isChecked()
        c["output_rate_hz"] = self.rate.currentData()
        c["align_mode"] = self.align.currentData()
        c["align_speed"] = self.align_speed.value()
        c["gate_chi2"] = self.gate.value()
        c["base_max_dt"] = self.basedt.value()
        adv = {}
        for line in self.extra.toPlainText().splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, val = line.split("=", 1)
                if k.strip():
                    adv[k.strip()] = val.strip()
        c["advanced"] = adv
        self.dock.save()
        self.dock.update_steps()

    def state(self):
        p = self.project
        if not p:
            return "todo", ""
        if self.dock._marine:
            return self.dock.mpage["process"].state()
        r = p.cfg.get("results") or {}
        if r.get("combine") or (r.get("mode") == "gnss" and r.get("gnss")):
            if pipeline.lever_bug_job(p):
                return "warn", "made before 2.0.1 with an output point: process again"
            if r.get("settings_sig") and r["settings_sig"] != pipeline.settings_sig(p):
                return "warn", "settings changed since %s: process again" % r.get("finished", "")[11:16]
            return "done", "processed %s" % r.get("finished", "")[:16]
        return "todo", {"tc": "tightly coupled", "lc": "loosely coupled", "gnss": "GNSS only",
                        "rt": "real-time solution"}.get(p.cfg["processing"].get("mode"), "")


# ---------------------------------------------------------------------------
class QualityPage(Page):
    def __init__(self, dock):
        super().__init__(dock)
        v = QVBoxLayout(self)
        v.addWidget(_title("Quality"))
        top = QHBoxLayout()
        self.donut = Donut()
        self.donut.setFixedSize(150, 150)
        top.addWidget(self.donut)
        self.legend = QLabel("")
        self.legend.setTextFormat(Qt.TextFormat.RichText)
        top.addWidget(self.legend, 1)
        v.addLayout(top)
        grid = QGridLayout()
        self.cards = {}
        for i, (k, label) in enumerate((("fixed", "fixed ambiguities"), ("ins", "bridged by the IMU only"),
                                         ("sep", "fwd/bwd separation (95%)"), ("sd", "largest 3D \u03c3"),
                                         ("gap", "longest GNSS gap"), ("time", "processing time"))):
            c = Card(label)
            self.cards[k] = c
            grid.addWidget(c, i // 2, i % 2)
        v.addLayout(grid)
        # marine jobs: how well the motion applied to the soundings holds up (2.9.0)
        mw = QWidget()
        mv = QVBoxLayout(mw)
        mv.setContentsMargins(0, 0, 0, 0)
        self.mgrid = QGridLayout()
        self.mgrid.setHorizontalSpacing(18)
        mv.addLayout(self.mgrid)
        from .plots import MotionPlot
        self.mplot = MotionPlot()
        self.mplot.setMinimumHeight(120)
        mv.addWidget(self.mplot)
        self.motion = Section("Motion check", mw, expanded=True)
        self.motion.hide()
        v.addWidget(self.motion)
        cg = QHBoxLayout()
        _cl = QLabel("COLOUR THE MAP BY")
        _cl.setObjectName("ppKey")
        cg.addWidget(_cl)
        self.colour = QComboBox()
        self.colour.addItem("Solution type", "status")
        self.colour.addItem("Estimated accuracy (3D \u03c3)", "accuracy")
        self.colour.addItem("Forward/backward separation", "separation")
        self.colour.currentIndexChanged.connect(lambda *_: self.dock.recolour(self.colour.currentData()))
        cg.addWidget(self.colour, 1)
        v.addLayout(cg)
        v.addWidget(_hint("Findings – click one to see it on the map and in the plots."))
        self.find = QListWidget()
        self.find.setWordWrap(True)
        self.find.itemClicked.connect(self.goto)
        v.addWidget(self.find, 1)
        b = QPushButton("Open the quality plots")
        b.clicked.connect(self.dock.show_plots)
        v.addWidget(b)

    def _refresh_main(self):
        p = self.project
        qc = self.dock.qc
        self.find.clear()
        if not p or not qc:
            self.donut.set_parts([])
            self.legend.setText("No results yet.")
            for c in self.cards.values():
                c.set("\u2013")
            return
        parts = results.status_shares(qc)
        self.donut.set_parts(parts)
        self.legend.setText("<br>".join('<span style="color:%s">\u25cf</span> %s %.1f%%' % (c, l, v) for l, v, c in parts))
        r = p.cfg.get("results") or {}
        cmb = r.get("combine") or {}
        fixed = next((v for l, v, c in parts if l == "Fixed"), 0.0)
        ins = next((v for l, v, c in parts if l == "INS only"), 0.0)
        self.cards["fixed"].set("%.1f%%" % fixed, "ok" if fixed >= 95 else "warn" if fixed >= 75 else "bad")
        self.cards["ins"].set("%.1f%%" % ins)
        try:
            s95 = float(cmb.get("sep_h_p95_m", "nan"))
            if s95 != s95:                      # NaN: one pass only (forward only, real-time), nothing to compare
                raise ValueError("single pass")
            self.cards["sep"].set("%.3f m" % s95, "ok" if s95 < 0.05 else "warn" if s95 < 0.2 else "bad")
        except (TypeError, ValueError):
            self.cards["sep"].set("\u2013")
        sd = max(qc["sd_3d"]) if qc["sd_3d"] else 0
        self.cards["sd"].set("%.3f m" % sd, "ok" if sd < 0.1 else "warn" if sd < 0.5 else "bad")
        gaps = results._runs(qc["gps_time"], [s == 1 for s in qc["status"]])
        g = max((b - a for a, b in gaps), default=0)
        self.cards["gap"].set("%.0f s" % g)
        self.cards["time"].set("%s s" % r.get("elapsed_s", "\u2013"))
        icons = {"ok": "\u2714", "warn": "\u26a0", "bad": "\u2716", "info": "\u2139"}
        cols = {"ok": theme.GREEN, "warn": theme.AMBER, "bad": theme.RED, "info": None}
        for lvl, text, t0, t1 in results.findings(qc, r.get("ins")):
            if t0 is not None:
                text += "  (%s UTC)" % geo.gps_to_utc(t0).strftime("%H:%M:%S")
            it = QListWidgetItem("%s  %s" % (icons.get(lvl, ""), text))
            if cols.get(lvl):
                it.setForeground(QColor(cols[lvl]))
            it.setData(Qt.ItemDataRole.UserRole, (t0, t1))
            self.find.addItem(it)

    def goto(self, item):
        t = item.data(Qt.ItemDataRole.UserRole)
        if t and t[0] is not None:
            self.dock.goto_time(t[0], t[1])

    def _motion(self):
        r = (self.project.cfg.get("results") or {}) if self.project else {}
        return (r.get("marine") or {}).get("motion") or {}

    def refresh_motion(self):
        """The Motion check section (marine jobs): one row per check with its value and mark, and the
        head-against-autopilot roll difference over time with the turns shaded."""
        from ..core import marine as M
        m = self._motion()
        on = bool(m) and bool(getattr(self.dock, "_marine", False))
        self.motion.setVisible(on)
        while self.mgrid.count():
            w = self.mgrid.takeAt(0).widget()
            if w is not None:
                w.deleteLater()
        if not on:
            return
        L = M.MOTION_LIMITS

        def mark(v, lim):
            if v is None:
                return "info"
            return "ok" if abs(v) <= lim else "warn" if abs(v) <= 2 * lim else "bad"
        rows = [
            ("Heads against each other", m.get("heads_deg"), "%.2f\u00b0", mark(m.get("heads_deg"), L["heads_deg"])),
            ("Heads against the autopilot, straight", m.get("straight_deg"), "%.2f\u00b0",
             mark(m.get("straight_deg"), L["heads_deg"])),
            ("Heads against the autopilot, in turns", m.get("turning_deg"), "%.2f\u00b0",
             mark(m.get("turning_deg"), L["turn_deg"])),
            ("Roll error per m/s\u00b2 sideways", m.get("turn_slope_deg_per_ms2"), "%.1f\u00b0", "info"),
            ("Worst roll error in this survey's turns", m.get("worst_turn_deg"), "%.2f\u00b0",
             mark(m.get("worst_turn_deg"), L["turn_deg"])),
            ("Heads' clock against the autopilot", m.get("offset_s"), "%.2f s", mark(m.get("offset_s"), L["offset_s"])),
            ("Autopilot heading against the course", m.get("heading_offset_deg"),
             "%%+.1f\u00b0 \u00b1 %.1f\u00b0" % (m.get("heading_scatter_deg") or 0), "info")]
        icons = {"ok": "\u2714", "warn": "\u26a0", "bad": "\u2716", "info": ""}
        cols = {"ok": theme.GREEN, "warn": theme.AMBER, "bad": theme.RED, "info": theme.DIM}
        for i, (label, val, fmt, lvl) in enumerate(rows):
            k = QLabel(label)
            k.setObjectName("ppKey")
            t = QLabel("\u2013" if val is None else fmt % val)
            t.setObjectName("ppVal")
            ic = QLabel(icons[lvl])
            ic.setStyleSheet("color: %s;" % cols[lvl])
            self.mgrid.addWidget(k, i, 0)
            self.mgrid.addWidget(t, i, 1)
            self.mgrid.addWidget(ic, i, 2)
        self.mgrid.setColumnStretch(3, 1)
        ser = None
        try:
            with open(os.path.join(self.project.work_dir, "marine", "motion_series.json")) as fh:
                ser = json.load(fh)
        except (OSError, ValueError):
            pass
        self.mplot.set_series(ser or {}, L["turn_deg"])

    def refresh(self, *a, **k):
        self._refresh_main(*a, **k)
        self.refresh_motion()

    def state(self):
        qc = self.dock.qc
        if not qc:
            return "todo", "after processing"
        parts = dict((l, v) for l, v, c in results.status_shares(qc))
        f = parts.get("Fixed", 0)
        fl = self._motion().get("flags") if getattr(self.dock, "_marine", False) else None
        if fl:
            return "warn", "%.1f%% fixed; motion: %s" % (f, fl[0])
        return ("done" if f >= 95 else "warn"), "%.1f%% fixed" % f


# ---------------------------------------------------------------------------
def recording_holes_of(project):
    """The finalized trajectory's recording holes (trajectory.json, PosPro 2.3.0), else from the SBET; cached by
    file time. None without a finalized trajectory."""
    od = getattr(project, "out_dir", None)
    if not od:
        return None
    tj = os.path.join(od, "trajectory.json")
    sb = os.path.join(od, "trajectory_sbet.out")
    try:
        key = (os.path.getmtime(tj) if os.path.exists(tj) else 0, os.path.getmtime(sb) if os.path.exists(sb) else 0)
    except OSError:
        return None
    c = getattr(project, "_holes_cache", None)
    if c and c[0] == key:
        return c[1]
    rh = None
    try:
        with open(tj, "r", encoding="utf-8") as fh:
            rh = json.load(fh).get("recording_holes")
    except (OSError, ValueError):
        pass
    if rh is None and os.path.exists(sb):
        from ..core import pipeline
        rh = pipeline.recording_holes(sb)
    project._holes_cache = (key, rh)
    return rh


class ReviewPage(Page):
    """Trajectory Review: find the parts of the trajectory that miss the
    quality limits and decide what to do with each (see core/review.py)."""

    COLS = ["#", "Found by", "Start (UTC)", "Duration", "Worst", "Decision"]

    def __init__(self, dock):
        super().__init__(dock)
        self.tool = None
        self.items = []
        self.all_items = []
        v = QVBoxLayout(self)
        v.addWidget(_title("Trajectory Review"))
        v.addWidget(_hint("Find where the trajectory misses your limits, then fix each place: open the Trajectory "
                          "editor to see it in plan and profile, select the bad points and interpolate across them, "
                          "bridge them with the IMU (processed again), mark them poor so later stages know, or "
                          "accept them."))
        # ---- limits ----
        lw = QWidget()
        g = QGridLayout(lw)
        g.setContentsMargins(0, 0, 0, 0)
        self.use, self.val = {}, {}
        rows = (("solution", "Solution worse than", None),
                ("sd_h", "Horizontal \u03c3 above", (" m", 3, 0.001, 10.0, 0.01)),
                ("sd_v", "Vertical \u03c3 above", (" m", 3, 0.001, 10.0, 0.01)),
                ("sep_h", "Fwd/bwd separation above", (" m", 3, 0.001, 10.0, 0.01)),
                ("imu_only", "IMU only longer than", (" s", 1, 0.5, 600.0, 1.0)),
                ("heading", "Heading \u03c3 above", ("\u00b0", 2, 0.01, 10.0, 0.05)))
        keymap = {"solution": ("use_solution", "min_solution"), "sd_h": ("use_sd_h", "sd_h_m"),
                  "sd_v": ("use_sd_v", "sd_v_m"), "sep_h": ("use_sep_h", "sep_h_m"),
                  "imu_only": ("use_imu_only", "imu_only_s"), "heading": ("use_heading", "heading_sd_deg")}
        self.keymap = keymap
        for r, (k, label, spec) in enumerate(rows):
            cb = QCheckBox(label)
            cb.toggled.connect(self.store)
            g.addWidget(cb, r, 0)
            if spec is None:
                w = QComboBox()
                for key, lab in (("fixed", "fixed"), ("float", "float"), ("dgnss", "DGNSS"), ("any", "single")):
                    w.addItem(lab, key)
                w.currentIndexChanged.connect(self.store)
            else:
                suf, dec, lo, hi, step = spec
                w = _dspin(lo, hi, dec, step, suf)
                w.valueChanged.connect(self.store)
            g.addWidget(w, r, 1)
            self.use[k], self.val[k] = cb, w
        r = len(rows)
        g.addWidget(QLabel("Widen each by (before / after)"), r, 0)
        ext = QHBoxLayout()
        self.eb = _dspin(0, 60, 1, 0.5, " s")
        self.ea = _dspin(0, 60, 1, 0.5, " s")
        for s in (self.eb, self.ea):
            s.valueChanged.connect(self.store)
            ext.addWidget(s)
        g.addLayout(ext, r, 1)
        g.addWidget(QLabel("\u03c3 given to poor parts"), r + 1, 0)
        self.poor_sd = _dspin(0.01, 10, 3, 0.05, " m")
        self.poor_sd.valueChanged.connect(self.store)
        g.addWidget(self.poor_sd, r + 1, 1)
        g.setColumnStretch(1, 1)
        v.addWidget(Section("Limits", lw, expanded=True))
        br = QHBoxLayout()
        self.b_detect = QPushButton("Find anomalies")
        self.b_detect.setObjectName("ppPrimary")
        self.b_detect.clicked.connect(self.detect)
        br.addWidget(self.b_detect)
        self.b_editor = QPushButton("Open Trajectory editor")
        self.b_editor.setObjectName("ppPrimary")
        self.b_editor.setToolTip("Plan view and height profile, linked: select bad points and fix them")
        self.b_editor.clicked.connect(self.dock.open_editor)
        br.addWidget(self.b_editor)
        br.addStretch(1)
        for mode, label in (("rectangle", "Rectangle"), ("polygon", "Polygon"), ("lasso", "Lasso")):
            b = QPushButton(label)
            b.setToolTip("Select part of the trajectory on the map with a %s; it is added to the list." % label.lower())
            b.clicked.connect(lambda _=False, m=mode: self.select_on_map(m))
            br.addWidget(b)
        b = QPushButton("Add plot range")
        b.setToolTip("Add the time range shown in the quality plots")
        b.clicked.connect(self.select_plot_range)
        br.addWidget(b)
        v.addLayout(br)
        # ---- list ----
        fr = QHBoxLayout()
        fl = QLabel("SHOW")
        fl.setObjectName("ppKey")
        fr.addWidget(fl)
        self.show_filter = QComboBox()
        for label, key in (("All windows", "all"), ("Open (no decision yet)", "open"),
                           ("Found by the limits (A)", "found"), ("Found in the point cloud (C)", "cloud"),
                           ("Selected by hand (S)", "manual"),
                           ("Decided", "decided")):
            self.show_filter.addItem(label, key)
        self.show_filter.currentIndexChanged.connect(lambda *_: self.fill())
        fr.addWidget(self.show_filter, 1)
        fr.addWidget(_hint("Click a column heading to sort by it; click again to reverse."))
        v.addLayout(fr)
        self._sort = (2, False)         # column, descending
        self.table = QTableWidget(0, len(self.COLS))
        self.table.setHorizontalHeaderLabels(self.COLS)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setMinimumHeight(220)
        self.table.itemSelectionChanged.connect(self.selection_changed)
        self.table.cellDoubleClicked.connect(lambda *_: self.zoom())
        self.table.horizontalHeader().setSectionsClickable(True)
        self.table.horizontalHeader().setSortIndicatorShown(True)
        self.table.horizontalHeader().setSortIndicator(2, Qt.SortOrder.AscendingOrder)
        self.table.horizontalHeader().sectionClicked.connect(self.sort_by)
        v.addWidget(self.table, 1)
        ar = QGridLayout()
        self.b_zoom = QPushButton("Zoom to")
        self.b_zoom.clicked.connect(self.zoom)
        self.b_excl = QPushButton("Bridge with IMU")
        self.b_excl.setToolTip("Do not use GNSS in these windows; the IMU carries the trajectory. Needs processing "
                               "again.")
        self.b_excl.clicked.connect(lambda: self.decide("exclude"))
        self.b_poor = QPushButton("Mark poor")
        self.b_poor.setToolTip("Keep it, but raise its \u03c3 to the value above (SMRMSG, quality, handover) so "
                               "later stages know not to trust it.")
        self.b_poor.clicked.connect(lambda: self.decide("poor"))
        self.b_interp = QPushButton("Interpolate")
        self.b_interp.setToolTip("Replace the positions between the good samples on both sides (method below). "
                                 "For longer stretches, Bridge with IMU lets the IMU carry the trajectory instead.")
        self.b_interp.clicked.connect(lambda: self.decide("interpolate"))
        self.b_accept = QPushButton("Accept")
        self.b_accept.clicked.connect(lambda: self.decide("accept"))
        self.b_clear = QPushButton("Clear decision")
        self.b_clear.clicked.connect(self.clear_decision)
        self.b_remove = QPushButton("Remove from list")
        self.b_remove.setToolTip("Take the selected hand selections (S rows) off the list. Rows found by "
                                 "Find anomalies come back while they still miss the limits.")
        self.b_remove.clicked.connect(self.remove_rows)
        for i, b in enumerate((self.b_zoom, self.b_excl, self.b_poor, self.b_interp, self.b_accept, self.b_clear,
                               self.b_remove)):
            ar.addWidget(b, i // 3, i % 3)
        v.addLayout(ar)
        hr = QHBoxLayout()
        self.interp_h = QCheckBox("Horizontal")
        self.interp_v = QCheckBox("Vertical")
        self.interp_h.setChecked(True)
        self.interp_v.setChecked(True)
        self.interp_lab = QLabel("Interpolate:")
        self.interp_method = QComboBox()
        self.interp_method.addItem("Smooth curve", "smooth")
        self.interp_method.addItem("Straight line", "straight")
        hr.addWidget(self.interp_lab)
        hr.addWidget(self.interp_method)
        hr.addWidget(self.interp_h)
        hr.addWidget(self.interp_v)
        hr.addStretch(1)
        v.addLayout(hr)
        self.pending = QLabel("")
        self.pending.setWordWrap(True)
        self.pending.setObjectName("ppHint")
        v.addWidget(self.pending)
        er = QHBoxLayout()
        self.b_reproc = QPushButton("Process again")
        self.b_reproc.setObjectName("ppPrimary")
        self.b_reproc.clicked.connect(self.dock.run_processing)
        er.addWidget(self.b_reproc)
        er.addStretch(1)
        for label, fn in (("Clear hand selections", self.clear_selections), ("Undo", self.undo),
                          ("Reset to original", self.reset), ("Edit log", self.show_log)):
            b = QPushButton(label)
            b.clicked.connect(fn)
            er.addWidget(b)
        v.addLayout(er)
        self._loading = False

    # ------------------------------------------------------------- state
    def refresh(self):
        p = self.project
        if not p:
            return
        from ..core import review
        r = review.state(p)
        th = r["thresholds"]
        self._loading = True
        for k, (uk, vk) in self.keymap.items():
            self.use[k].setChecked(bool(th[uk]))
            w = self.val[k]
            if isinstance(w, QComboBox):
                w.setCurrentIndex(max(0, w.findData(th[vk])))
            else:
                w.setValue(float(th[vk]))
            w.setEnabled(bool(th[uk]))
        self.eb.setValue(float(th["extend_before_s"]))
        self.ea.setValue(float(th["extend_after_s"]))
        self.poor_sd.setValue(float(th["poor_sd_m"]))
        self._loading = False
        mode = p.cfg["processing"].get("mode")
        self.b_excl.setVisible(mode in ("tc", "lc") and not self.dock._marine)
        self.b_excl.setEnabled(mode in ("tc", "lc") and not self.dock._marine)
        self.fill()

    def store(self, *_):
        if self._loading or not self.project:
            return
        from ..core import review
        th = review.state(self.project)["thresholds"]
        for k, (uk, vk) in self.keymap.items():
            th[uk] = self.use[k].isChecked()
            w = self.val[k]
            th[vk] = w.currentData() if isinstance(w, QComboBox) else w.value()
            w.setEnabled(th[uk])
        th["extend_before_s"], th["extend_after_s"] = self.eb.value(), self.ea.value()
        th["poor_sd_m"] = self.poor_sd.value()
        self.dock.save()

    def fill(self):
        from ..core import review
        p = self.project
        r = review.state(p)
        items = []
        for a in review.listed(p):
            e = review.edit_for(p, a["t0"], a["t1"])
            items.append({"id": a["id"], "t0": a["t0"], "t1": a["t1"], "what": review.KIND_LABEL.get(a["kind"], a["kind"]),
                          "worst": review.describe_max(a), "maxv": float(a.get("max") or 0), "edit": e})
        # edits that no anomaly covers (map selections, or found before different limits)
        for e in r["edits"]:
            if not any(it["edit"] is e for it in items):
                items.append({"id": e["id"], "t0": e["t0"], "t1": e["t1"],
                              "what": review.KIND_LABEL.get(e.get("source"), e.get("source", "")), "worst": "",
                              "maxv": 0.0, "edit": e})
        items.sort(key=lambda x: x["t0"])
        self.all_items = items
        items = self._filtered_sorted(items)
        self.items = items
        self.table.setRowCount(len(items))
        cols = {"exclude": theme.BLUE, "poor": theme.AMBER, "interpolate": theme.VIOLET, "accept": theme.GREEN,
                "reject": theme.RED}
        for i, it in enumerate(items):
            e = it["edit"]
            dec = review.ACTION_LABEL[e["action"]] if e else "open"
            if e and e["action"] == "interpolate":
                dec += " (%s)" % review.METHODS.get(e.get("method", "straight"), "")
            vals = [it["id"], it["what"], geo.gps_to_utc(it["t0"]).strftime("%H:%M:%S"), "%.1f s" % (it["t1"] - it["t0"]),
                    it["worst"], dec]
            for c, val in enumerate(vals):
                ti = QTableWidgetItem(str(val))
                if c == 5:
                    ti.setForeground(QColor(cols.get(e["action"], theme.TEXT) if e else theme.RED))
                self.table.setItem(i, c, ti)
        self.table.resizeColumnsToContents()
        self.table.horizontalHeader().setStretchLastSection(True)
        n_open = sum(1 for it in self.all_items if review.is_open(it["edit"]))
        msg = []
        if review.exclusions_pending(p):
            msg.append("GNSS exclusions changed since the last processing \u2013 press Process again to apply them.")
            self.pending.setStyleSheet("color: %s;" % theme.AMBER)
        else:
            self.pending.setStyleSheet("")
        if self.all_items:
            shown = "" if len(items) == len(self.all_items) else " (%d shown)" % len(items)
            msg.append("%d listed%s, %d still open." % (len(self.all_items), shown, n_open))
        from ..core import cloudareas
        cd = cloudareas.load(p)
        if cd is not None:
            n_c = len(cd["areas"])
            msg.append("Point cloud (CloudPro, %s): %d problem area%s%s." % (
                (cd.get("measured_utc") or "")[:16], n_c, "" if n_c == 1 else "s",
                "" if cd["current"] else
                (", measured on an earlier trajectory: check line separation in CloudPro again after it updates"
                 if cd["other"] == "earlier trajectory" else
                 ", measured on points not georeferenced with PosPro's trajectory")))
            if not cd["current"]:
                self.pending.setStyleSheet("color: %s;" % theme.AMBER)
        rh = recording_holes_of(p)
        if rh is not None:
            from dcs_core import sbet as dsbet
            if dsbet.holes_matter(rh):
                msg.insert(0, "Recording holes: the trajectory has no data for %.0f%% of %s (%d holes, longest "
                              "%.1f s); the recording lost INS data there. StripPro fills them from the Lidar: no need to "
                              "bridge them here." % (rh["missing_pct"],
                                                     "the survey lines' time" if rh.get("scope") == "lines"
                                                     else "its time", rh["count"], rh["longest_s"]))
                self.pending.setStyleSheet("color: %s;" % theme.AMBER)
            if rh.get("off_utc"):       # the system off between lines: information, not a hole
                msg.append("System off %s UTC." % ", ".join(t.replace("-", "\u2013") for t in rh["off_utc"]))
        self.pending.setText(" ".join(msg))
        self.b_reproc.setVisible(review.exclusions_pending(p))
        self._draw_map()
        self.selection_changed()

    def _filtered_sorted(self, items):
        from ..core import review
        f = self.show_filter.currentData() if hasattr(self, "show_filter") else "all"
        keep = {"all": lambda it: True,
                "open": lambda it: review.is_open(it["edit"]),
                "found": lambda it: str(it["id"]).startswith("A"),
                "cloud": lambda it: str(it["id"]).startswith("C"),
                "manual": lambda it: str(it["id"]).startswith("S"),
                "decided": lambda it: not review.is_open(it["edit"])}.get(f, lambda it: True)
        items = [it for it in items if keep(it)]
        col, desc = self._sort
        key = {0: lambda it: (str(it["id"])[:1], int(str(it["id"])[1:]) if str(it["id"])[1:].isdigit() else 0),
               1: lambda it: (it["what"], it["t0"]),
               2: lambda it: it["t0"],
               3: lambda it: it["t1"] - it["t0"],
               4: lambda it: it.get("maxv", 0.0),
               5: lambda it: (it["edit"]["action"] if it["edit"] else "", it["t0"])}.get(col, lambda it: it["t0"])
        return sorted(items, key=key, reverse=desc)

    def sort_by(self, col):
        c, desc = self._sort
        self._sort = (col, (not desc) if c == col else (col in (3, 4)))
        self.table.horizontalHeader().setSortIndicator(
            col, Qt.SortOrder.DescendingOrder if self._sort[1] else Qt.SortOrder.AscendingOrder)
        self.fill()

    def _draw_map(self):
        if not self.dock.qc:
            return
        rows = [{"id": it["id"], "t0": it["t0"], "t1": it["t1"], "what": it["what"],
                 "state": it["edit"]["action"] if it["edit"] else "open"} for it in self.all_items]
        try:
            maplayers.review_layer(self.project, self.dock.qc, rows)
        except Exception as e:      # noqa: BLE001
            self.dock.log("warning", "review layer: %s" % e)

    def selected_items(self):
        rows = sorted({i.row() for i in self.table.selectedIndexes()})
        return [self.items[r] for r in rows if r < len(self.items)]

    def selection_changed(self):
        n = len(self.selected_items())
        for b in (self.b_zoom, self.b_accept, self.b_poor, self.b_clear):
            b.setEnabled(n > 0)
        self.b_remove.setEnabled(any(str(it["id"]).startswith("S") for it in self.selected_items()))
        mode = self.project.cfg["processing"].get("mode") if self.project else ""
        self.b_excl.setEnabled(n > 0 and mode in ("tc", "lc") and not self.dock._marine)
        self.b_interp.setEnabled(n > 0)

    # ------------------------------------------------------------- actions
    def detect(self):
        from ..core import review
        if not self.dock.qc:
            theme.msg_info(self, "PosPro", "Process the project first.")
            return
        a = review.detect(self.project)
        self.dock.save()
        self.fill()
        self.dock.toast("%d anomal%s found" % (len(a), "y" if len(a) == 1 else "ies"),
                        "ok" if not a else "warn")

    def zoom(self):
        its = self.selected_items()
        if its:
            self.dock.goto_time(min(i["t0"] for i in its), max(i["t1"] for i in its))

    def decide(self, action):
        from ..core import review
        its = self.selected_items()
        if not its:
            return
        if action == "interpolate" and self.dock.qc and self.dock.qc.get("gps_time"):
            t = self.dock.qc["gps_time"]
            if any(it["t0"] <= t[0] or it["t1"] >= t[-1] for it in its):
                self.dock.toast("A window at the start or end of the trajectory is carried on from its one good "
                                "side at that sample's speed and direction.")
        for it in its:
            e = it["edit"]
            if e is not None and abs(e["t0"] - it["t0"]) < 0.01 and abs(e["t1"] - it["t1"]) < 0.01:
                review.state(self.project)["edits"] = [x for x in review.state(self.project)["edits"]
                                                       if x is not e]
            review.add_edit(self.project, it["t0"], it["t1"], action,
                            source=next((k for k, lab in review.KIND_LABEL.items() if lab == it["what"]), "manual"),
                            horizontal=self.interp_h.isChecked(), vertical=self.interp_v.isChecked(),
                            method=self.interp_method.currentData())
        self.dock.save()
        self.after_edit(action in ("poor", "interpolate"))

    def clear_decision(self):
        from ..core import review
        for it in self.selected_items():
            if it["edit"] is not None:
                review.remove_edit(self.project, it["edit"]["id"])
        self.dock.save()
        self.after_edit(True)

    def remove_rows(self):
        from ..core import review
        ids = {it["id"] for it in self.selected_items() if str(it["id"]).startswith("S")}
        if not ids:
            return
        n = review.remove_selections(self.project, ids)
        self.dock.save()
        self.fill()
        self.dock.toast("%d hand selection%s removed" % (n, "" if n == 1 else "s"))

    def clear_selections(self):
        from ..core import review
        n = sum(1 for a in review.state(self.project)["anomalies"] if a.get("kind") == "manual")
        if not n:
            self.dock.toast("No hand selections on the list")
            return
        if theme.msg_question(self, "PosPro", "Take all %d hand selections off the list? Decisions already made "
                                              "on them stay." % n) != QMessageBox.StandardButton.Yes:
            return
        review.remove_selections(self.project)
        self.dock.save()
        self.fill()
        self.dock.toast("%d hand selections removed" % n)

    def undo(self):
        from ..core import review
        if review.undo(self.project):
            self.dock.save()
            self.after_edit(True)

    def reset(self):
        from ..core import review
        if theme.msg_question(self, "PosPro", "Remove every review decision and go back to the trajectory as "
                                              "processed?") != QMessageBox.StandardButton.Yes:
            return
        review.reset(self.project)
        self.dock.save()
        self.after_edit(True)

    APPLY_DELAY_MS = 900        # quiet time after the last decision before the edits are applied

    def after_edit(self, reapply):
        """Poor / interpolate change the results (from the untouched copy) once the clicks stop: quick
        decisions in a row are applied together, since each apply rewrites the whole trajectory and the
        handover; exclusions wait for Process again."""
        if not reapply:
            self.fill()
            self.dock.update_steps()
            ed = self.dock.plugin.editor
            if ed is not None:
                ed.refresh_states()
            return
        self.fill()
        ed = self.dock.plugin.editor
        if ed is not None:
            ed.refresh_states()
        if getattr(self, "_apply_timer", None) is None:
            self._apply_timer = QTimer(self)
            self._apply_timer.setSingleShot(True)
            self._apply_timer.timeout.connect(self.apply_edits)
        self.dock.status.setText("Applying review edits\u2026")
        self._apply_timer.start(self.APPLY_DELAY_MS)

    def apply_edits(self):
        """Apply the review edits to the results now (and publish the trajectory)."""
        from ..core import review   # noqa: F401
        t = getattr(self, "_apply_timer", None)
        if t is not None:
            t.stop()
        p = self.project
        if p is None:
            return
        work_p = self.dock._work_copy()

        def work(ctx):
            n = review.apply(work_p)
            if work_p.dcs is not None and os.path.exists(os.path.join(work_p.work_dir, "results", "trajectory.bin")):
                with work_p.dcs.run("pospro", "PosPro", pipeline.plugin_version()):
                    pipeline.publish_handover(work_p, ctx)
            return n

        def done(ok, res):
            if p.dcs is not None:
                p.dcs.reload()
                self.dock.chain.refresh()
            ed = self.dock.plugin.editor
            if not ok:
                if ed is not None:
                    ed.edits_applied()
                theme.msg_warn(self, "PosPro", "Could not apply the review edits:\n%s" % res)
                return
            self.dock.qc = results.load_qc(os.path.join(p.work_dir, "results", "qc.csv"))
            self.dock.show_trajectory(zoom=False)      # keep the user's map view while reviewing
            if self.dock.plugin.plots:
                self.dock.plugin.plots.set_data(self.dock.qc)
            self.dock.page["quality"].refresh()
            self.fill()
            self.dock.update_steps()
            if ed is not None:
                ed.edits_applied()
        if self.dock.start_task("Applying review edits", work, done, quiet=True) is None:
            # another job is running: the edits are applied when it finishes
            self.dock._edits_pending = True
            self.dock.status.setText("Review edits will be applied when the current job finishes")
            self.fill()
            ed = self.dock.plugin.editor
            if ed is not None:
                ed.edits_applied()

    def select_on_map(self, mode):
        from .selecttool import SelectTool
        if not self.dock.qc:
            theme.msg_info(self, "PosPro", "Process the project first.")
            return
        canvas = self.dock.iface.mapCanvas()
        tool = getattr(self, "tool", None)
        if tool is None:                     # one tool, kept: a new one per click left rubber bands behind
            self.tool = tool = SelectTool(canvas, mode)
            tool.selected.connect(self.map_selected)
        if canvas.mapTool() is not tool:
            self._prev_tool = canvas.mapTool()   # given back after the selection
        tool.set_mode(mode)
        canvas.setMapTool(tool)
        self.dock.toast({"rectangle": "Drag a rectangle over the trajectory",
                         "polygon": "Click the corners; right-click or double-click to finish",
                         "lasso": "Drag around the part of the trajectory"}[mode])

    def end_select(self):
        """Give the map back the tool it had before the selection (pan, identify, ...)."""
        tool = getattr(self, "tool", None)
        if tool is None:
            return
        canvas = self.dock.iface.mapCanvas()
        try:
            if canvas.mapTool() is tool:
                prev = getattr(self, "_prev_tool", None)
                if prev is not None:
                    canvas.setMapTool(prev)
                else:
                    canvas.unsetMapTool(tool)
        except RuntimeError:            # the previous tool was deleted meanwhile
            canvas.unsetMapTool(tool)
        self._prev_tool = None

    def release_tool(self):
        tool = getattr(self, "tool", None)
        if tool is None:
            return
        self.end_select()
        try:
            self.dock.iface.mapCanvas().unsetMapTool(tool)
        except RuntimeError:
            pass
        tool.release()
        self.tool = None

    def map_selected(self, geom):
        from qgis.core import QgsCoordinateTransform, QgsGeometry, QgsPointXY, QgsProject
        from ..core import review
        self.end_select()
        canvas = self.dock.iface.mapCanvas()
        tr = QgsCoordinateTransform(maplayers._crs(self.project), canvas.mapSettings().destinationCrs(),
                                    QgsProject.instance())
        qc = self.dock.qc
        flags = None
        try:
            # the selection into the trajectory's coordinates once (edges densified so they keep their
            # shape), then every point tested at once - not one transform and one test per second of data
            import numpy as np
            from ..core.editor import inside_polygon
            g = QgsGeometry(geom).densifyByCount(16)
            g.transform(tr, QgsCoordinateTransform.TransformDirection.ReverseTransform
                        if hasattr(QgsCoordinateTransform, "TransformDirection") else 1)
            rings = g.asMultiPolygon() if g.isMultipart() else [g.asPolygon()]
            lon, lat = np.asarray(qc["lon_deg"]), np.asarray(qc["lat_deg"])
            inside = np.zeros(len(lon), bool)
            for poly in rings:
                if poly and len(poly[0]) >= 3:
                    inside |= inside_polygon(lon, lat, [(q.x(), q.y()) for q in poly[0]])
            flags = inside.tolist()
        except Exception:       # noqa: BLE001  (fall back to testing point by point)
            flags = None
        if flags is None:
            flags = []
            for lat, lon in zip(qc["lat_deg"], qc["lon_deg"]):
                try:
                    pt = tr.transform(QgsPointXY(lon, lat))
                except Exception:       # noqa: BLE001
                    flags.append(False)
                    continue
                flags.append(geom.contains(QgsGeometry.fromPointXY(pt)))
        runs = review._runs(qc["gps_time"], flags)
        if not runs:
            self.dock.toast("No part of the trajectory inside the selection", "warn")
            return
        wins = review.merge_windows(runs)
        for a, b in wins:
            review.add_selection(self.project, max(qc["gps_time"][0], a - 0.5), min(qc["gps_time"][-1], b + 0.5))
        self.dock.save()
        self.fill()
        self.dock.toast("%d window%s added to the list" % (len(wins), "" if len(wins) == 1 else "s"))

    def select_plot_range(self):
        plots = self.dock.plugin.plots
        pl = next(iter(plots.plots.values()), None) if plots else None
        if pl is None or pl.x0 is None or pl.x1 is None:
            theme.msg_info(self, "PosPro", "Open the quality plots and zoom to the part you want, then press this "
                                           "again.")
            return
        from ..core import review
        review.add_selection(self.project, pl.x0, pl.x1)
        self.dock.save()
        self.fill()

    def show_log(self):
        from ..core import review
        lines = review.state(self.project)["log"] if self.project else []
        d = QDialog(self)
        d.setWindowTitle("Trajectory Review log")
        lay = QVBoxLayout(d)
        t = QPlainTextEdit("\n".join(lines) or "No edits yet.")
        t.setReadOnly(True)
        lay.addWidget(t)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        bb.rejected.connect(d.reject)
        lay.addWidget(bb)
        d.resize(700, 420)
        d.exec()

    def state(self):
        from ..core import review
        p = self.project
        if not p or not self.dock.qc:
            return "todo", "after processing"
        r = review.state(p)
        if review.exclusions_pending(p):
            return "warn", "process again"
        # problem areas from the point cloud count while they were found on this trajectory (2.2.0)
        anoms = [a for a in review.listed(p) if a.get("current", True)]
        if not anoms and not r["edits"]:
            if r.get("detected_at"):
                return "done", "nothing over the limits"
            return "todo", "find anomalies"
        n_open = sum(1 for a in anoms if review.is_open(review.edit_for(p, a["t0"], a["t1"])))
        n_open += sum(1 for e in r["edits"] if e["action"] == "reject" and not any(
            review.edit_for(p, a["t0"], a["t1"]) is e for a in anoms))
        if n_open:
            return "warn", "%d open" % n_open
        return "done", "%d reviewed" % (len(anoms) + len([e for e in r["edits"] if e.get("source") == "manual"]))


# ---------------------------------------------------------------------------
class CalibPage(Page):
    """Antenna lever arms solved from the drive."""
    LEVER_ROWS = (("lever_antenna", "Primary antenna"), ("lever_antenna2", "Secondary antenna"))

    def __init__(self, dock):
        super().__init__(dock)
        v = QVBoxLayout(self)
        v.addWidget(_title("Calibration"))
        v.addWidget(_hint("Runs its own tightly coupled processing of the drive. Measure the offsets as well as you can "
                          "first; the solver then checks and refines them."))
        lg = QGroupBox("Antenna lever arms")
        ll = QVBoxLayout(lg)
        ll.addWidget(_hint("The tightly coupled filter estimates the IMU-to-antenna offsets together with the "
                           "trajectory. They become observable when the vehicle turns and changes speed: drive "
                           "a few figure-eights or loops in open sky. Horizontal offsets come out to about a "
                           "centimetre; the vertical offset is weaker, so keep the tape measure for that one."))
        self.flow1 = QLabel("MEASURE  \u2192  PROCESS  \u2192  SOLVE  \u2192  COMPARE  \u2192  APPLY  \u2192  PROCESS AGAIN")
        self.flow1.setObjectName("ppKey")
        ll.addWidget(self.flow1)
        self.b_lever = QPushButton("Solve lever arms")
        self.b_lever.setObjectName("ppPrimary")
        self.b_lever.clicked.connect(self.run_levers)
        ll.addWidget(self.b_lever)
        self.lt = QTableWidget(0, 5)
        self.lt.setHorizontalHeaderLabels(["OFFSET", "ENTERED", "SOLVED", "\u00b1 1\u03c3", "CHANGE"])
        self.lt.verticalHeader().setVisible(False)
        self.lt.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.lt.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        ll.addWidget(self.lt)
        self.lever_note = _hint("")
        ll.addWidget(self.lever_note)
        self.b_lever_apply = QPushButton("Apply solved offsets")
        self.b_lever_apply.clicked.connect(self.apply_levers)
        ll.addWidget(self.b_lever_apply)
        v.addWidget(lg)
        v.addStretch(1)

    def refresh(self):
        p = self.project
        if not p:
            return
        self.show_levers(p.cfg["calibration"].get("levers") or {})

    def show_levers(self, res):
        inst = self.project.cfg["installation"]
        rows = []
        for key, label in self.LEVER_ROWS:
            r = res.get(key)
            for i, ax in enumerate(("X fwd", "Y right", "Z down")):
                ent = (inst.get(key) or [0, 0, 0])[i]
                name = "%s %s" % ("GNSS 1" if key == "lever_antenna" else "GNSS 2", ax.split()[0])
                if r:
                    val, sd = r["value"][i], r["sd"][i]
                    rows.append((name, "%.3f" % ent, "%.3f" % val, "%.3f" % sd, "%+.3f" % (val - ent),
                                 abs(val - ent) > max(3 * sd, 0.02)))
                elif key == "lever_antenna":
                    rows.append((name, "%.3f" % ent, "\u2013", "\u2013", "\u2013", False))
        self.lt.setRowCount(len(rows))
        self.lt.setFixedHeight(40 + 32 * max(3, len(rows)))
        for r_, row in enumerate(rows):
            for c in range(5):
                it = QTableWidgetItem(row[c])
                if c == 4 and row[5]:
                    it.setForeground(QColor(theme.AMBER))
                self.lt.setItem(r_, c, it)
        self.b_lever_apply.setEnabled(bool(res.get("lever_antenna")))
        if res.get("lever_antenna"):
            big = [r for r in rows if r[5]]
            self.lever_note.setText(("Solved %s. " % res.get("finished", "")) +
                                    ("Amber changes are larger than three standard deviations: re-measure those "
                                     "offsets or apply the solved values and process again." if big else
                                     "The solved offsets agree with the entered ones within their uncertainty."))
        else:
            self.lever_note.setText("")

    def run_levers(self):
        p = self.project
        if p.cfg["processing"].get("mode") != "tc":
            theme.msg_info(self, "PosPro", "The lever-arm solver uses tight coupling: choose it on the "
                                                    "Processing page first.")
            return
        work_p = self.dock._work_copy()

        def work(ctx):
            return pipeline.solve_levers(work_p, ctx)

        def done(ok, res):
            if not ok:
                theme.msg_warn(self, "PosPro", "Lever-arm solution stopped:\n\n%s" % res)
                return
            p.cfg["calibration"]["levers"] = {k: v for k, v in res.items() if k != "passes"}
            self.dock.save()
            self.show_levers(p.cfg["calibration"]["levers"])
            self.dock.toast("Lever arms solved \u2013 compare them with the entered values.", "ok")
        self.dock.start_task("Solving lever arms", work, done)

    def apply_levers(self):
        p = self.project
        res = p.cfg["calibration"].get("levers") or {}
        txt = []
        for key, label in self.LEVER_ROWS:
            if res.get(key):
                p.cfg["installation"][key] = [round(x, 4) for x in res[key]["value"]]
                txt.append("%s: %.3f, %.3f, %.3f m" % ((label,) + tuple(res[key]["value"])))
        if not txt:
            return
        self.dock.save()
        self.dock.page["install"].refresh()
        self.show_levers(res)
        theme.msg_info(self, "PosPro", "Applied:\n" + "\n".join(txt) +
                                "\n\nProcess the trajectory again so it uses them, and update the Certus and the "
                                "mapper Settings if you keep them.")

    def state(self):
        p = self.project
        if not p:
            return "todo", ""
        if (p.cfg["calibration"].get("levers") or {}).get("lever_antenna"):
            return "done", "lever arms solved"
        return "todo", "antenna lever arms"


# ---------------------------------------------------------------------------
class ExportPage(Page):
    COLS = [("date_time_utc", "UTC date, time"), ("time_sow", "GPS seconds of week"), ("time_gps", "GPS seconds"),
            ("unix", "Unix time"), ("lat", "Latitude"), ("lon", "Longitude"), ("h", "Ellipsoidal height"),
            ("easting", "Easting"), ("northing", "Northing"), ("roll", "Roll"), ("pitch", "Pitch"),
            ("heading", "Heading"), ("vn", "Velocity N"), ("ve", "Velocity E"), ("vd", "Velocity D"),
            ("speed", "Speed"), ("sd_n", "\u03c3 North"), ("sd_e", "\u03c3 East"), ("sd_d", "\u03c3 Down"),
            ("sd_roll", "\u03c3 Roll"), ("sd_pitch", "\u03c3 Pitch"), ("sd_heading", "\u03c3 Heading"),
            ("status", "Solution type"), ("nsat", "Satellites"), ("sep_h", "Separation H"),
            ("sep_v", "Separation V")]

    def __init__(self, dock):
        super().__init__(dock)
        v = QVBoxLayout(self)
        v.addWidget(_title("Export"))
        f = QFormLayout()
        row = QHBoxLayout()
        self.folder = QLineEdit()
        b = QPushButton("Browse\u2026")
        b.clicked.connect(self.pick_folder)
        row.addWidget(self.folder)
        row.addWidget(b)
        f.addRow("Folder", row)
        self.point = QComboBox()
        f.addRow("Position of", self.point)
        self.rate = QComboBox()
        for label, hz in (("Every sample", 0), ("200 Hz", 200), ("100 Hz", 100), ("50 Hz", 50), ("10 Hz", 10), ("1 Hz", 1)):
            self.rate.addItem(label, hz)
        f.addRow("Rate", self.rate)
        self.crop = QCheckBox("Data-page time range only")
        f.addRow("", self.crop)
        v.addLayout(f)
        self.sbet = QCheckBox("SBET + SMRMSG")
        v.addWidget(self.sbet)
        v.addWidget(_hint("SBET trajectory and SMRMSG accuracy files: sbet_YYYYMMDD.out and smrmsg_YYYYMMDD.out."))
        self.ascii = QCheckBox("Text file")
        v.addWidget(self.ascii)
        tw = QWidget()
        tl = QVBoxLayout(tw)
        tl.setContentsMargins(18, 0, 0, 0)
        self.cols = QListWidget()
        self.cols.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.cols.setMaximumHeight(150)
        for k, label in self.COLS:
            it = QListWidgetItem(label)
            it.setData(Qt.ItemDataRole.UserRole, k)
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            it.setCheckState(Qt.CheckState.Unchecked)
            self.cols.addItem(it)
        tl.addWidget(_hint("Tick the columns; drag to reorder."))
        tl.addWidget(self.cols)
        f3 = QFormLayout()
        self.sep = QComboBox()
        for label, s in (("Comma", ","), ("Tab", "\t"), ("Space", " "), ("Semicolon", ";")):
            self.sep.addItem(label, s)
        f3.addRow("Separator", self.sep)
        try:
            from qgis.gui import QgsProjectionSelectionWidget
            self.crs = QgsProjectionSelectionWidget()
            self.crs.setCrs(QgsCoordinateReferenceSystem("EPSG:2953"))
        except Exception:          # noqa: BLE001
            self.crs = QLineEdit("EPSG:2953")
        f3.addRow("Easting/northing in", self.crs)
        tl.addLayout(f3)
        v.addWidget(tw)
        self.ascii.toggled.connect(tw.setVisible)
        tw.setVisible(False)
        self.layers = QCheckBox("Trajectory layer (GeoPackage)")
        v.addWidget(self.layers)
        self.gpx = QCheckBox("GPX track (1 s)")
        v.addWidget(self.gpx)
        self.b_export = QPushButton("Export")
        self.b_export.setObjectName("ppPrimary")
        self.b_export.clicked.connect(self.run)
        v.addWidget(self.b_export)
        self.out = QLabel("")
        self.out.setWordWrap(True)
        self.out.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        v.addWidget(self.out)
        v.addWidget(_hint("Heights are ellipsoidal in the trajectory's frame (the base station's; ITRF2020 "
                          "after PPP). SBET velocities are north, east, down with wander angle 0; angles in "
                          "radians, as Applanix defines."))
        v.addStretch(1)
        # the choices are kept as they are made (leaving the page used to put them back)
        self._filling = False
        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.timeout.connect(self.store)
        later = lambda *_: None if self._filling else self._save_timer.start(400)   # noqa: E731
        self.folder.textChanged.connect(later)
        for w in (self.point, self.rate, self.sep):
            w.currentIndexChanged.connect(later)
        for w in (self.crop, self.sbet, self.ascii, self.layers, self.gpx):
            w.toggled.connect(later)
        self.cols.itemChanged.connect(later)
        self.cols.model().rowsMoved.connect(later)
        if hasattr(self.crs, "crsChanged"):
            self.crs.crsChanged.connect(later)
        else:
            self.crs.textChanged.connect(later)

    def pick_folder(self):
        d = QFileDialog.getExistingDirectory(self, "Export folder", self.folder.text() or self.project.folder)
        if d:
            self.folder.setText(d)

    def _crs_id(self):
        c = self.crs.crs() if hasattr(self.crs, "crs") else QgsCoordinateReferenceSystem(self.crs.text())
        return c.authid() if c.isValid() else ""

    def store(self):
        """The page's choices into the project (and the export CRS as the shared horizontal CRS)."""
        p = self.project
        if not p or self._filling:
            return
        e = p.cfg["export"]
        e["folder"] = self.folder.text().strip()
        e["point"] = self.point.currentData() or "imu"
        e["rate_hz"] = self.rate.currentData()
        e["sbet"] = self.sbet.isChecked()
        e["ascii"] = self.ascii.isChecked()
        e["gpkg"] = self.layers.isChecked()
        e["gpx"] = self.gpx.isChecked()
        e["crop"] = self.crop.isChecked()
        e["ascii_cols"] = ",".join(self.cols.item(i).data(Qt.ItemDataRole.UserRole) for i in range(self.cols.count())
                                   if self.cols.item(i).checkState() == Qt.CheckState.Checked)
        e["ascii_sep"] = self.sep.currentData()
        e["ascii_crs"] = self._crs_id()
        self.dock.save()

    def refresh(self):
        p = self.project
        if not p:
            return
        self._filling = True
        try:
            self._refresh(p)
        finally:
            self._filling = False

    def _refresh(self, p):
        e = p.cfg["export"]
        self.folder.setText(e.get("folder") or p.export_dir)
        inst = p.cfg["installation"]
        self.point.clear()
        mp = self.dock.marine_export_points if self.dock._marine else None
        if mp is not None:                  # marine job: the antenna (reference point) and each sonar head
            for label, key, _lever in mp():
                self.point.addItem(label, key)
            self.point.setCurrentIndex(max(0, self.point.findData(e.get("point", "antenna"))))
        else:
            self.point.addItem("IMU centre", "imu")
            if any(inst["lever_output"]):
                self.point.addItem(inst.get("output_name") or "Output point", "output")
            self.point.addItem("GNSS antenna", "antenna")
            self.point.setCurrentIndex(max(0, self.point.findData(e.get("point", "imu"))))
        self.rate.setCurrentIndex(max(0, self.rate.findData(int(e.get("rate_hz", 0) or 0))))
        self.sbet.setChecked(bool(e.get("sbet", True)))
        self.ascii.setChecked(bool(e.get("ascii", False)))
        self.layers.setChecked(bool(e.get("gpkg", False)))
        self.gpx.setChecked(bool(e.get("gpx", False)))
        want = (e.get("ascii_cols") or "").split(",")
        for i in range(self.cols.count()):
            it = self.cols.item(i)
            it.setCheckState(Qt.CheckState.Checked if it.data(Qt.ItemDataRole.UserRole) in want else Qt.CheckState.Unchecked)
        self.sep.setCurrentIndex(max(0, self.sep.findData(e.get("ascii_sep", ","))))
        self.crop.setChecked(bool(e.get("crop", self.crop.isChecked())))
        # ticked columns first, in the order they were chosen
        order = {k: i for i, k in enumerate(c for c in want if c)}
        items = [self.cols.takeItem(0) for _ in range(self.cols.count())]
        items.sort(key=lambda it: order.get(it.data(Qt.ItemDataRole.UserRole), 1000))
        for it in items:
            self.cols.addItem(it)
        if e.get("ascii_crs"):
            c = QgsCoordinateReferenceSystem(e["ascii_crs"])
            if c.isValid():
                if hasattr(self.crs, "setCrs"):
                    self.crs.setCrs(c)
                else:
                    self.crs.setText(e["ascii_crs"])

    def run(self):
        p = self.project
        self._save_timer.stop()
        self.store()
        e = p.cfg["export"]
        cols = [c for c in (e.get("ascii_cols") or "").split(",") if c]
        mp = self.dock.marine_export_points if self.dock._marine else None
        if mp is not None:
            lever = next((lv for _l, k, lv in mp() if k == e["point"]), [0.0, 0.0, 0.0])
        else:
            lever = {"imu": [0, 0, 0], "output": p.cfg["installation"]["lever_output"],
                     "antenna": p.cfg["installation"]["lever_antenna"]}.get(e["point"], [0, 0, 0])
        proj = None
        if e["ascii"] and ("easting" in cols or "northing" in cols):
            crs = self.crs.crs() if hasattr(self.crs, "crs") else QgsCoordinateReferenceSystem(self.crs.text())
            proj = crs.toProj()
            if not any(k in proj for k in ("+proj=tmerc", "+proj=utm", "+proj=sterea")):
                theme.msg_warn(self, "PosPro", "Easting/northing: choose a transverse Mercator, UTM or "
                                                    "stereographic system (e.g. EPSG:2953).")
                return
        span = p.rover_span() if self.crop.isChecked() else None
        out_dir = e["folder"] or p.export_dir

        def work(ctx):
            files = pipeline.export(p, ctx, out_dir, e["rate_hz"], lever, e["sbet"],
                                    e["ascii_cols"] if e["ascii"] and cols else None, e["ascii_sep"], proj,
                                    span[0] if span else None, span[1] if span else None)
            return files

        def done(ok, res):
            if not ok:
                theme.msg_warn(self, "PosPro", "Export failed:\n%s" % res)
                return
            if e["gpkg"]:
                path = self.dock.save_layer_gpkg(out_dir)
                if path:
                    res.append(path)
            if e.get("gpx") and self.dock.qc:
                try:
                    res.append(results.write_gpx(self.dock.qc, os.path.join(out_dir, "%s_trajectory.gpx" % p.name),
                                                 p.name))
                except OSError as ex:
                    self.dock.log("warning", "GPX: %s" % ex)
            note = os.path.join(out_dir, "%s_export_note.txt" % p.name)
            try:
                with open(note, "w", encoding="utf-8") as fh:
                    fh.write(self.dock.export_note(e, lever))
                res.append(note)
            except OSError:
                pass
            self.out.setText("Written:\n" + "\n".join(res))
            p.cfg["export"]["last"] = {"time": time.strftime("%Y-%m-%d %H:%M:%S"),
                                       "results": (p.cfg.get("results") or {}).get("finished", ""),
                                       "files": len(res)}
            self.dock.save()
            self.dock.update_steps()
        self.dock.start_task("Export", work, done)

    def state(self):
        p = self.project
        r = (p.cfg.get("results") or {}) if p else {}
        if not p or not r.get("combine"):
            return "todo", "after processing"
        last = (p.cfg.get("export") or {}).get("last") or {}
        if last and last.get("results") == r.get("finished", ""):
            return "done", "exported %s" % last.get("time", "")[11:16]
        return "todo", "SBET, text, layers"


# ===========================================================================
# The steps in the order a trajectory is made, grouped in three phases:
#   Prepare  what was recorded, where the antennas are, the base station's data and position;
#   Process  the GNSS/INS solution, its quality, and (optional) solving the antenna lever arms, which needs
#            processing again - so it comes before any hand editing;
#   Finish   reviewing and fixing what is left, then the files for other software.
STEPS = [("data", "Data", "Prepare"), ("install", "Installation", "Prepare"), ("base", "Base", "Prepare"),
         ("process", "Processing", "Process"), ("quality", "Quality", "Process"),
         ("calib", "Calibration", "Process"),
         ("review", "Review", "Finalize"), ("export", "Export", "Finalize")]
PHASE_TIPS = {"Prepare": "What was recorded, where the antennas are, and the base station: everything processing "
                         "needs, checked before it runs",
              "Process": "The GNSS/INS solution and its quality; solve the lever arms here if needed (it means "
                         "processing again)",
              "Finalize": "Review and fix what is left, then export for other software"}


class PosProDock(PluginWindow):
    """PosPro's window: DCS Core's standard plugin window (floating by default, docked on request)."""

    def __init__(self, iface, plugin):
        super().__init__(iface, "pospro", "PosPro", size=(1400, 950), dock_size=720, object_name="PosProDock")
        self.iface = iface
        self.plugin = plugin
        self.project = None
        self.qc = None
        self.task = None
        self._run_lock = None           # the DCS stage lock of a running Processing job
        self._edits_pending = False     # review edits waiting for the running job
        self._closing = False
        self.antenna_check = None       # the last antenna check (shown in the editor)
        self._log_lines = []

        root = QWidget()
        theme.apply(root)
        outer = QVBoxLayout(root)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # header (DCS Core, the same in every plugin): logo, name, workflow boxes, project box, window, guide
        self.header = PluginHeader("pospro", "PosPro", window=self, guide=self.open_guide)
        mm = self.header.new_project_menu()
        mm.addAction("New project\u2026", self.new_project)
        mm.addAction("Open project\u2026", self.open_project)
        mm.addSeparator()
        mm.addAction("Open the project folder", self.open_folder)
        mm.addAction("Raw data moved? Relocate the job folder\u2026", self.relocate_raw)
        mm.addAction("Save the QGIS project in the project folder", self.save_qgis_project)
        mm.addAction("Show the log", self.show_log)
        mm.addAction("Engine version", self.engine_info)
        mm.addSeparator()
        mm.addAction("User guide (this version)", self.open_guide)
        mm.addAction("Reset window", self.reset_window)
        self.header.stepClicked.connect(self._phase_clicked)
        self.pbox = self.header.project_btn
        self.wbtn = self.header.window_btn
        self.helpbtn = self.header.help_btn
        self.chain = self.header.chain
        self.pname = self.pbox
        outer.addWidget(self.header)
        self._chain_timer = QTimer(self)
        self._chain_timer.setInterval(20000)      # other plugins' progress; also on window activation
        self._chain_timer.timeout.connect(self._refresh_chain)
        self._chain_timer.start()

        body = QHBoxLayout()
        body.setSpacing(0)
        side = QWidget()
        side.setObjectName("ppSidebar")
        side.setFixedWidth(186)
        sl = QVBoxLayout(side)
        sl.setContentsMargins(4, 8, 4, 8)
        sl.setSpacing(4)
        self.stack = QStackedWidget()
        # The workflow, in the order a trajectory is made (see STEPS): the pages are reached by key
        # (self.page["base"]), never by position, so the order can change in one place.
        self.page = {"data": DataPage(self), "install": InstallPage(self), "base": BasePage(self),
                     "process": ProcessPage(self), "quality": QualityPage(self), "calib": CalibPage(self),
                     "review": ReviewPage(self), "export": ExportPage(self)}
        self.keys = [k for k, _t, _ph in STEPS]
        self.pages = [self.page[k] for k in self.keys]
        titles = [t for _k, t, _ph in STEPS]
        self.step_buttons = []
        grp = QButtonGroup(self)
        grp.setExclusive(True)
        phase = None
        for i, (pg, t) in enumerate(zip(self.pages, titles)):
            if STEPS[i][2] != phase:
                phase = STEPS[i][2]
                ph = QLabel(phase.upper())
                ph.setObjectName("ppPhase")
                ph.setToolTip(PHASE_TIPS.get(phase, ""))
                ph.setStyleSheet("color: %s; font-size: 10px; letter-spacing: 1.5px; padding: %dpx 6px 0 6px;"
                                 % (theme.DIM, 2 if i == 0 else 10))
                sl.addWidget(ph)
            sb = StepButton(i + 1, t)
            grp.addButton(sb, i)
            sl.addWidget(sb)
            self.step_buttons.append(sb)
            sb.clicked.connect(lambda _=False, k=i: self.goto_page(k))
            self.stack.addWidget(_scroll(pg))
        sl.addStretch(1)
        # marine jobs (sonar recordings from the survey boat): the same steps with the marine page of each
        self._side = side
        self._marine = False
        self._mrecs = None
        self._mrecs_all = None
        self.mpage = {k: MARINE_PAGES[k](self) for k in self.keys}
        self.mpages = [self.mpage[k] for k in self.keys]
        self._mscroll = []
        for pg in self.mpages:
            sc = _scroll(pg)
            self._mscroll.append(sc)
            self.stack.addWidget(sc)
            theme.mapperize(pg)
        for pg in self.pages:
            theme.mapperize(pg)
            for cb in pg.findChildren(QComboBox):
                cb.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
                cb.setMinimumContentsLength(12)
        body.addWidget(side)
        content = QVBoxLayout()
        content.setContentsMargins(10, 4, 10, 4)
        content.addWidget(self.stack, 1)
        from dcs_core.stepnav import StepNav
        self.nav = StepNav(titles, self.goto_page, optional={"Review", "Calibration"}, stage="pospro")
        content.addWidget(self.nav)
        body.addLayout(content, 1)
        outer.addLayout(body, 1)

        self.toast_w = Toast()
        tw_ = QHBoxLayout()
        tw_.setContentsMargins(10, 0, 10, 0)
        tw_.addWidget(self.toast_w)
        outer.addLayout(tw_)
        foot = QHBoxLayout()
        foot.setContentsMargins(10, 4, 10, 6)
        self.status = QLabel("")
        self.status.setObjectName("ppStatus")
        self.status.setWordWrap(True)
        self.prog = QProgressBar()
        self.prog.setMaximumWidth(140)
        self.prog.setVisible(False)
        self.b_cancel = QPushButton("STOP")
        self.b_cancel.setObjectName("ppStop")
        self.b_cancel.setVisible(False)
        self.b_cancel.clicked.connect(self.cancel)
        foot.addWidget(self.status, 1)
        foot.addWidget(self.prog)
        foot.addWidget(self.b_cancel)
        outer.addLayout(foot)
        self.setWidget(root)
        theme.apply_dock(self)
        theme.polish(root)
        self.setMinimumWidth(690)
        self.goto_page(0)
        self.set_enabled(False)
        # 2.10.1 (Sean, 18 Nov 2026): opening PosPro starts with no project; a job opens from the project box or
        # from another plugin (Continue, the chain breadcrumbs)

    # ------------------------------------------------------------------
    def set_enabled(self, on):
        self.stack.setEnabled(on)
        self.nav.setEnabled(on)
        for b in self.step_buttons:
            b.setEnabled(on)

    def _lock_actions(self, busy):
        """While a job runs, the page actions that would start another job or change its inputs are off
        (viewing - the editor, plots, the guide - stays on)."""
        from qgis.PyQt.QtWidgets import QPushButton, QToolButton
        if busy:
            self._locked = []
            for b in self.stack.findChildren(QPushButton) + self.stack.findChildren(QToolButton):
                t = (b.text() or "").lower()
                if not b.isEnabled() or any(k in t for k in ("editor", "plot", "guide", "help", "show", "log")):
                    continue
                b.setEnabled(False)
                self._locked.append(b)
        else:
            for b in getattr(self, "_locked", []):
                try:
                    b.setEnabled(True)
                except RuntimeError:
                    pass
            self._locked = []

    def index_of(self, key):
        return self.keys.index(key)

    def active_pages(self):
        return self.mpages if self._marine else self.pages

    def current_index(self):
        """The step shown (0..7). A marine page left on show after a mobile mapping job was opened (or the other
        way round) counts as its step, never as an index past the steps (2.10.1: IndexError in update_nav)."""
        w = self.stack.currentWidget()
        if w in self._mscroll:
            return self._mscroll.index(w)
        k = self.stack.currentIndex()        # the mobile mapping page (also a marine job's shared steps)
        return k if 0 <= k < len(self.keys) else 0

    def goto_page(self, k):
        if isinstance(k, str):
            k = self.index_of(k)
        if self._marine:
            if getattr(self.mpages[k], "SHARED", False):
                self.stack.setCurrentIndex(k)   # the mobile mapping page itself (Base, Quality, Review, Export)
            else:
                self.stack.setCurrentWidget(self._mscroll[k])
            self.step_buttons[k].setChecked(True)
            if self.project:
                try:
                    self.mpages[k].refresh()
                except Exception as e:      # noqa: BLE001
                    self.log("warning", "marine page: %s" % e)
            self.update_steps()
            return
        self.stack.setCurrentIndex(k)
        self.step_buttons[k].setChecked(True)
        if self.project:
            self.pages[k].refresh()
        self.update_nav()

    def _phases(self):
        out = []
        for i, (_k, _t, ph) in enumerate(STEPS):
            if not out or out[-1][0] != ph:
                out.append((ph, ph, []))
            out[-1][2].append(i)
        return out

    def _phase_clicked(self, key):
        for ph, _l, pages in self._phases():
            if ph == key:
                self.goto_page(pages[0])

    def update_header_steps(self):
        """Prepare › Process › Finalize in the header, by the pages' states (DCS Core 1.11.0)."""
        from dcs_core.stepnav import crumbs
        states = []
        for pg in self.active_pages():
            try:
                states.append(pg.state() if self.project else ("todo", ""))
            except Exception:       # noqa: BLE001
                states.append(("todo", ""))
        if getattr(self, "task", None) is not None:
            k = self.current_index()
            states[k] = ("running", states[k][1])
        items, cur = crumbs(self._phases(), [t for _k, t, _p in STEPS], states, self.current_index(),
                            optional={"Review", "Calibration"})
        self.header.set_steps(items, cur)

    def update_steps(self):
        for pg, sb in zip(self.active_pages(), self.step_buttons):
            try:
                st, sub = pg.state()
            except Exception:       # noqa: BLE001
                st, sub = "todo", ""
            sb.set_state(st, sub)
        self.update_actions()
        self.update_nav()

    def update_actions(self):
        """Buttons that cannot work yet are off (with the reason as their tooltip)."""
        p = self.project
        if p is None or self.task is not None:
            return
        if self._marine:
            # 2.11.1: marine jobs share the Processing / Review / Export pages; their buttons follow the recordings
            # and the processed trajectory, not the (empty) rover files (Sean, 8 Dec: PROCESS stayed greyed out)
            have_recs = bool(self.marine_recordings_all())
            have_qc = bool(self.qc)
            rules = [("process", "b_run", have_recs, "Add the sonar recordings first (Data)"),
                     ("review", "b_detect", have_qc, "Process first"),
                     ("review", "b_editor", have_qc, "Process first"),
                     ("export", "b_export", have_qc, "Process first")]
        else:
            rules = None
        if rules is not None:
            for page, name, ok, why in rules:
                b = getattr(self.page.get(page), name, None)
                if b is None:
                    continue
                b.setEnabled(bool(ok))
                b.setToolTip("" if ok else why)
            return
        have_files = bool(p.cfg["rover"].get("files"))
        have_ex = bool(p.cfg["rover"].get("extract"))
        have_qc = bool(self.qc)
        tc = p.cfg["processing"].get("mode") == "tc"
        rules = [("data", "b_read", have_files, "Add the rover files first"),
                 ("install", "b_meas2", have_ex, "Read the rover files first (Data)"),
                 ("install", "b_antcheck", have_ex, "Read the rover files first (Data)"),
                 ("process", "b_run", have_ex, "Read the rover files first (Data)"),
                 ("review", "b_detect", have_qc, "Process first"),
                 ("review", "b_editor", have_qc, "Process first"),
                 ("calib", "b_lever", have_ex and tc and p.base() is not None,
                  "Needs the rover files read, a base station and Tightly coupled processing"),
                 ("export", "b_export", have_qc, "Process first")]
        for page, name, ok, why in rules:
            b = getattr(self.page.get(page), name, None)
            if b is None:
                continue
            b.setEnabled(bool(ok))
            if not ok:
                b.setToolTip(why)
            elif b.toolTip() == why:
                b.setToolTip("")

    def update_nav(self):
        """Back / Next under the pages: is the current step done, what is next."""
        if not hasattr(self, "nav"):
            return
        self.update_header_steps()
        k = self.current_index()
        if not self.project:
            self.nav.update(k, "todo", "open or create a project (project box, top right)")
            return
        try:
            st, sub = self.active_pages()[k].state()
        except Exception:           # noqa: BLE001
            st, sub = "todo", ""
        if getattr(self, "task", None) is not None:
            st = "running"
        todo = None
        key = self.keys[k]
        if self._marine:
            todo = {"data": "make the sonar recordings into .clraw with RemixPro and put them in the job",
                    "install": "check each sonar head's offsets", "base": "enter the base mark (FROM TIDALCAL)",
                    "process": "press PROCESS", "quality": "process first", "calib": "",
                    "review": "optional", "export": "EXPORT is only for other software"}.get(key)
            key = "_marine"
        if key == "data":
            todo = "press READ FILES" if self.project.cfg["rover"]["files"] else "add the rover files (ADD FILES\u2026)"
        elif key == "install":
            todo = "check the antenna offsets against the capture, then CHECK ANTENNAS"
        elif key == "base":
            todo = "add the base station's RINEX (ADD RINEX\u2026 or DOWNLOAD\u2026)"
            if st == "warn" and "approximate" in sub:
                sub += " (BUILT-IN PPP or CSRS-PPP fixes it)"
        elif key == "process":
            todo = "press PROCESS at the bottom of this page"
        elif key == "quality":
            todo = "process first (step %d)" % (self.index_of("process") + 1)
        elif key == "calib":
            todo = "SOLVE LEVER ARMS (needs a drive with turns), or skip"
        elif key == "review":
            todo = "FIND ANOMALIES, or skip if the quality is good"
        elif key == "export":
            todo = "EXPORT is only for other software (AlignPro reads the trajectory already)"
        self.nav.update(k, st, sub, todo=todo)
        dcs = self.project.dcs
        if dcs is None:
            self.nav.set_continue("alignpro", False, "This older stand-alone project is not part of a job: "
                                  "AlignPro reads the exported SBET instead.")
            return
        try:
            pst, why = dcs.state("pospro")
        except Exception:           # noqa: BLE001
            pst, why = "none", []
        if pst == "done":
            self.nav.set_continue("alignpro", True, "", dcs.path)
        elif pst == "stale":
            self.nav.set_continue("alignpro", False, "Out of date (%s): process again." % "; ".join(why))
        else:
            self.nav.set_continue("alignpro", False, "Process the trajectory to finalize it for AlignPro and "
                                  "CloudPro.")

    def save(self):
        if self.project:
            self.project.save()
        self.update_steps()

    def _set_pname(self, name):
        self.header.set_project_name(name)

    def toast(self, text, level="ok"):
        self.toast_w.show_message(text, level)

    def log_folder(self):
        """01_PosPro/LOG (2.11.1): PosPro's log is also written to disk, one file a day (pospro_YYYYMMDD.log)."""
        p = self.project
        if p is None:
            return None
        try:
            if getattr(p, "dcs", None) is not None:
                return p.dcs.stage_dir("pospro", "log", create=True)
            d = os.path.join(os.path.dirname(p.work_dir), "log")
            os.makedirs(d, exist_ok=True)
            return d
        except Exception:       # noqa: BLE001
            return None

    def _log_to_file(self, line):
        d = self.log_folder()
        if not d:
            return
        try:
            with open(os.path.join(d, "pospro_%s.log" % time.strftime("%Y%m%d")), "a", encoding="utf-8") as f:
                f.write(time.strftime("%Y-%m-%d ") + line + "\n")
        except OSError:
            pass

    def log(self, level, text):
        self._log_to_file("%s %s %s" % (time.strftime("%H:%M:%S"), level.upper(), text))
        if level in ("warning", "error"):
            self.toast(text if len(text) < 300 else text[:300] + "\u2026", "warn" if level == "warning" else "bad")
        self._log_lines.append("%s %s %s" % (time.strftime("%H:%M:%S"), level.upper(), text))
        self._log_lines = self._log_lines[-2000:]
        if level in ("warning", "error"):
            self.iface.messageBar().pushMessage("PosPro", text, Qgis.MessageLevel.Warning if level == "warning"
                                                else Qgis.MessageLevel.Critical, 8)
        if level != "info" or len(text) < 140:
            self.status.setText(text)

    def show_log(self):
        d = QDialog(self)
        d.setWindowTitle("PosPro log")
        lay = QVBoxLayout(d)
        t = QPlainTextEdit("\n".join(self._log_lines))
        t.setReadOnly(True)
        lay.addWidget(t)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        bb.rejected.connect(d.reject)
        lay.addWidget(bb)
        d.resize(780, 480)
        d.exec()

    def open_guide(self):
        from ..plugin import guide_path, open_guide
        if not guide_path():
            theme.msg_warn(self, "PosPro", "The user guide is missing from this installation; reinstall PosPro.")
            return
        open_guide()

    def engine_info(self):
        v, r = engine.version()
        theme.msg_info(self, "PosPro", "Engine %s\nRTKLIB %s\n%s" % (v or "not found", r or "", engine.engine_path()))

    def open_folder(self):
        if self.project:
            from qgis.PyQt.QtCore import QUrl
            from qgis.PyQt.QtGui import QDesktopServices
            QDesktopServices.openUrl(QUrl.fromLocalFile(self.project.project_folder))

    def _refresh_chain(self):
        w = self.window()
        if not self.isVisible() or (w is not None and w.isMinimized()):
            return
        if self.project is not None and self.project.dcs is not None and self.task is None:
            self.chain.refresh()
            self.update_nav()

    def event(self, ev):                    # noqa: N802
        from qgis.PyQt.QtCore import QEvent
        if ev.type() == QEvent.Type.WindowActivate:
            QTimer.singleShot(0, self._refresh_chain)
        return super().event(ev)

    def relocate_raw(self):
        if not self.project or not self.project.dcs:
            theme.msg_info(self, "PosPro", "This is an older stand-alone PosPro project; there is no job folder "
                                           "to relocate. Use Add files on the Data page.")
            return
        d = QFileDialog.getExistingDirectory(self, "New location of the job folder", self.project.dcs.job_folder)
        if not d:
            return
        still = self.project.dcs.relocate(d, "PosPro")
        if still:
            theme.msg_warn(self, "PosPro", "Not found under %s:\n%s" % (d, "\n".join(still[:6])))
            return
        self._remap_rover_files()
        self.toast("Raw data found in %s" % d)

    def _remap_rover_files(self):
        """After a relocation, point PosPro's rover file list at the files the
        shared project now resolves."""
        p = self.project
        now = {os.path.basename(f): f for f in p.dcs.capture_files()}
        files_ = p.cfg["rover"]["files"]
        p.cfg["rover"]["files"] = [now.get(os.path.basename(f), f) for f in files_]
        p.save()
        if self.project is p and getattr(self, "chain", None) is not None:
            self.page["data"].refresh()

    def save_qgis_project(self):
        if not self.project:
            return
        from qgis.core import QgsProject
        qp = QgsProject.instance()
        target = self.project.dcs.qgis_project_path() if self.project.dcs else \
            os.path.join(self.project.folder, self.project.name + ".qgz")
        if qp.fileName() and os.path.abspath(qp.fileName()) != os.path.abspath(target):
            r = theme.msg_question(self, "PosPro", "The QGIS project is %s.\n\nSave it as %s instead?" % (
                qp.fileName(), target))
            if r != QMessageBox.StandardButton.Yes:
                return
        qp.setFileName(target)
        if qp.write():
            self.toast("QGIS project saved: %s" % target)
        else:
            theme.msg_warn(self, "PosPro", "Could not save %s" % target)

    # ------------------------------------------------------------------
    def new_project(self):
        from dcs_core import dialogs
        dcs = dialogs.new_project(self, "PosPro")
        if dcs is None:
            return
        p = Project.from_dcs(dcs)
        found = find_captures(dcs.job_folder)
        use = self._choose_rover_files(dcs.job_folder, found)
        if use:
            p.cfg["rover"]["files"] = use
            p.save()
        self.set_project(p)
        self.toast("Project %s created in %s" % (dcs.name, dcs.folder))

    def _choose_rover_files(self, job, found):
        """Ask which of the captures found in a new project's job folder are the rover files."""
        def listing(fs):
            fs = sorted(fs, key=pipeline._in_time_order)              # in recording order
            names = "\n".join("  " + os.path.basename(f) for f in fs[:10])
            return names + ("\n  \u2026 and %d more" % (len(fs) - 10) if len(fs) > 10 else "")
        lines, nav = found["lines"], found["nav"]
        if lines and nav:
            r = theme.msg_choice(
                self, "PosPro",
                "This job holds the mapper's navigation recordings (%d file(s)) and %d survey line file(s).\n\n"
                "The navigation recordings hold everything the Certus sent while the project was open, also "
                "between the lines and in the static periods, so one trajectory covers every line: use them "
                "when you have them. The survey lines hold only the time of each line (and a few seconds "
                "around it).\n\nNavigation (nav/):\n%s\n\nSurvey lines (lines/):\n%s\n\nNeither: add the rover "
                "files by hand on the Data page."
                % (len(nav), len(lines), listing(nav), listing(lines)),
                ["Navigation", "Survey lines", "Neither"], 0)
            return nav if r == 0 else lines if r == 1 else None
        fs = lines or nav or found["anpp"]
        if not fs:
            return None
        what = ("navigation recording file(s)" if nav and not lines else
                "capture file(s)" if lines else "Certus log(s) (.anpp)")
        r = theme.msg_question(self, "PosPro", "Found %d %s in the job folder:\n\n%s\n\nUse them as the rover "
                                               "files?" % (len(fs), what, listing(fs)))
        return fs if r == QMessageBox.StandardButton.Yes else None

    def open_project(self):
        from dcs_core.project import SUFFIX
        f, _ = QFileDialog.getOpenFileName(self, "Open project", QSettings().value("PosPro/last_dir", ""),
                                           "Processing project (*%s);;Older PosPro project (*%s)"
                                           % (SUFFIX, PROJECT_SUFFIX))
        if f:
            self.open_path(f)

    def open_path(self, path):
        try:
            p = Project.open_any(path)
        except Exception as e:      # noqa: BLE001
            theme.msg_warn(self, "PosPro", "Cannot open the project:\n%s" % e)
            return False
        if p.dcs is not None:
            from dcs_core import dialogs
            if p.dcs.missing_captures():
                dialogs.check_raw(self, p.dcs, "PosPro")
            if any(not os.path.exists(f) for f in p.cfg["rover"]["files"]):
                self.project = p
                self._remap_rover_files()
        self.set_project(p)
        return True

    def focus_cloud(self, aid=None):
        """Trajectory Review, showing the point cloud rows (C), with area aid (C3; or its C3a / C3b) chosen."""
        if not self.project:
            return False
        self.goto_page("review")
        pg = self.page["review"]
        i = pg.show_filter.findData("cloud")
        if i >= 0 and pg.show_filter.currentIndex() != i:
            pg.show_filter.setCurrentIndex(i)        # fills the list again
        for r, it in enumerate(getattr(pg, "items", [])):
            iid = str(it["id"])
            if aid is None or iid == aid or (iid.startswith(aid) and iid[len(aid):] in ("a", "b")):
                pg.table.selectRow(r)
                pg.table.scrollToItem(pg.table.item(r, 0))
                return True
        return False

    def set_project(self, p):
        self.project = p
        QSettings().setValue("PosPro/last_project", p.dcs.path if p.dcs else p.path)
        QSettings().setValue("PosPro/last_dir", os.path.dirname(p.project_folder))
        self.chain.set_project(p.dcs)
        self._set_pname(p.name)
        self.set_enabled(True)
        from ..core import marine
        try:
            n = marine.adopt_sonar_files(p)      # sonar recordings listed as rover files: the job's recordings
        except Exception as e:      # noqa: BLE001
            n = 0
            self.log("warning", "could not move the sonar recordings into the job: %s" % e)
        if n:
            self.log("info", "%d sonar recording file(s) moved from the rover files to the job's recordings "
                             "(a marine job)" % n)
        self._marine = marine.is_marine(p)
        if self._marine:
            try:
                if marine.refresh_extent(p) or n:      # the recordings' span, runs and position (2.10.3)
                    p.save()
            except Exception as e:      # noqa: BLE001
                self.log("warning", "could not read the recordings' time span: %s" % e)
        self._mrecs = None
        self._mrecs_all = None
        self.nav.setVisible(True)
        self.qc = results.load_qc(os.path.join(p.work_dir, "results", "qc.csv"))
        if self._marine:
            p.cfg["processing"]["mode"] = "gnss"     # GNSS only (no IMU): Review and the editor offer what fits
            self.antenna_check = None
            self.traj_layer = None
            self._edits_pending = False
            try:
                if self.plugin.plots is not None:
                    self.plugin.plots.set_data(self.qc)
                if self.plugin.editor is not None:
                    self.plugin.editor.sel_windows = []
                    self.plugin.editor.reload(keep_view=False)
            except Exception as e:      # noqa: BLE001
                self.log("warning", "could not refresh the editor or plots: %s" % e)
            self.refresh_map_bases()
            if self.qc:
                self.show_trajectory()
            self.goto_page(0)
            return
        # nothing of the previous project stays on show
        self.antenna_check = None
        self.traj_layer = None
        self._edits_pending = False
        try:
            self.plugin._clear_marker()
            self.page["review"].end_select()
            if getattr(self.page["review"], "_apply_timer", None) is not None:
                self.page["review"]._apply_timer.stop()
            if self.plugin.plots is not None:
                self.plugin.plots.set_data(self.qc)
            if self.plugin.editor is not None:
                self.plugin.editor.sel_windows = []
                self.plugin.editor.reload(keep_view=False)
        except Exception as e:      # noqa: BLE001
            self.log("warning", "could not refresh the editor or plots: %s" % e)
        for pg in self.pages:
            pg.refresh()
        self.update_steps()
        self.refresh_map_bases()
        if pipeline.lever_bug_job(p):
            msg = ("This job was processed before PosPro 2.0.1 with an output point (%s) set. Its finalized "
                   "trajectory is at that point although it is labelled as the IMU centre, so AlignPro and CloudPro "
                   "apply the Lidar offset a second time. Press PROCESS to finalize it again at the IMU centre."
                   % (p.cfg["installation"].get("output_name") or "output point"))
            self.log("warning", msg)
            QTimer.singleShot(0, lambda: theme.msg_warn(self, "PosPro", msg))
        self.show_rt_track()
        if self.qc:
            self.show_trajectory()
        self.goto_page(self.current_index())     # the same step (never a marine page index) on the new job

    # ------------------------------------------------------------------
    def start_task(self, title, fn, on_done, quiet=False):
        if self.task is not None:
            if not quiet:
                theme.msg_info(self, "PosPro", "Wait for the current job to finish (or cancel it).")
            return None
        t = WorkTask("PosPro: %s" % title, fn)
        t.message.connect(self.log)
        t.stage.connect(lambda s: self.status.setText("%s \u2013 %s" % (title, s)))
        t.progressChanged.connect(lambda v: self.prog.setValue(int(v)))

        def finished(ok, res):
            if getattr(self, "_closing", False):     # QGIS is unloading the plugin: the widgets are going
                return
            self.task = None
            self._lock_actions(False)
            try:
                self.header.set_busy(False)
                self.prog.setVisible(False)
                self.b_cancel.setVisible(False)
                self.status.setText("%s: %s" % (title, "done" if ok else "stopped"))
                if not ok:
                    self.log("error", "%s: %s" % (title, str(res).splitlines()[0] if res else "stopped"))
                on_done(ok, res)
            except Exception as e:      # noqa: BLE001  (a failing callback must not leave the panel busy)
                self.log("error", "%s: %s" % (title, e))
            finally:
                if self._run_lock is not None:          # a stage lock the callback did not release
                    self._release_run(ok, res)
                self.update_steps()
                if self._edits_pending and self.task is None:
                    # review edits made while this job ran: apply them now
                    self._edits_pending = False
                    QTimer.singleShot(0, self.page["review"].apply_edits)
        t.done.connect(finished)
        self.task = t
        self._lock_actions(True)
        self.header.set_busy(True)
        self.prog.setValue(0)
        self.prog.setVisible(True)
        self.b_cancel.setVisible(True)
        self.status.setText(title + "\u2026")
        self.update_nav()
        QgsApplication.taskManager().addTask(t)
        return t

    def _release_run(self, ok, res):
        run, self._run_lock = self._run_lock, None
        if run is None:
            return
        try:
            run.__exit__(None if ok else RuntimeError, None if ok else RuntimeError(str(res)[:400]), None)
        except Exception as e:      # noqa: BLE001
            self.log("warning", "could not close the DCS run record: %s" % e)

    def shutdown(self):
        """QGIS is unloading the plugin: stop the running job and let go of the DCS stage lock."""
        self._closing = True
        t, self.task = self.task, None
        if t is not None:
            try:
                t.done.disconnect()
            except (TypeError, RuntimeError):
                pass
            try:
                t.cancel()
            except RuntimeError:
                pass
        self._release_run(False, "QGIS closed the plugin while the job ran")
        try:
            rv = self.page["review"]
            rv.release_tool()
            if getattr(rv, "_apply_timer", None) is not None:
                rv._apply_timer.stop()
        except Exception:       # noqa: BLE001
            pass

    def _work_copy(self):
        """The background job works on its own copy of the settings, so the
        panel can keep saving the project while it runs."""
        return copy.deepcopy(self.project)

    def _merge_back(self, work_p):
        src, dst = work_p.cfg, self.project.cfg
        for k in ("extract", "extract_files", "hardware", "system"):
            dst["rover"][k] = src["rover"].get(k)
        dst["results"] = src.get("results") or {}
        sr, dr = src.get("review") or {}, dst.setdefault("review", {})
        dr["excluded_in_run"] = sr.get("excluded_in_run", [])
        if "anomalies" in sr:
            # found again on the new trajectory; hand selections from before were taken off
            dr["anomalies"] = sr["anomalies"]
            if sr.get("detected_at"):
                dr["detected_at"] = sr["detected_at"]
        old_log = set(dr.get("log") or [])
        dr["log"] = ((dr.get("log") or []) + [x for x in sr.get("log") or [] if x not in old_log])[-500:]

    def cancel(self):
        if self.task:
            self.task.cancel()

    def run_extract(self, force=False):
        if not self.project or not self.project.cfg["rover"]["files"]:
            return

        work_p = self._work_copy()

        def work(ctx):
            out = pipeline.extract(work_p, ctx, force)
            try:            # which system recorded the job (for its saved profile)
                from dcs_core import profiles
                ident = profiles.identity(work_p.cfg["rover"].get("hardware") or {})
                files = list(work_p.cfg["rover"]["files"])
                if work_p.dcs is not None:
                    files = list(work_p.dcs.survey_clraw_files())[:3] + files
                for k, val in profiles.identity_of_files(files).items():
                    ident.setdefault(k, val)
                work_p.cfg["rover"]["system"] = ident
            except Exception as e:      # noqa: BLE001
                ctx.log("warning", "could not tell which system recorded the job: %s" % e)
            return out

        def done(ok, res):
            if ok:
                self._merge_back(work_p)
                self.save()
                self.page["data"].refresh()
                self.show_rt_track()
                self.refresh_map_bases()
                inst = self.project.cfg["installation"]
                if not inst.get("source") and not any(abs(x) > 1e-9 for x in inst["lever_antenna"]):
                    got = self.page["install"].use_hardware(quiet=True)
                    if got:
                        self.toast("Installation offsets filled from the capture (%s)" % inst.get("source"))
                self.page["install"].refresh()
                QTimer.singleShot(0, self.page["install"].suggest_profile)
        self.start_task("Reading rover files", work, done)

    def run_processing(self):
        p = self.project
        if self._marine:                    # the boat: its own processing behind the same Process button
            return self.run_marine()
        problems = []
        if not (p.cfg["rover"].get("extract") or {}):
            problems.append("Read the rover files (Data).")
        if p.cfg["processing"].get("positioning") != "ppp" and p.cfg["processing"].get("mode") != "rt":
            b = p.base()
            if not b:
                problems.append("Add a base station (Base stations).")
            elif b.get("pos_source", "rinex") == "rinex":
                r = theme.msg_question(self, "PosPro", "The base position comes from the RINEX header and may be "
                                         "metres off; every point of the trajectory inherits that error.\n\n"
                                         "Process anyway?")
                if r != QMessageBox.StandardButton.Yes:
                    return
        if problems:
            theme.msg_info(self, "PosPro", "\n".join(problems))
            return
        if self.task is not None:
            theme.msg_info(self, "PosPro", "Wait for the current job to finish (or cancel it).")
            return
        self.save()
        run = None
        if p.dcs is not None:
            from dcs_core.locks import Locked
            run = p.dcs.run("pospro", "PosPro", pipeline.plugin_version())
            try:
                run.__enter__()
            except Locked as e:
                theme.msg_warn(self, "PosPro", str(e))
                return
            self._run_lock = run
            self.chain.refresh()
        work_p = self._work_copy()

        def work(ctx):
            summary = pipeline.run_all(work_p, ctx.sub(0, 0.93))
            if work_p.dcs is not None:
                summary["handover"] = pipeline.publish_handover(work_p, ctx.sub(0.93, 1.0))
            return summary

        def done(ok, res):
            if run is not None:
                self._release_run(ok, res)
                p.dcs.reload()
                self.chain.refresh()
            if not ok:
                # a fresh read of the rover files is kept even when a later step failed
                if work_p.cfg["rover"].get("extract_files") != p.cfg["rover"].get("extract_files"):
                    for k in ("extract", "extract_files", "hardware"):
                        p.cfg["rover"][k] = work_p.cfg["rover"].get(k)
                    self.save()
                theme.msg_warn(self, "PosPro", "Processing stopped:\n\n%s" % res)
                return
            self._merge_back(work_p)
            self.save()
            self.qc = results.load_qc(os.path.join(p.work_dir, "results", "qc.csv"))
            self.show_trajectory()
            self.page["quality"].refresh()
            self.page["review"].refresh()
            self.goto_page("quality")
            if self.plugin.plots:
                self.plugin.plots.set_data(self.qc)
            if self.plugin.editor is not None and self.plugin.editor.isVisible():
                self.plugin.editor.reload(keep_view=True)
        if self.start_task("Processing", work, done) is None:
            self._release_run(False, "not started")

    def marine_export_points(self):
        """Export 'Position of' on a marine job: [(label, key, lever [F, S, D] from the GNSS antenna)]."""
        out = [("GNSS antenna", "antenna", [0.0, 0.0, 0.0])]
        s = ((self.project.cfg.get("results") or {}).get("marine") or {}) if self.project else {}
        for d, h in sorted((s.get("heads") or {}).items()):
            if h.get("lever_m"):
                out.append(("Sonar %s (looks %s)" % (h.get("nickname") or d, h.get("looks") or "?"), "head:%s" % d,
                            [float(v) for v in h["lever_m"]]))
        return out

    def marine_recordings(self):
        """The job's sonar recordings (dcs_core.marine.SonarRecording, or the exception that stopped one), read
        once per project."""
        if self._mrecs is None:
            from dcs_core.marine import SonarRecording
            from ..core import marine
            out = []
            for paths in marine.recordings(self.project.dcs) if self.project and self.project.dcs else []:
                try:
                    out.append(SonarRecording(paths))
                except Exception as e:      # noqa: BLE001
                    out.append(e)
            self._mrecs = out
        return self._mrecs

    def marine_recordings_all(self):
        """Every sonar recording found or added, also those left out: [(recording or exception, paths, used,
        added)], read once per project (the Data page's list)."""
        if getattr(self, "_mrecs_all", None) is None:
            from dcs_core.marine import SonarRecording
            from ..core import marine
            out = []
            dcs = self.project.dcs if self.project else None
            if dcs is not None:
                off = {os.path.normcase(os.path.abspath(f)) for f in dcs.sonar_excluded()}
                added = {os.path.normcase(os.path.abspath(f)) for f in dcs.sonar_added()}
                for paths in marine.recordings(dcs, include_excluded=True):
                    keys = {os.path.normcase(os.path.abspath(f)) for f in paths}
                    try:
                        r = SonarRecording(paths)
                    except Exception as e:      # noqa: BLE001
                        r = e
                    out.append((r, paths, not (keys & off), bool(keys & added)))
            self._mrecs_all = out
        return self._mrecs_all

    def marine_selection_changed(self):
        """The recordings used changed (Data page): read them again, new span and position, steps."""
        self._mrecs = None
        self._mrecs_all = None
        p = self.project
        if p is not None:
            from ..core import marine
            span, xyz = marine.rover_extent(p)
            p.cfg["rover"]["marine_span"] = list(span) if span else None
            p.cfg["rover"]["marine_xyz"] = list(xyz) if xyz else None
            p.cfg["rover"]["marine_runs"] = marine.recording_runs(p)
            self.save()
        self.update_steps()

    def marine_trajectory(self):
        """The last processed boat trajectory (work/marine/trajectory.npy) or None."""
        p = self.project
        if p is None:
            return None
        f = os.path.join(p.wpath("marine", "x")[:-2], "trajectory.npy")
        try:
            return np.load(f) if os.path.exists(f) else None
        except Exception:       # noqa: BLE001
            return None

    def run_marine(self):
        """Marine job: trajectory of the GNSS antenna and each head's attitude, finalized for AlignPro and CloudPro."""
        p = self.project
        if p is None or p.dcs is None:
            return
        if self.task is not None:
            theme.msg_info(self, "PosPro", "Wait for the current job to finish (or cancel it).")
            return
        self.save()
        from dcs_core.locks import Locked
        from ..core import marine
        run = p.dcs.run("pospro", "PosPro", pipeline.plugin_version())
        try:
            run.__enter__()
        except Locked as e:
            theme.msg_warn(self, "PosPro", str(e))
            return
        self._run_lock = run
        self.chain.refresh()
        work_p = self._work_copy()

        def work(ctx):
            atx = None
            try:
                atx = products.antex(lambda m: ctx.log("info", m))
            except products.DownloadError:
                ctx.log("warning", "antenna calibrations (igs20.atx) not available: the base antenna's phase centre "
                                   "is taken from its type where PosPro knows it")
            summary = marine.process(work_p, ctx.sub(0, 0.9), atx)
            summary["handover"] = marine.publish(work_p, ctx.sub(0.9, 1.0))
            return summary

        def done(ok, res):
            self._release_run(ok, res)
            p.dcs.reload()
            self.chain.refresh()
            if not ok:
                theme.msg_warn(self, "PosPro", "Processing stopped:\n\n%s" % res)
                return
            self._merge_back(work_p)            # the same results as a mobile mapping run (+ results.marine)
            p.cfg["rover"]["marine_span"] = work_p.cfg["rover"].get("marine_span")
            self.save()
            for r in res.get("recordings", []):
                self.log("info", "%s: %s, %.1f %% fixed" % (r["name"], r["source_label"],
                                                           (r.get("quality_pct") or {}).get("fixed", 0.0)))
            self._mrecs = None
            self._mrecs_all = None
            self.qc = results.load_qc(os.path.join(p.work_dir, "results", "qc.csv"))
            self.show_trajectory()
            if self.plugin.plots:
                self.plugin.plots.set_data(self.qc)
            if self.plugin.editor is not None and self.plugin.editor.isVisible():
                self.plugin.editor.reload(keep_view=True)
            self.goto_page("quality")
        if self.start_task("Marine trajectory", work, done) is None:
            self._release_run(False, "not started")

    # ------------------------------------------------------------------
    def show_coverage(self, view, bases=False):
        p = self.project
        if not p or not p.work_dir:
            view.set_data([], 0, 1)
            return
        path = os.path.join(p.work_dir, "extract", "coverage.csv")
        try:
            key = (path, os.path.getmtime(path))
        except OSError:
            span = p.cfg["rover"].get("marine_span") if self._marine else None
            if not span:
                view.set_data([], 0, 1)
                return
            t0, t1 = span                               # marine job: the sonar recordings against each base
            runs = sorted(p.cfg["rover"].get("marine_runs") or [[t0, t1, "sonar recordings"]])
            segs = []
            for k, (a, b, n) in enumerate(runs):         # each recording; red between them (nothing recorded)
                if k and a - runs[k - 1][1] > 1.0:
                    segs.append([runs[k - 1][1], a, theme.RED, "no recording"])
                segs.append([a, b, "#00e5aa", n])
            rows = [("Recordings", segs)]
            if bases:
                for b in p.cfg["bases"]:
                    rows.append(("Base " + str(b.get("name", "?"))[:8], results.base_runs(b, t0, t1)))
            view.set_data(rows, t0, t1, (t0, t1))
            return
        if getattr(self, "_cov_key", None) != key:
            ex = p.cfg["rover"].get("extract") or {}
            try:
                rate = int(round(float(ex.get("imu_rate_hz") or 0))) or None
            except ValueError:
                rate = None
            self._cov = results.load_coverage(path, rate)
            self._cov_key = key
        c = self._cov
        if not c:
            view.set_data([], 0, 1)
            return
        rows = list(c["rows"])
        if bases:
            for b in p.cfg["bases"]:
                rows.append(("Base " + str(b.get("name", "?"))[:8], results.base_runs(b, c["t0"], c["t1"])))
        view.set_data(rows, c["t0"], c["t1"], p.rover_span())

    def refresh_map_bases(self):
        if self.project and self.project.cfg["bases"]:
            try:
                maplayers.bases_layer(self.project)
            except Exception as e:      # noqa: BLE001
                self.log("warning", "base layer: %s" % e)

    def show_rt_track(self):
        p = self.project
        rows = results.load_rt(os.path.join(p.work_dir, "extract", "rt.bin"), 1.0)
        if rows:
            lyr = maplayers.rt_layer(p, rows)
            if not self.qc:
                maplayers.zoom_to(self.iface, lyr)

    def show_trajectory(self, zoom=True):
        if not self.qc:
            return
        lyr = maplayers.trajectory_layers(self.project, self.qc, self.page["quality"].colour.currentData() or "status")
        self.traj_layer = lyr
        if zoom:
            maplayers.zoom_to(self.iface, lyr)

    @property
    def traj_layer(self):
        """The trajectory layer, looked up by id each time (the user may have removed it from the map)."""
        lid = getattr(self, "_traj_layer_id", None)
        return QgsProject.instance().mapLayer(lid) if lid else None

    @traj_layer.setter
    def traj_layer(self, lyr):
        self._traj_layer_id = lyr.id() if lyr is not None else None

    def recolour(self, how):
        lyr = self.traj_layer
        if lyr is not None:
            try:
                maplayers.style_trajectory(lyr, how)
            except RuntimeError:
                self.show_trajectory()

    def show_plots(self):
        self.plugin.show_plots(self.qc)

    def pages_review(self):
        return self.page["review"]

    def open_editor(self, *_):
        if not self.qc:
            theme.msg_info(self, "PosPro", "Process the project first: the editor works on the processed trajectory.")
            return
        self.plugin.show_editor()

    def goto_time(self, t0, t1=None):
        self.plugin.goto_time(t0, t1)

    def save_layer_gpkg(self, out_dir):
        from qgis.core import QgsVectorFileWriter
        lyr = self.traj_layer
        if lyr is None:
            return None
        path = os.path.join(out_dir, "%s_trajectory.gpkg" % self.project.name)
        opts = QgsVectorFileWriter.SaveVectorOptions()
        opts.driverName = "GPKG"
        opts.layerName = "trajectory"
        res = QgsVectorFileWriter.writeAsVectorFormatV3(lyr, path, QgsProject.instance().transformContext(), opts)
        return path if res[0] == QgsVectorFileWriter.WriterError.NoError else None

    def export_note(self, e, lever):
        p = self.project
        b = p.base()
        fr = p.trajectory_frame()
        span = p.rover_span()
        rt_mode = p.cfg["processing"].get("mode") == "rt"
        lines = ["PosPro export", "=============", "",
                 "Project      %s" % p.name,
                 "Processed    %s (%s)" % ((p.cfg.get("results") or {}).get("finished", ""),
                                          "real-time solution" if rt_mode else "%s, %s passes" % (
                                              p.cfg["processing"].get("mode"), p.cfg["processing"].get("passes"))),
                 ("Frame        as the Certus real-time solution (the frame of its RTK corrections)" if rt_mode else
                  "Frame        %s, epoch %s (%s)" % (fr.get("name"), fr.get("epoch"),
                                                     "PPP: precise orbits, at the observation date"
                                                     if p.cfg["processing"].get("positioning") == "ppp"
                                                     else "that of the base position")),
                 "Base         %s, position from %s" % (b.get("name") if b else "-", b.get("pos_source") if b else "-"),
                 "Heights      ellipsoidal",
                 "Time         GPS; SBET time is GPS seconds of week %s" % (geo.gps_week_sow(span[0])[0] if span else ""),
                 "Point        %s, offset from the reference point (IMU centre; GNSS antenna on a boat) (X fwd, Y right, Z down) %.3f %.3f %.3f m" % (
                     e.get("point"), lever[0], lever[1], lever[2]),
                 "Attitude     roll, pitch, heading of the Certus aligned (vehicle) frame",
                 "",
                 "Use the same reference point in the point-cloud processing as in this export."]
        return "\n".join(lines) + "\n"
