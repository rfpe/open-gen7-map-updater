#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""The window's helpers for people who are not the developer: missing system tools named with the apt line,
the notice when Mazda publishes a new app, and "Copy diagnostics" with the identifiers masked.
In-process window with simulated cards; nothing is installed, no card is touched. Skipped without a display.
Usage: python3 tests/test_gui_extras.py
"""
import contextlib
import io
import os
import sys
import tempfile
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
os.environ["MAZDA_MAP_DATA"] = tempfile.mkdtemp(prefix="mazda-test-extras-")   # never the real profiles
os.environ["MAZDA_MAP_CFG"] = os.path.join(os.environ["MAZDA_MAP_DATA"], "cfg.json")
sys.path.insert(0, str(HERE.parent))
from gen7map import card_detect, card_profile, core, diagnostics, gui, system  # noqa: E402

CID = "0941503747454E2010123456780161FD"      # synthetic, valid CRC7
H = core.Cid(bytes.fromhex(CID)).cid_hash(core.Secrets().cid_salt)
NO_DISPLAY = []


@contextlib.contextmanager
def window(cards=(), **patches):
    """The standard window on simulated cards; patches: attributes of gen7map.gui / gen7map.gui.messagebox."""
    try:
        root = gui.tk.Tk()
    except gui.tk.TclError:
        NO_DISPLAY.append(1)
        yield None
        return
    root.withdraw()
    saved = {}
    for k, v in patches.items():
        obj, name = (gui.messagebox, k[3:]) if k.startswith("mb_") else (gui.system, k[4:]) if k.startswith("sys_") \
            else (gui, k)
        saved[(obj, name)] = getattr(obj, name)
        setattr(obj, name, v)
    try:
        app = gui.StandardApp(root, scanner=lambda: [card_detect.Card(**vars(c)) for c in cards], auto=False)
        root.update()
        yield app
    finally:
        for (obj, name), v in saved.items():
            setattr(obj, name, v)
        for after_id in root.tk.call("after", "info"):
            root.after_cancel(after_id)
        root.destroy()


def known_card(root: Path) -> card_detect.Card:
    sd = root / "card"
    (sd / "MAP/map").mkdir(parents=True)
    (sd / "MAP/m7g.lcf").write_bytes(b"L" * 128)
    (sd / "MAP/map/baseversion.properties").write_text("majorVersion=26Q1\nminorVersion=20260325230702\n")
    prof, _ = card_profile.update_from_card(cid_hex=CID, cid_hash=H, product="7GEN ", area="eu",
                                            version="26Q1032523", lcfs=[b"L" * 128], map_dir=sd / "MAP")
    prof.update(available="26Q2042003")
    card_profile.save(prof)
    return card_detect.Card(dev="/dev/sdc", part="/dev/sdc1", size=31 * 10**9, reader="usb", mount=str(sd),
                            uuid="1A2B-3C4D", cid=CID)


def case_apt_line(root):
    assert system.apt_line(["fsck.vfat", "losetup", "mount", "7z"]) == "sudo apt install 7zip dosfstools mount"
    text = system.describe(["fsck.vfat"])
    assert "checking the updated image" in text and text.endswith("sudo apt install dosfstools"), text
    saved = system.shutil.which
    system.shutil.which = lambda t: None if t in ("fsck.vfat", "my7z") else "/usr/bin/" + t
    try:
        assert system.missing(sevenzip="my7z") == (["7z"] if os.name == "nt" else ["7z", "fsck.vfat"])
    finally:
        system.shutil.which = saved


def case_missing_tools_named(root):
    """A missing tool: the action refuses and says exactly what to install."""
    shown = []
    with window(sys_missing=lambda tools=None, sevenzip="7z": ["fsck.vfat"],
                mb_showerror=lambda title, msg, **k: shown.append(msg)) as app:
        if app is None:
            return
        assert app.need_tools(["fsck.vfat"], "Restore a backup") is False
    assert shown and "sudo apt install dosfstools" in shown[0] and "Restore a backup needs" in shown[0], shown


def case_update_without_image_tools(root):
    """Image-mode tools missing: the update asks before falling back to files mode; 'no' starts nothing."""
    asked = []
    card = known_card(root)

    def ask(title, msg, **k):
        asked.append(msg)
        return False
    with window([card], sys_missing=lambda tools=None, sevenzip="7z": [t for t in (tools or []) if t == "fsck.vfat"],
                mb_askyesno=ask) as app:
        if app is None:
            return
        assert app.ident.kind == "known" and app.b_main["text"] == "Update the card", (app.ident, app.b_main["text"])
        app.update()
        assert not app.busy, "nothing started"
    assert asked and "sudo apt install dosfstools" in asked[0] and "files mode" in asked[0], asked


def case_mazda_app_notice(root):
    """The core warns that Mazda published a newer app: the window says it in plain words."""
    with window() as app:
        if app is None:
            return
        assert "new version of its app" not in app.detail["text"]
        app._write("[12:00:00] WARNING: Mazda published app 2.2.0; the embedded keys are from 2.1.1. If ...\n")
        app.show()
        assert "Mazda released a new version of its app (2.2.0)" in app.detail["text"], app.detail["text"]


def case_diagnostics_masked(root):
    """Copy diagnostics: to the clipboard, shown first, and nothing that identifies the card or the user."""
    card = known_card(root)
    with window([card]) as app:
        if app is None:
            return
        app._write(f"[12:00:00] CID {CID}  CidHash {H}  volume 1A2B-3C4D  folder {Path.home()}/x\n")
        app.copy_diagnostics()
        app.root.update()
        text = app.diag_text
        assert app.root.clipboard_get() == text
    for secret in (CID, H, H[:8], "1A2B-3C4D", str(Path.home())):
        assert secret.upper() not in text.upper(), f"not masked: {secret[:4]}…"
    assert "gen7map " in text and "Card now: known, usb reader, 31 GB, map 26Q1" in text and "<hex32>" in text, text
    assert "Profile: map 26Q1032523, available 26Q2042003" in text, text


def case_mask_keeps_versions(root):
    t = diagnostics.mask("map 26Q2042003 on 2026-01-02 20260102 in /dev/sdc1, hash abcdef0123456789")
    assert "26Q2042003" in t and "20260102" in t and "/dev/sdc1" in t and "<hex16>" in t, t


def case_help_and_version(root):
    """-h and --version answer in the terminal and never open the window."""
    def no_window():
        raise AssertionError("the window was opened")
    argv, tk_class = sys.argv, gui.tk.Tk
    gui.tk.Tk = no_window
    try:
        for opt, expected in (("-h", "usage: gen7-map-gui"), ("--help", "--standard"),
                              ("--version", f"gen7-map-gui {gui.__version__}")):
            sys.argv = ["gen7-map-gui", opt]
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                assert gui.main() == 0
            assert expected in out.getvalue(), out.getvalue()
    finally:
        sys.argv, gui.tk.Tk = argv, tk_class


CASES = [("apt line and missing tools", case_apt_line),
         ("missing tool: refused with the exact apt install line", case_missing_tools_named),
         ("image-mode tools missing: update asks before files mode", case_update_without_image_tools),
         ("Mazda published a new app: said in plain words", case_mazda_app_notice),
         ("Copy diagnostics: clipboard, shown, identifiers masked", case_diagnostics_masked),
         ("masking keeps map versions, dates and devices", case_mask_keeps_versions),
         ("-h and --version do not open the window", case_help_and_version)]

if __name__ == "__main__":
    ok = 0
    for name, fn in CASES:
        for sub in ("cards", "journal"):
            d = card_profile.data_dir() / sub
            for f in d.glob("*.json") if d.is_dir() else []:
                f.unlink()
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
