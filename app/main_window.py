from __future__ import annotations

import dataclasses
import json
from html import escape
import sys
import os
import subprocess

from PySide6.QtCore import Qt, QSettings, QProcess
from PySide6.QtWidgets import (
    QMainWindow, QWidget, QSplitter, QVBoxLayout, QHBoxLayout, QListWidget,
    QListWidgetItem, QTableWidget, QTableWidgetItem, QPushButton, QLabel,
    QFileDialog, QMessageBox, QTabWidget, QInputDialog,
    QDialog, QDialogButtonBox, QComboBox,
    QHeaderView, QRadioButton, QButtonGroup, QTextEdit, QAbstractItemView, QCheckBox, QApplication,
)

from .msgbox import MessageBox as QMessageBox                  # scrolls when the text is too long
from .model import BoardModel, StackupLayer, Port, Component, DriveTerminal
from .canvas import BoardCanvas, MODE_SELECT, MODE_PORT_POINT, MODE_PORT_EDGE, MODE_COMPONENT, MODE_DRIVE
from .op_dialog import ComponentDialog, DriveTerminalDialog, OperatingPointDialog
from .importer import load_fab_outputs, load_netlist
from . import connectivity
from .fabfiles import FabMappingNeeded, scan_folder
from .layer_mapping_dialog import LayerMappingDialog
from .fasthenry_gen import generate_fasthenry_deck, DeckBuildError
from .fh_settings_dialog import FastHenrySettingsDialog
from .pypeec_gen import PeecBuildError
from .fasthenry_gen import pad_at_point
from .peec_dialog import PeecRunDialog, PeecSettingsDialog, summarize_zc
from .elmer_gen import ElmerBuildError
from .spice_gen import (
    parse_zc_mat, parse_cmatrix, build_spice_subcircuit, SpiceGenError,
    valid_subckt_name, suggest_subckt_name, write_labeled_cmatrix, DEFAULT_PRUNE_BELOW,
)
from .cap_alloc import allocate_capacitance


class StackupDialog(QDialog):
    def __init__(self, stackup: list[StackupLayer], parent=None):
        super().__init__(parent)
        self.setWindowTitle("Board Stackup (top to bottom)")
        self.resize(640, 360)
        self._layers = [dataclasses.replace(l) for l in stackup]

        layout = QVBoxLayout(self)
        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(
            ["Name", "Kind", "Thickness (mm)", "Material", "Dk", "Df"])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        layout.addWidget(self.table)
        for l in self._layers:
            self._append_row(l)

        btn_row = QHBoxLayout()
        add_cu = QPushButton("+ Copper layer")
        add_di = QPushButton("+ Dielectric layer")
        remove = QPushButton("Remove selected")
        add_cu.clicked.connect(lambda: self._append_row(StackupLayer("Cu", "copper", 0.035)))
        add_di.clicked.connect(lambda: self._append_row(StackupLayer("core", "dielectric", 0.2, "FR4", 4.5, 0.02)))
        remove.clicked.connect(self._remove_selected)
        btn_row.addWidget(add_cu); btn_row.addWidget(add_di); btn_row.addWidget(remove)
        layout.addLayout(btn_row)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _append_row(self, layer: StackupLayer):
        row = self.table.rowCount()
        self.table.insertRow(row)
        self.table.setItem(row, 0, QTableWidgetItem(layer.name))
        kind_box = QComboBox(); kind_box.addItems(["copper", "dielectric"])
        kind_box.setCurrentText(layer.kind)
        self.table.setCellWidget(row, 1, kind_box)
        self.table.setItem(row, 2, QTableWidgetItem(str(layer.thickness_mm)))
        self.table.setItem(row, 3, QTableWidgetItem(layer.material or ""))
        self.table.setItem(row, 4, QTableWidgetItem(str(layer.dk) if layer.dk is not None else ""))
        self.table.setItem(row, 5, QTableWidgetItem(str(layer.df) if layer.df is not None else ""))

    def _remove_selected(self):
        rows = sorted({idx.row() for idx in self.table.selectedIndexes()}, reverse=True)
        for r in rows:
            self.table.removeRow(r)

    def result_stackup(self) -> list[StackupLayer]:
        out = []
        for row in range(self.table.rowCount()):
            def txt(col):
                item = self.table.item(row, col)
                return item.text().strip() if item else ""
            name = txt(0) or f"layer{row}"
            kind = self.table.cellWidget(row, 1).currentText()
            try:
                thickness = float(txt(2))
            except ValueError:
                thickness = 0.035
            material = txt(3) or None
            dk = float(txt(4)) if txt(4) else None
            df = float(txt(5)) if txt(5) else None
            out.append(StackupLayer(name, kind, thickness, material, dk, df))
        return out


def _kill_tree(proc) -> None:
    """Kill a QProcess and everything it started (e.g. ElmerSolver under python -m app.thermal)."""
    try:
        import psutil
        root = psutil.Process(int(proc.processId()))
        for ch in root.children(recursive=True):
            try:
                ch.kill()
            except psutil.Error:
                pass
    except Exception:                                    # noqa: BLE001 -- psutil missing / already gone
        pass
    proc.kill()
    proc.waitForFinished(3000)


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("PCB Parasitic Extractor - Board Import & Port Definition")
        self.resize(1400, 900)

        self.model = BoardModel()
        self._selected_obj = None
        self._settings = QSettings("PCBParasiticExtractor", "PCBParasiticExtractor")
        self._last_deck_path: Optional[str] = None
        self._last_zc_path: Optional[str] = None            # Zc.mat of the last PyPEEC extraction
        self._last_elmer_case_dir: Optional[str] = None
        self._last_elmer_mesh_path: Optional[str] = None
        self.project_root: Optional[str] = None             # board project folder (app.layout)

        self.canvas = BoardCanvas()
        self.canvas.netClicked.connect(self._on_net_clicked)
        self.canvas.featureClicked.connect(self._on_feature_clicked)
        self.canvas.pointPortRequested.connect(self._on_point_port_requested)
        self.canvas.edgePortRequested.connect(self._on_edge_port_requested)
        self.canvas.componentRequested.connect(self._on_component_requested)
        self.canvas.driveRequested.connect(self._on_drive_requested)
        # cursor position on the board (bottom right of the window), with what is under the cursor
        from PySide6.QtGui import QFontDatabase
        self._coord_label = QLabel("")
        self._coord_label.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        self._coord_label.setToolTip("Cursor position in board coordinates (mm, as in the Gerber files), and what is "
                                     "under the cursor. While placing a component or an edge port: the distance "
                                     "from the first point.")
        self.statusBar().addPermanentWidget(self._coord_label)
        self.canvas.cursorInfo.connect(self._coord_label.setText)
        self._last_comp_model = None
        self._last_op_csv = ""
        self._last_op_gen = None

        left_panel = self._build_left_panel()
        right_panel = self._build_right_panel()
        left_panel.setMinimumWidth(180)
        self.canvas.setMinimumWidth(200)
        right_panel.setMinimumWidth(180)

        splitter = QSplitter(Qt.Horizontal)
        splitter.setChildrenCollapsible(False)
        splitter.addWidget(left_panel)
        splitter.addWidget(self.canvas)
        splitter.addWidget(right_panel)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setStretchFactor(2, 0)
        splitter.setSizes([260, 900, 320])
        self.setCentralWidget(splitter)

        self._build_menu()
        self._update_title()
        self.statusBar().showMessage("Open a project (File > Open Project) or import Gerbers/Excellon to begin.")

    # ------------------------------------------------------------- menu
    def _build_menu(self):
        m = self.menuBar()
        file_menu = m.addMenu("&File")
        act_new_proj = file_menu.addAction("New Project (folder for all results of a board)...")
        act_new_proj.triggered.connect(self._new_project)
        act_open_proj = file_menu.addAction("Open Project...")
        act_open_proj.triggered.connect(self._open_project)
        act_save_proj = file_menu.addAction("Save Project")
        act_save_proj.setShortcut("Ctrl+S")
        act_save_proj.triggered.connect(lambda: self._save_project(quiet=False))
        act_proj_dir = file_menu.addAction("Show Project Folder")
        act_proj_dir.triggered.connect(self._show_project_folder)
        file_menu.addSeparator()
        act_import_fab = file_menu.addAction("Import Fab Outputs Folder (Gerbers + Excellon)...")
        act_import_fab.triggered.connect(self._import_fab_folder)
        act_map = file_menu.addAction("Check / Edit Layer Mapping of the Imported Folder...")
        act_map.triggered.connect(self._edit_layer_mapping)
        act_import_net = file_menu.addAction("Import / Reload IPC-356 Netlist...")
        act_import_net.triggered.connect(self._import_netlist)
        file_menu.addSeparator()
        act_export = file_menu.addAction("Save Annotations (stackup, ports, zone nets)...")
        act_export.triggered.connect(self._export_json)
        act_import_annot = file_menu.addAction("Load Annotations...")
        act_import_annot.triggered.connect(self._import_annotations)

        edit_menu = m.addMenu("&Edit")
        act_stackup = edit_menu.addAction("Board Stackup...")
        act_stackup.triggered.connect(self._edit_stackup)
        act_refdes = edit_menu.addAction("Name Components by Their Board Designators (IPC-356)...")
        act_refdes.triggered.connect(self._name_by_designators)
        act_autoplace = edit_menu.addAction("Place Parts and Terminals from the Layout (IPC-356 + KiCad board)...")
        act_autoplace.triggered.connect(self._place_from_layout)

        extract_menu = m.addMenu("&Extract")
        # R/L: PyPEEC runs by itself (default). FastHenry needs its own window clicked through, so it
        # is kept only as an optional cross-check (it resolves skin effect at conductor edges with
        # graded filaments, which a uniform voxel grid cannot afford).
        act_peec = extract_menu.addAction("Extract R, L with PyPEEC (automatic)...")
        act_peec.triggered.connect(self._extract_with_pypeec)
        act_pv = extract_menu.addAction("View Current Density in ParaView...")
        act_pv.triggered.connect(self._view_fields_in_paraview)
        act_pv_path = extract_menu.addAction("Set ParaView Executable Path...")
        act_pv_path.triggered.connect(self._set_paraview_path)
        extract_menu.addSeparator()
        act_op = extract_menu.addAction("Operating Point from Current Waveforms (losses, J, voltage drop)...")
        act_op.triggered.connect(self._run_operating_point)
        act_resume = extract_menu.addAction("Resume an Interrupted Extraction...")
        act_resume.setToolTip("Every solved frequency is kept until a run has finished: a run stopped by hand, "
                              "by the memory limit, a crash or a reboot goes on from there.")
        act_resume.triggered.connect(self._resume_extraction)
        act_anim = extract_menu.addAction("Remake Operating-Point Animation (other number of frames)...")
        act_anim.triggered.connect(self._remake_op_animation)
        act_report = extract_menu.addAction("Operating-Point Report (PDF)...")
        act_report.triggered.connect(self._make_op_report)
        act_thermal = extract_menu.addAction("Board Temperature from the Losses (Elmer)...")
        act_thermal.triggered.connect(self._run_thermal)
        act_thermal_open = extract_menu.addAction("Open a Board-Temperature Result (maps, ParaView)...")
        act_thermal_open.triggered.connect(self._open_thermal_result)
        act_et = extract_menu.addAction("Electro-thermal: Losses Again at the Board Temperature...")
        act_et.triggered.connect(self._run_electrothermal)
        act_sw = extract_menu.addAction("Parameter Sweep (copper, dielectric, parts left out, copper temperature)...")
        act_sw.setToolTip("An operating point or a board model once per value of one parameter, queued; then all "
                          "runs side by side")
        act_sw.triggered.connect(self._parameter_sweep)
        act_sws = extract_menu.addAction("Parameter Sweep Summary (the runs of a sweep side by side)...")
        act_sws.triggered.connect(self._sweep_summary)
        act_cmp = extract_menu.addAction("Compare Two Runs (losses, temperatures, R/L, loops, emissions)...")
        act_cmp.setToolTip("Two runs of the same kind side by side: A, B, B - A and the change in %, with a chart")
        act_cmp.triggered.connect(self._compare_runs)
        act_queue = extract_menu.addAction("Run Queue (runs one after the other, e.g. overnight)...")
        act_queue.triggered.connect(self._show_queue)
        fh_menu = extract_menu.addMenu("FastHenry (manual cross-check)")
        act_fasthenry = fh_menu.addAction("Generate FastHenry Deck (R, L)...")
        act_fasthenry.triggered.connect(self._generate_fasthenry_deck)
        act_set_fh_path = fh_menu.addAction("Set FastHenry Executable Path...")
        act_set_fh_path.triggered.connect(self._set_fasthenry_path)
        act_run_fh = fh_menu.addAction("Run FastHenry")
        act_run_fh.triggered.connect(self._run_fasthenry)

        extract_menu.addSeparator()
        act_elmer_case = extract_menu.addAction("Generate Elmer Case (C)...")
        act_elmer_case.triggered.connect(self._generate_elmer_case)
        act_set_gmsh_path = extract_menu.addAction("Set Gmsh Executable Path...")
        act_set_gmsh_path.triggered.connect(self._set_gmsh_path)
        act_open_gmsh = extract_menu.addAction("Open Mesh in Gmsh")
        act_open_gmsh.triggered.connect(self._open_mesh_in_gmsh)
        act_set_elmer_dir = extract_menu.addAction("Set Elmer Bin Directory...")
        act_set_elmer_dir.triggered.connect(self._set_elmer_bin_dir)
        act_run_elmer = extract_menu.addAction("Run Elmer (Convert + Solve)")
        act_run_elmer.triggered.connect(self._run_elmer)
        act_label_c = extract_menu.addAction("Write Labeled Capacitance Matrix...")
        act_label_c.triggered.connect(self._write_labeled_cmatrix_action)

        spice_menu = m.addMenu("&SPICE")
        act_spice = spice_menu.addAction("Generate SPICE Subcircuit (R+L+C)...")
        act_spice.triggered.connect(self._generate_spice_subcircuit)
        act_board = spice_menu.addAction("Board Model for QSpice (pins at the parts and terminals)...")
        act_board.triggered.connect(self._board_model)
        act_bsch = spice_menu.addAction("Board-Ready QSpice Schematic (the circuit on the board model)...")
        act_bsch.triggered.connect(self._board_schematic)
        act_loops = spice_menu.addAction("Loop Inductances of a Board Model (hot loop, gate loops)...")
        act_loops.triggered.connect(self._loop_inductances)
        act_bcap = spice_menu.addAction("Copper Capacitance for a Board Model (Elmer)...")
        act_bcap.triggered.connect(self._board_capacitance)
        spice_menu.addSeparator()
        act_emi = spice_menu.addAction("Conducted Emissions (CISPR 25, LISN + EMI Receiver)...")
        act_emi.triggered.connect(self._conducted_emissions)

        help_menu = m.addMenu("&Help")
        act_guide = help_menu.addAction("User Guide")
        act_guide.triggered.connect(self._open_guide)
        act_upd = help_menu.addAction("Check for Updates...")
        act_upd.triggered.connect(self._check_updates)
        act_about = help_menu.addAction("About")
        act_about.triggered.connect(self._about)

    # ------------------------------------------------------- left panel
    def _build_left_panel(self) -> QWidget:
        panel = QWidget()
        layout = QVBoxLayout(panel)

        layout.addWidget(QLabel("<b>Mode</b>"))
        self.mode_group = QButtonGroup(panel)
        rb_select = QRadioButton("Select / inspect")
        rb_point = QRadioButton("Define point port (click a pad/via for C extraction)")
        rb_edge = QRadioButton("Define edge port (click two points for R/L extraction)")
        rb_comp = QRadioButton("Place component (click its two pads: capacitor, resistor ...)")
        rb_drive = QRadioButton("Place current terminal (click a pad where current enters / leaves)")
        rb_select.setChecked(True)
        for rb, mode in ((rb_select, MODE_SELECT), (rb_point, MODE_PORT_POINT), (rb_edge, MODE_PORT_EDGE),
                         (rb_comp, MODE_COMPONENT), (rb_drive, MODE_DRIVE)):
            self.mode_group.addButton(rb)
            rb.toggled.connect(lambda checked, mo=mode: self.canvas.set_mode(mo) if checked else None)
            layout.addWidget(rb)

        layout.addWidget(QLabel("<b>Layers</b> (select a row to bring it to front)"))
        self.layers_list = QListWidget()
        self.layers_list.setSelectionMode(QAbstractItemView.SingleSelection)
        self.layers_list.itemChanged.connect(self._on_layer_item_changed)
        self.layers_list.currentItemChanged.connect(self._on_layer_selection_changed)
        layout.addWidget(self.layers_list, 1)

        layout.addWidget(QLabel("<b>Nets</b>"))
        self.net_list = QListWidget()
        self.net_list.currentTextChanged.connect(self._on_net_list_selected)
        layout.addWidget(self.net_list, 2)

        auto_row = QHBoxLayout()
        self.auto_nets_cb = QCheckBox("Nets from copper connectivity (no netlist)")
        self.auto_nets_cb.setToolTip(
            "Fallback when the fab folder has no IPC-356 netlist: copper that touches, and copper joined by "
            "plated holes, becomes one net (AUTO_0001, ...). Read the warning shown when you tick it.")
        self.auto_nets_cb.toggled.connect(self._auto_nets_toggled)
        rename_btn = QPushButton("Rename net...")
        rename_btn.setToolTip("Give the net selected in the list (or clicked on the canvas) a real name. "
                              "Only for nets derived from connectivity.")
        rename_btn.clicked.connect(self._rename_net)
        auto_row.addWidget(self.auto_nets_cb, 1)
        auto_row.addWidget(rename_btn)
        layout.addLayout(auto_row)

        hint = QLabel(
            "<i>Pours/zones aren't auto-tagged with a net (Gerber region "
            "objects carry no net attribute, and IPC-356 is point-based). "
            "Click a pour on the canvas, pick its net below, then Assign.</i>")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        assign_row = QHBoxLayout()
        self.assign_net_combo = QComboBox()
        self.assign_net_combo.setEditable(True)
        assign_btn = QPushButton("Assign net to selection")
        assign_btn.clicked.connect(self._assign_net_to_selection)
        assign_row.addWidget(self.assign_net_combo, 1)
        assign_row.addWidget(assign_btn)
        layout.addLayout(assign_row)

        return panel

    # ------------------------------------------------------ right panel
    def _build_right_panel(self) -> QWidget:
        tabs = QTabWidget()

        info_tab = QWidget(); info_layout = QVBoxLayout(info_tab)
        self.info_text = QTextEdit(); self.info_text.setReadOnly(True)
        info_layout.addWidget(self.info_text)
        tabs.addTab(info_tab, "Selection")

        ports_tab = QWidget(); ports_layout = QVBoxLayout(ports_tab)
        self.ports_table = QTableWidget(0, 4)
        self.ports_table.setHorizontalHeaderLabels(["Name", "Net", "Kind", "Location"])
        self.ports_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        ports_layout.addWidget(self.ports_table)
        remove_port_btn = QPushButton("Remove selected port")
        remove_port_btn.clicked.connect(self._remove_selected_port)
        ports_layout.addWidget(remove_port_btn)
        tabs.addTab(ports_tab, "Ports")

        op_tab = QWidget(); op_layout = QVBoxLayout(op_tab)
        op_layout.addWidget(QLabel("<b>Components</b> (operating-point solve)"))
        self.comp_table = QTableWidget(0, 4)
        self.comp_table.setHorizontalHeaderLabels(["Name", "Side", "Model", "Pads"])
        self.comp_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.comp_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.comp_table.setToolTip("Double-click a component to change its name, side or value.")
        self.comp_table.cellDoubleClicked.connect(lambda r, _c: self._edit_components([r]))
        op_layout.addWidget(self.comp_table, 2)
        row_c = QHBoxLayout()
        ed_comp = QPushButton("Edit selected...")
        ed_comp.setToolTip("One component: name, side and value. Several selected: the value is applied to all.")
        ed_comp.clicked.connect(lambda: self._edit_components(
            sorted({i.row() for i in self.comp_table.selectedIndexes()})))
        rm_comp = QPushButton("Remove selected components")
        rm_comp.clicked.connect(self._remove_selected_components)
        row_c.addWidget(ed_comp)
        row_c.addWidget(rm_comp)
        op_layout.addLayout(row_c)
        op_layout.addWidget(QLabel("<b>Current terminals</b>"))
        self.drive_table = QTableWidget(0, 3)
        self.drive_table.setHorizontalHeaderLabels(["Name", "0 V reference", "Pads"])
        self.drive_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        op_layout.addWidget(self.drive_table, 1)
        row = QHBoxLayout()
        rm_drive = QPushButton("Remove selected terminals")
        rm_drive.clicked.connect(self._remove_selected_drives)
        tog = QPushButton("Toggle 0 V reference")
        tog.clicked.connect(self._toggle_reference)
        row.addWidget(rm_drive)
        row.addWidget(tog)
        op_layout.addLayout(row)
        tabs.addTab(op_tab, "Operating point")

        return tabs

    # ------------------------------------------------------------ import
    def _import_fab_folder(self):
        directory = QFileDialog.getExistingDirectory(self, "Select folder with Gerbers + Excellon files")
        if not directory:
            return
        self._import_directory(directory, None)

    def _import_directory(self, directory: str, overrides, spans=None):
        """Import; when a file's role cannot be decided (or the user asks) show the mapping dialog.
        `spans`: drill layer spans set by hand (blind/buried vias), see load_fab_outputs."""
        while True:
            try:
                model = load_fab_outputs(directory, overrides, spans)
                break
            except FabMappingNeeded as need:
                dlg = LayerMappingDialog(need.files, self, f"Could not decide automatically: {need}.", spans)
                if dlg.exec() != QDialog.Accepted:
                    return
                overrides, spans = dlg.overrides(), dlg.spans()
            except Exception as exc:                                    # noqa: BLE001
                QMessageBox.critical(self, "Import failed", f"Could not load fab outputs:\n{exc}")
                return
        self.model = model
        if self.auto_nets_cb.isChecked():
            self._apply_auto_nets(report=False)
        self._refresh_all()
        roles = [r for r in model.import_report if r[2] and r[2] != "ignore"]
        self.statusBar().showMessage(
            f"Loaded {len(self.model.features)} copper features, {len(self.model.vias)} vias, "
            f"{len(self.model.net_names())} nets from {directory} ({len(roles)} files used; "
            f"File > Check / Edit Layer Mapping shows which is which)")

    def _edit_layer_mapping(self):
        directory = self.model.source_dir
        if not directory:
            QMessageBox.information(self, "Nothing imported", "Import a fabrication folder first.")
            return
        files = scan_folder(directory)
        current = {r[0]: r[2] for r in self.model.import_report}
        for f in files:
            if current.get(f.name):
                f.role = current[f.name]
        dlg = LayerMappingDialog(files, self, "Current mapping of the imported folder (change and press Import "
                                              "to re-import; stackup and ports of the current model are kept only "
                                              "if you save and reload the annotations).",
                                 self.model.drill_span_overrides)
        if dlg.exec() == QDialog.Accepted:
            self._import_directory(directory, dlg.overrides(), dlg.spans())

    def _import_netlist(self):
        path, _ = QFileDialog.getOpenFileName(self, "Select IPC-356 netlist file", filter="IPC-356 (*.ipc *.d356 *.356 *.net);;All files (*)")
        if not path:
            return
        auto = bool(self.model.auto_net_uids)
        if auto:                       # the netlist decides first; connectivity only fills what it leaves
            connectivity.clear_auto_nets(self.model)
        try:
            load_netlist(self.model, path)
        except Exception as exc:
            QMessageBox.critical(self, "Netlist import failed", f"{exc}")
            return
        finally:
            if auto:
                self._apply_auto_nets(report=False)
        self._refresh_all()
        self.statusBar().showMessage(f"Applied netlist {os.path.basename(path)}: {len(self.model.net_names())} nets")

    def _edit_stackup(self):
        dlg = StackupDialog(self.model.stackup, self)
        if dlg.exec() == QDialog.Accepted:
            self.model.stackup = dlg.result_stackup()
            self.model.resolve_stackup_z()
            self.statusBar().showMessage(f"Stackup updated: {len(self.model.stackup)} layers")
            if self.model.stackup_mismatch():
                QMessageBox.warning(self, "Stackup does not fit the board", self.model.stackup_mismatch())

    def _export_json(self):
        path, _ = QFileDialog.getSaveFileName(self, "Save annotations", self.project_root or "",
                                              filter="JSON (*.json)")
        if not path:
            return
        with open(path, "w") as fh:
            json.dump(self._annotations(), fh, indent=2)
        self.statusBar().showMessage(f"Saved annotations to {path}")

    def _annotations(self) -> dict:
        # Geometry regenerates identically from the same Gerber/Excellon
        # files, so only the manual annotations need to survive an app
        # restart: stackup, ports, and any net a user manually assigned to a
        # zone/pour (those never auto-tag, see the Nets panel hint). uid is
        # stable across re-imports of the same folder since it's assigned in
        # a fixed iteration order, so re-applying by uid on reload is safe.
        zone_overrides = [{"uid": f.uid, "net_name": f.net_name}
                           for f in self.model.features
                           if f.is_zone and f.net_name is not None and f.uid not in self.model.auto_net_uids]
        data = {
            "source_dir": self.model.source_dir,
            "netlist_path": self.model.netlist_path,
            "stackup": [dataclasses.asdict(l) for l in self.model.stackup],
            "ports": [dataclasses.asdict(p) for p in self.model.ports],
            "components": [dataclasses.asdict(c) for c in self.model.components],
            "drive_terminals": [dataclasses.asdict(d) for d in self.model.drive_terminals],
            "zone_net_overrides": zone_overrides,
            # nets from copper connectivity are re-derived on load (same files -> same AUTO names)
            "auto_nets": {"enabled": self.auto_nets_cb.isChecked(),
                          "renames": dict(self.model.auto_net_renames)},
        }
        return data

    def _import_annotations(self):
        if not self.model.features and not self.model.vias:
            QMessageBox.information(self, "Import Fab Outputs first",
                                     "Load the same Gerber/Excellon folder these annotations were "
                                     "saved from before loading annotations, so uids line up.")
            return
        path, _ = QFileDialog.getOpenFileName(self, "Load annotations", self.project_root or "",
                                              filter="JSON (*.json)")
        if not path:
            return
        with open(path) as fh:
            data = json.load(fh)
        self._apply_annotations(data)

    # ------------------------------------------------------------ project (app.layout)
    def _update_title(self):
        base = "PCB Parasitic Extractor"
        self.setWindowTitle(f"{base} - {os.path.basename(self.project_root)}  [{self.project_root}]"
                            if self.project_root else f"{base} - no project")

    def _new_project(self) -> Optional[str]:
        """Create a board project folder (fixed sub-folder per analysis) and save the board into it."""
        from . import layout
        src = self.model.source_dir or ""
        start = os.path.dirname(os.path.normpath(src)) if src else (self._settings.value("project/last_parent", "") or "")
        parent = QFileDialog.getExistingDirectory(self, "Where to create the project folder (the project will be a "
                                                        "new folder inside this one)", start)
        if not parent:
            return None
        guess = os.path.basename(os.path.normpath(src)) if src else "Board"
        for tail in ("_Gerber", "_gerber", "_GERBER", "_Fab", "_fab"):
            if guess.endswith(tail):
                guess = guess[:-len(tail)]
        name, ok = QInputDialog.getText(self, "New project", f"Project name (folder in {parent}):",
                                        text=layout.safe_name(guess, "Board"))
        if not ok or not name.strip():
            return None
        root = os.path.join(parent, layout.safe_name(name, "Board"))
        if os.path.isfile(os.path.join(root, layout.PROJECT_FILE)):
            if QMessageBox.question(self, "Project exists", f"{root} is already a project. Use it (the board "
                                    f"currently loaded is saved into it)?") != QMessageBox.Yes:
                return None
        layout.create_project(root, os.path.basename(root))
        self._settings.setValue("project/last_parent", parent)
        self.project_root = root
        self._save_project(quiet=True)
        self._update_title()
        self.statusBar().showMessage(f"Project {root}: every analysis now writes into its own folder there")
        return root

    def _project_data(self) -> dict:
        from . import layout
        data = layout.load_project(self.project_root) if os.path.isfile(
            os.path.join(self.project_root, layout.PROJECT_FILE)) else {}
        data.update(name=os.path.basename(self.project_root), gerber_dir=self.model.source_dir,
                    netlist=self.model.netlist_path,
                    layer_roles={r[0]: r[2] for r in self.model.import_report
                                 if r[2] and not str(r[0]).startswith("(")},
                    drill_spans=self.model.drill_span_overrides,
                    annotations=self._annotations())
        return data

    def _save_project(self, quiet: bool = True) -> bool:
        from . import layout
        if not self.project_root:
            if quiet:
                return False
            return self._new_project() is not None
        if not self.model.source_dir:                   # nothing loaded: keep what the file has
            return False
        layout.save_project(self.project_root, self._project_data())
        self._settings.setValue("project/last", self.project_root)
        if not quiet:
            self.statusBar().showMessage(f"Saved {os.path.join(self.project_root, layout.PROJECT_FILE)}")
        return True

    def _open_project(self):
        from . import layout
        start = self._settings.value("project/last", "") or ""
        path, _ = QFileDialog.getOpenFileName(self, "Open project", start, filter="Project (project.json)")
        if not path:
            return
        root = os.path.dirname(path)
        data = layout.load_project(root)
        layout.create_project(root)                     # make missing sub-folders / README (keeps project.json)
        self.project_root = root
        self._settings.setValue("project/last", root)
        self._update_title()
        gd = data.get("gerber_dir")
        if not gd or not os.path.isdir(gd):
            QMessageBox.warning(self, "Gerber folder not found",
                                f"The project's Gerber folder\n{gd or '(none)'}\nis not there. Import it with "
                                f"File > Import Fab Outputs Folder, then File > Save Project.")
            return
        self._import_directory(gd, data.get("layer_roles") or None, data.get("drill_spans") or None)
        if not self.model.source_dir:
            return
        nl = data.get("netlist")
        if nl and os.path.isfile(nl):
            try:
                load_netlist(self.model, nl)
            except Exception as exc:                    # noqa: BLE001
                QMessageBox.warning(self, "Netlist not loaded", f"{nl}\n{exc}")
        if data.get("annotations"):
            self._apply_annotations(data["annotations"])
        self.statusBar().showMessage(f"Opened project {root}")

    def _show_project_folder(self):
        if not self.project_root:
            QMessageBox.information(self, "No project", "No project is open (File > New Project / Open Project).")
            return
        os.startfile(self.project_root)

    def _require_project(self) -> Optional[str]:
        """The project folder; offers to create one when none is open."""
        if self.project_root:
            return self.project_root
        if QMessageBox.question(
                self, "Project folder",
                "Results are kept in a project folder, one per board, with a fixed folder for every kind of "
                "analysis (RL_PyPEEC, C_Elmer, Losses, Thermal, SPICE, Reports ...).\n\nCreate the project now?"
        ) != QMessageBox.Yes:
            return None
        return self._new_project()

    def _run_folder(self, kind: str, default: str, what: str) -> Optional[str]:
        """Ask for the name of a new run and return <project>\\<kind folder>\\<name> (created); never an
        existing folder, so earlier results are never overwritten."""
        from . import layout
        root = self._require_project()
        if not root:
            return None
        parent = layout.kind_dir(root, kind)
        name = layout.unique_name(parent, default)
        while True:
            name, ok = QInputDialog.getText(self, what, f"Name of this run (a new folder in\n{parent}):", text=name)
            if not ok or not name.strip():
                return None
            name = layout.safe_name(name)
            path = os.path.join(parent, name)
            if not os.path.exists(path):
                os.makedirs(path)
                self._save_project(quiet=True)
                return path
            QMessageBox.warning(self, "Name in use", f"{path} exists already: runs are never overwritten. "
                                                     f"Choose another name.")
            name = layout.unique_name(parent, name)

    def _default_op_run(self) -> str:
        """The last operating-point run used, else the newest finished Losses run of the project."""
        from . import layout
        last = getattr(self, "_last_op_dir", "") or ""
        if last or not self.project_root:
            return last
        base = os.path.join(self.project_root, layout.FOLDERS["losses"])
        return next((os.path.join(base, r) for r in layout.list_runs(self.project_root, "losses")
                     if layout.is_op_run(os.path.join(base, r))), "")

    def _apply_annotations(self, data: dict):
        self.model.stackup = [StackupLayer(**d) for d in data.get("stackup", [])]
        self.model.resolve_stackup_z()
        self.model.ports = [Port(**d) for d in data.get("ports", [])]
        self.model.components = [Component(**d) for d in data.get("components", [])]
        self.model.drive_terminals = [DriveTerminal(**d) for d in data.get("drive_terminals", [])]

        by_uid = {f.uid: f for f in self.model.features}
        applied, missing = 0, 0
        for entry in data.get("zone_net_overrides", []):
            feat = by_uid.get(entry["uid"])
            if feat is not None:
                feat.net_name = entry["net_name"]
                applied += 1
            else:
                missing += 1

        auto = data.get("auto_nets") or {}
        self.model.auto_net_renames = dict(auto.get("renames") or {})
        if self.model.auto_net_uids:
            connectivity.clear_auto_nets(self.model)
        self.auto_nets_cb.blockSignals(True)
        self.auto_nets_cb.setChecked(bool(auto.get("enabled")))
        self.auto_nets_cb.blockSignals(False)
        if auto.get("enabled"):
            self._apply_auto_nets(report=False)
        self._refresh_all()
        msg = f"Loaded annotations: {len(self.model.ports)} ports, {applied} zone net(s) applied"
        if missing:
            msg += f", {missing} zone override(s) had no matching uid (re-import produced different geometry?)"
        self.statusBar().showMessage(msg)

    def _generate_fasthenry_deck(self):
        try:
            dlg = FastHenrySettingsDialog(self.model, self)
        except DeckBuildError as exc:
            QMessageBox.critical(self, "Cannot generate deck", str(exc))
            return
        if dlg.exec() != QDialog.Accepted:
            return
        try:
            deck_text, warnings = generate_fasthenry_deck(self.model, dlg.settings())
        except DeckBuildError as exc:
            QMessageBox.critical(self, "Cannot generate deck", str(exc))
            return

        if warnings:
            msg = "\n\n".join(w.message for w in warnings)
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Warning)
            box.setWindowTitle("Deck generated with warnings")
            box.setText(f"{len(warnings)} warning(s) -- review before trusting the result:")
            box.setDetailedText(msg)
            box.exec()

        ports = "_".join(p.name for p in self.model.ports if p.kind == "edge")[:40]
        run_dir = self._run_folder("rl_fasthenry", ports or "FH", "FastHenry deck")
        if not run_dir:
            return
        path = os.path.join(run_dir, os.path.basename(run_dir) + ".inp")
        with open(path, "w") as fh:
            fh.write(deck_text)
        self._last_deck_path = path
        self.statusBar().showMessage(f"Wrote FastHenry deck to {path}")

    def _extract_with_pypeec(self):
        try:
            dlg = PeecSettingsDialog(self.model, self)
        except (PeecBuildError, DeckBuildError) as exc:
            QMessageBox.critical(self, "Cannot set up the extraction", str(exc))
            return
        if dlg.exec() != QDialog.Accepted or dlg.case() is None:
            return
        case = dlg.case()
        out_dir = self._run_folder("rl_pypeec", "_".join(case.port_names)[:40] or "RL", "R, L extraction (PyPEEC)")
        if not out_dir:
            return
        run = PeecRunDialog(case, out_dir, n_jobs=dlg.n_jobs(), max_gb=dlg.max_gb_value(),
                            export_fields=dlg.export_fields(), field_drives=dlg.field_drives(), parent=self,
                            extra_meta={"n_jobs_auto": dlg.jobs.value() == 0})
        ok = run.exec() == QDialog.Accepted
        res = run.result or {}
        if not ok:
            if res.get("status") not in (None, "cancelled"):
                QMessageBox.critical(self, "PyPEEC extraction did not finish",
                                     f"{res.get('status')}: {res.get('message', '')}")
            self.statusBar().showMessage(f"PyPEEC extraction: {res.get('status', 'cancelled')}")
            return
        zc = os.path.join(out_dir, "Zc.mat")
        self._last_zc_path = zc
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Information)
        box.setWindowTitle("PyPEEC extraction finished")
        g = res.get("grid", {})
        box.setText(
            f"Wrote {zc}\n\n"
            f"{summarize_zc(zc, case.port_names)}\n\n"
            f"Grid {g.get('nx')} x {g.get('ny')} x {g.get('nz')}, {res.get('n_sweeps')} sweeps in "
            f"{res.get('solve_s', 0):.0f} s, peak memory {res.get('peak_gb', 0):.1f} GB; largest mismatch between "
            f"Z[i][j] and Z[j][i]: {100 * res.get('asymmetry', 0):.2g} %.\n"
            f"Next: SPICE > Generate SPICE Subcircuit (it will offer this Zc.mat)."
            + (f"\n\nCurrent-density and voltage maps: {os.path.join(out_dir, 'fields')}" if res.get("fields") else ""))
        font = box.font()
        font.setFamily("Consolas")
        box.setFont(font)
        if res.get("notes"):
            box.setDetailedText("\n\n".join(res["notes"]))
        pv_btn = box.addButton("Open maps in ParaView", QMessageBox.ActionRole) if res.get("fields") else None
        box.addButton(QMessageBox.Ok)
        box.exec()
        self.statusBar().showMessage(f"PyPEEC extraction finished: {zc}")
        if pv_btn is not None and box.clickedButton() is pv_btn:
            self._open_paraview(os.path.join(out_dir, "fields"))

    # ------------------------------------------------------- ParaView (current-density maps)
    def _paraview_exe(self) -> str:
        from .peec_fields import find_paraview
        exe = self._settings.value("paraview_exe_path", "") or ""
        if exe and os.path.isfile(exe):
            return exe
        exe = find_paraview()
        if exe:
            self._settings.setValue("paraview_exe_path", exe)
        return exe

    def _set_paraview_path(self):
        current = self._paraview_exe()
        path, _ = QFileDialog.getOpenFileName(
            self, "Select paraview.exe", os.path.dirname(current) if current else "",
            filter="Executable (*.exe);;All files (*)")
        if path:
            self._settings.setValue("paraview_exe_path", path)
            self.statusBar().showMessage(f"ParaView executable set to {path}")

    def _view_fields_in_paraview(self):
        start = os.path.join(os.path.dirname(self._last_zc_path), "fields") if self._last_zc_path else ""
        folder = QFileDialog.getExistingDirectory(
            self, "Folder with the maps (an RL_PyPEEC or Losses run, or its fields / Results folder)",
            start or (self.project_root or ""))
        if folder:
            for sub in ("fields", "Results", "op"):
                if not os.path.isfile(os.path.join(folder, "open_in_paraview.py")) and \
                        os.path.isfile(os.path.join(folder, sub, "open_in_paraview.py")):
                    folder = os.path.join(folder, sub)
            self._open_paraview(folder)

    def _open_paraview(self, folder: str, script_name: str = "open_in_paraview.py"):
        script = os.path.join(folder, script_name)
        if not os.path.isfile(script):
            QMessageBox.warning(self, "No maps in this folder",
                                f"{folder} has no open_in_paraview.py. Maps are written by a PyPEEC extraction with "
                                f"'Write current-density and voltage maps for ParaView' checked.")
            return
        exe = self._paraview_exe()
        if not exe:
            QMessageBox.information(self, "ParaView not found",
                                    "ParaView was not found under C:\\Program Files. Install it (paraview.org, free) "
                                    "or use Extract > Set ParaView Executable Path...")
            return
        ok = QProcess.startDetached(exe, [f"--script={script}"], folder)
        ok = ok[0] if isinstance(ok, tuple) else ok
        self.statusBar().showMessage(f"ParaView started with {script}" if ok else f"Could not start {exe}")

    def _open_paraview_file(self, path: str):
        exe = self._paraview_exe()
        if not exe:
            QMessageBox.information(self, "ParaView not found",
                                    "ParaView was not found under C:\\Program Files. Install it (paraview.org, free) "
                                    "or use Extract > Set ParaView Executable Path...")
            return
        ok = QProcess.startDetached(exe, [path], os.path.dirname(path))
        ok = ok[0] if isinstance(ok, tuple) else ok
        self.statusBar().showMessage(f"ParaView started with {path}" if ok else f"Could not start {exe}")

    def _set_fasthenry_path(self):
        current = self._settings.value("fasthenry_exe_path", "")
        start_dir = os.path.dirname(current) if current else ""
        path, _ = QFileDialog.getOpenFileName(
            self, "Select FastHenry2 executable", start_dir,
            filter="Executable (*.exe);;All files (*)")
        if not path:
            return
        self._settings.setValue("fasthenry_exe_path", path)
        self.statusBar().showMessage(f"FastHenry executable set to {path}")

    def _run_fasthenry(self):
        exe_path = self._settings.value("fasthenry_exe_path", "")
        if not exe_path or not os.path.isfile(exe_path):
            QMessageBox.information(
                self, "Set FastHenry path first",
                "No valid FastHenry executable is configured yet -- "
                "use Extract > Set FastHenry Executable Path... first.")
            return

        # Don't ask for the .inp file here: FastHenry's own Run Menu already
        # has an input-file field (pre-filled from whatever's passed on the
        # command line) with its own Browse button, so a second file picker
        # in this app was pure redundancy. Use the deck this session last
        # generated, if any; otherwise launch bare and let FastHenry's own
        # dialog take it from there.
        args = [self._last_deck_path] if self._last_deck_path else []
        work_dir = os.path.dirname(self._last_deck_path) if self._last_deck_path else ""

        ok = QProcess.startDetached(exe_path, args, work_dir)
        if ok:
            what = self._last_deck_path or "(no deck pre-selected -- use its Browse button)"
            self.statusBar().showMessage(f"Launched FastHenry: {what}")
        else:
            QMessageBox.critical(self, "Launch failed", f"Could not start:\n{exe_path}")

    def _generate_elmer_case(self):
        point_ports = [p for p in self.model.ports if p.kind == "point"]
        from .layout import stamp
        out_dir = self._run_folder("c_elmer", "_".join(p.name for p in point_ports)[:40] or stamp(),
                                   "Capacitance case (Elmer)")
        if not out_dir:
            return
        # The mesh of app.board_cap: each net's surface from its own copper (nets whose bounding boxes overlap,
        # a trace over a plane, keep their own surfaces), quadratic elements, an iterative solver.
        from . import board_cap
        nets, warnings = [], []
        for port in point_ports:
            net = self.model.net_at_point(*port.points[0])
            if net is None:
                warnings.append(f"Port '{port.name}': no net found at its point, skipped.")
            elif net not in nets:
                nets.append(net)
        if not nets:
            QMessageBox.critical(self, "Cannot generate Elmer case",
                                 "No point ports resolved to a net. Switch to 'Define point port' and click one "
                                 "pad/via per conductor you want in the capacitance matrix.")
            return
        try:
            msh_path, net_tag, body_tag, region_by_label, w = board_cap.build_mesh(
                self.model, nets, out_dir, board_cap.H_DEFAULT_MM, log=lambda *_a: None)
            board_cap.write_sif(out_dir, net_tag, body_tag, region_by_label)
        except (ElmerBuildError, board_cap.BoardCapError) as exc:
            QMessageBox.critical(self, "Cannot generate Elmer case", str(exc))
            return
        warnings = [type("W", (), {"message": m})() for m in warnings + w]

        self._last_elmer_case_dir = out_dir
        self._last_elmer_mesh_path = msh_path

        if warnings:
            msg = "\n\n".join(w.message for w in warnings)
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Warning)
            box.setWindowTitle("Elmer case generated with warnings")
            box.setText(f"{len(warnings)} warning(s) -- review before trusting the result:")
            box.setDetailedText(msg)
            box.exec()

        self.statusBar().showMessage(
            f"Wrote Elmer case to {out_dir} (mesh: {os.path.basename(msh_path)}, sif: case.sif)")

    def _set_gmsh_path(self):
        current = self._settings.value("gmsh_exe_path", "")
        start_dir = os.path.dirname(current) if current else ""
        path, _ = QFileDialog.getOpenFileName(
            self, "Select Gmsh executable", start_dir,
            filter="Executable (*.exe);;All files (*)")
        if not path:
            return
        self._settings.setValue("gmsh_exe_path", path)
        self.statusBar().showMessage(f"Gmsh executable set to {path}")

    def _open_mesh_in_gmsh(self):
        # Mesh generation itself never needs this -- it uses the `gmsh`
        # Python package directly (already proven end-to-end). This is only
        # for visually opening the generated mesh in Gmsh's own GUI, the
        # same human-verification step FastHenry's Run Menu has always
        # required, applied here by choice rather than necessity.
        exe_path = self._settings.value("gmsh_exe_path", "")
        if not exe_path or not os.path.isfile(exe_path):
            QMessageBox.information(
                self, "Set Gmsh path first",
                "No valid Gmsh executable is configured yet -- "
                "use Extract > Set Gmsh Executable Path... first.")
            return
        if not self._last_elmer_mesh_path or not os.path.isfile(self._last_elmer_mesh_path):
            QMessageBox.information(self, "No mesh yet",
                                     "Generate an Elmer case first (Extract > Generate Elmer Case).")
            return
        ok = QProcess.startDetached(exe_path, [self._last_elmer_mesh_path])
        if ok:
            self.statusBar().showMessage(f"Opened {self._last_elmer_mesh_path} in Gmsh")
        else:
            QMessageBox.critical(self, "Launch failed", f"Could not start:\n{exe_path}")

    def _set_elmer_bin_dir(self):
        current = self._settings.value("elmer_bin_dir", "")
        path = QFileDialog.getExistingDirectory(
            self, "Select Elmer bin directory (containing ElmerGrid.exe / ElmerSolver.exe)", current)
        if not path:
            return
        self._settings.setValue("elmer_bin_dir", path)
        self.statusBar().showMessage(f"Elmer bin directory set to {path}")

    def _run_elmer(self):
        bin_dir = self._settings.value("elmer_bin_dir", "")
        grid_exe = os.path.join(bin_dir, "ElmerGrid.exe") if bin_dir else ""
        solver_exe = os.path.join(bin_dir, "ElmerSolver.exe") if bin_dir else ""
        if not bin_dir or not os.path.isfile(grid_exe) or not os.path.isfile(solver_exe):
            QMessageBox.information(
                self, "Set Elmer bin directory first",
                "ElmerGrid.exe / ElmerSolver.exe not found -- "
                "use Extract > Set Elmer Bin Directory... first.")
            return
        if not self._last_elmer_case_dir:
            QMessageBox.information(self, "No case yet",
                                     "Generate an Elmer case first (Extract > Generate Elmer Case).")
            return

        case_dir = self._last_elmer_case_dir
        mesh_file = os.path.basename(self._last_elmer_mesh_path)
        # Unlike FastHenry, ElmerSolver needs no interactive click-through
        # for this case (Direct linear solver, no prompts), so it's run
        # synchronously here and its actual output -- including the
        # capacitance matrix -- is shown directly, rather than launched
        # detached the way FastHenry's own GUI popup forced.
        try:
            grid_result = subprocess.run([grid_exe, "14", "2", mesh_file], cwd=case_dir,
                                          capture_output=True, text=True, timeout=120)
            solve_result = subprocess.run([solver_exe, "case.sif"], cwd=case_dir,
                                           capture_output=True, text=True, timeout=3600)
        except Exception as exc:
            QMessageBox.critical(self, "Run failed", str(exc))
            return

        output = ("=== ElmerGrid ===\n" + grid_result.stdout[-3000:] +
                  "\n\n=== ElmerSolver ===\n" + solve_result.stdout[-6000:])
        labeled = self._label_cmatrix_in(case_dir)
        box = QMessageBox(self)
        box.setWindowTitle("Elmer run complete")
        box.setText("ElmerGrid + ElmerSolver finished -- see details for the capacitance matrix output."
                    + (f"\n\nLabeled capacitance matrix: {labeled}" if labeled else ""))
        box.setDetailedText(output)
        box.exec()

    @staticmethod
    def _find_mesh_names(case_dir: str):
        for entry in sorted(os.listdir(case_dir)):
            cand = os.path.join(case_dir, entry, "mesh.names")
            if os.path.isfile(cand):
                return cand
        return None

    def _label_cmatrix_in(self, case_dir: str):
        """cmatrix_labeled.txt next to case_dir/cmatrix.txt (None if it can't be made)."""
        cmatrix = os.path.join(case_dir, "cmatrix.txt")
        names = self._find_mesh_names(case_dir)
        if not os.path.isfile(cmatrix) or names is None:
            return None
        try:
            return write_labeled_cmatrix(cmatrix, names)
        except Exception:                                   # noqa: BLE001 -- a convenience copy only
            return None

    def _write_labeled_cmatrix_action(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Select Elmer's cmatrix.txt", self._last_elmer_case_dir or "",
            filter="Elmer capacitance matrix (cmatrix.txt);;All files (*)")
        if not path:
            return
        out = self._label_cmatrix_in(os.path.dirname(path))
        if out is None:
            QMessageBox.critical(
                self, "Cannot label the matrix",
                "Needs a cmatrix.txt with the ElmerGrid mesh folder (containing mesh.names) beside it.")
            return
        self.statusBar().showMessage(f"Wrote {out}")
        QMessageBox.information(self, "Labeled capacitance matrix", f"Wrote {out}")

    def _generate_spice_subcircuit(self):
        edge_ports = [p for p in self.model.ports if p.kind == "edge"]
        if not edge_ports:
            QMessageBox.information(
                self, "No edge ports",
                "Define at least one edge port (R/L extraction) before generating a "
                "SPICE subcircuit -- each becomes a 2-terminal port in the output.")
            return
        # Edge ports created before net resolution was added at edge-port
        # creation time carry net_name=None in memory -- resolve from their
        # own click points here rather than forcing the user to redefine
        # every port after an app restart.
        for p in edge_ports:
            if not p.net_name and len(p.points) >= 2:
                p.net_name = (self.model.net_at_point(*p.points[0])
                              or self.model.net_at_point(*p.points[1]))
        missing_net = [p.name for p in edge_ports if not p.net_name]
        if missing_net:
            QMessageBox.critical(
                self, "Edge port(s) missing a net",
                "These edge ports have no resolved net, so they can't be matched to "
                "FastHenry's Zc.mat rows or Elmer's capacitance matrix:\n" +
                "\n".join(missing_net))
            return

        from . import layout
        start_dir = self._last_zc_path or (os.path.dirname(self._last_deck_path) if self._last_deck_path else "") \
            or (os.path.join(self.project_root, layout.FOLDERS["rl_pypeec"]) if self.project_root else "")
        zc_path, _ = QFileDialog.getOpenFileName(
            self, "Select the R/L result: Zc.mat (from the PyPEEC extraction, or from FastHenry)",
            start_dir, filter="Impedance matrix (Zc.mat);;All files (*)")
        if not zc_path:
            return

        case_dir = QFileDialog.getExistingDirectory(
            self, "Select Elmer case directory (containing cmatrix.txt)",
            self._last_elmer_case_dir
            or (os.path.join(self.project_root, layout.FOLDERS["c_elmer"]) if self.project_root else ""))
        if not case_dir:
            return
        cmatrix_path = os.path.join(case_dir, "cmatrix.txt")
        if not os.path.isfile(cmatrix_path):
            QMessageBox.critical(self, "cmatrix.txt not found",
                                  f"No cmatrix.txt in {case_dir} -- run Elmer first.")
            return
        mesh_names_path = None
        if self._last_elmer_mesh_path:
            mesh_name = os.path.splitext(os.path.basename(self._last_elmer_mesh_path))[0]
            candidate = os.path.join(case_dir, mesh_name, "mesh.names")
            if os.path.isfile(candidate):
                mesh_names_path = candidate
        if mesh_names_path is None:
            for entry in os.listdir(case_dir):
                candidate = os.path.join(case_dir, entry, "mesh.names")
                if os.path.isfile(candidate):
                    mesh_names_path = candidate
                    break
        if mesh_names_path is None:
            QMessageBox.critical(self, "mesh.names not found",
                                  f"Could not find a mesh.names under {case_dir} -- "
                                  f"run ElmerGrid (part of Run Elmer) first.")
            return

        root = self._require_project()
        if not root:
            return
        spice_dir = layout.kind_dir(root, "spice")
        rl_run = os.path.basename(os.path.dirname(zc_path))
        out_path, _ = QFileDialog.getSaveFileName(
            self, "Save SPICE subcircuit (in the project's SPICE folder)",
            os.path.join(spice_dir, layout.unique_name(spice_dir, rl_run) + ".sub"),
            filter="SPICE subcircuit (*.sub *.cir);;All files (*)")
        if not out_path:
            return

        # Name of the .SUBCKT. It defaults to one derived from the file name because QSpice
        # silently gives EVERY instance the last of two same-named definitions, so two
        # extracted models (say two versions) in one schematic need different names.
        subckt_name = suggest_subckt_name(out_path)
        while True:
            subckt_name, ok = QInputDialog.getText(
                self, "Subcircuit name",
                "Name of the .SUBCKT in the file (your schematic symbol refers to it).\n"
                "Use a different name for every extracted model placed in one schematic:",
                text=subckt_name)
            if not ok:
                return
            subckt_name = subckt_name.strip()
            if valid_subckt_name(subckt_name):
                break
            QMessageBox.warning(self, "Invalid name",
                                "Use letters, digits and underscores only, and don't start with a digit.")

        # Every port pair costs two helper ladders, so the model grows as N^2 with the port count.
        # Pairs whose coupling stays below this at every frequency are dropped (both directions).
        # The dropped coupling is the error introduced for that pair. Only worth asking with >= 3 ports.
        prune_below = DEFAULT_PRUNE_BELOW
        if len(edge_ports) >= 3:
            pct, ok = QInputDialog.getDouble(
                self, "Coupling pruning",
                "Drop port-to-port couplings that stay weaker than this (% of sqrt(Zii*Zjj), at every\n"
                "frequency). The dropped coupling is the error you accept for that pair; 0 keeps them all:",
                prune_below * 100, 0.0, 100.0, 2)
            if not ok:
                return
            prune_below = pct / 100.0

        # Elmer gives one capacitance per net pair. Lumped at one pin pair it is wrong for a plane with
        # several terminals (a capacitor bank, a diode, a load): spread it over the overlap area instead,
        # each share connected between the two ports' pins nearest to it.
        distribute_cap = QMessageBox.question(
            self, "Coupling capacitance",
            "Distribute each net-to-net capacitance over the ports by the nearest-terminal share of the "
            "overlap area?\n\nYes: capacitor slices between the closest port pins (recommended for planes "
            "with several terminals).\nNo: one lumped capacitor at each net's first port.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes) == QMessageBox.Yes

        try:
            freqs, mats = parse_zc_mat(zc_path)
            cap = parse_cmatrix(cmatrix_path, mesh_names_path)
            port_defs = [(p.name, p.net_name, p.points) for p in edge_ports]
            cap_slices = None
            if distribute_cap:
                alloc = allocate_capacitance(self.model, port_defs, cap)
                cap_slices = alloc.slices
            subckt_text, warnings, fit_report = build_spice_subcircuit(
                port_defs, freqs, mats, cap, subckt_name=subckt_name, prune_below=prune_below,
                cap_slices=cap_slices)
            if distribute_cap:
                fit_report += [f"Capacitance note: {n}" for n in alloc.notes]
        except SpiceGenError as exc:
            QMessageBox.critical(self, "Cannot generate SPICE subcircuit", str(exc))
            return

        with open(out_path, "w") as fh:
            fh.write(subckt_text)

        box = QMessageBox(self)
        box.setIcon(QMessageBox.Warning if warnings else QMessageBox.Information)
        box.setWindowTitle("SPICE subcircuit generated")
        box.setText(f"Wrote {out_path}\nSubcircuit name: {subckt_name}\n\n" + "\n".join(fit_report))
        if warnings:
            box.setDetailedText("\n\n".join(w.message for w in warnings))
        box.exec()
        self.statusBar().showMessage(f"Wrote SPICE subcircuit to {out_path}")
        self.statusBar().showMessage(f"Ran Elmer in {case_dir}")

    # -------------------------------------------------------------- UI
    def _refresh_all(self):
        self.canvas.load_model(self.model)

        self.layers_list.blockSignals(True)
        self.layers_list.clear()
        for layer in self.model.layers():
            item = QListWidgetItem(layer)
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked)
            self.layers_list.addItem(item)
        self.layers_list.blockSignals(False)
        if self.layers_list.count():
            self.layers_list.setCurrentRow(0)

        self.net_list.clear()
        for net in self.model.net_names():
            self.net_list.addItem(QListWidgetItem(net))

        self.assign_net_combo.clear()
        self.assign_net_combo.addItems(self.model.net_names())

        self._refresh_ports_table()
        self._refresh_op_tables()

    def _refresh_op_tables(self):
        from .components import describe
        self.comp_table.setRowCount(0)
        for c in self.model.components:
            r = self.comp_table.rowCount()
            self.comp_table.insertRow(r)
            for k, v in enumerate((c.name, c.side, describe(c.model),
                                   " - ".join(f"({x:.2f}, {y:.2f})" for x, y in c.pads))):
                self.comp_table.setItem(r, k, QTableWidgetItem(v))
        self.drive_table.setRowCount(0)
        for d in self.model.drive_terminals:
            r = self.drive_table.rowCount()
            self.drive_table.insertRow(r)
            for k, v in enumerate((d.name, "yes" if d.reference else "",
                                   ("pin through hole: " if getattr(d, "through", False) else "")
                                   + ", ".join(f"({x:.2f}, {y:.2f})"
                                               + (f" {(d.pad_layers[i] or '').replace('_copper', '')}"
                                                  if i < len(d.pad_layers or []) and d.pad_layers[i] else "")
                                               for i, (x, y) in enumerate(d.points)))):
                self.drive_table.setItem(r, k, QTableWidgetItem(v))
        self.canvas.set_markers(self.model.components, self.model.drive_terminals)

    def _edit_components(self, rows):
        rows = [r for r in rows if 0 <= r < len(self.model.components)]
        if not rows:
            QMessageBox.information(self, "Edit component", "Select a component in the table first.")
            return
        first = self.model.components[rows[0]]
        sides = [s for s in self._pad_sides(*first.pads[0]) if s in self._pad_sides(*first.pads[1])] or [first.side]
        if first.side not in sides:
            sides.append(first.side)
        dlg = ComponentDialog(first.name, first.side, sides, first.model, self)
        if len(rows) > 1:
            dlg.setWindowTitle(f"Value for the {len(rows)} selected components")
            dlg.name.setEnabled(False)
            dlg.side.setEnabled(False)
        else:
            dlg.setWindowTitle(f"Edit {first.name}")
        if dlg.exec() != QDialog.Accepted:
            return
        model = dlg.model()
        for r in rows:
            self.model.components[r].model = dict(model)
        if len(rows) == 1:
            first.name = dlg.name.text().strip() or first.name
            first.side = dlg.side.currentText()
        self._last_comp_model = model
        self._refresh_op_tables()
        from .components import describe
        self.statusBar().showMessage(f"Changed {len(rows)} component(s): {describe(model)}")

    def _remove_selected_components(self):
        for r in sorted({i.row() for i in self.comp_table.selectedIndexes()}, reverse=True):
            if 0 <= r < len(self.model.components):
                del self.model.components[r]
        self._refresh_op_tables()

    def _remove_selected_drives(self):
        for r in sorted({i.row() for i in self.drive_table.selectedIndexes()}, reverse=True):
            if 0 <= r < len(self.model.drive_terminals):
                del self.model.drive_terminals[r]
        self._refresh_op_tables()

    def _toggle_reference(self):
        for r in {i.row() for i in self.drive_table.selectedIndexes()}:
            if 0 <= r < len(self.model.drive_terminals):
                d = self.model.drive_terminals[r]
                d.reference = not d.reference
        self._refresh_op_tables()

    def _pad_sides(self, x, y):
        """Outer copper layers ('top' / 'bottom') that have a pad at (x, y)."""
        from .pypeec_gen import _copper_index, _pad_shape
        keys = sorted(set(self.model.layers()), key=lambda k: _copper_index(k, max(1, len(
            [l for l in self.model.stackup if l.kind == "copper"]))))
        out = []
        for side, key in (("top", keys[0]), ("bottom", keys[-1])):
            g, net = _pad_shape(self.model, x, y, key)
            if g is not None and net and net != "N/C":
                out.append(side)
        return out

    def _on_component_requested(self, x0, y0, x1, y1):
        if not self.model.stackup:
            QMessageBox.information(self, "Stackup first", "Set the board stackup (Edit > Board Stackup) first.")
            return
        front_l = self.canvas._front_layer
        p0 = (pad_at_point(self.model, x0, y0, front_l) or [None])[0] or self.model.pad_center_at_point(x0, y0) or (x0, y0)
        p1 = (pad_at_point(self.model, x1, y1, front_l) or [None])[0] or self.model.pad_center_at_point(x1, y1) or (x1, y1)
        sides = [s for s in self._pad_sides(*p0) if s in self._pad_sides(*p1)]
        if not sides:
            QMessageBox.warning(self, "No pads there", "Both clicks must land on pads (with a net) on the top or "
                                                       "the bottom copper.")
            return
        front = self.canvas._front_layer or ""
        side = "bottom" if ("bottom" in sides and front.startswith("bottom")) else sides[0]
        n = len(self.model.components) + 1
        while any(c.name == f"C{n}" for c in self.model.components):
            n += 1
        name = self._designator(p0, p1, side)                # the layout's own name (C1133 ...), when it is known
        if not name or any(c.name == name for c in self.model.components):
            name = f"C{n}"
        else:
            self.statusBar().showMessage(f"{name}: designator from the IPC-356 netlist")
        dlg = ComponentDialog(name, side, sides, self._last_comp_model, self)
        if dlg.exec() != QDialog.Accepted:
            return
        self._last_comp_model = dlg.model()
        self.model.components.append(Component(dlg.name.text().strip(), [tuple(p0), tuple(p1)],
                                               dlg.side.currentText(), dlg.model()))
        self._refresh_op_tables()
        self.statusBar().showMessage(f"Placed {dlg.name.text().strip()} ({len(self.model.components)} components)")

    def _board_model(self, sweep_only: bool = False):
        """The copper of the operating point as a subcircuit for QSpice (app.board_model)."""
        from .peec_dialog import BoardModelDialog, ask_board_grouping
        if not self.model.stackup:
            QMessageBox.information(self, "Stackup first", "Set the board stackup (Edit > Board Stackup) first.")
            return
        group = ask_board_grouping(self, self.model)
        if not group:
            return
        op_case, run = {}, self._default_op_run()
        if run:
            try:
                with open(os.path.join(run, "case.json")) as fh:
                    op_case = dict(json.load(fh)["case"], _run=os.path.basename(run))
            except (OSError, ValueError, KeyError):
                op_case = {}
        try:
            dlg = BoardModelDialog(self.model, group, op_case, self)
        except PeecBuildError as exc:
            QMessageBox.critical(self, "Cannot set up the board model", str(exc))
            return
        if dlg.exec() != QDialog.Accepted or dlg.case() is None:
            return
        case = dlg.case()
        out_dir = self._run_folder("spice", f"board_{group}_{'_'.join(case.net_domains)}"[:48],
                                   "Board model for QSpice")
        if not out_dir:
            return
        from .queue_dialog import ask_run_mode, queue_path
        try:
            mode = "sweep" if sweep_only is True else ask_run_mode(self, "Board model", self.project_root, sweep=True)
        except KeyboardInterrupt:
            return
        if mode == "sweep":
            from . import sweep
            s_bm = dlg.settings()
            board = {"group": group, "compact_only": getattr(s_bm, "compact_only", False)}
            self._queue_sweep("Board model", "rl", out_dir, lambda v: sweep.build(self.model, s_bm, v, board=board),
                              {"export_fields": dlg.export_fields(), "field_drives": dlg.field_drives()},
                              dlg.max_gb_value(), s_bm.copper_temp_c)
            return
        later = mode == "queue"
        if later:
            from . import run_queue as rq
            with open(os.path.join(out_dir, "case.json"), "w") as fh:
                json.dump({"case": case.to_json(), "n_jobs": dlg.n_jobs(), "export_fields": dlg.export_fields(),
                           "field_drives": dlg.field_drives(), "n_jobs_auto": dlg.jobs.value() == 0}, fh)
            rq.add_job(queue_path(self.project_root), "op", os.path.basename(out_dir), dir=out_dir,
                       max_gb=dlg.max_gb_value(), need_gb=round(0.7 * dlg.max_gb_value(), 1))
            self.statusBar().showMessage(f"Queued: {out_dir} (Extract > Run Queue...)")
            return
        run = PeecRunDialog(case, out_dir, n_jobs=dlg.n_jobs(), max_gb=dlg.max_gb_value(),
                            export_fields=dlg.export_fields(), field_drives=dlg.field_drives(), parent=self,
                            extra_meta={"n_jobs_auto": dlg.jobs.value() == 0})
        ok = run.exec() == QDialog.Accepted
        res = run.result or {}
        if not ok:
            if res.get("status") not in (None, "cancelled"):
                QMessageBox.critical(self, "Board model did not finish", f"{res.get('status')}: {res.get('message', '')}")
            return
        try:
            with open(os.path.join(out_dir, "board_pins.txt")) as fh:
                pins = fh.read()
        except OSError:
            pins = res.get("board_error", "(no board_pins.txt written)")
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Information if res.get("board_lib") else QMessageBox.Warning)
        box.setWindowTitle("Board model finished")
        sym = os.path.splitext(os.path.join(out_dir, res.get("board_lib", "?")))[0] + ".qsym"
        csym = os.path.splitext(sym)[0] + "_compact.qsym"
        only = str(res.get("board_lib", "")).endswith("_compact.lib")
        try:
            with open(os.path.join(out_dir, "loops.txt")) as fh:
                loops_txt = fh.read().strip() + "\n\n"
        except OSError:
            loops_txt = ""
        box.setText(f"Subcircuit{' (compact version only)' if only else ''}: "
                    f"{os.path.join(out_dir, res.get('board_lib', '?'))}\n"
                    + (f"QSpice symbol: {sym}\n" if os.path.isfile(sym) else "")
                    + (f"LTspice symbol: {os.path.splitext(sym)[0]}.asy;  KiCad (ngspice): "
                       f"{os.path.splitext(sym)[0]}.kicad_sym\n" if os.path.isfile(os.path.splitext(sym)[0] + ".asy")
                       else "")
                    + (f"Compact version (fast, for converter simulation): {csym}\n" if os.path.isfile(csym) else "")
                    + "\n" + loops_txt
                    + "\n".join(pins.splitlines()[:24]))
        box.setDetailedText(pins)
        font = box.font()
        font.setFamily("Consolas")
        box.setFont(font)
        box.exec()

    def _loop_inductances(self):
        """Named loop inductances (app.loops) of a finished board model run."""
        from . import loops
        start = loops.newest_board_run(self.project_root)
        run = QFileDialog.getExistingDirectory(self, "Board model run folder", start or self.project_root or "")
        if not run:
            return
        try:
            case, freqs, mats = loops.from_run(run)
            r = loops.compute(case, freqs, mats, loops.suggest(case))
        except Exception as exc:                                  # noqa: BLE001 - shown to the user
            QMessageBox.critical(self, "Loop inductances", str(exc))
            return
        text = "\n".join(loops.report_lines(r, case))
        written = ""
        if not os.path.exists(os.path.join(run, "loops.txt")):           # a run from before: keep them with it
            try:
                loops.write(run, case, freqs, mats)
                written = "\n\nWritten to loops.txt, loops.csv (per frequency) and loops.json in the run folder."
            except OSError:
                pass
        box = QMessageBox(self)
        box.setWindowTitle("Loop inductances")
        box.setText(f"Board model run {os.path.basename(os.path.normpath(run))}\n\n{text}{written}")
        font = box.font()
        font.setFamily("Consolas")
        box.setFont(font)
        box.exec()

    def _board_capacitance(self):
        """The copper's capacitance between the pins of a finished board model (app.board_cap): mesh, Elmer and
        the _C versions of the model in a separate process; its log is shown while it runs."""
        import pickle
        from PySide6.QtWidgets import QApplication
        from . import board_cap, layout, loops
        from .board_cap_dialog import BoardCapDialog
        if not self.model.features or not self.model.stackup:
            QMessageBox.information(self, "Open the board first", "Open the project of the board model (its copper "
                                                                  "and stackup are meshed).")
            return
        dlg = BoardCapDialog(loops.newest_board_run(self.project_root), self)
        if dlg.exec() != QDialog.Accepted:
            return
        cfg = dlg.config()
        run = cfg["board_run"]
        try:
            case = board_cap.load_case(run)
        except (board_cap.BoardCapError, OSError, ValueError, KeyError) as exc:
            QMessageBox.critical(self, "Copper capacitance", str(exc))
            return
        nets = {t["net"] for t in case["terminals"]}
        missing = sorted(nets - set(self.model.net_names()))
        if missing:
            QMessageBox.critical(self, "Another board", "The board open in the application has no net "
                                 f"{', '.join(missing)} of this board model: open its project first.")
            return
        old = [board_cap.c_path(p) for p in board_cap.board_libs(run) if os.path.exists(board_cap.c_path(p))]
        if old:
            if QMessageBox.question(self, "Replace?", "This board model has the capacitance versions already:\n"
                                    + "\n".join(os.path.basename(p) for p in old)
                                    + "\n\nReplace them with the new ones?") != QMessageBox.Yes:
                return
            cfg["replace"] = True
        root = layout.find_project(run) or self.project_root
        parent = layout.kind_dir(root, "c_elmer") if root else run
        os.makedirs(parent, exist_ok=True)
        case_dir = os.path.normpath(os.path.join(parent, layout.unique_name(
            parent, os.path.basename(os.path.normpath(run)) + "_cap")))
        os.makedirs(case_dir)
        cfg["case_dir"] = case_dir
        with open(os.path.join(case_dir, "model.pkl"), "wb") as fh:
            pickle.dump(self.model, fh)
        cfg_path = os.path.join(case_dir, "config.json")
        with open(cfg_path, "w") as fh:
            json.dump(cfg, fh, indent=1)
        proc = QProcess(self)
        proc.setProcessChannelMode(QProcess.MergedChannels)
        proc.setWorkingDirectory(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from .busy import BusyDialog
        wait = BusyDialog("Meshing the board ...", "Stop", self, "Copper capacitance")
        wait.show()
        log, pending = [], ""

        def take(chunk: str, final: bool = False):
            nonlocal pending
            pending += chunk
            lines = pending.split("\n")
            pending = "" if final else lines.pop()
            for ln in lines:
                ln = ln.rstrip("\r")
                if ln.startswith("PROGRESS "):
                    parts = ln.split(" ", 2)
                    try:
                        wait.set_progress(float(parts[1]), parts[2] if len(parts) > 2 else "")
                    except ValueError:
                        pass
                elif ln.strip():
                    log.append(ln + "\n")
                    wait.setLabelText(ln[:160])

        proc.start(sys.executable, ["-W", "ignore", "-m", "app.board_cap", cfg_path])
        wait.attach(proc.processId())
        while not proc.waitForFinished(200):
            QApplication.processEvents()
            chunk = bytes(proc.readAll()).decode("utf-8", "replace")
            if chunk:
                wait.output_seen()
                take(chunk)
            if wait.wasCanceled():
                _kill_tree(proc)                         # ElmerSolver runs as a child: stop it too
                wait.close()
                self.statusBar().showMessage("Copper capacitance stopped")
                return
        take(bytes(proc.readAll()).decode("utf-8", "replace"), final=True)
        wait.close()
        text = "".join(log)
        with open(os.path.join(case_dir, "run.log"), "w", encoding="utf-8") as fh:
            fh.write(text)
        if proc.exitCode() != 0 or "BOARD-CAP DONE" not in text:
            QMessageBox.critical(self, "Copper capacitance failed", text[-2500:] or "no output")
            return
        try:
            with open(os.path.join(run, "board_cap.txt")) as fh:
                rep = fh.read()
        except OSError:
            rep = text[-4000:]
        box = QMessageBox(self)
        box.setWindowTitle("Copper capacitance")
        box.setText(rep + f"\nElmer case: {case_dir}")
        font = box.font()
        font.setFamily("Consolas")
        box.setFont(font)
        box.exec()

    def _parameter_sweep(self):
        """Extract > Parameter Sweep: the operating point or the board model dialog, then the sweep."""
        if not self._require_project():
            return
        box = QMessageBox(self)
        box.setWindowTitle("Parameter sweep")
        box.setText("Sweep which analysis?")
        box.setInformativeText(
            "The analysis is set up in its own dialog as usual (waveforms, grid, frequencies); then you choose the "
            "parameter and its values, and one run per value goes to the run queue. When the queue has run them, "
            "the summary puts them side by side (Extract > Parameter Sweep Summary).")
        b_op = box.addButton("Operating point (losses)", QMessageBox.AcceptRole)
        b_bm = box.addButton("Board model (R, L, loop inductances)", QMessageBox.ActionRole)
        box.addButton(QMessageBox.Cancel)
        box.exec()
        if box.clickedButton() is b_op:
            self._run_operating_point(sweep_only=True)
        elif box.clickedButton() is b_bm:
            self._board_model(sweep_only=True)

    def _queue_sweep(self, what: str, kind: str, base_dir: str, build, meta: dict, max_gb: float, temp_c: float):
        """The sweep dialog, then one run folder per variant (the first is base_dir, the board as drawn), each
        queued, and Sweeps\\<name>\\sweep.json."""
        import shutil
        from . import layout, sweep
        from . import run_queue as rq
        from .pypeec_gen import pick_n_jobs
        from .queue_dialog import QueueDialog, queue_path
        from .sweep_dialog import SweepDialog

        def drop_base():
            try:
                if os.path.isdir(base_dir) and not os.listdir(base_dir):
                    os.rmdir(base_dir)                     # the empty folder made for this run
            except OSError:
                pass
        base_name = os.path.basename(os.path.normpath(base_dir))
        dlg = SweepDialog(self.model, build, what, base_name, temp_c, max_gb, self)
        if dlg.exec() != QDialog.Accepted or not dlg.result_runs():
            drop_base()
            return
        info = dlg.info()
        sdir = sweep.sweep_dir(self.project_root, info["name"])
        rec = sweep.new_record(os.path.basename(sdir), kind, info["param"], info["target"], info["target_label"])
        parent = os.path.dirname(os.path.normpath(base_dir))
        gen_csv = (meta.get("op_generator") or {}).get("csv")
        runs = dlg.result_runs()
        for v, case in runs:
            run_dir = base_dir if v.base else os.path.join(parent, layout.unique_name(parent, f"{base_name}__{v.tag}"))
            os.makedirs(run_dir, exist_ok=True)
            if gen_csv and not v.base and os.path.isfile(os.path.join(base_dir, gen_csv)):
                shutil.copy2(os.path.join(base_dir, gen_csv), os.path.join(run_dir, gen_csv))
            with open(os.path.join(run_dir, "case.json"), "w") as fh:
                json.dump({"case": case.to_json(), "n_jobs": pick_n_jobs(case, max_gb), "export_fields": False,
                           "field_drives": "", **meta, "n_jobs_auto": True,
                           "sweep": {"dir": sdir, "tag": v.tag, "label": v.label}}, fh)
            rq.add_job(queue_path(self.project_root), "op", os.path.basename(run_dir), dir=run_dir, max_gb=max_gb,
                       need_gb=round(0.7 * max_gb, 1), sweep=sdir)
            rec["runs"].append({"tag": v.tag, "label": v.label, "value": v.value, "run": run_dir})
        if not any(v.base for v, _c in runs):
            drop_base()
        sweep.write_record(sdir, rec)
        self.statusBar().showMessage(f"Sweep {rec['name']}: {len(runs)} run(s) queued")
        if QMessageBox.question(
                self, "Parameter sweep",
                f"{len(runs)} run(s) of the sweep {rec['name']} are in the run queue.\n\nWhen the queue has run "
                f"them, the summary is written to\n{sdir}\n(also: Extract > Parameter Sweep Summary).\n\n"
                f"Open the run queue now (to start it)?") == QMessageBox.Yes:
            QueueDialog(self.project_root, self).exec()

    def _sweep_summary(self):
        """The runs of a parameter sweep side by side (app.sweep.summarize), as far as they have finished."""
        from PySide6.QtWidgets import QApplication
        from . import sweep
        from .compare_dialog import CompareResultDialog
        if not self.project_root:
            QMessageBox.information(self, "Parameter sweep", "Sweeps belong to a project: open it first.")
            return
        found = sweep.list_sweeps(self.project_root)
        if not found:
            QMessageBox.information(self, "Parameter sweep", "The project has no parameter sweep yet "
                                                              "(Extract > Parameter Sweep).")
            return
        names = [os.path.basename(d) for d in found]
        name, ok = QInputDialog.getItem(self, "Parameter sweep summary", "Sweep (newest first):", names, 0, False)
        if not ok:
            return
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            res = sweep.summarize(found[names.index(name)])
        except Exception as exc:                   # noqa: BLE001 - shown to the user
            QApplication.restoreOverrideCursor()
            QMessageBox.warning(self, "Parameter sweep", f"The summary failed:\n\n{exc}")
            return
        QApplication.restoreOverrideCursor()
        CompareResultDialog(res, self, title=f"Parameter sweep: {name}").exec()

    def _compare_runs(self):
        """Two runs of the same kind side by side (app.compare), written to Compare\\<A>_vs_<B>."""
        from PySide6.QtWidgets import QApplication
        from . import compare
        from .compare_dialog import CompareDialog, CompareResultDialog
        dlg = CompareDialog(self.project_root or "", self)
        if dlg.exec() != QDialog.Accepted:
            return
        a, b, name = dlg.runs()
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            res = compare.compare(a, b, name=name)
        except Exception as e:                     # noqa: BLE001 - shown to the user
            QApplication.restoreOverrideCursor()
            QMessageBox.warning(self, "Compare two runs", f"The comparison failed:\n\n{e}")
            return
        QApplication.restoreOverrideCursor()
        self.statusBar().showMessage(f"Comparison written to {res['out_dir']}")
        CompareResultDialog(res, self).exec()

    def _conducted_emissions(self):
        """CISPR 25 conducted emissions of a QSpice circuit (app.emi): the LISN test bench, QSpice and the EMI
        receiver in a separate process, in a new run folder (EMI\\<schematic> in the project)."""
        from PySide6.QtWidgets import QApplication
        from . import layout
        from .emi_dialog import EmiDialog, EmiResultDialog
        dlg = EmiDialog(self)
        if dlg.exec() != QDialog.Accepted:
            return
        cfg = dlg.config()
        qsch = cfg["qsch"]
        root = layout.find_project(os.path.dirname(qsch)) or self.project_root
        parent = layout.kind_dir(root, "emi") if root else os.path.join(os.path.dirname(qsch), "EMI")
        os.makedirs(parent, exist_ok=True)
        stem = layout.safe_name(os.path.splitext(os.path.basename(qsch))[0], "emi")
        run_dir = os.path.normpath(os.path.join(parent, layout.unique_name(parent, stem)))
        os.makedirs(run_dir)
        cfg["run_dir"], cfg["name"] = run_dir, os.path.basename(run_dir)
        cfg_path = os.path.join(run_dir, "config.json")
        with open(cfg_path, "w") as fh:
            json.dump(cfg, fh, indent=1)
        proc = QProcess(self)
        proc.setProcessChannelMode(QProcess.MergedChannels)
        proc.setWorkingDirectory(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from .busy import BusyDialog
        wait = BusyDialog("Netlisting the schematic ...", "Stop", self, "Conducted emissions")
        wait.show()
        log, pending = [], ""

        def take(chunk: str, final: bool = False):
            nonlocal pending
            pending += chunk
            lines = pending.split("\n")
            pending = "" if final else lines.pop()
            for ln in lines:
                ln = ln.rstrip("\r")
                if ln.startswith("PROGRESS "):
                    parts = ln.split(" ", 2)
                    try:
                        wait.set_progress(float(parts[1]), parts[2] if len(parts) > 2 else "")
                    except ValueError:
                        pass
                elif ln.strip():
                    log.append(ln + "\n")
                    wait.setLabelText(ln[:160])

        proc.start(sys.executable, ["-W", "ignore", "-m", "app.emi", cfg_path])
        wait.attach(proc.processId())
        while not proc.waitForFinished(200):
            QApplication.processEvents()
            chunk = bytes(proc.readAll()).decode("utf-8", "replace")
            if chunk:
                wait.output_seen()
                take(chunk)
            if wait.wasCanceled():
                _kill_tree(proc)                         # QSpice runs as a child: stop it too
                wait.close()
                self.statusBar().showMessage("Conducted emissions stopped")
                return
        take(bytes(proc.readAll()).decode("utf-8", "replace"), final=True)
        wait.close()
        text = "".join(log)
        with open(os.path.join(run_dir, "run.log"), "w", encoding="utf-8") as fh:
            fh.write(text)
        if proc.exitCode() != 0 or "EMI DONE" not in text:
            QMessageBox.critical(self, "Conducted emissions failed", text[-2500:] or "no output")
            return
        EmiResultDialog(run_dir, self).exec()

    def _board_schematic(self):
        """A copy of the circuit's QSpice schematic with the board model in it (app.qsch_board)."""
        from .qsch_board_dialog import BoardSchematicDialog
        BoardSchematicDialog(self.project_root or "", getattr(self, "_last_op_csv", "") or "", self).exec()

    def _designator(self, p0, p1, side) -> str:
        """The IPC-356 designator both pads belong to ("" without a netlist or a unique match)."""
        from .ipc_parts import designator
        n_cu = sum(1 for L in self.model.stackup if L.kind == "copper")
        return designator(self.model.netlist_path or "", p0, p1, side, n_cu)

    def _place_from_layout(self):
        """Components and current terminals from the IPC-356 netlist and the KiCad board (app.layout_parts)."""
        if not self.model.features:
            QMessageBox.information(self, "Import first", "Import the board (File > Import Fab Outputs Folder) and "
                                                          "its IPC-356 netlist first.")
            return
        if not self.model.stackup:
            QMessageBox.information(self, "Stackup first", "Set the board stackup (Edit > Board Stackup) first.")
            return
        from .layout_parts_dialog import PlacePartsDialog
        dlg = PlacePartsDialog(self.model, self)
        if dlg.exec() != QDialog.Accepted:
            return
        self._refresh_op_tables()
        n_c, n_t = dlg.placed
        self.statusBar().showMessage(f"Placed {n_c} component(s) and {n_t} current terminal(s) from the layout "
                                     f"(Operating point tab)")
        if not any(d.reference for d in self.model.drive_terminals) and self.model.drive_terminals:
            QMessageBox.information(self, "0 V reference", "No current terminal is a 0 V reference yet: mark one per "
                                    "network (Operating point tab, Toggle 0 V reference) before the loss run.")

    def _name_by_designators(self):
        if not self.model.netlist_path or not os.path.exists(self.model.netlist_path):
            QMessageBox.information(self, "No netlist", "Load the board's IPC-356 netlist first (File menu): the "
                                    "designators come from it.")
            return
        taken = {c.name for c in self.model.components}
        ren, missing = [], []
        for c in self.model.components:
            d = self._designator(c.pads[0], c.pads[1], c.side)
            if not d:
                missing.append(c.name)
            elif d != c.name and d not in taken:
                ren.append((c, d))
        if not ren:
            QMessageBox.information(self, "Designators", "Nothing to rename." + (
                f" No unique designator for: {', '.join(missing)}." if missing else ""))
            return
        txt = "<br>".join(f"{escape(c.name)} &rarr; {escape(d)}" for c, d in ren)
        if QMessageBox.question(
                self, "Name components by their designators",
                f"Rename {len(ren)} component(s) to the designators of the layout?<br><br>{txt}"
                + (f"<br><br>No unique designator (kept): {escape(', '.join(missing))}" if missing else "")
                + "<br><br>Runs made before keep the old names. Give the parts the same names in the QSpice "
                  "schematic: the simulated currents then map to the parts directly.") != QMessageBox.Yes:
            return
        for c, d in ren:
            c.name = d
        self._refresh_op_tables()
        self.statusBar().showMessage(f"Renamed {len(ren)} component(s) to their board designators")

    def _open_guide(self):
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        from .version import ROOT
        # the PDF (print layout, bookmarks) when it is there, else the Markdown, else the guide on GitHub
        p = next((q for q in (os.path.join(ROOT, n) for n in ("USER_GUIDE.pdf", "USER_GUIDE.md"))
                  if os.path.exists(q)), None)
        QDesktopServices.openUrl(QUrl.fromLocalFile(p) if p
                                 else QUrl("https://github.com/florinadrian-moraru/PCBParasiticExtractor/blob/main/USER_GUIDE.md"))

    def _about(self):
        from .version import installed, REPO
        v = installed()
        QMessageBox.about(self, "PCB Parasitic Extractor",
                          f"<b>PCB Parasitic Extractor</b> {escape(v['version'])}"
                          + (f" (commit {escape(v['commit'][:7])})" if v.get("commit") else "")
                          + "<br>Gerber/Excellon &rarr; PyPEEC (R, L, losses), Elmer (C, temperature) &rarr; SPICE, "
                            f"PDF report.<br><br>https://github.com/{REPO}")

    def _check_updates(self):
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        from PySide6.QtWidgets import QApplication, QProgressDialog
        from . import updates
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            r = updates.check()
        except updates.UpdateError as exc:
            QApplication.restoreOverrideCursor()
            QMessageBox.warning(self, "Check for updates", f"Could not check: {escape(str(exc))}")
            return
        QApplication.restoreOverrideCursor()
        if r["kind"] == "commit" and not r.get("known"):
            QMessageBox.information(self, "Check for updates",
                                    f"No release on GitHub yet. The latest change: {escape(r['latest'])}.<br>"
                                    "This copy does not know which commit it was built from, so it cannot "
                                    "compare.")
            return
        if not r["newer"]:
            QMessageBox.information(self, "Check for updates",
                                    f"This is the latest version ({escape(r['current'])}).")
            return
        notes = escape(r["notes"][:1500]).replace("\n", "<br>") if r["notes"] else ""
        if not r["asset"]:
            if QMessageBox.question(self, "Update available",
                                    f"A newer version is on GitHub: {escape(r['latest'])} (this one: "
                                    f"{escape(r['current'])}).<br><br>Open its page?") == QMessageBox.Yes:
                QDesktopServices.openUrl(QUrl(r["url"]))
            return
        size = f" ({r['asset_size'] / 1e6:.1f} MB)" if r.get("asset_size") else ""
        if QMessageBox.question(
                self, "Update available",
                f"Version {escape(r['latest'])} is available (this one: {escape(r['current'])}).<br><br>{notes}"
                f"<br><br>Download the installer {escape(r['asset_name'])}{size} from GitHub and run it? The "
                "application closes; your projects and results are not touched.") != QMessageBox.Yes:
            return
        prog = QProgressDialog("Downloading the installer...", "Cancel", 0, 100, self)
        prog.setWindowModality(Qt.WindowModal)
        prog.show()

        def step(done, total):
            if total:
                prog.setValue(int(100 * done / total))
            QApplication.processEvents()
            if prog.wasCanceled():
                raise updates.UpdateError("cancelled")
        try:
            exe = updates.download(r["asset"], r["asset_name"], step)
        except updates.UpdateError as exc:
            prog.close()
            QMessageBox.warning(self, "Update", f"Not updated: {escape(str(exc))}")
            return
        prog.close()
        ok = QProcess.startDetached(exe, [])
        if ok[0] if isinstance(ok, tuple) else ok:
            QApplication.quit()
        else:
            QMessageBox.warning(self, "Update", f"Could not start {escape(exe)}: run it by hand.")

    def _on_drive_requested(self, x, y):
        inside = pad_at_point(self.model, x, y, self.canvas._front_layer)
        net = (inside[2] if inside and inside[2] else None) or self.model.net_at_point(x, y)
        if net is None:
            QMessageBox.warning(self, "No copper there", "Click a pad of a net.")
            return
        # inside a plated hole: the hole (slot) centre; inside a pad: that pad, the front layer's first
        # (a large pad clicked off-centre used to snap to a neighbouring via or to nothing)
        hole = next((v for v in self.model.vias if v.is_plated and v.net_name == net
                     and (v.x - x) ** 2 + (v.y - y) ** 2 < (v.drill_dia / 2) ** 2), None)
        pad = None if hole else pad_at_point(self.model, x, y, self.canvas._front_layer)
        if hole is not None:
            p, pad_layer = (hole.slot_center or (hole.x, hole.y)), None
        elif pad is not None and pad[2] == net:
            p, pad_layer = pad[0], pad[1]
        else:
            p, pad_layer = (self.model.pad_center_at_point(x, y) or (x, y)), None
        on_hole = any(v.is_plated and v.net_name == net and
                      abs((v.slot_center or (v.x, v.y))[0] - p[0]) < 1e-3 and
                      abs((v.slot_center or (v.x, v.y))[1] - p[1]) < 1e-3 for v in self.model.vias)
        n = len(self.model.drive_terminals) + 1
        dlg = DriveTerminalDialog(f"T{n}", [d.name for d in self.model.drive_terminals], self, on_hole=on_hole)
        if dlg.exec() != QDialog.Accepted:
            return
        if dlg.target.currentIndex() > 0:
            d = self.model.drive_terminals[dlg.target.currentIndex() - 1]
            d.pad_layers = (list(d.pad_layers) + [None] * len(d.points))[:len(d.points)] + [pad_layer]
            d.points.append(tuple(p))
        else:
            self.model.drive_terminals.append(DriveTerminal(dlg.name.text().strip() or f"T{n}", [tuple(p)],
                                                            dlg.ref.isChecked(),
                                                            through=dlg.through.isChecked(),
                                                            pad_layers=[pad_layer]))
        self._refresh_op_tables()

    def _run_operating_point(self, sweep_only: bool = False):
        if not self.model.stackup:
            QMessageBox.information(self, "Stackup first", "Set the board stackup (Edit > Board Stackup) first.")
            return
        dlg = OperatingPointDialog(self.model, self, self._last_op_csv, self._last_op_gen)
        if dlg.exec() != QDialog.Accepted or dlg.case() is None:
            return
        self._last_op_csv = dlg.csv.text().strip()
        self._last_op_gen = dlg.generator_spec()
        case = dlg.case()
        nets = "_".join(case.net_domains)[:40] if getattr(case, "net_domains", None) else "OP"
        out_dir = self._run_folder("losses", f"{nets}_{float(getattr(case, 'copper_temp_c', 20.0)):g}C",
                                   "Operating point (losses)")
        if not out_dir:
            return
        meta = {"op_frames": dlg.frames_value(), "op_waveform": dlg.input_waveform(),
                # which simulated current each terminal got: the board-ready schematic ties the terminals
                # to the circuit's pins from it
                "op_mapping": {t: [c, s] for t, (c, s) in dlg._mapping().items()},
                "op_source": dlg.csv.text().strip()}
        if self._last_op_gen["active"]:              # keep the generated waveform with the results
            from .waveforms import write_csv
            meta["op_generator"] = dict(self._last_op_gen)
            name, k = "generated_waveform.csv", 1
            while os.path.exists(os.path.join(out_dir, name)):       # never overwrite an earlier one
                k += 1
                name = f"generated_waveform_{k}.csv"
            try:
                write_csv(os.path.join(out_dir, name), dlg._w)
                meta["op_generator"]["csv"] = name
            except OSError:
                pass
        meta["n_jobs_auto"] = True                         # chosen from memory; may rise after the grid crop
        from .queue_dialog import ask_run_mode, queue_path
        try:
            mode = "sweep" if sweep_only is True else ask_run_mode(self, "Operating point", self.project_root,
                                                                    sweep=True)
        except KeyboardInterrupt:
            return
        if mode == "sweep":
            from . import sweep
            s_op, op = dlg.settings(), {"harmonics": dlg._harm}
            self._queue_sweep("Operating point", "op", out_dir,
                              lambda v: sweep.build(self.model, s_op, v, op=op), meta, dlg.max_gb_value(),
                              s_op.copper_temp_c)
            return
        later = mode == "queue"
        if later:
            from . import run_queue as rq
            with open(os.path.join(out_dir, "case.json"), "w") as fh:
                json.dump({"case": case.to_json(), "n_jobs": dlg.n_jobs(), "export_fields": False, "field_drives": "",
                           **meta}, fh)
            rq.add_job(queue_path(self.project_root), "op", os.path.basename(out_dir), dir=out_dir,
                       max_gb=dlg.max_gb_value(), need_gb=round(0.7 * dlg.max_gb_value(), 1))
            self.statusBar().showMessage(f"Queued: {out_dir} (Extract > Run Queue...)")
            return
        run = PeecRunDialog(case, out_dir, n_jobs=dlg.n_jobs(), max_gb=dlg.max_gb_value(), parent=self,
                            extra_meta=meta)
        ok = run.exec() == QDialog.Accepted
        res = run.result or {}
        if not ok:
            if res.get("status") not in (None, "cancelled"):
                QMessageBox.critical(self, "Operating-point solve did not finish",
                                     f"{res.get('status')}: {res.get('message', '')}")
            return
        self._show_op_finished(out_dir)

    def _show_op_finished(self, out_dir: str):
        from .layout import op_results_dir
        op_dir = op_results_dir(out_dir)
        try:
            with open(os.path.join(op_dir, "op_report.txt")) as fh:
                text = fh.read()
        except OSError:
            text = "(no report written)"
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Information)
        box.setWindowTitle("Operating point finished")
        box.setText(f"Results in {op_dir}\n\n" + "\n".join(text.splitlines()[:9]))
        box.setDetailedText(text)
        font = box.font()
        font.setFamily("Consolas")
        box.setFont(font)
        self._last_op_dir = out_dir
        pv_btn = box.addButton("Open maps in ParaView", QMessageBox.ActionRole)
        an_btn = box.addButton("Open animation", QMessageBox.ActionRole)             if os.path.isfile(os.path.join(op_dir, "open_animation.py")) else None
        box.addButton(QMessageBox.Ok)
        box.exec()
        if box.clickedButton() is pv_btn:
            self._open_paraview(op_dir)
        elif an_btn is not None and box.clickedButton() is an_btn:
            self._open_paraview(op_dir, "open_animation.py")

    def _resume_extraction(self):
        """Go on with a PyPEEC run (operating point or R/L) that stopped before the end."""
        import json
        from . import layout
        from .peec_dialog import PeecRunDialog
        from .pypeec_gen import PeecCase
        from .pypeec_run import checkpoint_status
        start = os.path.join(self.project_root, layout.FOLDERS["losses"]) if self.project_root else ""
        folder = QFileDialog.getExistingDirectory(self, "Folder of the interrupted run", start)
        if not folder:
            return
        st = checkpoint_status(folder)
        if st is None:
            QMessageBox.information(self, "Nothing to resume",
                                    f"{folder} holds no checkpoint that belongs to its case.json: either the run "
                                    f"finished (the checkpoint is removed then), it was made before this version, "
                                    f"or the case was changed. Start it again from the Extract menu.")
            return
        kept, total, mesh = st
        try:
            with open(os.path.join(folder, "case.json")) as fh:
                meta = json.load(fh)
            case = PeecCase.from_json(meta["case"])
        except (OSError, ValueError, KeyError, TypeError) as exc:
            QMessageBox.critical(self, "Cannot read the run", str(exc))
            return
        try:
            import psutil
            gb = max(4.0, round(psutil.virtual_memory().available / 2 ** 30 * 0.9))
        except ImportError:
            gb = 12.0
        gb, ok = QInputDialog.getDouble(
            self, "Resume the run",
            f"{os.path.basename(folder)}: {kept} of {total} frequencies solved"
            + (", mesh kept" if mesh else "") + f".\nThe other {total - kept} will be solved.\n\n"
            "Stop above this memory (GB):", gb, 1, 512, 0)
        if not ok:
            return
        run = PeecRunDialog(case, folder, n_jobs=int(meta.get("n_jobs", 0)), max_gb=gb, parent=self, resume=True)
        ok = run.exec() == QDialog.Accepted
        res = run.result or {}
        if not ok:
            if res.get("status") not in (None, "cancelled"):
                QMessageBox.critical(self, "The run did not finish", f"{res.get('status')}: {res.get('message', '')}")
            return
        if case.mode == "op":
            self._show_op_finished(folder)
        else:
            QMessageBox.information(self, "Extraction finished",
                                    f"Results in {folder} (Zc.mat). Next: SPICE > Generate SPICE Subcircuit.")

    def _remake_op_animation(self):
        """Redo the operating-point maps with another number of animation frames, from the solution kept
        by the run (python -m app.pypeec_run <folder> --post-only --frames N): no solving."""
        from PySide6.QtWidgets import QApplication, QInputDialog, QProgressDialog
        from .layout import FOLDERS, op_results_dir
        folder = QFileDialog.getExistingDirectory(
            self, "Operating-point run folder (Losses\\<run>, holds solution.pkl.gz)",
            getattr(self, "_last_op_dir", "")
            or (os.path.join(self.project_root, FOLDERS["losses"]) if self.project_root else ""))
        if not folder:
            return
        if not os.path.isfile(os.path.join(folder, "solution.pkl.gz")):
            QMessageBox.warning(self, "No kept solution", f"{folder} has no solution.pkl.gz (it is written by an "
                                                         f"operating-point run).")
            return
        try:
            with open(os.path.join(folder, "case.json")) as fh:
                cur = int(json.load(fh).get("op_frames", 24))
        except (OSError, ValueError):
            cur = 24
        n, ok = QInputDialog.getInt(self, "Animation frames", "Frames over one period (each is one map of the "
                                    "board on disk):", max(cur, 1), 1, 500)
        if not ok:
            return
        proc = QProcess(self)
        proc.setProcessChannelMode(QProcess.MergedChannels)
        proc.setWorkingDirectory(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from .busy import BusyDialog
        wait = BusyDialog(f"Writing {n} frames ...", None, self, "Remaking the animation")
        wait.show()
        proc.start(sys.executable, ["-m", "app.pypeec_run", folder, "--post-only", "--frames", str(n)])
        wait.attach(proc.processId())
        while not proc.waitForFinished(100):
            QApplication.processEvents()
        wait.close()
        log = bytes(proc.readAll()).decode("utf-8", "replace")
        if proc.exitCode() != 0 or "post-processing redone" not in log:
            QMessageBox.critical(self, "Remake failed", log[-2000:] or "no output")
            return
        self._last_op_dir = folder
        msg = f"{n} frames written to {op_results_dir(folder)}.\n\nOpen the animation in ParaView?"
        if QMessageBox.question(self, "Animation ready", msg) == QMessageBox.Yes:
            self._open_paraview(op_results_dir(folder), "open_animation.py")

    def _make_op_report(self):
        """PDF report of an operating-point result folder: sections chosen in the dialog, written by
        python -m app.op_report_pdf (in a separate process, so the window stays responsive)."""
        from PySide6.QtWidgets import QApplication, QProgressDialog
        from .report_dialog import ReportDialog
        dlg = ReportDialog(self._default_op_run(), self)
        if dlg.exec() != QDialog.Accepted:
            return
        proc = QProcess(self)
        proc.setProcessChannelMode(QProcess.MergedChannels)
        proc.setWorkingDirectory(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from .busy import BusyDialog
        wait = BusyDialog("Writing the report ...", None, self, "Report")
        wait.show()
        proc.start(sys.executable, ["-m", "app.op_report_pdf"] + dlg.args())
        wait.attach(proc.processId())
        while not proc.waitForFinished(100):
            QApplication.processEvents()
        wait.close()
        log = bytes(proc.readAll()).decode("utf-8", "replace")
        path = next((ln.split("REPORT:", 1)[1].strip() for ln in log.splitlines() if ln.startswith("REPORT:")), None)
        if proc.exitCode() != 0 or not path:
            QMessageBox.critical(self, "Report failed", log[-2000:] or "no output")
            return
        self._last_op_dir = dlg.folder.text().strip()
        note = "" if path.lower().endswith(".pdf") else ("\n\nNo Edge or Chrome found to print it: this is the HTML; "
                                                         "open it in a browser and print to PDF.")
        if QMessageBox.question(self, "Report written", f"{path}{note}\n\nOpen it?") == QMessageBox.Yes:
            os.startfile(path)

    def _run_thermal(self):
        """Steady-state board temperature from the losses of an operating-point run: python -m app.thermal
        (mesh, Elmer HeatSolver, maps) in a separate process; its log is shown while it runs."""
        from PySide6.QtWidgets import QApplication, QProgressDialog
        from .thermal_dialog import ThermalDialog
        from . import layout
        dlg = ThermalDialog(self._default_op_run(), self.model.source_dir or "", self)
        if dlg.exec() != QDialog.Accepted:
            return
        cfg = dlg.config()
        if self.model.drill_span_overrides and os.path.normcase(os.path.abspath(cfg["fab_dir"] or ".")) == \
                os.path.normcase(os.path.abspath(self.model.source_dir or ".")):
            cfg["drill_spans"] = self.model.drill_span_overrides       # the blind/buried spans you set
        if not layout.find_project(cfg["op_dir"]):
            if QMessageBox.question(self, "Not in a project",
                                    "This operating-point run is not in a project folder, so the thermal case goes "
                                    "inside it (thermal_<case>), as before. Continue?") != QMessageBox.Yes:
                return
        out_dir, lay = layout.thermal_case_dir(cfg["op_dir"], cfg["name"])
        while os.path.exists(out_dir):                  # never overwrite an earlier case
            k = 2
            while os.path.exists(layout.thermal_case_dir(cfg["op_dir"], f"{cfg['name']}_{k}")[0]):
                k += 1
            name, ok = QInputDialog.getText(self, "Case exists", f"{out_dir} exists already (cases are never "
                                                                 f"overwritten).\nName of this case:",
                                            text=f"{cfg['name']}_{k}")
            if not ok or not name.strip():
                return
            cfg["name"] = layout.safe_name(name, "case")
            out_dir, lay = layout.thermal_case_dir(cfg["op_dir"], cfg["name"])
        os.makedirs(out_dir)
        cfg.update(out_dir=out_dir, layout=lay)
        cfg_path = os.path.join(out_dir, "config.json")
        with open(cfg_path, "w") as fh:
            json.dump(cfg, fh, indent=1)
        from .queue_dialog import ask_queue, queue_path
        try:
            later = ask_queue(self, "Board temperature", self.project_root)
        except KeyboardInterrupt:
            return
        if later:
            from . import run_queue as rq
            rq.add_job(queue_path(self.project_root), "thermal", os.path.basename(out_dir), config=cfg_path, need_gb=6)
            self.statusBar().showMessage(f"Queued: {out_dir} (Extract > Run Queue...)")
            return
        proc = QProcess(self)
        proc.setProcessChannelMode(QProcess.MergedChannels)
        proc.setWorkingDirectory(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from .busy import BusyDialog
        wait = BusyDialog("Building the thermal model ...", "Stop", self, "Board temperature")
        wait.show()
        log, pending = [], ""

        def take(chunk: str, final: bool = False):
            """Split the output into PROGRESS lines (-> the bar) and the log (-> the label and run.log)."""
            nonlocal pending
            pending += chunk
            lines = pending.split("\n")
            pending = "" if final else lines.pop()
            for ln in lines:
                ln = ln.rstrip("\r")
                if ln.startswith("PROGRESS "):
                    parts = ln.split(" ", 2)
                    try:
                        wait.set_progress(float(parts[1]), parts[2] if len(parts) > 2 else "")
                    except ValueError:
                        pass
                elif ln.strip():
                    log.append(ln + "\n")
                    wait.setLabelText(ln[:160])

        proc.start(sys.executable, ["-W", "ignore", "-m", "app.thermal", cfg_path])
        wait.attach(proc.processId())
        while not proc.waitForFinished(200):
            QApplication.processEvents()
            chunk = bytes(proc.readAll()).decode("utf-8", "replace")
            if chunk:
                wait.output_seen()
                take(chunk)
            if wait.wasCanceled():
                _kill_tree(proc)                         # ElmerSolver runs as a child: stop it too
                wait.close()
                self.statusBar().showMessage("Thermal run stopped")
                return
        take(bytes(proc.readAll()).decode("utf-8", "replace"), final=True)
        wait.close()
        text = "".join(log)
        with open(os.path.join(out_dir, "run.log"), "w", encoding="utf-8") as fh:
            fh.write(text)
        if proc.exitCode() != 0 or "THERMAL DONE" not in text:
            QMessageBox.critical(self, "Thermal run failed", text[-2500:] or "no output")
            return
        self._show_thermal_result(out_dir, fallback=text[-2000:])

    def _show_queue(self):
        if not self.project_root:
            QMessageBox.information(self, "Run queue", "The run queue belongs to a project: open or make one first "
                                                       "(File > Open Project...).")
            return
        from .queue_dialog import QueueDialog
        QueueDialog(self.project_root, self).exec()

    def _pick_thermal_case(self, title: str):
        """A thermal case folder: from the open project's Thermal folder, or chosen by hand."""
        from . import layout
        folder = self.project_root
        cases = layout.find_thermal_cases(folder) if folder else []
        if not cases:
            start = getattr(self, "_last_thermal_dir", "") or getattr(self, "_last_op_dir", "") or ""
            folder = QFileDialog.getExistingDirectory(
                self, f"{title} (a Thermal case, a project, or an operating-point run)", start)
            if not folder:
                return None
            cases = layout.find_thermal_cases(folder)
        if not cases:
            QMessageBox.warning(self, "No board-temperature result",
                                f"No thermal case with a thermal_report.txt in {folder}.\n"
                                f"Cases are written by Extract > Board Temperature from the Losses (Elmer).")
            return None
        if len(cases) == 1:
            return cases[0][1]
        labels = [c[0] for c in cases]
        pick, ok = QInputDialog.getItem(self, title, "Case:", labels, len(labels) - 1, False)
        return cases[labels.index(pick)][1] if ok else None

    def _run_electrothermal(self):
        """python -m app.electrothermal: the losses solved again with every copper voxel at the board
        temperature of a thermal case, then the thermal case again; repeated until it settles."""
        from PySide6.QtWidgets import QApplication
        case_dir = self._pick_thermal_case("Electro-thermal: start from")
        if not case_dir:
            return
        try:
            with open(os.path.join(case_dir, "thermal_settings.json")) as fh:
                op_dir = json.load(fh)["op_dir"]
            with open(os.path.join(op_dir, "result.json")) as fh:
                r0 = json.load(fh)
        except (OSError, ValueError, KeyError) as exc:
            QMessageBox.critical(self, "Cannot start", f"{case_dir}: {exc}")
            return
        mins = (float(r0.get("mesh_s", 0)) + float(r0.get("solve_s", 0)) + float(r0.get("post_s", 0))) / 60
        try:
            import psutil
            gb = max(4.0, round(psutil.virtual_memory().available / 2 ** 30 * 0.9))
        except ImportError:
            gb = 12.0
        steps, ok = QInputDialog.getInt(
            self, "Electro-thermal",
            f"Start: {os.path.basename(case_dir)}\n(losses {os.path.basename(op_dir)}: {mins:.0f} min, "
            f"{r0.get('peak_gb', 0):.1f} GB)\n\nEach step solves the losses again with the copper resistivity of every "
            f"voxel at this board temperature (parts with measured curves at their own temperature), then the board "
            f"temperature again with the same settings, in new folders ..._ET1, ..._ET2. It stops earlier when the "
            f"hottest point moves less than 1 K and the copper loss less than 1 %.\n\nOne step takes about "
            f"{mins:.0f} min + the thermal run. Number of steps:", 2, 1, 5)
        if not ok:
            return
        gb, ok = QInputDialog.getDouble(self, "Electro-thermal", "Stop a loss run above this memory (GB):", gb, 1, 512, 0)
        if not ok:
            return
        from .queue_dialog import ask_queue, queue_path
        try:
            later = ask_queue(self, "Electro-thermal", self.project_root)
        except KeyboardInterrupt:
            return
        if later:
            from . import run_queue as rq
            rq.add_job(queue_path(self.project_root), "electrothermal", os.path.basename(case_dir) + " (electro-thermal)",
                       thermal=case_dir, steps=steps, max_gb=gb, need_gb=round(0.7 * gb, 1))
            self.statusBar().showMessage("Queued: electro-thermal loop (Extract > Run Queue...)")
            return
        proc = QProcess(self)
        proc.setProcessChannelMode(QProcess.MergedChannels)
        proc.setWorkingDirectory(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from .busy import BusyDialog
        wait = BusyDialog("Electro-thermal loop ...", "Stop", self, "Electro-thermal")
        wait.show()
        log, pending = [], ""

        def take(chunk: str, final: bool = False):
            nonlocal pending
            pending += chunk
            lines = pending.split("\n")
            pending = "" if final else lines.pop()
            for ln in lines:
                ln = ln.rstrip("\r")
                if ln.startswith("PROGRESS "):
                    parts = ln.split(" ", 2)
                    try:
                        wait.set_progress(float(parts[1]), parts[2] if len(parts) > 2 else "")
                    except ValueError:
                        pass
                elif ln.startswith("ET : "):
                    log.append(ln[5:] + "\n")
                    wait.setLabelText(ln[5:160])

        proc.start(sys.executable, ["-W", "ignore", "-m", "app.electrothermal", case_dir, "--steps", str(steps),
                                    "--max-gb", f"{gb:g}"])
        wait.attach(proc.processId())
        while not proc.waitForFinished(200):
            QApplication.processEvents()
            chunk = bytes(proc.readAll()).decode("utf-8", "replace")
            if chunk:
                wait.output_seen()
                take(chunk)
            if wait.wasCanceled():
                _kill_tree(proc)
                wait.close()
                self.statusBar().showMessage("Electro-thermal loop stopped: start it again from the same case to go on")
                return
        take(bytes(proc.readAll()).decode("utf-8", "replace"), final=True)
        wait.close()
        text = "".join(log)
        box = QMessageBox(self)
        box.setWindowTitle("Electro-thermal")
        box.setIcon(QMessageBox.Information if proc.exitCode() == 0 else QMessageBox.Warning)
        box.setText("Electro-thermal steps (the losses at the board temperature of the step before)"
                    if proc.exitCode() == 0 else "The electro-thermal loop stopped")
        box.setInformativeText(f"<pre>{escape(text[-6000:] or 'no output')}</pre>")
        box.addButton(QMessageBox.Close)
        box.exec()

    def _open_thermal_result(self):
        """Show a thermal case: picked from the project's Thermal folder, or from a folder chosen by hand
        (a case, a project, or an operating-point run holding thermal_<case> folders from before projects)."""
        from . import layout
        folder = self.project_root
        cases = layout.find_thermal_cases(folder) if folder else []
        if not cases:
            start = getattr(self, "_last_thermal_dir", "") or getattr(self, "_last_op_dir", "") or ""
            folder = QFileDialog.getExistingDirectory(
                self, "Board-temperature result (a Thermal case, a project, or an operating-point run)", start)
            if not folder:
                return
            cases = layout.find_thermal_cases(folder)
        if not cases:
            QMessageBox.warning(self, "No board-temperature result",
                                f"No thermal case with a thermal_report.txt in {folder}.\n"
                                f"Cases are written by Extract > Board Temperature from the Losses (Elmer).")
            return
        if len(cases) == 1:
            case_dir = cases[0][1]
        else:
            labels = [c[0] for c in cases]
            pick, ok = QInputDialog.getItem(self, "Board temperature", "Case:", labels, len(labels) - 1, False)
            if not ok:
                return
            case_dir = cases[labels.index(pick)][1]
        self._show_thermal_result(case_dir)

    def _show_thermal_result(self, case_dir: str, fallback: str = ""):
        """The report of a thermal case, with buttons for the PNG maps and the prepared ParaView view."""
        from .layout import thermal_results_dir
        self._last_thermal_dir = os.path.dirname(case_dir)
        out_dir = thermal_results_dir(case_dir)
        rep = os.path.join(out_dir, "thermal_report.txt")
        body = open(rep, encoding="utf-8").read() if os.path.exists(rep) else fallback
        box = QMessageBox(self)
        box.setWindowTitle("Board temperature")
        box.setText(f"Results in {out_dir}")
        box.setDetailedText(body)
        parts = body.split("\n\n")
        box.setInformativeText(parts[1] if len(parts) > 1 else body[:600])
        open_btn = box.addButton("Open the temperature maps", QMessageBox.ActionRole)
        pv_btn = box.addButton("Open in ParaView", QMessageBox.ActionRole)
        box.addButton(QMessageBox.Close)
        box.exec()
        if box.clickedButton() is open_btn:
            for f in ("temperature_layers.png", "temperature_board.png"):
                if os.path.isfile(os.path.join(out_dir, f)):
                    os.startfile(os.path.join(out_dir, f))
        elif box.clickedButton() is pv_btn:
            if os.path.isfile(os.path.join(out_dir, "thermal_grid.vtr")):
                try:                                         # cases made before: bring the view up to date
                    from .thermal import refresh_paraview_script
                    refresh_paraview_script(out_dir)
                except Exception as exc:                     # noqa: BLE001 -- the old script still works
                    self.statusBar().showMessage(f"ParaView script not refreshed ({exc}); using the old one")
            if os.path.isfile(os.path.join(out_dir, "open_in_paraview.py")):
                self._open_paraview(out_dir)                 # prepared view (board, layers, isotherms)
            else:                                            # results made before the script existed
                self._open_paraview_file(os.path.join(out_dir, "thermal_grid.vtr"))

    def _on_layer_item_changed(self, item: QListWidgetItem):
        self.canvas.set_layer_visible(item.text(), item.checkState() == Qt.Checked)

    def _on_layer_selection_changed(self, current: QListWidgetItem, previous: QListWidgetItem):
        if current is not None:
            self.canvas.bring_layer_to_front(current.text())

    def _assign_net_to_selection(self):
        if self._selected_obj is None:
            QMessageBox.information(self, "No selection", "Click a pour/trace/pad/via on the canvas first.")
            return
        net_name = self.assign_net_combo.currentText().strip()
        if not net_name:
            return
        self._selected_obj.net_name = net_name
        self.model.auto_net_uids.discard(self._selected_obj.uid)
        self._refresh_all()
        self.statusBar().showMessage(f"Assigned net '{net_name}' to uid {self._selected_obj.uid}")

    _AUTO_NETS_WARNING = (
        "<b>Nets will be worked out from the copper geometry alone.</b><br><br>"
        "&bull; Copper that touches on a layer is one net. A plated hole joins the copper that reaches its "
        "wall on every layer; an inner-layer clearance around the hole keeps that layer apart, as on the board."
        "<br>&bull; Nothing in the Gerbers lets the program check the result: a short in the layout merges two "
        "nets into one, and a missing or wrong drill file splits or joins nets. All plated holes are taken as "
        "through holes (blind/buried vias and back-drilling are not known)."
        "<br>&bull; The names are AUTO_0001, AUTO_0002 ... (largest copper first), with no reference "
        "designators. Click the copper you want to analyse and use <i>Rename net...</i>; renames are kept in "
        "saved annotations."
        "<br>&bull; Before analysing, select the nets in the list and check on the canvas that the "
        "highlighted copper is what you expect (on every layer)."
        "<br><br>The IPC-356 netlist from the CAD tool is the reliable source (Altium: File &gt; Fabrication "
        "Outputs &gt; Test Point Report, format IPC-D-356A). Use this only when you cannot get it."
        "<br><br>Copper that already has a net (Gerber X2 or netlist) keeps it.")

    def _auto_nets_toggled(self, checked: bool):
        if checked:
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Warning)
            box.setWindowTitle("Nets from copper connectivity")
            box.setTextFormat(Qt.RichText)
            box.setText(self._AUTO_NETS_WARNING)
            ok = box.addButton("Derive nets", QMessageBox.AcceptRole)
            box.addButton(QMessageBox.Cancel)
            box.exec()
            if box.clickedButton() is not ok:
                self.auto_nets_cb.blockSignals(True)
                self.auto_nets_cb.setChecked(False)
                self.auto_nets_cb.blockSignals(False)
                return
            self._apply_auto_nets(report=True)
            self._refresh_all()
        else:
            auto_names = {o.net_name for o in self.model.features + self.model.vias
                          if o.uid in self.model.auto_net_uids}
            n = connectivity.clear_auto_nets(self.model)
            stale = [p.name for p in self.model.ports if p.net_name in auto_names]
            self._refresh_all()
            msg = f"Removed the connectivity nets from {n} copper objects"
            if stale:
                msg += f"; ports still naming them: {', '.join(stale)}"
            self.statusBar().showMessage(msg)

    def _apply_auto_nets(self, report: bool):
        if not self.model.features:
            self.statusBar().showMessage("Nets from connectivity will be derived when a board is imported.")
            return
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            st = connectivity.derive_nets(self.model)
        finally:
            QApplication.restoreOverrideCursor()
        msg = (f"Nets from connectivity: {st['new_nets']} new net(s); {st['features']} copper pieces and "
               f"{st['vias']} holes named ({st['seconds']:.1f} s)")
        self.statusBar().showMessage(msg)
        self.model.import_report = [r for r in self.model.import_report if r[0] != "(connectivity nets)"] + [
            ("(connectivity nets)", "info", "", msg)]
        if st["conflicts"]:
            def short(c, n=6):
                c = list(c)
                return " + ".join(c[:n]) + (f" ... and {len(c) - n} more" if len(c) > n else "")
            groups = sorted(st["conflicts"], key=len, reverse=True)
            lines = [f"{len(c)} nets: {short(c)}" for c in groups[:12]]
            if len(groups) > 12:
                lines.append(f"... and {len(groups) - 12} more group(s)")
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Warning)
            box.setWindowTitle("Copper joins named nets")
            box.setText(f"{len(groups)} group(s) of copper connect two or more nets that already had names "
                        f"(netlist or Gerber X2): a short in the data, or a hole/feature the netlist does not know. "
                        f"Their unnamed copper was left without a net.")
            box.setInformativeText("Largest groups:\n" + "\n".join(lines)
                                   + "\n\nShow Details lists every group with all its nets (selectable, to copy).")
            box.setDetailedText("\n\n".join(f"Group {i + 1} ({len(c)} nets):\n" + ", ".join(c)
                                             for i, c in enumerate(groups)))
            box.exec()
        elif report:
            QMessageBox.information(self, "Nets from connectivity",
                                    msg + ".\n\nClick the copper you want to analyse, check the highlighted net "
                                    "on every layer, and give it a name with Rename net...")

    def _rename_net(self):
        item = self.net_list.currentItem()
        old = item.text() if item is not None else ""
        if not old:
            QMessageBox.information(self, "No net selected", "Select a net in the list or click its copper first.")
            return
        if not connectivity.is_auto_net(self.model, old):
            QMessageBox.information(self, "Not a derived net",
                                    f"'{old}' comes from the netlist or the Gerber attributes; only nets derived "
                                    f"from copper connectivity are renamed here.")
            return
        new, ok = QInputDialog.getText(self, "Rename net", f"New name for {old}:", text=old)
        new = new.strip() if ok else ""
        if not new or new == old:
            return
        if new in self.model.net_names():
            QMessageBox.warning(self, "Name in use", f"There is already a net '{new}'.")
            return
        connectivity.rename_net(self.model, old, new)
        self._refresh_all()
        hits = self.net_list.findItems(new, Qt.MatchExactly)
        if hits:
            self.net_list.setCurrentItem(hits[0])
        self.statusBar().showMessage(f"Renamed net {old} -> {new}")

    def _refresh_ports_table(self):
        self.ports_table.setRowCount(0)
        for port in self.model.ports:
            row = self.ports_table.rowCount()
            self.ports_table.insertRow(row)
            self.ports_table.setItem(row, 0, QTableWidgetItem(port.name))
            self.ports_table.setItem(row, 1, QTableWidgetItem(port.net_name or ""))
            self.ports_table.setItem(row, 2, QTableWidgetItem(port.kind))
            loc = ", ".join(f"({x:.3f}, {y:.3f})" for x, y in port.points)
            self.ports_table.setItem(row, 3, QTableWidgetItem(loc))

    def _remove_selected_port(self):
        rows = sorted({idx.row() for idx in self.ports_table.selectedIndexes()}, reverse=True)
        for r in rows:
            if 0 <= r < len(self.model.ports):
                del self.model.ports[r]
        self._refresh_ports_table()

    # --------------------------------------------------------- canvas cb
    def _on_net_clicked(self, net_name):
        self.canvas.highlight_net(net_name)
        if net_name:
            items = self.net_list.findItems(net_name, Qt.MatchExactly)
            if items:
                self.net_list.setCurrentItem(items[0])

    def _on_net_list_selected(self, net_name):
        self.canvas.highlight_net(net_name or None)

    def _on_feature_clicked(self, obj):
        self._selected_obj = obj
        lines = [f"uid: {obj.uid}", f"net: {getattr(obj, 'net_name', None)}"]
        if hasattr(obj, "layer"):
            lines.append(f"layer: {obj.layer}")
            lines.append(f"kind: {obj.kind}")
            lines.append(f"geom: {obj.geom}")
            if obj.ref_des:
                lines.append(f"ref_des: {obj.ref_des}")
        else:
            lines.append(f"via at ({obj.x:.4f}, {obj.y:.4f}) mm, drill {obj.drill_dia:.4f} mm, plated={obj.is_plated}")
            from .canvas import span_label
            lines.append(f"joins: {span_label(obj) or 'every copper layer (through hole)'}")
        self.info_text.setPlainText("\n".join(lines))

    def _on_point_port_requested(self, x, y, obj):
        net_name = getattr(obj, "net_name", None) if obj is not None else None
        layer = getattr(obj, "layer", None) if obj is not None else None
        default_name = f"PORT_{len(self.model.ports) + 1}"
        name, ok = QInputDialog.getText(self, "Name this port", "Port name:", text=default_name)
        if not ok or not name:
            return
        self.model.ports.append(Port(name=name, net_name=net_name, kind="point", points=[(x, y)], layer=layer))
        self._refresh_ports_table()
        self.statusBar().showMessage(f"Added point port '{name}' on net {net_name}")

    def _on_edge_port_requested(self, x1, y1, x2, y2):
        default_name = f"PORT_{len(self.model.ports) + 1}"
        name, ok = QInputDialog.getText(self, "Name this edge port", "Port name:", text=default_name)
        if not ok or not name:
            return
        # Resolved from the click points (not required by fasthenry_gen's own
        # geometry-based port resolution, but needed to later match this port
        # to a net name in spice_gen -- FastHenry's Zc.mat rows and Elmer's
        # cmatrix.txt are both correlated to edge/point ports by net name).
        net_a = self.model.net_at_point(x1, y1)
        net_b = self.model.net_at_point(x2, y2)
        net_name = net_a or net_b
        self.model.ports.append(Port(name=name, net_name=net_name, kind="edge", points=[(x1, y1), (x2, y2)]))
        self._refresh_ports_table()
        if net_a and net_b and net_a != net_b:
            self.statusBar().showMessage(
                f"Added edge port '{name}' -- WARNING: endpoints resolved to different nets "
                f"({net_a} vs {net_b}); using {net_name}")
        else:
            self.statusBar().showMessage(f"Added edge port '{name}' on net {net_name}")
