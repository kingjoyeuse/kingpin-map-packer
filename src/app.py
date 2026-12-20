"""Application entry point for Kingpin Map Packer by Joyeuse & Gravitas."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import List, Optional

from PySide6.QtWidgets import QApplication

from . import APP_TITLE
from .main_window import KingpinMapPackerWindow


def main(argv: Optional[list[str]] = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    initial_bsps: List[Path] = []
    for a in args:
        p = Path(a)
        if p.is_file() and p.suffix.lower() == ".bsp":
            initial_bsps.append(p)

    app = QApplication(sys.argv)
    app.setApplicationName(APP_TITLE)
    app.setStyle("Fusion")

    win = KingpinMapPackerWindow(initial_bsps=initial_bsps or None)
    win.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
