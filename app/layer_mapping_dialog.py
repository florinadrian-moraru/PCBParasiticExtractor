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


class LayerMappingDialog(QDialog):
    def __init__(self, files: list, parent=None, reason: str = ""):
        super().__init__(parent)
        self.setWindowTitle("Which file is which layer?")
        self.resize(980, 460)
        self._files = files
        root = QVBoxLayout(self)
        intro = QLabel(
            (reason + "\n\n" if reason else "") +
            "The application only needs the COPPER layers, the DRILL files and, if you have one, the IPC-D-356 "
            "netlist. Silkscreen, solder mask, paste and outline can stay 'ignore'.\n"
            "Inner copper layers are numbered from the top down (inner 1 = the layer below top copper): when "
            "the order was only guessed from the names, check it here and in Edit > Board Stackup.")
        intro.setWordWrap(True)
        root.addWidget(intro)

        self.table = QTableWidget(len(files), 4)
        self.table.setHorizontalHeaderLabels(["File", "Content", "Why (evidence)", "Use as"])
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

    def overrides(self) -> dict:
        """{file name: role} for every file, exactly as shown."""
        return {f.name: f.role for f in self._current()}
