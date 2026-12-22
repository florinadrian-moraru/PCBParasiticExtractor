import os
import sys

from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication

from app.main_window import MainWindow


def main():
    if sys.platform == "win32":                     # its own taskbar entry and icon, not Python's
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("PCBParasiticExtractor.App")
        except (AttributeError, OSError):
            pass
    app = QApplication(sys.argv)
    icon = os.path.join(os.path.dirname(os.path.abspath(__file__)), "app", "icon.png")
    if os.path.exists(icon):
        app.setWindowIcon(QIcon(icon))
    win = MainWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
