#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Automatic card detection (card_detect.py) on a fake sysfs / proc / by-uuid tree. Touches no card.
Usage: python3 tests/test_card_detect.py
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
os.environ["MAZDA_MAP_DATA"] = tempfile.mkdtemp(prefix="mazda-test-profiles-")   # never the real profile
sys.path.insert(0, str(HERE.parent))
from gen7map import card_detect  # noqa: E402
from gen7map import card_profile  # noqa: E402
from gen7map import core as m  # noqa: E402

CID = "0941503747454E2010123456780161FD"      # synthetic, valid CRC7 (as in test_sm_cid.py)
SALT = m.Secrets().cid_salt


def put(p: Path, text: str = "") -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    return p


def fake_system(root: Path, *, mounted=True, card_files=None) -> dict:
    """sda (fixed disk), mmcblk0 (built-in slot, CID), sdb (USB reader with a card), sdc (empty USB slot)."""
    sysr, dev = root / "sys", root / "dev"
    block = sysr / "block"
    block.mkdir(parents=True)
    # fixed SATA disk: never a card
    sda = sysr / "devices/pci0000:00/ata1/host0/block/sda"
    put(sda / "removable", "0\n"); put(sda / "size", "1000000000\n"); put(sda / "sda1/partition", "1\n")
    (block / "sda").symlink_to(sda)
    # built-in slot
    mmc = sysr / "devices/pci0000:00/usb1/1-2/mmc0/block/mmcblk0"
    put(mmc / "removable", "0\n"); put(mmc / "size", "60526592\n"); put(mmc / "mmcblk0p1/partition", "1\n")
    put(mmc / "device/type", "SD\n"); put(mmc / "device/cid", CID[:30].lower() + "01\n")   # sysfs: CRC byte 01
    (block / "mmcblk0").symlink_to(mmc)
    # USB reader: one slot with a card, one empty
    usb = sysr / "devices/pci0000:00/usb2/2-2/2-2:1.0/host2/target2:0:0"
    sdb, sdc = usb / "2:0:0:0/block/sdb", usb / "2:0:0:1/block/sdc"
    put(sdb / "removable", "1\n"); put(sdb / "size", "60526592\n"); put(sdb / "sdb1/partition", "1\n")
    put(sdc / "removable", "1\n"); put(sdc / "size", "0\n")
    (block / "sdb").symlink_to(sdb); (block / "sdc").symlink_to(sdc)
    # mounts and UUIDs
    mnt_slot, mnt_usb = root / "media/SLOT CARD", root / "media/USBCARD"
    for mp in (mnt_slot, mnt_usb):
        for rel, data in (card_files or {"MAP/m7g.lcf": "L" * 128, "MAP/m7g.vlf": "v" * 96,
                                         "MAP/map/baseversion.properties":
                                             "majorVersion=26Q1\nminorVersion=20260325230702\n"}).items():
            put(mp / rel, data)
    mounts = put(root / "mounts", "/dev/sda1 / ext4 rw 0 0\n" + (
        f"/dev/mmcblk0p1 {str(mnt_slot).replace(' ', chr(92) + '040')} vfat rw 0 0\n"
        f"/dev/sdb1 {mnt_usb} vfat rw 0 0\n" if mounted else ""))
    byu = dev / "disk/by-uuid"
    byu.mkdir(parents=True)
    for name, uuid in (("mmcblk0p1", "1111-AAAA"), ("sdb1", "1A2B-3C4D"), ("sda1", "abcd-ef")):
        put(dev / name)
        (byu / uuid).symlink_to(dev / name)
    return {"sys": str(sysr), "mounts": str(mounts), "byu": str(byu), "slot": mnt_slot, "usb": mnt_usb}


def scan(f):
    return card_detect.scan(f["sys"], f["mounts"], f["byu"])


def case_scan(root):
    f = fake_system(root)
    cards = {c.dev: c for c in scan(f)}
    assert set(cards) == {"/dev/mmcblk0", "/dev/sdb"}, f"no fixed disk, no empty slot: {list(cards)}"
    slot, usb = cards["/dev/mmcblk0"], cards["/dev/sdb"]
    assert slot.reader == "sd_slot" and slot.part == "/dev/mmcblk0p1" and slot.mount == str(f["slot"]), slot
    assert slot.cid == CID, f"CRC7 byte recomputed from sysfs: {slot.cid}"
    assert slot.size == 60526592 * 512 and slot.uuid == "1111-AAAA"
    assert usb.reader == "usb" and usb.cid is None and usb.mount == str(f["usb"]) and usb.uuid == "1A2B-3C4D", usb


def case_not_mounted(root):
    f = fake_system(root, mounted=False)
    kinds = {c.dev: card_detect.identify(c, []).kind for c in scan(f)}
    assert kinds == {"/dev/mmcblk0": "not_mounted", "/dev/sdb": "not_mounted"}, kinds


def case_identify_new_then_known(root):
    f = fake_system(root)
    cards = {c.dev: c for c in scan(f)}
    i = card_detect.identify(cards["/dev/mmcblk0"], [])
    h = m.Cid(bytes.fromhex(CID)).cid_hash(SALT)
    assert i.kind == "new" and i.cid_hash == h and i.version.startswith("26Q1"), i
    # the first read on the built-in slot creates the profile (what 'check --sd' does)
    prof, _ = card_profile.update_from_card(cid_hex=CID, cid_hash=h, product="7GEN ", area="eu",
                                            version=i.version, lcfs=[b"L" * 128], map_dir=f["slot"] / "MAP")
    i = card_detect.identify(cards["/dev/mmcblk0"], [prof])
    assert i.kind == "known" and i.profile["cid_hash"] == h, i
    # the same card in the USB reader: no CID, recognised by its licenses
    u = card_detect.identify(cards["/dev/sdb"], [prof])
    assert u.kind == "known" and u.cid_hash == h, u


def case_identify_unknown_usb(root):
    f = fake_system(root)
    usb = next(c for c in scan(f) if c.reader == "usb")
    other = {"cid_hash": "x" * 32, "lcf_md5": {"m7g.lcf": "0" * 32}}
    assert card_detect.identify(usb, [other]).kind == "needs_id"
    assert card_detect.identify(usb, [{"cid_hash": "y" * 32, "lcf_md5": {}}]).kind == "needs_id", \
        "an empty license fingerprint never matches"


def case_identify_test_and_other(root):
    f = fake_system(root)
    cards = {c.dev: c for c in scan(f)}
    put(f["usb"] / m.TEST_MARKS[1], json.dumps({"cid": CID}))          # old marker name
    assert card_detect.identify(cards["/dev/sdb"], []).kind == "test"
    import shutil
    shutil.rmtree(f["slot"] / "MAP")
    assert card_detect.identify(cards["/dev/mmcblk0"], []).kind == "not_navigation"


def case_cid_from_session(root):
    """After the window read the CID from the controller (sm_cid), the same card is 'new' (profile next)."""
    f = fake_system(root)
    usb = next(c for c in scan(f) if c.reader == "usb")
    i = card_detect.identify(usb, [], cids={(usb.part, usb.uuid): CID})
    assert i.kind == "new" and i.card.cid == CID and i.cid_hash == m.Cid(bytes.fromhex(CID)).cid_hash(SALT), i
    other = next(c for c in scan(f) if c.reader == "usb")
    other.uuid = "AAAA-BBBB"      # another card in the same slot: the session CID does not apply
    assert card_detect.identify(other, [], cids={(usb.part, usb.uuid): CID}).kind == "needs_id"


def case_cli(root):
    f = fake_system(root)
    real_scan = card_detect.scan
    card_detect.scan = lambda: real_scan(f["sys"], f["mounts"], f["byu"])   # never the real cards
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            assert card_detect.main() == 0
    finally:
        card_detect.scan = real_scan
    out = buf.getvalue()
    assert "/dev/mmcblk0" in out and "/dev/sdb" in out and CID not in out, out   # the CID is never printed whole


CASES = [("scan: built-in slot and USB reader; no fixed disk, no empty slot", case_scan),
         ("not mounted", case_not_mounted),
         ("built-in slot: new card, then known; same card on USB known by its licenses", case_identify_new_then_known),
         ("USB reader without a matching profile -> needs_id", case_identify_unknown_usb),
         ("test card and a card without MAP", case_identify_test_and_other),
         ("CID read in this session (sm_cid) applies only to the same card", case_cid_from_session),
         ("diagnostics command (fake system; never prints the whole CID)", case_cli)]

if __name__ == "__main__":
    if os.name == "nt":   # card detection is Linux only (sysfs); the fake tree also needs symlinks
        print("(Windows: card detection is Linux only; skipped)\n\n0/0 cases passed")
        sys.exit(0)
    ok = 0
    for name, fn in CASES:
        with tempfile.TemporaryDirectory() as td:
            buf = io.StringIO()
            try:
                with contextlib.redirect_stdout(buf):
                    fn(Path(td))
                print(f"PASS  {name}"); ok += 1
            except BaseException:
                print(f"FAIL  {name}\n{buf.getvalue()[-3000:]}{traceback.format_exc()}")
    print(f"\n{ok}/{len(CASES)} cases passed")
    sys.exit(0 if ok == len(CASES) else 1)
