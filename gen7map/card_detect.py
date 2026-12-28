#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Automatic card detection, without root: which SD cards are connected, in which reader,
mounted where, and whether this is the user's navigation card.

Linux only (sysfs, /proc/mounts, /dev/disk/by-uuid); elsewhere scan() returns nothing and the window falls back
to asking for the card folder.

Any reader works:
  - a reader that exposes the CID in sysfs (the built-in SD slot, /dev/mmcblkN): the card is known by its CidHash;
  - a reader that does not (USB): the card is recognised by the MD5 of its licenses (m7g*.lcf), saved in the
    profile by any earlier read. The first time, the window reads the CID from the card's controller
    (sm_cid.py, like Mazda's app) and creates the profile.

Usage (diagnostics): python3 tools/card_detect.py
"""
from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
from . import core
from . import card_profile


@dataclass
class Card:
    dev: str                  # whole device: /dev/mmcblk0, /dev/sdb
    part: str                 # partition with the file system (or the device itself)
    size: int                 # bytes
    reader: str               # "sd_slot" (CID in sysfs, e.g. the built-in slot) or "usb"
    mount: str | None = None  # mount point, if mounted
    uuid: str | None = None   # FAT volume serial number as udev shows it (1A2B-3C4D)
    cid: str | None = None    # 32 hex, with the real CRC7 byte (from sysfs, or read by sm_cid this session)

    @property
    def key(self) -> tuple:
        """Changes when another card is inserted or this one is (un)mounted."""
        return (self.dev, self.part, self.mount, self.uuid, self.cid, self.size)


def _read(p: Path) -> str:
    try:
        return p.read_text().strip()
    except OSError:
        return ""


def _mounts(proc_mounts: Path) -> dict[str, str]:
    """Device -> mount point (first one)."""
    out: dict[str, str] = {}
    for line in _read(proc_mounts).splitlines():
        f = line.split()
        if len(f) >= 2 and f[0].startswith("/dev/"):
            out.setdefault(f[0], f[1].replace("\\040", " "))
    return out


def _uuids(by_uuid: Path) -> dict[str, str]:
    """Block device name -> file system UUID (from the /dev/disk/by-uuid symlinks)."""
    out = {}
    try:
        for link in by_uuid.iterdir():
            out[Path(os.path.realpath(link)).name] = link.name
    except OSError:
        pass
    return out


def scan(sys_root: str = "/sys", proc_mounts: str = "/proc/mounts",
         by_uuid: str = "/dev/disk/by-uuid") -> list[Card]:
    """SD cards connected now. Fixed disks are never listed."""
    if os.name == "nt":
        return []
    block = Path(sys_root) / "block"
    mounts, uuids = _mounts(Path(proc_mounts)), _uuids(Path(by_uuid))
    cards = []
    try:
        names = sorted(p.name for p in block.iterdir())
    except OSError:
        return []
    for name in names:
        d = block / name
        sd_slot = name.startswith("mmcblk") and _read(d / "device" / "type") == "SD"
        if not sd_slot and not (_read(d / "removable") == "1" and "/usb" in os.path.realpath(d)):
            continue
        size = int(_read(d / "size") or 0) * 512
        if size == 0:                      # empty slot of a reader
            continue
        parts = sorted(p.name for p in d.iterdir() if (p / "partition").exists()) if d.is_dir() else []
        part = parts[0] if parts else name
        dev = f"/dev/{name}"
        mount = mounts.get(f"/dev/{part}")
        cid = None
        if sd_slot and _read(d / "device" / "cid"):
            try:
                cid = core.cid_from_sysfs(_read(d / "device" / "cid")).hex().upper()
            except (core.Fail, ValueError):
                cid = None
        cards.append(Card(dev=dev, part=f"/dev/{part}", size=size, reader="sd_slot" if sd_slot else "usb",
                          mount=mount, uuid=uuids.get(part), cid=cid))
    return cards


# --------------------------------------------------------------------------
# What is this card?
# --------------------------------------------------------------------------
@dataclass
class Identity:
    kind: str                     # see KINDS
    card: Card
    profile: dict | None = None
    version: str = ""             # map on the card (when it is mounted)
    cid_hash: str | None = None


KINDS = {
    "not_mounted": "the card is connected but not mounted",
    "not_navigation": "the card has no MAP folder",
    "test": "a test card (development)",
    "known": "the user's card, known by its profile",
    "new": "a navigation card with a known CID and no profile yet (the first read creates it)",
    "needs_id": "a navigation card whose CID the reader does not expose and no profile matches yet",
}


def identify(card: Card, profiles: list[dict] | None = None, cids: dict | None = None) -> Identity:
    """Reads only the mounted file system (MAP version, license MD5s); never the raw device.
    cids: CIDs obtained some other way in this session (sm_cid), by (partition, volume uuid)."""
    if not card.mount:
        return Identity("not_mounted", card)
    sd = Path(card.mount)
    if not core.sd_file(sd, "MAP").is_dir():
        return Identity("not_navigation", card)
    version = core.read_map_version(sd)
    mark = core.test_marker(sd)
    if mark is not None:   # its marker has the (simulated) CID: enough to restore its own backups
        cid = str(mark.get("cid") or "")
        h = core.Cid(bytes.fromhex(cid)).cid_hash(core.Secrets().cid_salt) if len(cid) == 32 else None
        card.cid = card.cid or (cid.upper() if h else None)
        return Identity("test", card, version=version, cid_hash=h)
    profiles = card_profile.all_profiles() if profiles is None else profiles
    if not card.cid and (cids or {}).get((card.part, card.uuid)):
        card.cid = cids[(card.part, card.uuid)]
    if card.cid:
        h = core.Cid(bytes.fromhex(card.cid)).cid_hash(core.Secrets().cid_salt)
        prof = next((p for p in profiles if p.get("cid_hash") == h), None)
        return Identity("known" if prof else "new", card, prof, version, h)
    lcf = card_profile.card_state(core.sd_file(sd, "MAP"))["lcf_md5"]
    prof = next((p for p in profiles if lcf and p.get("lcf_md5") == lcf), None)
    if prof is None:
        return Identity("needs_id", card, version=version)
    return Identity("known", card, prof, version, prof.get("cid_hash"))


def main() -> int:
    cards = scan()
    if not cards:
        print("No SD card connected.")
    for c in cards:
        ident = identify(c)
        d = asdict(c)
        if d.get("cid"):
            d["cid"] = d["cid"][:6] + "…"   # diagnostics output: do not print the whole CID
        print(json.dumps(d), "->", ident.kind, ident.version, (ident.cid_hash or "")[:8])
    return 0


if __name__ == "__main__":
    sys.exit(main())
