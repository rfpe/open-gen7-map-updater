# SPDX-License-Identifier: GPL-3.0-or-later
"""The app's settings (the window's Settings): folders, backups kept, parallel parts, developer options.

~/.config/mazda-map/config.json (Windows: %APPDATA%\\mazda-map\\config.json); tests: $MAZDA_MAP_CFG.
The text menu's tui.json, from before 2.0, is read once if config.json does not exist yet.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

DEFAULTS = {"cache": "~/.cache/mazda-map", "backup_dir": "~/mazda-backups", "jobs": 3, "sevenzip": "7z",
            "secrets": "", "cid": "", "keep_backups": 2, "dev_mode": False, "allow_test_update": False}


def _base() -> Path:
    if os.name == "nt" and os.environ.get("APPDATA"):
        return Path(os.environ["APPDATA"]) / "mazda-map"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "mazda-map"


def path() -> Path:
    if os.environ.get("MAZDA_MAP_CFG"):          # tests: never the user's configuration
        return Path(os.environ["MAZDA_MAP_CFG"])
    return _base() / "config.json"


def load() -> dict:
    cfg = dict(DEFAULTS)
    p = path()
    sources = [p] if p.exists() or os.environ.get("MAZDA_MAP_CFG") else [p, _base() / "tui.json"]
    for src in sources:
        try:
            cfg.update(json.loads(src.read_text(encoding="utf-8")))
            break
        except (OSError, ValueError):
            continue
    return cfg


def save(cfg: dict) -> None:
    p = path()
    p.parent.mkdir(parents=True, exist_ok=True)
    keep = {k: v for k, v in cfg.items() if k in DEFAULTS}     # the text menu's own keys are left behind
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(keep, indent=1), encoding="utf-8")
    os.replace(tmp, p)
