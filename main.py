import os
import sys

# The desktop icon starts the app with pythonw.exe (no console). Runs started from it must use
# python.exe: under pythonw the parallel PyPEEC workers (joblib/loky) die at the first solve
# ("TerminatedWorkerError"). Qt starts the children without a console window anyway.
if os.path.basename(sys.executable).lower() == "pythonw.exe":
    _py = os.path.join(os.path.dirname(sys.executable), "python.exe")
    if os.path.isfile(_py):
        sys.executable = _py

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
