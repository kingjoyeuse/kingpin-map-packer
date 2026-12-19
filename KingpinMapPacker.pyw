"""Double-click GUI launcher (no console window) for Kingpin Map Packer by Joyeuse & Gravitas."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.app import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
