#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""The window's "Identify the card" (StandardApp.identify_card): a USB reader that does not expose the CID, a card
with no profile. The window unmounts the card (udisksctl), reads the CID from its controller (pkexec sm_cid.py
read), mounts it again whatever happened, and the next scan finds the card by that CID.
udisksctl, pkexec and sm_cid are simulated: nothing runs, no card is touched. Skipped without a display.
Usage: python3 tests/test_identify_card.py
"""
import contextlib
import io
import os
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
os.environ["MAZDA_MAP_DATA"] = tempfile.mkdtemp(prefix="mazda-test-identify-")   # never the real profiles
os.environ["MAZDA_MAP_CFG"] = os.path.join(os.environ["MAZDA_MAP_DATA"], "no-cfg.json")
sys.path.insert(0, str(HERE.parent))
from gen7map import card_detect  # noqa: E402
from gen7map import gui  # noqa: E402

CID = "0941503747454E2010123456780161FD"      # synthetic, valid CRC7
REAL_RUN = subprocess.run
NO_DISPLAY = []


def make_card(root: Path) -> card_detect.Card:
    sd = root / "card"
    (sd / "MAP/map").mkdir(parents=True)
    (sd / "MAP/m7g.lcf").write_bytes(os.urandom(128))           # matches no profile
    (sd / "MAP/map/baseversion.properties").write_text("majorVersion=26Q1\nminorVersion=20260325230702\n")
    return card_detect.Card(dev="/dev/sdc", part="/dev/sdc1", size=31 * 10**9, reader="usb", mount=str(sd),
                            uuid="5E6F-7A8B", cid=None)


class Fake:
    """Answers for the three commands; records every call."""
    def __init__(self, unmount=0, smcid=(0, f"variant 6\nCID={CID}\n")):
        self.unmount, self.smcid, self.calls = unmount, smcid, []

    def __call__(self, cmd, **kw):
        self.calls.append(cmd)
        if cmd[:2] == ["udisksctl", "unmount"]:
            return subprocess.CompletedProcess(cmd, self.unmount, "Unmounted.\n" if not self.unmount else "",
                                               "target is busy\n" if self.unmount else "")
        if cmd[:2] == ["udisksctl", "mount"]:
            return subprocess.CompletedProcess(cmd, 0, "Mounted.\n", "")
        if any("gen7map.sm_cid" in str(c) for c in cmd):
            rc, out = self.smcid
            return subprocess.CompletedProcess(cmd, rc, out, "")
        raise AssertionError(f"unexpected command: {cmd}")

    def kinds(self):
        return ["unmount" if c[:2] == ["udisksctl", "unmount"] else "mount" if c[:2] == ["udisksctl", "mount"]
                else "sm_cid" for c in self.calls]


def run_window(root: Path, fake: Fake, *, as_root=False, confirm=True):
    """Opens the standard window on the simulated card, clicks Identify, waits for the end."""
    try:
        tk_root = gui.tk.Tk()
    except gui.tk.TclError:
        NO_DISPLAY.append(1)
        return None
    tk_root.withdraw()
    card = make_card(root)
    saved = gui.subprocess.run, gui._is_root, gui.messagebox.askokcancel, gui.system.missing
    gui.subprocess.run, gui._is_root = fake, (lambda: as_root)
    gui.system.missing = lambda tools=None, sevenzip="7z": []          # udisksctl/pkexec "installed"
    gui.messagebox.askokcancel = lambda *a, **k: confirm
    try:
        app = gui.StandardApp(tk_root, scanner=lambda: [card_detect.Card(**vars(card))], auto=False)
        tk_root.update()
        assert app.ident and app.ident.kind == "needs_id", app.ident
        assert app.b_main["text"] == "Identify the card", app.b_main["text"]
        app.identify_card()
        for _ in range(200):
            tk_root.update()
            if not app.busy:
                break
            time.sleep(0.02)
        assert not app.busy and not app.identifying, "the window is free again"
        app.scan()                       # what the 2 s timer does next
        tk_root.update()
        app.shown = {"status": app.status["text"], "detail": app.detail["text"],
                     "button": app.b_main["text"] if app.b_main.winfo_manager() else ""}
        return app
    finally:
        gui.subprocess.run, gui._is_root, gui.messagebox.askokcancel, gui.system.missing = saved
        for after_id in tk_root.tk.call("after", "info"):    # the window's timers (scan, poll)
            tk_root.after_cancel(after_id)
        tk_root.destroy()


def case_success(root):
    fake = Fake()
    app = run_window(root, fake)
    if app is None:
        return
    assert fake.kinds() == ["unmount", "sm_cid", "mount"], fake.calls
    assert fake.calls[0] == ["udisksctl", "unmount", "-b", "/dev/sdc1"] and fake.calls[2][-1] == "/dev/sdc1"
    sm = fake.calls[1]
    assert sm[0] == "pkexec" and "gen7map.sm_cid" in sm[-4] and sm[-3:] == ["read", "--dev", "/dev/sdc"], sm
    assert app.cids == {("/dev/sdc1", "5E6F-7A8B"): CID} and app.last_error == "", (app.cids, app.last_error)
    assert app.ident.kind == "new" and app.ident.card.cid == CID, app.ident   # the next check creates the profile


def case_as_root_no_pkexec(root):
    fake = Fake()
    app = run_window(root, fake, as_root=True)
    if app is None:
        return
    assert fake.calls[1][0] != "pkexec" and fake.calls[1][0] == sys.executable, fake.calls[1]


def case_controller_error(root):
    """sm_cid fails (unsupported controller): its ERROR line is shown; the card is mounted again."""
    fake = Fake(smcid=(1, "[12:00:00] ERROR: the controller did not answer the vendor command\n"))
    app = run_window(root, fake)
    if app is None:
        return
    assert fake.kinds() == ["unmount", "sm_cid", "mount"], fake.calls
    assert "did not answer the vendor command" in app.last_error and not app.cids, app.last_error
    assert app.ident.kind == "needs_id" and app.last_error in app.shown["detail"], app.shown
    assert app.shown["button"] == "Identify the card", "it can be tried again"


def case_password_cancelled(root):
    fake = Fake(smcid=(126, ""))                  # pkexec: the password dialog was dismissed
    app = run_window(root, fake)
    if app is None:
        return
    assert "password was not given" in app.last_error and fake.kinds()[-1] == "mount", (app.last_error, fake.calls)


def case_card_in_use(root):
    """Another program holds the card: nothing is sent to the controller."""
    fake = Fake(unmount=1)
    app = run_window(root, fake)
    if app is None:
        return
    assert "sm_cid" not in fake.kinds(), fake.calls
    assert "in use by another program" in app.last_error, app.last_error


def case_cancel_does_nothing(root):
    fake = Fake()
    app = run_window(root, fake, confirm=False)
    if app is None:
        return
    assert fake.calls == [] and app.ident.kind == "needs_id", fake.calls


CASES = [("CID read: unmount, pkexec sm_cid, mount again; the card becomes 'new'", case_success),
         ("already root: no pkexec", case_as_root_no_pkexec),
         ("controller error: shown in plain words, card mounted again, can retry", case_controller_error),
         ("password dialog dismissed: says so, card mounted again", case_password_cancelled),
         ("card in use: nothing sent to the controller", case_card_in_use),
         ("dialog cancelled: nothing runs", case_cancel_does_nothing)]

if __name__ == "__main__":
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
    if NO_DISPLAY:
        print("(no display: the window was not opened)")
    print(f"\n{ok}/{len(CASES)} cases passed")
    sys.exit(0 if ok == len(CASES) else 1)
