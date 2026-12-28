#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Card profile, check/download without the card, and the backup catalog.
Simulated server and 7z (those from test_simulation); profiles in a temporary folder.
Usage: python3 tests/test_profile.py
"""
import contextlib
import hashlib
import importlib.util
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
spec = importlib.util.spec_from_file_location("sim", HERE / "test_simulation.py")
sim = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sim)
m = sim.m
sys.path.insert(0, str(HERE.parent))
from gen7map import card_profile  # noqa: E402

CID = sim.CID
REAL_RUN = subprocess.run      # the mocks replace subprocess.run; the GUI test needs the real one


def setup(root: Path):
    os.environ["MAZDA_MAP_DATA"] = str(root / "data")
    os.environ["MAZDA_MAP_CFG"] = str(root / "no-cfg.json")     # never the user's configuration
    card_profile.OFFICIAL_BACKUP_ROOTS = (root / "official",)
    sd, cache = sim.make_sd(root), root / "cache"
    seen = sim.install_mocks(cache)
    auths = []
    orig_auth = m.Api.auth

    def auth(self, lcf, cid):
        auths.append(lcf)
        return orig_auth(self, lcf, cid)
    m.Api.auth = auth
    m.Api.confirm = lambda self, vlf, v: seen.append(("confirm", v)) or True
    return sd, cache, seen, auths


def cid_hash():
    return m.Cid(bytes.fromhex(CID)).cid_hash(m.Secrets().cid_salt)


def case_check_creates_profile(root):
    sd, cache, seen, _ = setup(root)
    m.cmd_check(sim.args_for(sd, cache))
    pr = card_profile.load(cid_hash())
    assert pr and pr["version"] == sim.OLD and pr["available"] == sim.NEW, pr
    assert pr["lcfs"] == [(b"L" * 128).hex()] and pr["cid"] == CID.upper(), pr
    assert pr["vlf_md5"] == hashlib.md5(b"o" * 96).hexdigest() and pr["deadline"] == "2027-12-31", pr
    assert "UPDATE AVAILABLE" in card_profile.status_line(pr), card_profile.status_line(pr)


def case_check_without_card(root):
    sd, cache, seen, auths = setup(root)
    m.cmd_check(sim.args_for(sd, cache))
    seen.clear(); auths.clear()
    import shutil
    shutil.rmtree(sd)                                   # the card "stayed in the car"
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        m.cmd_check(sim.args_for("", cache, cid=None))
    out = buf.getvalue()
    assert "No card connected" in out and "UPDATE AVAILABLE" in out, out
    assert auths == [b"L" * 128], "authenticates with the lcf saved in the profile"
    assert not [x for x in seen if x[0] == "confirm"], "without the card no license is confirmed"


def case_download_without_card(root):
    sd, cache, seen, _ = setup(root)
    m.cmd_check(sim.args_for(sd, cache))
    seen.clear()
    m.cmd_download(sim.args_for("", cache, cid=None))
    assert ("notify", "StartDataDownload") in seen and ("download", 2) in seen, seen
    assert any((cache / cid_hash() / sim.NEW).glob("*.001")), "packages in the cache"


def case_update_saves_profile(root):
    sd, cache, seen, _ = setup(root)
    m.cmd_update(sim.args_for(sd, cache))
    pr = card_profile.load(cid_hash())
    assert pr["version"] == sim.NEW and pr["history"][-1]["version"] == sim.NEW, pr
    assert pr["vlf_md5"] == hashlib.md5(sim.NEW_VLF).hexdigest(), "new license in the profile"
    assert "up to date" in card_profile.status_line({**pr, "available": sim.NEW}), pr
    seen.clear()
    m.cmd_check(sim.args_for(sd, cache))
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        m.cmd_check(sim.args_for(sd, cache))
    assert "WARNING: the card changed" not in buf.getvalue(), "the update itself does not count as an external change"


def case_card_changed_outside(root):
    sd, cache, seen, _ = setup(root)
    m.cmd_check(sim.args_for(sd, cache))
    (sd / "MAP/m7g.vlf").write_bytes(b"x" * 96)          # someone touched it (e.g. the dealer)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        m.cmd_check(sim.args_for(sd, cache))
    assert "WARNING: the card changed since this app last read it: license m7g.vlf changed" in buf.getvalue()


def case_test_card_does_not_save_profile(root):
    setup(root)
    card, _bk, _lic = sim._prepare_test_card(root)
    vlf = root / "v.vlf"; vlf.write_bytes(b"S" * 96)
    m.cmd_update(sim.args_for(card, root / "cache", test_card=True, test_vlf=str(vlf)))
    virt = sim.make_sd(root / "virtual"); (virt / m.VIRTUAL_MARK).write_text("")
    m.cmd_check(sim.args_for(virt, root / "cache"))
    assert card_profile.all_profiles() == [], "test card and virtual SD must not overwrite the real profile"


def case_no_profile_and_several(root):
    sd, cache, _, _ = setup(root)
    try:
        m.cmd_check(sim.args_for("", cache, cid=None)); raise AssertionError("no profile should fail")
    except m.Fail as e:
        assert "No known card" in str(e), e
    m.cmd_check(sim.args_for(sd, cache))
    other = dict(card_profile.load(cid_hash()), cid_hash="ffff" + "0" * 28, nickname="other")
    card_profile.save(other)
    try:
        m.cmd_check(sim.args_for("", cache, cid=None)); raise AssertionError("two profiles without --profile")
    except m.Fail as e:
        assert "More than one known card" in str(e) and "ffff0000 (other)" in str(e), e
    m.cmd_check(sim.args_for("", cache, cid=None, profile=cid_hash()[:6]))


def case_catalog(root):
    sd, cache, _, _ = setup(root)
    bk = root / "bk"
    m.cmd_update(sim.args_for(sd, cache, no_backup=False, backup_dir=str(bk)))
    (off := root / "official/MapUpdateGlobalAdv/BkupData" / cid_hash() / "24Q4101423_20260102030405" / "MAP").mkdir(
        parents=True)
    (root / "official/MapUpdateGlobalAdv/BkupData" / ("e" * 32) / "23Q1_20230101000000" / "MAP").mkdir(parents=True)
    items = card_profile.catalog(cid_hash(), bk)
    assert [(b["source"], b["map"]) for b in items] == [("this app", sim.OLD), ("official app", "24Q4101423")], items
    assert items[0]["verified"] and items[1]["date"] == "2026-01-02 03:04", items
    info = json.loads((Path(items[0]["path"]) / "backup.json").read_text(encoding="utf-8"))
    assert info["cid_hash"] == cid_hash() and Path(items[0]["path"]).parent.name == cid_hash(), info
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        m.main(["--backup-dir", str(bk), "backups"])
        m.main(["profiles"])
    assert "official app" in buf.getvalue() and "up to date" in buf.getvalue(), buf.getvalue()


def case_gui(root):
    setup(root)
    run = lambda: REAL_RUN([sys.executable, "-I", "-c", GUI_MAIN, "--dev", "--self-test"],
                                 env=dict(os.environ), capture_output=True, text=True, timeout=60)
    r = run()
    if "Could not open the window" in r.stdout or "tkinter is not installed" in r.stdout + r.stderr:
        print("(no display/tkinter: GUI not tested)"); return
    assert "No known card" in r.stdout and "disabled disabled" in r.stdout, r.stdout + r.stderr
    card_profile.save({"cid": CID.upper(), "cid_hash": cid_hash(), "version": sim.OLD, "available": sim.NEW,
                       "deadline": "2027-12-31", "lcfs": []})
    r = run()
    assert "UPDATE AVAILABLE" in r.stdout and "normal normal" in r.stdout, r.stdout + r.stderr
    r = REAL_RUN([sys.executable, "-I", "-c", GUI_MAIN, "--dev", "--self-test", "--self-test-flow"],
                 env=dict(os.environ), capture_output=True, text=True, timeout=60, encoding="utf-8")
    assert "step: ✓ Check the card" in r.stdout and "bars: 45.0 30.0" in r.stdout, r.stdout + r.stderr


CASES = [("check with the card creates the profile", case_check_creates_profile),
         ("check WITHOUT the card uses the profile (no license confirmation)", case_check_without_card),
         ("download WITHOUT the card fills the cache", case_download_without_card),
         ("update saves the new version in the profile", case_update_saves_profile),
         ("card changed outside the app -> warning", case_card_changed_outside),
         ("test card / virtual SD do not save a profile", case_test_card_does_not_save_profile),
         ("no profile / several profiles / --profile", case_no_profile_and_several),
         ("catalog: backups from this app and from the official one", case_catalog),
         ("GUI: profile state and the flow progress panel", case_gui)]

if __name__ == "__main__":
    ok = 0
    for name, fn in CASES:
        with tempfile.TemporaryDirectory() as td:
            buf = io.StringIO()
            try:
                with contextlib.redirect_stdout(buf):
                    fn(Path(td))
                print(f"PASS  {name}"); ok += 1
            except Exception:
                print(f"FAIL  {name}\n{buf.getvalue()[-3000:]}{traceback.format_exc()}")
    print(f"\n{ok}/{len(CASES)} cases passed")
    sys.exit(0 if ok == len(CASES) else 1)
