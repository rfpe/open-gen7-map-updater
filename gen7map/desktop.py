# SPDX-License-Identifier: GPL-3.0-or-later
"""Settings > "Add to the applications menu": a .desktop launcher for the window, in the user's own folder.

It runs the same Python and the same copy of the app as now (a checkout or an install), so it keeps working
without root and without installing anything system-wide.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
NAME = "gen7-map.desktop"


def apps_dir() -> Path:
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "applications"


def _quote(arg: str) -> str:
    """Desktop Entry Exec quoting: arguments with spaces or reserved characters go in double quotes."""
    if arg and not any(c in arg for c in ' \t\n"\'\\><~|&;$*?#()`'):
        return arg
    return '"' + arg.replace("\\", "\\\\").replace('"', '\\"').replace("`", "\\`").replace("$", "\\$") + '"'


def entry_text(python: str | None = None, root: Path | None = None) -> str:
    python, root = python or sys.executable, root or HERE.parent
    exe = " ".join(_quote(a) for a in ("env", f"PYTHONPATH={root}", python, "-m", "gen7map.gui"))
    return ("[Desktop Entry]\nType=Application\nName=Map updater for Mazda Connect (7G)\n"
            "Comment=Update the navigation map on the SD card (unofficial)\n"
            f"Exec={exe}\nIcon={HERE / 'icon.svg'}\nTerminal=false\nCategories=Utility;\n")


def install() -> Path:
    d = apps_dir()
    d.mkdir(parents=True, exist_ok=True)
    p = d / NAME
    p.write_text(entry_text(), encoding="utf-8")
    p.chmod(0o755)
    return p
