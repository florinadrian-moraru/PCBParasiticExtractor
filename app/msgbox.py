"""A QMessageBox that never grows past the screen.

When the text (or the informative text) would make the box taller or wider than about 85 % of the
screen, it is moved into a scroll area of a size that fits; the box stays a normal message box
(icon, buttons, Show Details...). Use it as a drop-in replacement:

    from .msgbox import MessageBox as QMessageBox

The static helpers (information, warning, critical, question) are reimplemented here because Qt's own
static functions build a plain QMessageBox, which would bypass the size check.
"""
from __future__ import annotations

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices, QFont, QGuiApplication
from PySide6.QtWidgets import (QDialog, QDialogButtonBox, QFrame, QLabel, QMessageBox, QPlainTextEdit, QScrollArea,
                               QVBoxLayout)

_FILL = 0.85          # largest share of the screen the box may take before the text scrolls


class MessageBox(QMessageBox):
    def showEvent(self, ev):
        if not getattr(self, "_fitted", False):
            self._fitted = True
            self._scrolled = self._fit_to_screen()
        super().showEvent(ev)                    # QMessageBox sizes itself here (it assumes its own label)
        if getattr(self, "_scrolled", False):
            self._resize_to_layout()

    def event(self, ev):
        r = super().event(ev)
        # Show Details... toggles the size; QMessageBox recomputes it from its label: redo ours afterwards
        if getattr(self, "_scrolled", False) and ev.type() == ev.Type.LayoutRequest:
            self._resize_to_layout()
        return r

    def _resize_to_layout(self):
        lay = self.layout()
        lay.activate()
        hint = lay.totalSizeHint()
        area = self._screen_area()
        self.setFixedSize(min(hint.width(), area.width()), min(hint.height(), area.height()))

    def _screen_area(self):
        scr = (self.parentWidget().screen() if self.parentWidget() is not None else None) or self.screen() \
            or QGuiApplication.primaryScreen()
        return scr.availableGeometry()

    def _fit_to_screen(self):
        area = self._screen_area()
        max_w, max_h = int(area.width() * _FILL), int(area.height() * _FILL)
        hint = self.sizeHint()
        if hint.height() <= max_h and hint.width() <= max_w:
            return False
        lay = self.layout()
        # room for the title bar, icon, buttons and margins
        text_w = min(max(560, int(area.width() * 0.45)), max_w - 120)
        text_h = max(200, max_h - 160)
        for name in ("qt_msgbox_label", "qt_msgbox_informativelabel"):
            lab = self.findChild(QLabel, name)
            if lab is None or not lab.text() or lay.indexOf(lab) < 0:
                continue
            row, col, rs, cs = lay.getItemPosition(lay.indexOf(lab))
            lay.removeWidget(lab)
            lab.setWordWrap(True)
            lab.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.LinksAccessibleByMouse)
            lab.setAlignment(Qt.AlignLeft | Qt.AlignTop)
            lab.setMinimumWidth(text_w - 30)
            lab.setMaximumWidth(text_w - 30)
            sa = QScrollArea(self)
            sa.setFrameShape(QFrame.NoFrame)
            sa.setWidgetResizable(True)
            sa.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            sa.setWidget(lab)
            need = lab.heightForWidth(text_w - 30)
            sa.setFixedWidth(text_w)
            sa.setFixedHeight(min(text_h, max(80, need + 4)))
            lay.addWidget(sa, row, col, rs, cs)
            text_h = max(120, text_h - sa.height())       # the informative label gets what is left
        return True

    # ---- static helpers with Qt's signatures
    @classmethod
    def _static(cls, icon, parent, title, text, buttons, default):
        box = cls(parent)
        box.setIcon(icon)
        box.setWindowTitle(title)
        box.setText(text)
        box.setStandardButtons(buttons)
        if default != QMessageBox.NoButton:
            box.setDefaultButton(default)
        box.exec()
        btn = box.clickedButton()
        return box.standardButton(btn) if btn is not None else QMessageBox.NoButton

    @classmethod
    def information(cls, parent, title, text, buttons=QMessageBox.Ok, defaultButton=QMessageBox.NoButton):
        return cls._static(QMessageBox.Information, parent, title, text, buttons, defaultButton)

    @classmethod
    def warning(cls, parent, title, text, buttons=QMessageBox.Ok, defaultButton=QMessageBox.NoButton):
        return cls._static(QMessageBox.Warning, parent, title, text, buttons, defaultButton)

    @classmethod
    def critical(cls, parent, title, text, buttons=QMessageBox.Ok, defaultButton=QMessageBox.NoButton):
        return cls._static(QMessageBox.Critical, parent, title, text, buttons, defaultButton)

    @classmethod
    def question(cls, parent, title, text, buttons=QMessageBox.Yes | QMessageBox.No,
                 defaultButton=QMessageBox.NoButton):
        return cls._static(QMessageBox.Question, parent, title, text, buttons, defaultButton)


class TextDialog(QDialog):
    """A long plain-text result (a report, a table) in a resizable window: monospaced, not wrapped, scrolls both
    ways, sized to the text but never past about 80 % of the screen. Optional "Open the folder" button."""

    def __init__(self, title: str, text: str, parent=None, folder: str = ""):
        super().__init__(parent)
        self.setWindowTitle(title)
        lay = QVBoxLayout(self)
        txt = QPlainTextEdit()
        txt.setReadOnly(True)
        txt.setFont(QFont("Consolas", 9))
        txt.setLineWrapMode(QPlainTextEdit.NoWrap)
        txt.setPlainText(text)
        lay.addWidget(txt)
        bb = QDialogButtonBox(QDialogButtonBox.Close)
        if folder:
            bo = bb.addButton("Open the folder", QDialogButtonBox.ActionRole)
            bo.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(folder)))
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        scr = (parent.screen() if parent is not None else None) or QGuiApplication.primaryScreen()
        area = scr.availableGeometry()
        fm = txt.fontMetrics()
        lines = text.splitlines() or [""]
        w = max(fm.horizontalAdvance(ln) for ln in lines) + 60
        h = fm.lineSpacing() * len(lines) + 110
        self.resize(max(640, min(w, int(area.width() * 0.8))), max(320, min(h, int(area.height() * 0.8))))
