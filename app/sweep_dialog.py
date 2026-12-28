"""Parameter sweep (app.sweep): which parameter, which values; the runs are reviewed (grid, time, memory) and
then queued."""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout,
                               QHeaderView, QLabel, QLineEdit, QListWidget, QListWidgetItem, QPushButton,
                               QTableWidget, QTableWidgetItem, QVBoxLayout)

from . import sweep


class SweepDialog(QDialog):
    """build(variant) -> PeecCase with the settings of the operating-point or board-model dialog."""

    def __init__(self, model, build, what: str, base_name: str, temp_c: float, max_gb: float, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"Parameter sweep: {what}")
        self.resize(900, 720)
        self._model, self._build, self._temp, self._max_gb = model, build, temp_c, max_gb
        self._variants, self._cases = [], []
        lay = QVBoxLayout(self)
        intro = QLabel(
            f"Runs the {what.lower()} once per value of one parameter, with the settings you chose (grid, "
            "harmonics, frequencies), on a copy of the board with that parameter changed; the board itself is not "
            "changed. The runs go to the project's run queue, one after the other. When the queue has run them, "
            "the sweep's summary (Sweeps\\<name>: every run side by side) is written.")
        intro.setWordWrap(True)
        lay.addWidget(intro)
        form = QFormLayout()
        self.param = QComboBox()
        for k, lab in sweep.PARAMS.items():
            self.param.addItem(lab, k)
        form.addRow("Parameter:", self.param)
        self.target = QComboBox()
        self.lb_target = QLabel("Layers:")
        form.addRow(self.lb_target, self.target)
        self.values = QLineEdit()
        self.lb_values = QLabel("Values:")
        form.addRow(self.lb_values, self.values)
        self.parts = QListWidget()
        self.parts.setMaximumHeight(150)
        for c in model.components:
            it = QListWidgetItem(c.name)
            it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
            it.setCheckState(Qt.Unchecked)
            self.parts.addItem(it)
        self.lb_parts = QLabel("Parts:")
        form.addRow(self.lb_parts, self.parts)
        self.together = QCheckBox("All checked parts left out together (one run), not one at a time")
        form.addRow("", self.together)
        self.base = QCheckBox("Also run the board as drawn (the reference the others are compared with)")
        self.base.setChecked(True)
        form.addRow("", self.base)
        self.name = QLineEdit()
        self._base_name = base_name
        form.addRow("Sweep name:", self.name)
        lay.addLayout(form)
        self.hint = QLabel()
        self.hint.setWordWrap(True)
        lay.addWidget(self.hint)
        self.b_review = QPushButton("Review the runs")
        self.b_review.clicked.connect(self._review)
        lay.addWidget(self.b_review)
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["Run", "Change", "Grid cells", "Rough time", "Memory"])
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        lay.addWidget(self.table, 1)
        self.total = QLabel()
        self.total.setWordWrap(True)
        lay.addWidget(self.total)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self._ok = bb.button(QDialogButtonBox.Ok)
        self._ok.setText("Queue the runs")
        self._ok.setEnabled(False)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        self.param.currentIndexChanged.connect(self._param_changed)
        for w in (self.target.currentIndexChanged, self.values.textChanged, self.parts.itemChanged,
                  self.together.toggled, self.base.toggled):
            w.connect(self._stale)
        self._param_changed()

    def _param_changed(self):
        p = self.param.currentData()
        self.target.blockSignals(True)
        self.target.clear()
        tg = (sweep.copper_targets(self._model) if p == "copper" else
              sweep.dielectric_targets(self._model) if p == "dielectric" else [])
        for k, lab, idx in tg:
            now = ", ".join(sorted({f"{self._model.stackup[i].thickness_mm * (1000 if p == 'copper' else 1):g}"
                                    for i in idx}))
            self.target.addItem(f"{lab} (now {now} {'um' if p == 'copper' else 'mm'})", k)
        self.target.blockSignals(False)
        for w in (self.target, self.lb_target):
            w.setVisible(p in ("copper", "dielectric"))
        for w in (self.values, self.lb_values):
            w.setVisible(p != "remove")
        for w in (self.parts, self.lb_parts, self.together):
            w.setVisible(p == "remove")
        self.values.setPlaceholderText({"copper": "e.g. 35, 70, 105 (um; 1 oz = 35 um)",
                                        "dielectric": "e.g. 0.2, 0.8, 1.5 (mm)",
                                        "temp": f"e.g. 25, 60, 100 (degC; the dialog has {self._temp:g})"}.get(p, ""))
        self.lb_values.setText({"copper": "Thickness (um):", "dielectric": "Thickness (mm):",
                                "temp": "Temperature (degC):"}.get(p, "Values:"))
        self.name.setText(f"{self._base_name}_{p}")
        self._stale()

    def _stale(self, *_):
        self._variants, self._cases = [], []
        self._ok.setEnabled(False)
        self.table.setRowCount(0)
        self.total.setText("")
        p = self.param.currentData()
        note = sweep.same_layers_note(self._model, p, self.target.currentData() or "")
        hint = {"copper": "The copper thickness of the chosen layers (the copper shapes stay as drawn).",
                "dielectric": "The thickness of the chosen dielectric layers: the copper-to-copper spacing, which "
                              "sets the loop inductance between layers.",
                "remove": "Leaves parts out of the board (e.g. one capacitor of a bank) to see how the others "
                          "share the current, or how much the loop changes.",
                "temp": "The copper temperature (its resistivity), all else the same."}.get(p, "")
        self.hint.setText(hint + (" " + note if note else ""))

    def _review(self):
        from PySide6.QtWidgets import QApplication
        from .pypeec_gen import PeecBuildError, estimate_cost, pick_n_jobs
        p = self.param.currentData()
        try:
            vals = sweep.parse_values(self.values.text()) if p != "remove" else []
            parts = [self.parts.item(i).text() for i in range(self.parts.count())
                     if self.parts.item(i).checkState() == Qt.Checked]
            vs = sweep.make_variants(self._model, p, self.target.currentData() or "", vals, parts,
                                     self.together.isChecked(), self.base.isChecked(), self._temp)
            if len(vs) < 2 and not (len(vs) == 1 and not vs[0].base):
                raise sweep.SweepError("A sweep needs at least one changed run.")
        except sweep.SweepError as exc:
            self.total.setText(f"<span style='color:#b00020'>{exc}</span>")
            return
        QApplication.setOverrideCursor(Qt.WaitCursor)
        cases, rows, t_all, gb_max = [], [], 0.0, 0.0
        try:
            for v in vs:
                try:
                    case = self._build(v)
                except PeecBuildError as exc:
                    raise sweep.SweepError(f"{v.label}: {exc}")
                nj = pick_n_jobs(case, self._max_gb)
                t_s, gb = estimate_cost(case, nj)
                t_s *= 2 if case.components else 1             # the components need more solver passes
                t_all += t_s
                gb_max = max(gb_max, gb)
                cases.append(case)
                rows.append((v.tag, v.label, f"{case.grid['cells'] / 1e6:.2f} M", f"{t_s / 60:.0f} min",
                             f"{gb:.1f} GB"))
        except sweep.SweepError as exc:
            self.total.setText(f"<span style='color:#b00020'>{exc}</span>")
            return
        finally:
            QApplication.restoreOverrideCursor()
        self.table.setRowCount(len(rows))
        for r, row in enumerate(rows):
            for c, val in enumerate(row):
                self.table.setItem(r, c, QTableWidgetItem(val))
        self.table.resizeColumnsToContents()
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self._variants, self._cases = vs, cases
        self.total.setText(f"{len(vs)} run(s), roughly {t_all / 3600:.1f} h one after the other (the estimate is "
                           f"rough), at most {gb_max:.1f} GB each. Every run gets its own folder; nothing existing "
                           "is overwritten.")
        self._ok.setEnabled(bool(self.name.text().strip()))

    def result_runs(self) -> list:
        """[(Variant, PeecCase)] of the last review."""
        return list(zip(self._variants, self._cases))

    def info(self) -> dict:
        p = self.param.currentData()
        lab = self.target.currentText().split(" (now")[0] if p in ("copper", "dielectric") else ""
        return {"name": self.name.text().strip(), "param": p, "target": self.target.currentData() or "",
                "target_label": lab}
