"""Dialog to check / correct which file is which layer before (re)importing a fabrication folder."""
from __future__ import annotations

from PySide6.QtWidgets import (
    QComboBox, QDialog, QDialogButtonBox, QHeaderView, QLabel, QTableWidget, QTableWidgetItem, QVBoxLayout,
)

from . import fabfiles

_CHOICES = [
    ("(choose)", None),
    ("top copper", fabfiles.ROLE_TOP),
    ("bottom copper", fabfiles.ROLE_BOTTOM),
] + [(f"inner copper {n}", fabfiles.inner_role(n)) for n in range(1, 13)] + [
    ("drill - plated", fabfiles.ROLE_DRILL_PLATED),
    ("drill - non-plated", fabfiles.ROLE_DRILL_NONPLATED),
    ("drill - plating unknown", fabfiles.ROLE_DRILL_UNKNOWN),
    ("netlist (IPC-D-356)", fabfiles.ROLE_NETLIST),
    ("ignore (not needed)", fabfiles.ROLE_IGNORE),
]


_AUTO = "auto"


class LayerMappingDialog(QDialog):
    def __init__(self, files: list, parent=None, reason: str = "", spans: dict = None):
        super().__init__(parent)
        self.setWindowTitle("Which file is which layer?")
        self.resize(1120, 460)
        self._files = files
        spans = spans or {}
        root = QVBoxLayout(self)
        intro = QLabel(
            (reason + "\n\n" if reason else "") +
            "The application only needs the COPPER layers, the DRILL files and, if you have one, the IPC-D-356 "
            "netlist. Silkscreen, solder mask, paste and outline can stay 'ignore'.\n"
            "Inner copper layers are numbered from the top down (inner 1 = the layer below top copper): when "
            "the order was only guessed from the names, check it here and in Edit > Board Stackup.\n"
            "'Holes join' is for drill files of blind or buried vias: which copper layers (L1 = top) their holes "
            "connect. It is read from the file (X2 comment, KiCad layer-pair name); set it here if the file does not say.")
        intro.setWordWrap(True)
        root.addWidget(intro)

        self.table = QTableWidget(len(files), 5)
        self.table.setHorizontalHeaderLabels(["File", "Content", "Why (evidence)", "Use as", "Holes join"])
        self.table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeToContents)
        n_cu = max(2, sum(1 for f in files if f.role in (fabfiles.ROLE_TOP, fabfiles.ROLE_BOTTOM)
                          or fabfiles.is_inner(f.role)))
        self._span_boxes = []
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeToContents)
        self._combos = []
        for row, f in enumerate(files):
            for col, txt in enumerate((f.name, {"gerber": "Gerber", "excellon": "Excellon drill",
                                                "ipc356": "IPC-356 netlist"}.get(f.kind, "other"), f.how)):
                item = QTableWidgetItem(txt)
                item.setToolTip(txt)
                self.table.setItem(row, col, item)
            box = QComboBox()
            for label, role in _CHOICES:
                box.addItem(label, role)
            idx = next((i for i, (_l, r) in enumerate(_CHOICES) if r == f.role), 0)
            box.setCurrentIndex(idx)
            box.currentIndexChanged.connect(self._check)
            self.table.setCellWidget(row, 3, box)
            self._combos.append(box)
            sb = None
            if f.kind == "excellon":
                sb = QComboBox()
                sb.addItem(f"as the file says: {fabfiles.span_text(f.span)}", _AUTO)
                sb.addItem("all layers (through)", None)
                for a in range(1, n_cu):
                    for b in range(a + 1, n_cu + 1):
                        if (a, b) != (1, n_cu):
                            span = (a, fabfiles.BOTTOM if b == n_cu else b)
                            sb.addItem(fabfiles.span_text(span), list(span))
                sb.setToolTip(f.span_how or "nothing in the file says which layers: through holes")
                if f.name in spans:
                    want = list(spans[f.name]) if spans[f.name] else None
                    k = next((i for i in range(1, sb.count()) if sb.itemData(i) == want), 0)
                    sb.setCurrentIndex(k)
                self.table.setCellWidget(row, 4, sb)
            self._span_boxes.append(sb)
        root.addWidget(self.table, 1)

        self.status = QLabel()
        self.status.setWordWrap(True)
        root.addWidget(self.status)
        self.buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.buttons.button(QDialogButtonBox.Ok).setText("Import")
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        root.addWidget(self.buttons)
        self._check()

    def _current(self) -> list:
        out = []
        for f, box in zip(self._files, self._combos):
            out.append(fabfiles.FabFile(f.path, f.kind, box.currentData(), f.how))
        return out

    def _check(self):
        problems = fabfiles.missing_roles(self._current())
        self.status.setText("Ready to import." if not problems else "Not ready: " + "; ".join(problems) + ".")
        self.buttons.button(QDialogButtonBox.Ok).setEnabled(not problems)

    def spans(self) -> dict:
        """{drill file name: [first, last] or None (through)} for the files whose layers you set by hand."""
        out = {}
        for f, sb in zip(self._files, self._span_boxes):
            if sb is not None and sb.currentData() != _AUTO:
                out[f.name] = sb.currentData()
        return out

    def overrides(self) -> dict:
        """{file name: role} for every file, exactly as shown."""
        return {f.name: f.role for f in self._current()}
