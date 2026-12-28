#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Privacy guard: no identifier of a real card may end up in the repository.

Reads, without changing anything, what this machine knows about real cards (profiles, backup metadata, the
CidHash folder names of backups and downloads) and fails if any of those values appears in a tracked file:
CID, CidHash, license MD5s, licenses, FAT volume serial numbers. Prints where and what kind, never the value.
With no local card data (a fresh machine), there is nothing to compare and it passes.
Usage: python3 tests/test_privacy.py
"""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HEX = re.compile(r"^[0-9a-fA-F]{8,}$")


def data_dir() -> Path:
    if os.environ.get("MAZDA_MAP_DATA"):
        return Path(os.environ["MAZDA_MAP_DATA"])
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "mazda-map"


def config() -> dict:
    for name in ("config.json", "tui.json"):
        p = Path.home() / ".config" / "mazda-map" / name
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
    return {}


def secrets() -> dict:
    """value (upper case) -> kind, from the local data of real cards."""
    out = {}

    def add(value, kind):
        if isinstance(value, str) and HEX.match(value.replace("-", "")):
            v = value.upper()
            out[v] = kind
            if len(v) == 9 and v[4] == "-":                   # volume serial: both spellings
                out[v.replace("-", "")] = kind
            if len(v) == 8:
                out[v[:4] + "-" + v[4:]] = kind
    cards = data_dir() / "cards"
    for p in sorted(cards.glob("*.json")) if cards.is_dir() else []:
        try:
            prof = json.loads(p.read_text(encoding="utf-8"))
        except ValueError:
            continue
        add(prof.get("cid"), "CID")
        add(prof.get("cid_hash"), "CidHash")
        add(p.stem, "CidHash")
        for k in ("vlf_md5", "par_md5"):
            add(prof.get(k), "license MD5")
        for v in (prof.get("lcf_md5") or {}).values():
            add(v, "license MD5")
        for lcf in prof.get("lcfs") or []:
            add(lcf, "license")
    cfg = config()
    for base in (Path(cfg.get("backup_dir") or "~/mazda-backups").expanduser(),
                 Path(cfg.get("cache") or "~/.cache/mazda-map").expanduser()):
        for d in base.iterdir() if base.is_dir() else []:
            add(d.name, "CidHash")
        for meta in base.glob("*/*/card.img.json") if base.is_dir() else []:
            try:
                m = json.loads(meta.read_text(encoding="utf-8"))
            except ValueError:
                continue
            add(m.get("volume_id"), "volume serial")
            add(m.get("device_cid"), "CID")
    return out


def tracked() -> list[Path]:
    try:
        r = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True)
        names = r.stdout.splitlines()
    except (OSError, subprocess.CalledProcessError):
        names = [str(p.relative_to(ROOT)) for p in ROOT.rglob("*")
                 if p.is_file() and ".git" not in p.parts and "__pycache__" not in p.parts]
    return [ROOT / n for n in names]


def main() -> int:
    found = secrets()
    if not found:
        print("PASS  no local card data on this machine: nothing to compare")
        print("\n1/1 cases passed")
        return 0
    hits = []
    for f in tracked():
        try:
            text = f.read_text(encoding="utf-8", errors="replace").upper()
        except OSError:
            continue
        for value, kind in found.items():
            if value in text:
                line = text[:text.index(value)].count("\n") + 1
                hits.append(f"{f.relative_to(ROOT)}:{line}: a {kind} of a real card")
    if hits:
        print("FAIL  identifiers of real cards in the repository (replace them with synthetic values):")
        for h in sorted(set(hits)):
            print("      " + h)
        print("\n0/1 cases passed")
        return 1
    print(f"PASS  none of {len(found)} local card identifiers appears in {len(tracked())} tracked files")
    print("\n1/1 cases passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
