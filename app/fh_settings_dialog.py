"""Dialog to review / override the FastHenry mesh settings before a deck is written.

Every field starts at the value `suggest_settings` recommends for this board; the user can
change any of them. A field the user has edited keeps its value when the frequency range
changes (the others follow the new suggestion), and a live review shows what the current
choice costs and where it under-resolves skin depth or the contacts.
"""
from __future__ import annotations

from PySide6.QtWidgets import (
    QCheckBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFormLayout, QGroupBox, QHBoxLayout,
    QLabel, QPlainTextEdit, QPushButton, QSpinBox, QVBoxLayout, QWidget,
)

from .fasthenry_gen import (
    DEFAULT_FMAX, DEFAULT_FMIN, DEFAULT_NDEC, DeckBuildError, FastHenrySettings, PLANE_BUDGET_UNITS,
    review_settings, suggest_settings,
)
from .model import BoardModel

_MHZ = 1e6


class FastHenrySettingsDialog(QDialog):
    def __init__(self, model: BoardModel, parent=None):
        super().__init__(parent)
        self.setWindowTitle("FastHenry mesh settings")
        self.resize(720, 760)
        self._model = model
        self._loading = True
        self._user_set: set[str] = set()
        self._sugg = suggest_settings(model)              # raises DeckBuildError to the caller
        self._widgets: dict[str, QWidget] = {}
        self._sugg_labels: dict[str, QLabel] = {}

        root = QVBoxLayout(self)
        intro = QLabel(
            "Values start at the recommendation for this board. Change any of them: an edited value is kept; "
            "'Reset' returns one to the suggestion. The review at the bottom updates as you type.")
        intro.setWordWrap(True)
        root.addWidget(intro)

        # ---- frequency
        box, form = self._group("Frequency sweep")
        self._add(form, "fmin", "Lowest frequency (MHz)", self._dspin(0.0001, 10000, 4, 0.01), self._sugg.fmin / _MHZ,
                  "Lower end of the sweep. The SPICE fit takes R0 from here.")
        self._add(form, "fmax", "Highest frequency (MHz)", self._dspin(0.001, 100000, 3, 10), self._sugg.fmax / _MHZ,
                  "Sets the skin depth the filament suggestions are sized for (CISPR 25 goes to 108 MHz).")
        self._add(form, "ndec", "Points per decade", self._dspin(0.25, 20, 2, 0.5), self._sugg.ndec,
                  "Solve time is proportional to the number of frequency points.")
        root.addWidget(box)

        # ---- traces
        box, form = self._group("Routed traces (FastHenry E segments)")
        self._add(form, "seg_nhinc", "Filaments across thickness (nhinc)", self._ispin(1, 30), self._sugg.seg_nhinc,
                  "Number of filaments in the thickness direction.")
        self._add(form, "seg_nwinc", "Filaments across width (nwinc)", self._ispin(1, 40), self._sugg.seg_nwinc,
                  "Number of filaments in the width direction (applies to every trace; the widest sets the suggestion).")
        self._add(form, "seg_rh", "Thickness filament ratio (rh)", self._dspin(1.0, 8.0, 2, 0.1), self._sugg.seg_rh,
                  "Ratio of adjacent filament heights; 2 = FastHenry default (smallest filaments at the surface).")
        self._add(form, "seg_rw", "Width filament ratio (rw)", self._dspin(1.0, 8.0, 2, 0.1), self._sugg.seg_rw,
                  "Ratio of adjacent filament widths.")
        root.addWidget(box)

        # ---- planes
        box, form = self._group("Copper pours / planes (FastHenry G planes)")
        self._add(form, "plane_nhinc", "Filaments across thickness (nhinc)", self._ispin(1, 30), self._sugg.plane_nhinc,
                  "Skin effect in planes. 1 = uniform current across the thickness (no skin effect).")
        self._add(form, "plane_rh", "Thickness filament ratio (rh)", self._dspin(1.0, 8.0, 2, 0.1), self._sugg.plane_rh,
                  "Ratio of adjacent filament heights in the plane.")
        self._add(form, "plane_cell_mm", "Mesh cell (mm)", self._dspin(0.02, 50, 3, 0.05), self._sugg.plane_cell_mm,
                  "Plane node spacing. Aim for >= 3 nodes across the smallest port pad; cost grows roughly with the "
                  "square of the cell count.")
        self._patch = QCheckBox("Contact patches: tie every plane node under a via/port pad together (recommended)")
        self._patch.setChecked(self._sugg.contact_patches)
        self._patch.toggled.connect(self._changed_patch)
        form.addRow(self._patch)
        self._poly = QCheckBox("Follow the true pour shape: notches, cut-outs and holes (off = bounding box)")
        self._poly.setChecked(self._sugg.polygon_planes)
        self._poly.toggled.connect(self._changed_patch)
        form.addRow(self._poly)
        self._trim = QCheckBox("Start traces at the pad edge, the pad being one node (off = from the pad centre)")
        self._trim.setChecked(self._sugg.trim_at_pads)
        self._trim.toggled.connect(self._changed_patch)
        form.addRow(self._trim)
        root.addWidget(box)

        # ---- vias
        box, form = self._group("Vias (plated holes)")
        self._via = QCheckBox("Model each via as a plated barrel with its own R and L (off = ideal short between layers)")
        self._via.setChecked(self._sugg.model_vias)
        self._via.toggled.connect(self._changed_patch)
        form.addRow(self._via)
        self._add(form, "via_plating_um", "Barrel plating thickness (um)", self._dspin(5, 100, 1, 1), self._sugg.via_plating_um,
                  "Copper on the wall of the drilled hole. Not in the fab files: ask your fab house (typically 20-25 um). "
                  "Barrel resistance is inversely proportional to it.")
        self._add(form, "via_nhinc", "Filaments across the plating (nhinc)", self._ispin(1, 10), self._sugg.via_nhinc,
                  "Skin effect inside the barrel wall. 1 is enough below a few MHz; 5 for 25 um at 100 MHz.")
        root.addWidget(box)

        # ---- review
        self._info = QPlainTextEdit()
        self._info.setReadOnly(True)
        self._info.setMinimumHeight(190)
        root.addWidget(self._info, 1)

        row = QHBoxLayout()
        reset_all = QPushButton("Reset all to suggested")
        reset_all.clicked.connect(self._reset_all)
        row.addWidget(reset_all)
        row.addStretch(1)
        root.addLayout(row)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("Generate deck")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

        self._loading = False
        self._update_suggestion_labels()
        self._refresh_info()

    # ------------------------------------------------------------------ building blocks
    def _group(self, title):
        box = QGroupBox(title)
        form = QFormLayout(box)
        return box, form

    @staticmethod
    def _ispin(lo, hi):
        w = QSpinBox()
        w.setRange(lo, hi)
        return w

    @staticmethod
    def _dspin(lo, hi, decimals, step):
        w = QDoubleSpinBox()
        w.setRange(lo, hi)
        w.setDecimals(decimals)
        w.setSingleStep(step)
        return w

    def _add(self, form: QFormLayout, key: str, label: str, widget, value, tip: str):
        widget.setValue(value)
        widget.setToolTip(tip)
        widget.valueChanged.connect(lambda _v, k=key: self._changed(k))
        sugg = QLabel()
        reset = QPushButton("Reset")
        reset.setToolTip("Return this value to the suggestion")
        reset.setFixedWidth(52)
        reset.clicked.connect(lambda _c=False, k=key: self._reset(k))
        line = QHBoxLayout()
        line.addWidget(widget)
        line.addWidget(sugg, 1)
        line.addWidget(reset)
        form.addRow(label, line)
        self._widgets[key] = widget
        self._sugg_labels[key] = sugg

    # ------------------------------------------------------------------ values <-> widgets
    _SCALE = {"fmin": _MHZ, "fmax": _MHZ}

    def _widget_value(self, key):
        v = self._widgets[key].value()
        return v * self._SCALE.get(key, 1.0)

    _FREQ_DEFAULTS = {"fmin": DEFAULT_FMIN, "fmax": DEFAULT_FMAX, "ndec": DEFAULT_NDEC}

    def _suggested(self, key):
        if key in self._FREQ_DEFAULTS:            # the sweep itself is not derived from the board
            return self._FREQ_DEFAULTS[key]
        return getattr(self._sugg, key)

    def _set_widget(self, key, value):
        w = self._widgets[key]
        was = self._loading
        self._loading = True
        w.setValue(value / self._SCALE.get(key, 1.0))
        self._loading = was

    def settings(self) -> FastHenrySettings:
        s = FastHenrySettings()
        for key in self._widgets:
            v = self._widget_value(key)
            setattr(s, key, int(round(v)) if isinstance(getattr(s, key), int) and not isinstance(getattr(s, key), bool) else v)
        s.contact_patches = self._patch.isChecked()
        s.polygon_planes = self._poly.isChecked()
        s.trim_at_pads = self._trim.isChecked()
        s.model_vias = self._via.isChecked()
        return s

    # ------------------------------------------------------------------ reactions
    def _changed(self, key):
        if self._loading:
            return
        self._user_set.add(key)
        if key in ("fmin", "fmax", "ndec"):
            self._resuggest()
        self._update_suggestion_labels()
        self._refresh_info()

    def _changed_patch(self, _checked):
        if not self._loading:
            self._refresh_info()

    def _resuggest(self):
        """Frequency range changed: recompute the suggestions and move every field the user
        has not edited to them."""
        cur = self.settings()
        try:
            self._sugg = suggest_settings(self._model, cur.fmin, cur.fmax, cur.ndec)
        except DeckBuildError:
            return
        for key in self._widgets:
            if key not in ("fmin", "fmax", "ndec") and key not in self._user_set:
                self._set_widget(key, self._suggested(key))

    def _reset(self, key):
        self._user_set.discard(key)
        self._set_widget(key, self._suggested(key))
        self._update_suggestion_labels()
        self._refresh_info()

    def _reset_all(self):
        self._user_set.clear()
        self._loading = True
        self._sugg = suggest_settings(self._model, DEFAULT_FMIN, DEFAULT_FMAX, DEFAULT_NDEC)
        for key in self._widgets:
            self._set_widget(key, self._suggested(key))
        self._patch.setChecked(self._sugg.contact_patches)
        self._poly.setChecked(self._sugg.polygon_planes)
        self._trim.setChecked(self._sugg.trim_at_pads)
        self._via.setChecked(self._sugg.model_vias)
        self._loading = False
        self._update_suggestion_labels()
        self._refresh_info()

    def _update_suggestion_labels(self):
        for key, lab in self._sugg_labels.items():
            sug = self._suggested(key)
            shown = sug / self._SCALE.get(key, 1.0)
            txt = f"suggested: {shown:g}"
            differs = abs(self._widget_value(key) - sug) > 1e-9 * max(1.0, abs(sug))
            lab.setText(txt)
            lab.setStyleSheet("color: #b36b00;" if differs else "color: gray;")

    def _refresh_info(self):
        s = self.settings()
        try:
            est = review_settings(self._model, s)
        except DeckBuildError as exc:
            self._info.setPlainText(str(exc))
            return
        lines = [f"Skin depth at {s.fmax / _MHZ:g} MHz: {est.delta_mm * 1000:.2f} um     "
                 f"Frequency points: {est.n_freq_points}"]
        if est.seg_smallest_h_um is not None:
            lines.append(f"Traces: smallest filament {est.seg_smallest_h_um:.1f} um thick x "
                         f"{est.seg_smallest_w_um:.1f} um wide (widest trace)")
        if est.plane_cells:
            lines.append(f"Planes: smallest filament {est.plane_smallest_um:.1f} um thick; "
                         f"{est.total_plane_cells} nodes x nhinc {s.plane_nhinc} = {est.plane_units} "
                         f"(measured comfortable budget ~{PLANE_BUDGET_UNITS})")
            for label, nx, ny, kept in est.plane_cells:
                lines.append(f"    {label}: {nx} x {ny} lattice, {kept} nodes meshed")
        if est.vias_modelled:
            lines.append(f"Vias: {est.vias_modelled} plated barrel(s); one barrel over the full board thickness is about "
                         f"{est.via_typ_r_mohm:.3g} mOhm and {est.via_typ_l_nh:.3g} nH")
        if est.trimmed_ends:
            lines.append(f"Traces: {est.trimmed_ends} end(s) start at a pad edge instead of its centre "
                         f"({est.trimmed_mm:.2f} mm of trace length counted as pad copper)")
        if est.width_expanded:
            lines.append("Trace width filaments are written as parallel segments (FastHenry 3.0 rejects "
                         "trace nwinc > 1 together with plane nhinc > 1); the result is the same.")
        lines.append("")
        if est.warnings:
            lines.append(f"{len(est.warnings)} note(s):")
            lines += [f" - {w}" for w in est.warnings]
        else:
            lines.append("No mesh warnings for these settings.")
        self._info.setPlainText("\n".join(lines))
