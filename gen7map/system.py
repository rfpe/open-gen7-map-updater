# SPDX-License-Identifier: GPL-3.0-or-later
"""System tools the app needs, and the Ubuntu packages that provide them.

The window names what is missing with the exact `apt install` line instead of silently doing less.
"""
from __future__ import annotations

import os
import shutil

# tool -> (Ubuntu package, what it is for)
TOOLS = {
    "7z": ("7zip", "opening the map packages (Ubuntu 22.04: p7zip-full)"),
    "losetup": ("mount", "image mode: attaching the working image"),
    "mount": ("mount", "image mode: mounting the working image"),
    "fsck.vfat": ("dosfstools", "image mode: checking the updated image"),
    "udisksctl": ("udisks2", "opening and closing the card without a password"),
    "pkexec": ("pkexec", "asking for the password for the steps that need it"),
}
IMAGE_MODE = ("losetup", "mount", "fsck.vfat")


def missing(tools=None, sevenzip: str = "7z") -> list[str]:
    """The tools (of `tools`, default all) not found. On Windows only 7z matters."""
    names = list(tools or TOOLS)
    if os.name == "nt":
        names = [t for t in names if t == "7z"]
    return [t for t in names if not shutil.which(sevenzip if t == "7z" else t)]


def apt_line(tools) -> str:
    pkgs = sorted({TOOLS[t][0] for t in tools if t in TOOLS})
    return "sudo apt install " + " ".join(pkgs) if pkgs else ""


def describe(tools) -> str:
    """'fsck.vfat (image mode: checking the updated image)', one per line, then the apt line."""
    return "\n".join(f"  {t}: {TOOLS[t][1]}" for t in tools if t in TOOLS) + f"\n\n{apt_line(tools)}"
