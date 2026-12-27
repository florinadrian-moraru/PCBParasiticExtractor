"""Edit > Place Parts and Terminals from the Layout: components and current terminals from the IPC-356 netlist
and the KiCad board (app.layout_parts), in place of clicking every pad."""
from __future__ import annotations

import os
import re

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QHBoxLayout,
                               QHeaderView, QLabel, QLineEdit, QPushButton, QSplitter, QTableWidget,
                               QTableWidgetItem, QVBoxLayout, QWidget)

from . import layout_parts as lp
from .components import describe
from .model import Component, DriveTerminal
from .msgbox import MessageBox as QMessageBox

ACTIONS = [("component", "Component"), ("terminals", "Current terminals"), ("skip", "Off")]


class PlacePartsDialog(QDialog):
    def __init__(self, model, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Place parts and current terminals from the layout")
        self.resize(1180, 820)
        self._model = model
        self._parts = []
        self._groups = {}                 # (prefix, value, footprint) -> model dict
        self._terms = []                  # [TerminalPlan]
        self._n_cu = sum(1 for L in model.stackup if L.kind == "copper")
        lay = QVBoxLayout(self)
        lay.addWidget(QLabel(
            "The parts come from the board's IPC-356 netlist (where every pad is and whose it is). A KiCad board "
            "(.kicad_pcb) adds the values, footprints and pin names. Capacitors and resistors on the power path "
            "become components; inductors, transistors and power connectors get a current terminal per net (the "
            "pins on one net together, the gate left out). Change anything below, then <b>Place</b>.",
            wordWrap=True))
        row = QHBoxLayout()
        row.addWidget(QLabel("IPC-356 netlist:"))
        self.ipc = QLineEdit(model.netlist_path or "")
        self.ipc.setReadOnly(True)
        row.addWidget(self.ipc, 2)
        row.addWidget(QLabel("KiCad board:"))
        self.kpcb = QLineEdit(lp.find_kicad_pcb(os.path.dirname(model.netlist_path or ""), model.source_dir or ""))
        self.kpcb.setPlaceholderText("optional: values and pin names")
        row.addWidget(self.kpcb, 2)
        b = QPushButton("Browse...")
        b.clicked.connect(self._browse)
        row.addWidget(b)
        rd = QPushButton("Read")
        rd.clicked.connect(self._read)
        row.addWidget(rd)
        lay.addLayout(row)
        frow = QHBoxLayout()
        frow.addWidget(QLabel("Focus on the parts:"))
        self.focus = QLineEdit()
        self.focus.setPlaceholderText("e.g. Q1, Q2, L1 (one stage of a large board); empty: the whole board's power path")
        self.focus.setToolTip(
            "Only the copper of the nets with a placed part or terminal is meshed, so on a large board place one "
            "stage only. Name that stage's parts here (its switches and inductor; add the input connector or "
            "an output part to take their nets in): they get their terminals, the capacitors and resistors between "
            "their nets become components, other connectors and inductors only when all their pins are on those "
            "nets. Everything else is proposed Off.")
        self.focus.returnPressed.connect(self._propose)
        frow.addWidget(self.focus, 1)
        pb = QPushButton("Propose")
        pb.setToolTip("Propose the placement again (for the parts named, or the whole board); your changes to the "
                      "Place as column are replaced.")
        pb.clicked.connect(self._propose)
        frow.addWidget(pb)
        lay.addLayout(frow)

        split = QSplitter(Qt.Vertical)
        self.parts = QTableWidget(0, 6)
        self.parts.setHorizontalHeaderLabels(["Place as", "Part", "Value", "Footprint", "Side", "Pins (net)"])
        self._fit_columns(self.parts, 5)
        split.addWidget(self._boxed("<b>Parts</b>", self.parts))
        self.groups = QTableWidget(0, 5)
        self.groups.setHorizontalHeaderLabels(["Value", "Footprint", "Parts", "Model", ""])
        self._fit_columns(self.groups, 2)
        split.addWidget(self._boxed("<b>Component models</b>, one per value and footprint (from the value: "
                                    "capacitors get the default ESR 5 mOhm and ESL 0.5 nH; <i>Set...</i> gives "
                                    "them measured curves or a SPICE model)", self.groups))
        self.terms = QTableWidget(0, 6)
        self.terms.setHorizontalHeaderLabels(["Use", "Terminal name", "Part", "Net", "Pins", "0 V reference"])
        self._fit_columns(self.terms, 4)
        split.addWidget(self._boxed("<b>Current terminals</b> (rename them freely; one 0 V reference per network, "
                                    "e.g. the connector's pins, see 6.5d of the guide)", self.terms))
        split.setSizes([380, 200, 300])
        lay.addWidget(split, 1)
        self.replace = QCheckBox("Replace the components and terminals placed before (otherwise only the ones not "
                                 "placed yet, by name, are added)")
        lay.addWidget(self.replace)
        self.info = QLabel("")
        self.info.setWordWrap(True)
        lay.addWidget(self.info)
        bb = QDialogButtonBox(QDialogButtonBox.Cancel)
        self.place_btn = bb.addButton("Place", QDialogButtonBox.AcceptRole)
        bb.accepted.connect(self._place)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        self.placed = (0, 0)
        if self.ipc.text() and os.path.isfile(self.ipc.text()):
            self._read()
        else:
            self.place_btn.setEnabled(False)
            self.info.setText("Load the board's IPC-356 netlist first (File > Import / Reload IPC-356 Netlist): "
                              "the parts and their pads come from it.")

    @staticmethod
    def _fit_columns(table, stretch):
        h = table.horizontalHeader()
        for c in range(table.columnCount()):
            h.setSectionResizeMode(c, QHeaderView.Stretch if c == stretch else QHeaderView.Interactive)
        table.setProperty("stretch", stretch)

    @staticmethod
    def _widen(table):
        """Columns as wide as their texts, with room for the style's cell padding (the Windows 11 style draws
        more than Qt's size hint allows for, and elides)."""
        table.resizeColumnsToContents()
        for c in range(table.columnCount()):
            if c != table.property("stretch"):
                table.setColumnWidth(c, table.columnWidth(c) + 18)

    @staticmethod
    def _boxed(title, w):
        box = QWidget()
        v = QVBoxLayout(box)
        v.setContentsMargins(0, 4, 0, 0)
        v.addWidget(QLabel(title, wordWrap=True))
        v.addWidget(w, 1)
        return box

    def _browse(self):
        p, _ = QFileDialog.getOpenFileName(self, "KiCad board", os.path.dirname(self.kpcb.text() or self.ipc.text()),
                                           "KiCad board (*.kicad_pcb)")
        if p:
            self.kpcb.setText(os.path.normpath(p))
            self._read()

    # ------------------------------------------------------------------ reading and the proposal
    def _read(self):
        try:
            self._parts = lp.read_parts(self.ipc.text(), self.kpcb.text().strip())
            lp.assign_nets(self._model, self._parts)
        except Exception as exc:                                      # noqa: BLE001 - shown, nothing placed
            QMessageBox.critical(self, "Cannot read the parts", f"{type(exc).__name__}: {exc}")
            return
        focus = lp.parse_focus(self.focus.text(), self._parts)
        prop = lp.propose(self._parts, focus or None)
        self.parts.setRowCount(len(self._parts))
        for r, p in enumerate(self._parts):
            cb = QComboBox()
            for key, text in ACTIONS:
                cb.addItem(text, key)
            cb.setCurrentIndex([k for k, _t in ACTIONS].index(prop[p.ref]))
            cb.currentIndexChanged.connect(self._refill)
            self.parts.setCellWidget(r, 0, cb)
            pins = ", ".join(f"{q.name if q.name == q.number else q.name + '(' + q.number + ')'} "
                             f"{q.net or 'no net'}" for q in p.pins)
            for c, t in enumerate((p.ref, p.value, p.footprint.split(":")[-1], lp.side_of(p, self._n_cu), pins), 1):
                it = QTableWidgetItem(t)
                it.setFlags(it.flags() & ~Qt.ItemIsEditable)
                self.parts.setItem(r, c, it)
        self._groups = {}
        self._refill()
        self._widen(self.parts)
        n_val = sum(1 for p in self._parts if p.value)
        self.info.setText(f"{len(self._parts)} parts" + (f", {n_val} with a value from {os.path.basename(self.kpcb.text())}"
                                                         if n_val else ", no values (no KiCad board): set the "
                                                                       "component models below") + ".")
        self.place_btn.setEnabled(True)

    def _propose(self):
        if not self._parts:
            return
        names = [t for t in re.split(r"[\s,;]+", self.focus.text()) if t]
        bad = lp.unknown_refs(self._parts, names)
        if bad:
            QMessageBox.warning(self, "Not on the board", "No part named " + ", ".join(bad) + " in the netlist.")
            return
        prop = lp.propose(self._parts, set(lp.parse_focus(self.focus.text(), self._parts)) or None)
        for r, p in enumerate(self._parts):
            cb = self.parts.cellWidget(r, 0)
            cb.blockSignals(True)
            cb.setCurrentIndex([k for k, _t in ACTIONS].index(prop[p.ref]))
            cb.blockSignals(False)
        self._refill()
        n_c = sum(1 for a in prop.values() if a == "component")
        n_t = sum(1 for a in prop.values() if a == "terminals")
        self.info.setText((f"Focus on {', '.join(sorted(lp.parse_focus(self.focus.text(), self._parts)))}: "
                           if names else "Whole board: ") + f"{n_c} components and {n_t} parts with terminals "
                          f"proposed, {len(self._parts) - n_c - n_t} off.")

    def _action(self, r) -> str:
        return self.parts.cellWidget(r, 0).currentData()

    @staticmethod
    def _gkey(p):
        return (p.prefix[:1], p.value, p.footprint.split(":")[-1])

    def _refill(self, *_):
        if self._terms and self.terms.rowCount() == len(self._terms):
            self._read_terms()                                   # keep the names and ticks typed so far
        comps = [p for r, p in enumerate(self._parts) if self._action(r) == "component"]
        keys = []
        for p in comps:
            k = self._gkey(p)
            if k not in keys:
                keys.append(k)
            if k not in self._groups:
                m = lp.default_model(p)
                if m.get("C"):
                    m.update(R=5e-3, L=0.5e-9)
                self._groups[k] = m
        self._keys = keys
        self.groups.setRowCount(len(keys))
        for r, k in enumerate(keys):
            refs = [p.ref for p in comps if self._gkey(p) == k]
            for c, t in enumerate((k[1] or "(no value)", k[2], f"{len(refs)}: {', '.join(refs)}",
                                   describe(self._groups[k]) if lp.model_ok(self._groups[k]) else "not set")):
                it = QTableWidgetItem(t)
                it.setFlags(it.flags() & ~Qt.ItemIsEditable)
                self.groups.setItem(r, c, it)
            b = QPushButton("Set...")
            b.clicked.connect(lambda _=False, kk=k: self._set_model(kk))
            self.groups.setCellWidget(r, 4, b)
        self._widen(self.groups)
        old = {(t.ref, t.net): t for t in self._terms}
        self._terms = []
        for r, p in enumerate(self._parts):
            if self._action(r) == "terminals":
                for t in lp.terminals_of(p):
                    o = old.get((t.ref, t.net))
                    if o:
                        t.name, t.use, t.reference = o.name, o.use, o.reference
                    self._terms.append(t)
        self.terms.blockSignals(True)
        self.terms.setRowCount(len(self._terms))
        for r, t in enumerate(self._terms):
            use = QTableWidgetItem()
            use.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled)
            use.setCheckState(Qt.Checked if t.use else Qt.Unchecked)
            self.terms.setItem(r, 0, use)
            self.terms.setItem(r, 1, QTableWidgetItem(t.name))
            for c, txt in ((2, t.ref), (3, t.net),
                           (4, ", ".join(q.name if q.name == q.number else f"{q.name}({q.number})" for q in t.pins)
                            + (" through-hole" if t.through else ""))):
                it = QTableWidgetItem(txt)
                it.setFlags(it.flags() & ~Qt.ItemIsEditable)
                self.terms.setItem(r, c, it)
            ref = QTableWidgetItem()
            ref.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled)
            ref.setCheckState(Qt.Checked if t.reference else Qt.Unchecked)
            self.terms.setItem(r, 5, ref)
        self.terms.blockSignals(False)
        self._widen(self.terms)

    def _set_model(self, key):
        from .op_dialog import ComponentDialog
        refs = [p.ref for r, p in enumerate(self._parts) if self._action(r) == "component" and self._gkey(p) == key]
        dlg = ComponentDialog(refs[0] if refs else "", "top", ["top"], self._groups[key], self)
        dlg.setWindowTitle(f"Model for {key[1] or 'the parts'} {key[2]} ({len(refs)} parts)")
        dlg.name.setEnabled(False)
        dlg.side.setEnabled(False)
        if dlg.exec() == QDialog.Accepted:
            self._groups[key] = dlg.model()
            self._refill()

    def _read_terms(self):
        for r, t in enumerate(self._terms):
            t.use = self.terms.item(r, 0).checkState() == Qt.Checked
            t.name = self.terms.item(r, 1).text().strip() or t.name
            t.reference = self.terms.item(r, 5).checkState() == Qt.Checked

    # ------------------------------------------------------------------ placing
    def _place(self):
        self._read_terms()
        comps = [p for r, p in enumerate(self._parts) if self._action(r) == "component"]
        bad = sorted({self._gkey(p)[1] or "(no value)" for p in comps if not lp.model_ok(self._groups[self._gkey(p)])})
        if bad:
            QMessageBox.warning(self, "Models missing", "Set the model of: " + ", ".join(bad) + " (Set... in the "
                                "component models), or place those parts Off.")
            return
        terms = [t for t in self._terms if t.use]
        names = [t.name for t in terms] + [p.ref for p in comps]
        dup = sorted({n for n in names if names.count(n) > 1})
        if dup:
            QMessageBox.warning(self, "Names used twice", "Give these a name of their own: " + ", ".join(dup))
            return
        m = self._model
        if self.replace.isChecked():
            m.components, m.drive_terminals = [], []
        have_c = {c.name for c in m.components}
        have_t = {d.name for d in m.drive_terminals}
        n_c = n_t = 0
        for p in comps:
            if p.ref in have_c:
                continue
            m.components.append(Component(p.ref, [(p.pins[0].x, p.pins[0].y), (p.pins[1].x, p.pins[1].y)],
                                          lp.side_of(p, self._n_cu), dict(self._groups[self._gkey(p)])))
            n_c += 1
        for t in terms:
            if t.name in have_t:
                continue
            m.drive_terminals.append(DriveTerminal(t.name, [(q.x, q.y) for q in t.pins], t.reference,
                                                   through=t.through, pad_layers=[q.layer for q in t.pins]))
            n_t += 1
        self.placed = (n_c, n_t)
        self.accept()
