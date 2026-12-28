#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""The window's standard mode: what it says and which main button it offers in each state. Opens the real
window (gui.py --self-test) with simulated cards (--cards); no network, no card. Skipped without a display.
Usage: python3 tests/test_gui_standard.py
"""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
GUI_MAIN = (f"import sys; sys.path.insert(0, {str(HERE.parent)!r}); "   # the window, as gen7-map-gui runs it
            "from gen7map.gui import main; sys.exit(main())")
os.environ["MAZDA_MAP_DATA"] = tempfile.mkdtemp(prefix="mazda-test-profiles-")   # never the real profile
os.environ["MAZDA_MAP_CFG"] = os.path.join(os.environ["MAZDA_MAP_DATA"], "no-cfg.json")   # nor the user's config
sys.path.insert(0, str(HERE.parent))
from gen7map import card_profile  # noqa: E402
from gen7map import core as m  # noqa: E402

CID = "0941503747454E2010123456780161FD"      # synthetic, valid CRC7
H = m.Cid(bytes.fromhex(CID)).cid_hash(m.Secrets().cid_salt)
OLD, NEW = "26Q1032523", "26Q2042003"
NO_DISPLAY = []


def make_card(root: Path, *, test=False, lcf=b"L" * 128, version="26Q1") -> Path:
    sd = root / "card"
    (sd / "MAP/map").mkdir(parents=True, exist_ok=True)
    (sd / "MAP/m7g.lcf").write_bytes(lcf)
    (sd / "MAP/map/baseversion.properties").write_text(
        f"majorVersion={version}\nminorVersion=20260325230702\n")
    if test:
        (sd / m.TEST_MARK).write_text(json.dumps({"cid": CID}))
    return sd


def profile(root: Path, sd: Path, **kw):
    prof, _ = card_profile.update_from_card(cid_hex=CID, cid_hash=H, product="7GEN ", area="eu", version=OLD,
                                            lcfs=[b"L" * 128], map_dir=sd / "MAP")
    prof.update(kw)
    card_profile.save(prof)


def window(root: Path, cards=None, *extra) -> dict:
    argv = [sys.executable, "-I", "-c", GUI_MAIN, "--self-test", "--standard", *extra]   # Windows: dev by default
    if cards is not None:
        f = root / "cards.json"
        f.write_text(json.dumps(cards))
        argv += ["--cards", str(f)]
    r = subprocess.run(argv, env=dict(os.environ), capture_output=True, text=True, timeout=60, encoding="utf-8")
    if "Could not open the window" in r.stdout or "tkinter is not installed" in r.stdout + r.stderr:
        NO_DISPLAY.append(1)
        return {}
    out = {ln.split(":", 1)[0]: ln.split(":", 1)[1].strip() for ln in r.stdout.splitlines() if ":" in ln}
    assert "status" in out, r.stdout + r.stderr
    return out


def usb(sd: Path, mounted=True) -> dict:
    return {"dev": "/dev/sdb", "part": "/dev/sdb1", "size": 31 * 10**9, "reader": "usb",
            "mount": str(sd) if mounted else None, "uuid": "1A2B-3C4D", "cid": None}


def reset():
    d = card_profile.data_dir()
    for sub in ("cards", "journal"):
        for f in (d / sub).glob("*.json") if (d / sub).is_dir() else []:
            f.unlink()


def case_no_card_no_profile(root):
    w = window(root, [])
    if w:
        assert w["status"].startswith("Connect the navigation SD card") and "any SD card reader" in w["detail"], w
        assert w["button"].startswith("-"), w


def case_no_card_update_available(root):
    profile(root, make_card(root), available=NEW, last_check="2099-01-01T00:00:00")
    w = window(root, [])
    if w:
        assert w["status"] == f"New map available: {NEW}" and w["button"].startswith("Download now"), w


def case_known_card_update(root):
    sd = make_card(root)
    profile(root, sd, available=NEW)
    w = window(root, [usb(sd)])
    if w:
        assert w["status"].startswith("New map available: 26Q1") and NEW in w["status"], w
        assert w["button"] == "Update the card normal", w


def case_up_to_date(root):
    sd = make_card(root, version="26Q2")
    profile(root, sd, available=m.read_map_version(sd))
    w = window(root, [usb(sd)])
    if w:
        assert w["status"].startswith("Your card is up to date") and w["button"].startswith("-"), w


def case_test_card(root):
    w = window(root, [usb(make_card(root, test=True))])
    if w:
        assert w["status"] == "This is a test card." and "Developer mode" in w["detail"], w


def case_test_card_update_allowed(root):
    """Settings > Developer mode > "Allow updating a TEST card": the standard window offers the update."""
    sd = make_card(root, test=True)
    profile(root, make_card(root / "real"), available=NEW, last_check="2099-01-01T00:00:00")
    cfg, saved = root / "cfg.json", os.environ["MAZDA_MAP_CFG"]
    cfg.write_text(json.dumps({"allow_test_update": True}))
    os.environ["MAZDA_MAP_CFG"] = str(cfg)
    try:
        w = window(root, [usb(sd)])
        if w:
            assert w["status"].startswith("TEST card: 26Q1") and NEW in w["status"], w
            assert w["button"] == "Update the test card normal" and "license" in w["detail"], w
        cfg.write_text(json.dumps({"allow_test_update": False}))
        w = window(root, [usb(sd)])
        if w:
            assert w["status"] == "This is a test card." and w["button"].startswith("-"), w
    finally:
        os.environ["MAZDA_MAP_CFG"] = saved


def case_unknown_usb(root):
    w = window(root, [usb(make_card(root, lcf=b"Z" * 128))])
    if w:
        assert w["status"] == "First time with this card." and w["button"] == "Identify the card normal", w


def case_not_mounted(root):
    w = window(root, [usb(make_card(root), mounted=False)])
    if w:
        assert w["button"] == "Open the card normal", w


def case_interrupted_update(root):
    sd = make_card(root)
    profile(root, sd, available=NEW)
    jd = card_profile.data_dir() / "journal"
    jd.mkdir(parents=True, exist_ok=True)
    (jd / f"{H}.json").write_text(json.dumps({"status": "failed", "from": OLD, "to": NEW, "mode": "image",
                                              "steps": {}}))
    w = window(root, [])
    if w:
        assert w["status"] == "An update did not finish." and "Connect the card" in w["detail"], w
    w = window(root, [usb(sd)])
    if w:
        assert w["button"] == "Continue the update normal", w


def write_image_meta(bk: Path, version: str, **meta):
    img = bk / H / f"{version}_20260101-000000" / "card.img"
    img.parent.mkdir(parents=True, exist_ok=True)
    img.write_text("x")
    Path(str(img) + ".json").write_text(json.dumps({"status": "verified", "cid_hash": H, "map": version,
                                                     "created": "2026-01-01T00:00:00", "blocks": [[0, 10, "h"]],
                                                     "size": 31 * 10**9, "volume_id": "1A2B3C4D", **meta}))


def case_restorable_backups(root):
    sd = make_card(root)
    profile(root, sd, available=NEW)
    bk = root / "bk"
    write_image_meta(bk, "25Q4101423")                                   # this card: listed
    write_image_meta(bk, "25Q3000000", test=True)                        # a test-card backup: never
    write_image_meta(bk, "25Q2000000", volume_id="5E6F7A8B", size=62 * 10**9)   # another device: not now
    cfg, saved = root / "cfg.json", os.environ["MAZDA_MAP_CFG"]
    cfg.write_text(json.dumps({"backup_dir": str(bk)}))
    os.environ["MAZDA_MAP_CFG"] = str(cfg)
    try:
        w = window(root, [usb(sd)])
    finally:
        os.environ["MAZDA_MAP_CFG"] = saved
    if w:
        assert w["backups"] == "25Q4101423", w


def case_test_card_restore(root):
    sd = make_card(root, test=True)
    profile(root, make_card(root), available=NEW, last_check="2099-01-01T00:00:00")   # the real card's profile
    bk = root / "bk"
    write_image_meta(bk, "26Q1032523")                     # untagged (older), same size and volume: listed
    write_image_meta(bk, "25Q4000000", test=True)          # tagged test: listed
    write_image_meta(bk, "25Q3000000", test=False)         # a real card's backup: never on the test card
    cfg, saved = root / "cfg.json", os.environ["MAZDA_MAP_CFG"]
    cfg.write_text(json.dumps({"backup_dir": str(bk)}))
    os.environ["MAZDA_MAP_CFG"] = str(cfg)
    try:
        w = window(root, [usb(sd)])
    finally:
        os.environ["MAZDA_MAP_CFG"] = saved
    if w:
        assert w["status"] == "This is a test card." and w["button"].startswith("-"), w   # no update here
        assert w["card_ready"] == "True", "test card: Back up now / Restore available"
        assert sorted(w["backups"].split(",")) == ["25Q4000000", "26Q1032523"], w


def case_flow_with_log_hidden(root):
    """Regression: starting a flow while the log is hidden raised TclError ("isn't packed")."""
    w = window(root, [], "--self-test-flow")
    if w:
        assert w.get("flow", "").startswith("✓"), w     # the step event reached the panel
        assert w["flow_error"] == "✗ y: fsck found problems in the image:", w   # first line only
        assert w["activity_seen"] == "True", "fsck-like step: moving bar"
        assert w["card_bar"].startswith("determinate 40") and "4/10 files" in w["card_bar"], w


def case_back_up_now_needs_open_identified_card(root):
    sd = make_card(root)
    profile(root, sd, available=NEW)
    assert window(root, [usb(sd)]).get("card_ready", "True") == "True"
    assert window(root, [usb(sd, mounted=False)]).get("card_ready", "False") == "False"
    reset()
    assert window(root, [usb(make_card(root, lcf=b"X" * 128))]).get("card_ready", "False") == "False"  # needs_id


def case_interrupted_restore(root):
    sd = make_card(root)
    profile(root, sd, available=NEW)
    jd = card_profile.data_dir() / "journal"
    jd.mkdir(parents=True, exist_ok=True)
    (jd / f"{H}.json").write_text(json.dumps({"kind": "restore", "status": "running", "from": OLD,
                                              "to": "25Q4101423", "mode": "image", "image": "/x/card.img",
                                              "steps": {}}))
    w = window(root, [usb(sd, mounted=False)])       # the interrupted write may leave it unmountable
    if w:
        assert w["status"] == "A restore did not finish." and w["button"] == "Continue restoring normal", w


def case_dev_mode_still_there(root):
    r = subprocess.run([sys.executable, "-I", "-c", GUI_MAIN, "--dev", "--self-test"],
                       env=dict(os.environ), capture_output=True, text=True, timeout=60)
    if "Could not open the window" in r.stdout:
        return
    assert "No known card" in r.stdout and "buttons:" in r.stdout, r.stdout + r.stderr


CASES = [("no card, no profile: connect it, any reader", case_no_card_no_profile),
         ("no card, update known: Download now", case_no_card_update_available),
         ("known card in a USB reader, update available: Update the card", case_known_card_update),
         ("card up to date: no button", case_up_to_date),
         ("test card: refused, points to developer mode", case_test_card),
         ("test card: update offered only when allowed in Settings", case_test_card_update_allowed),
         ("reader without CID, card not known: Identify the card", case_unknown_usb),
         ("card not mounted: Open the card", case_not_mounted),
         ("interrupted update: connect the card, then Continue", case_interrupted_update),
         ("backups: only verified images of the connected card, never test ones", case_restorable_backups),
         ("test card: no update, but its own backups can be restored", case_test_card_restore),
         ("Back up now: only for an open, identified card", case_back_up_now_needs_open_identified_card),
         ("a flow starts with the log hidden (progress panel shown)", case_flow_with_log_hidden),
         ("interrupted restore: Continue restoring, even if the card does not mount", case_interrupted_restore),
         ("--dev opens the full window", case_dev_mode_still_there)]

if __name__ == "__main__":
    ok = 0
    for name, fn in CASES:
        reset()
        with tempfile.TemporaryDirectory() as td:
            buf = io.StringIO()
            try:
                with contextlib.redirect_stdout(buf):
                    fn(Path(td))
                print(f"PASS  {name}"); ok += 1
            except BaseException:
                print(f"FAIL  {name}\n{buf.getvalue()[-3000:]}{traceback.format_exc()}")
    if NO_DISPLAY:
        print("(no display: the window was not opened)")
    print(f"\n{ok}/{len(CASES)} cases passed")
    sys.exit(0 if ok == len(CASES) else 1)
