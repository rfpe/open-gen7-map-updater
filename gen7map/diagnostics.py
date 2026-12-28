# SPDX-License-Identifier: GPL-3.0-or-later
"""Settings > "Copy diagnostics": what a bug report needs, without what identifies the card or the user.

Masked: every hex string of 8+ characters with letters and digits (CID, CidHash, license MD5s, licenses, volume
serial numbers without the dash), volume serial numbers (XXXX-XXXX) and the home folder.
"""
from __future__ import annotations

import json
import os
import platform
import re
import sys
from pathlib import Path

from . import __version__, card_profile, config, system

HEX = re.compile(r"\b(?=[0-9A-Fa-f]*[A-Fa-f])(?=[0-9A-Fa-f]*\d)[0-9A-Fa-f]{8,}\b")
SERIAL = re.compile(r"\b[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}\b")
LOG_LINES = 200


def mask(text: str) -> str:
    text = HEX.sub(lambda m: f"<hex{len(m.group())}>", text)
    text = SERIAL.sub("<serial>", text)
    home = str(Path.home())
    if len(home) > 1:
        text = text.replace(home, "~")
    return text


def collect(card: str = "", log: str = "") -> str:
    """card: one line about the connected card (kind, reader, size, map); log: the window's log."""
    cfg = config.load()
    out = [f"gen7map {__version__}", f"Python {platform.python_version()} ({sys.executable})",
           f"System: {platform.platform()}"]
    miss = system.missing(sevenzip=cfg.get("sevenzip") or "7z")
    out.append("Tools: all found" if not miss else f"Tools missing: {', '.join(miss)}  ({system.apt_line(miss)})")
    out.append("Settings: " + json.dumps({k: cfg.get(k) for k in ("jobs", "keep_backups", "dev_mode",
                                                                 "allow_test_update")}))
    out.append(f"Card now: {card or 'none'}")
    for p in card_profile.all_profiles():
        out.append(f"Profile: map {p.get('version')}, available {p.get('available')}, checked {p.get('last_check')}, "
                   f"updated {p.get('updated')}")
    jd = card_profile.data_dir() / "journal"
    for f in sorted(jd.glob("*.json")) if jd.is_dir() else []:
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except ValueError:
            continue
        steps = " ".join(f"{k}:{v.get('state')}" for k, v in d.get("steps", {}).items())
        err = next((v.get("error") for v in d.get("steps", {}).values() if v.get("error")), "")
        out.append(f"Journal: {d.get('kind', 'update')} {d.get('mode')} {d.get('from')} -> {d.get('to')} "
                   f"{d.get('status')}  {steps}" + (f"  error: {err.splitlines()[0]}" if err else ""))
    lines = [ln for ln in log.splitlines() if ln.strip()][-LOG_LINES:]
    if lines:
        out += ["", f"Last {len(lines)} log lines:"] + lines
    return mask("\n".join(out)) + "\n"
