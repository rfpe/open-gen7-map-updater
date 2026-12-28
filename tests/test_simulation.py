#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Offline simulation of `update`: fake card in a temporary folder, simulated server and 7z.
Touches neither the network nor the real card.  Usage: python3 tests/test_simulation.py
"""
import argparse
import contextlib
import hashlib
import importlib.util
import io
import sys
import shutil
import subprocess
import tempfile
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
import os  # noqa: E402
os.environ["MAZDA_MAP_DATA"] = tempfile.mkdtemp(prefix="mazda-test-profiles-")   # never the real profile
sys.path.insert(0, str(HERE))
# its own copy of the core, inside the package (relative imports work): the mocks below change this copy only
spec = importlib.util.spec_from_file_location("gen7map.sim_core_copy", HERE / "gen7map" / "core.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
m.time.sleep = lambda s: None  # no waiting in the simulation

CID = (bytes.fromhex("035350") + b"7GEN " + bytes.fromhex("8012345678015101")).hex()
OLD, NEW = "25Q4101518", "26Q1032523"

NEW_FILES = {  # content of the new map's ".7z archive"
    "MAP/map/baseversion.properties": b"majorVersion=26Q1\nminorVersion=20260325230702\n",
    "MAP/map/region1.dat": b"new-1" * 100,
    "MAP/data/roads.bin": b"new-2" * 200,
    "squashfs/poi.img": b"new-3" * 50,
}
NEW_VLF = b"V" * 96
PAR = b"P" * 64

CATALOG = f"""<RESULT><CODE>0</CODE><KEY>x</KEY><KEY2>x</KEY2>
<GEN model="7.0OV"><AREA area="7GEN" name="EU"><DOWNLOAD_URL>https://cdn.invalid/</DOWNLOAD_URL>
<CONSIDER_YEAR_QUARTER>20260101</CONSIDER_YEAR_QUARTER>
<CMU version="cmu007g" range="10002">
 <YEAR yyyy="2025"><QUARTER no="4"><MAP no="1"><MAP_VERSION>{OLD}</MAP_VERSION>
  <MAP_RELEASE_DATE>20260101</MAP_RELEASE_DATE><MAP_SIZE>1GB</MAP_SIZE><CF>{OLD}.lst</CF>
  <MAP_FILE_NAME>EU{OLD}_1</MAP_FILE_NAME><MAP_FILE_SPLIT_COUNT>2</MAP_FILE_SPLIT_COUNT></MAP></QUARTER></YEAR>
 <YEAR yyyy="2026"><QUARTER no="1"><MAP no="1"><MAP_VERSION>{NEW}</MAP_VERSION>
  <MAP_RELEASE_DATE>20261001</MAP_RELEASE_DATE><MAP_SIZE>1GB</MAP_SIZE><CF>{NEW}.lst</CF>
  <MAP_FILE_NAME>EU{NEW}_1</MAP_FILE_NAME><MAP_FILE_SPLIT_COUNT>2</MAP_FILE_SPLIT_COUNT></MAP></QUARTER></YEAR>
</CMU></AREA></GEN></RESULT>"""


def lst_xml(corrupt: str | None = None) -> str:
    items = []
    for name, data in NEW_FILES.items():
        md5 = hashlib.md5(data).hexdigest() if name != corrupt else "0" * 32
        items.append(f"<CHECK_SUM><FILE_NAME>{name}</FILE_NAME><CHECK_SUM_VALUE>{md5}</CHECK_SUM_VALUE>"
                     f"<SIZE>{len(data)}</SIZE></CHECK_SUM>")
    return "<FILES>" + "".join(items) + "</FILES>"


def make_sd(root: Path) -> Path:
    sd = root / "sd"
    files = {
        "MAP/m7g.lcf": b"L" * 128,
        "MAP/m7g.vlf": b"o" * 96,
        "MAP/map/baseversion.properties": b"majorVersion=25Q4\nminorVersion=20251015180000\n",
        "MAP/map/old_region.dat": b"old" * 100,
        "MAP/obsolete/junk.bin": b"old" * 10,
        "squashfs/old_poi.img": b"old" * 30,
        "telenav_resources/not_in_list.txt": b"do not touch",
        "USER-README.txt": b"do not touch",
    }
    for rel, data in files.items():
        p = sd / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    return sd


def tree(sd: Path) -> dict[str, str]:
    return {p.relative_to(sd).as_posix(): hashlib.md5(p.read_bytes()).hexdigest()
            for p in sorted(sd.rglob("*")) if p.is_file()}


def install_mocks(cache: Path, *, auth_ok=True, test_rc=0, corrupt=None, seen=None, side_effect=None):
    seen = seen if seen is not None else []
    shutil.rmtree(m._profiles().data_dir() / "licenses", ignore_errors=True)   # each case starts without one

    def tool_version(self, ov):
        self.s.sum = "12345678"
        return "2.1.1"

    def auth(self, lcf, cid):
        assert len(lcf) == 128 and cid.zeroed_crc()[-1] == 0
        if not auth_ok:
            raise m.Fail("auth: result_code=1")
        return "TOKEN"

    def request(self, url, data, headers):
        assert url.endswith(f"{NEW}.lst") and "/7GEN/" in url, url
        return 200, lst_xml(corrupt)

    def security(self, token, ver):
        seen.append(("security", ver))
        return NEW_VLF, hashlib.md5(NEW_VLF).hexdigest()

    m.Api.tool_version = tool_version
    m.Api.auth = auth
    m.Api.info = lambda self, t: {"map_all_update_term": "2027-12-31T00:00:00.000Z", "result_code": 0}
    m.Api.sd_info = lambda self, h: (PAR, hashlib.md5(PAR).hexdigest())
    m.Api.map_info = lambda self, v: CATALOG
    m.Api.confirm = lambda self, vlf, v: True
    m.Api.security = security
    m.Api.notify = lambda self, ep, params: seen.append(("notify", ep))
    m.Api._request = request
    m.Secrets.archive_password = lambda self: "password"
    m.Secrets.decode_hex = lambda self, h: "2026-01-02T03:04:05.0000000Z"
    m.shutil.which = lambda x: "/usr/bin/7z"

    def download(self):
        d = self.cache_dir
        d.mkdir(parents=True, exist_ok=True)
        for i in range(1, self.parts + 1):
            (d / f"{self.archive_base}.{i:03d}").write_bytes(b"7z")
        seen.append(("download", self.parts))
        return d
    m.Session.download = download

    def fake_run(cmd, **kw):
        op, out = cmd[1], next((c[2:] for c in cmd if c.startswith("-o")), None)
        assert any(c == "-ppassword" for c in cmd), cmd
        if op == "l":   # like the real packages: headers not encrypted, the listing works with any password
            body = "".join(f"Path = {rel}\nFolder = -\nSize = {len(data)}\nBlock = 0\n\n"
                           for rel, data in NEW_FILES.items())
            return subprocess.CompletedProcess(cmd, 0, "Path = x.7z.001\nType = 7z\n\n----------\n" + body, "")
        if op == "t":
            assert len(cmd) == 5 and cmd[4] in NEW_FILES, f"tests one file only, not the whole package: {cmd}"
            return subprocess.CompletedProcess(cmd, test_rc, "", "Wrong password" if test_rc else "")
        if op == "x":
            for rel, data in NEW_FILES.items():
                p = Path(out) / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(data)
            if side_effect:
                side_effect(Path(out))   # a misbehaving extraction (tests of check_preserved)
            return subprocess.CompletedProcess(cmd, 0, "", "")
        raise AssertionError(cmd)
    m.subprocess.run = fake_run
    m.extract_with_progress = lambda cmd, label="Extraction": fake_run(cmd).returncode   # same fake 7z
    return seen


def args_for(sd: Path, cache: Path, **kw) -> argparse.Namespace:
    base = dict(secrets=str(HERE / "secrets.json"), cid=CID, cid_sysfs=None, expect_hash=None,
                os_version="0", cache=str(cache), verbose=False, sd=str(sd), yes=True, dry_run=False,
                force=False, no_backup=True, backup_dir=None, keep_cache=False, sevenzip="7z")
    base.update(kw)
    return argparse.Namespace(**base)


def run_case(name, fn):
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                fn(root)
            print(f"PASS  {name}")
            return True
        except Exception:
            print(f"FAIL  {name}\n{buf.getvalue()}{traceback.format_exc()}")
            return False


# ------------------------------------------------------------------ cases
def case_success(root):
    sd, cache = make_sd(root), root / "cache"
    seen = install_mocks(cache)
    m.cmd_update(args_for(sd, cache))
    t = tree(sd)
    for rel, data in NEW_FILES.items():
        assert t[rel] == hashlib.md5(data).hexdigest(), rel
    assert t["MAP/m7g.lcf"] == hashlib.md5(b"L" * 128).hexdigest(), "the LCF must be kept"
    assert t["MAP/m7g.vlf"] == hashlib.md5(NEW_VLF).hexdigest(), "new VLF written"
    assert t["MAP/m7g.par"] == hashlib.md5(PAR).hexdigest(), "PAR written"
    for gone in ("MAP/map/old_region.dat", "MAP/obsolete/junk.bin", "squashfs/old_poi.img"):
        assert gone not in t, f"{gone} should have been deleted"
    assert not (sd / "MAP/obsolete").exists(), "empty folder removed"
    assert "telenav_resources/not_in_list.txt" in t and "USER-README.txt" in t
    assert (sd / m.NAVI_RESOURCE_DIR).is_dir()
    eps = [e for k, e in seen if k == "notify"]
    assert eps == ["StartDataUpdate", "StartDataDownload", "StartMapDataUpdate", "StartDataExtract",
                   "UpdateUserData"], eps
    assert seen.index(("security", NEW)) < [i for i, s in enumerate(seen) if s == ("notify", "StartMapDataUpdate")][0], \
        "the license must be obtained before deleting anything on the card"


def case_license_saved_and_reused(root):
    """/security issues a license on every call: it is saved off the card and a retry reuses it."""
    sd, cache = make_sd(root), root / "cache"
    seen = install_mocks(cache)
    m.cmd_update(args_for(sd, cache))
    h = m.Cid(bytes.fromhex(CID)).cid_hash(m.Secrets().cid_salt)
    saved = m.license_dir(h, NEW) / "m7g.vlf"
    assert saved.read_bytes() == NEW_VLF, "license saved off the card"
    assert seen.count(("security", NEW)) == 1
    sd2 = make_sd(root / "again")                  # e.g. the first attempt failed before the card was written
    m.cmd_update(args_for(sd2, cache))
    assert seen.count(("security", NEW)) == 1, f"the retry must not ask for a new license: {seen}"
    assert (sd2 / "MAP/m7g.vlf").read_bytes() == NEW_VLF, "the saved license is written"


def _unchanged(root, expect_err, **mock):
    sd, cache = make_sd(root), root / "cache"
    before = tree(sd)
    install_mocks(cache, **mock)
    try:
        m.cmd_update(args_for(sd, cache))
        raise AssertionError("should fail")
    except m.Fail as e:
        assert expect_err in str(e), e
    assert tree(sd) == before, "the card must not have been changed"


def case_wrong_7z_password(root):
    _unchanged(root, "password does not work", test_rc=2)


def case_auth_refused(root):
    _unchanged(root, "Authentication refused", auth_ok=False)


def case_dry_run(root):
    sd, cache = make_sd(root), root / "cache"
    before = tree(sd)
    seen = install_mocks(cache)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        m.cmd_update(args_for(sd, cache, dry_run=True, yes=False))
    out = buf.getvalue()
    assert tree(sd) == before, "dry-run must not change the card"
    assert not any(k in ("security", "download") or k == "notify" for k, *_ in seen), seen
    assert "Would delete from the card : 3 files" in out, out
    assert "MAP/m7g.lcf" in out.replace("\\", "/")


def case_md5_mismatch(root):
    sd, cache = make_sd(root), root / "cache"
    install_mocks(cache, corrupt="MAP/data/roads.bin")
    try:
        m.cmd_update(args_for(sd, cache))
        raise AssertionError("should fail")
    except m.Fail as e:
        assert "MD5" in str(e)
    t = tree(sd)
    assert t["MAP/m7g.vlf"] == hashlib.md5(b"o" * 96).hexdigest(), "the VLF must NOT be replaced if verification fails"
    assert "MAP/m7g.par" not in t


def case_no_yes(root):
    sd, cache = make_sd(root), root / "cache"
    install_mocks(cache)
    try:
        m.cmd_update(args_for(sd, cache, yes=False))
        raise AssertionError("should require --yes")
    except m.Fail as e:
        assert "--yes" in str(e)


def case_wrong_cid_hash(root):
    sd, cache = make_sd(root), root / "cache"
    before = tree(sd)
    install_mocks(cache)
    try:
        m.cmd_update(args_for(sd, cache, expect_hash="0" * 32))
        raise AssertionError("should abort")
    except m.Fail as e:
        assert "CidHash differs" in str(e)
    assert tree(sd) == before


def case_virtual_sd(root):
    sd, cache = make_sd(root), root / "cache"
    (sd / m.VIRTUAL_MARK).write_text("path\tsize\tmd5\nMAP/map/old_region.dat\t5000000000\tx\n", encoding="utf-8")
    before = tree(sd)
    install_mocks(cache)
    try:
        m.cmd_update(args_for(sd, cache))
        raise AssertionError("a real update on a virtual SD should be refused")
    except m.Fail as e:
        assert "virtual SD" in str(e)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        m.cmd_update(args_for(sd, cache, dry_run=True))
    assert "(5.0 GB)" in buf.getvalue(), buf.getvalue()
    assert tree(sd) == before


def case_update_with_backup(root):
    sd, cache = make_sd(root), root / "cache"
    before = tree(sd)
    install_mocks(cache)
    m.cmd_update(args_for(sd, cache, no_backup=False, backup_dir=str(root / "bk")))   # default: with backup
    (who,) = list((root / "bk").iterdir())
    (bdir,) = list(who.iterdir())
    got = {k: v for k, v in tree(bdir).items() if k not in (m.BACKUP_MANIFEST, m.BACKUP_INFO)}
    assert got == before, "the backup must hold the WHOLE OLD card (MAP, squashfs, telenav...)"
    assert bdir.name.startswith(OLD), bdir.name


def case_backup_no_space(root):
    sd, cache = make_sd(root), root / "cache"
    before = tree(sd)
    seen = install_mocks(cache)
    real = m.shutil.disk_usage
    m.shutil.disk_usage = lambda p: real(p)._replace(free=10)
    try:
        m.cmd_update(args_for(sd, cache, no_backup=False, backup_dir=str(root / "bk")))
        raise AssertionError("no space for the backup should refuse")
    except m.Fail as e:
        assert "No space for the automatic backup" in str(e), e
    finally:
        m.shutil.disk_usage = real
    assert tree(sd) == before, "card untouched"
    assert not [x for x in seen if x[0] in ("download", "security")], f"refused before the download: {seen}"


def case_incomplete_update_redone(root):
    sd, cache = make_sd(root), root / "cache"
    install_mocks(cache, corrupt="MAP/map/region1.dat")
    try:
        m.cmd_update(args_for(sd, cache)); raise AssertionError("a wrong MD5 should fail")
    except m.Fail:
        pass
    assert (sd / m.INCOMPLETE_MARK).exists() and tree(sd)["MAP/m7g.vlf"] == hashlib.md5(b"o" * 96).hexdigest()
    buf = io.StringIO()
    install_mocks(cache)                         # the next attempt (without the defect) must REDO the update
    with contextlib.redirect_stdout(buf):
        m.cmd_update(args_for(sd, cache))
    assert "a previous update did not finish" in buf.getvalue() and "already on the latest" not in buf.getvalue()
    t = tree(sd)
    assert t["MAP/map/region1.dat"] == hashlib.md5(NEW_FILES["MAP/map/region1.dat"]).hexdigest()
    assert t["MAP/m7g.vlf"] == hashlib.md5(NEW_VLF).hexdigest() and m.INCOMPLETE_MARK not in t


def _prepare_test_card(root, marker=None):
    """Test card as docs/development.md describes it: old backup + current lcf + marker."""
    import json
    card = make_sd(root / "card_base")
    (card / "MAP/m7g.lcf").write_bytes(b"A" * 128)
    cid = m.Cid(bytes.fromhex(CID))
    (card / (marker or m.TEST_MARK)).write_text(json.dumps({"cid": cid.hex, "cid_hash": cid.cid_hash(m.Secrets().cid_salt),
                                                            "status": "ready"}), encoding="utf-8")
    lic = root / "lic"; lic.mkdir(); (lic / "m7g.lcf").write_bytes(b"A" * 128)
    return card, None, lic


def case_test_card_update(root):
    card, _bk, _lic = _prepare_test_card(root)
    cache = root / "cache"
    seen = install_mocks(cache)
    test_vlf = root / "new_license.vlf"; test_vlf.write_bytes(b"S" * 96)
    m.cmd_update(args_for(card, cache, test_card=True, test_vlf=str(test_vlf)))
    t = tree(card)
    for rel, data in NEW_FILES.items():
        assert t[rel] == hashlib.md5(data).hexdigest(), rel
    assert t["MAP/m7g.vlf"] == hashlib.md5(b"S" * 96).hexdigest(), "writes the given VLF"
    assert t["MAP/m7g.lcf"] == hashlib.md5(b"A" * 128).hexdigest(), "lcf kept"
    assert not [x for x in seen if x[0] in ("notify", "security")], f"no server at all: {seen}"
    assert (cache / "x").parent.exists() and any(cache.rglob("*.001")), "cache kept in test mode"


def _bad_extraction(root, effect, expect):
    sd, cache = make_sd(root), root / "cache"
    install_mocks(cache, side_effect=effect)
    try:
        m.cmd_update(args_for(sd, cache))
        raise AssertionError("should fail")
    except m.Fail as e:
        assert expect in str(e), e
    assert (sd / m.INCOMPLETE_MARK).exists(), "the card stays marked incomplete (the next attempt redoes it)"


def case_preserved_outside_changed(root):
    _bad_extraction(root, lambda sd: (sd / "telenav_resources/not_in_list.txt").write_bytes(b"changed"),
                    "outside the map were changed")


def case_preserved_outside_removed(root):
    _bad_extraction(root, lambda sd: (sd / "USER-README.txt").unlink(), "outside the map were removed")


def case_preserved_stray_in_map(root):
    _bad_extraction(root, lambda sd: (sd / "MAP/stray.bin").write_bytes(b"x"), "not in the official list")


def case_messages_image_vs_card(root):
    """Called by the workflow (backup already made) the update does not warn about a missing backup nor makes a
    second one; on the image (--on-image) it says 'image', not 'card'."""
    for on_image in (True, False):
        r = root / str(on_image); r.mkdir()
        sd, cache, bk = make_sd(r), r / "cache", r / "bk"
        install_mocks(cache)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            m.cmd_update(args_for(sd, cache, no_backup=False, backup_dir=str(bk), backup_done="/x/card.img",
                                  on_image=on_image, defer_registration=str(r / "pending.json")))
        out = buf.getvalue()
        assert not bk.exists(), "no second backup"
        assert "WITHOUT a backup" not in out and "already made and verified before this step (/x/card.img)" in out
        if on_image:
            assert "straight to the card" not in out and "Extracting into the image" in out, out[-1500:]
            assert "from the image (a working copy" in out and "every file in the image" in out
            assert "deferred until the card is written" in out
        else:
            assert "Extracting straight to the card" in out and "every file on the card" in out
            assert "Card updated to" in out and "deferred until the card is written" not in out


def case_removal_progress(root):
    """Deleting the old map (~44,000 tiles on a real card) reports progress the window's bar understands."""
    import re
    sd, cache = make_sd(root), root / "cache"
    for i in range(40):
        (sd / f"MAP/map/tile_{i:03d}.dat").write_bytes(b"t")
    install_mocks(cache)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        m.cmd_update(args_for(sd, cache))
    lines = [ln for ln in buf.getvalue().splitlines() if "Old map removal" in ln]
    assert lines and "100%" in lines[-1] and "files" in lines[-1], buf.getvalue()[-1500:]
    pcts = [int(ln.split("removal")[1].split("%")[0]) for ln in lines]
    assert pcts == sorted(pcts) and len(set(pcts)) == len(pcts), pcts
    prog = re.compile(r"^\[\d\d:\d\d:\d\d\] (?P<label>[^\d@\[][^%]*?)\s+(?P<pct>\d+(?:\.\d+)?)%\s+(?P<rest>.*)$")
    assert all(prog.match(ln) for ln in lines), lines   # same pattern as gui.App.PROG
    assert not any((sd / f"MAP/map/tile_{i:03d}.dat").exists() for i in range(40))


def case_preserved_ok_logged(root):
    sd, cache = make_sd(root), root / "cache"
    (sd / "MAP/m7gB.lcf").write_bytes(b"B" * 128)          # a protected file the package does not bring
    install_mocks(cache)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        m.cmd_update(args_for(sd, cache))
    # lcf, m7gB.lcf, telenav, README, and the old vlf (recorded; the update rewrites it on purpose)
    assert "OK: 5 file(s) kept" in buf.getvalue(), buf.getvalue()[-1500:]
    assert (sd / "MAP/m7gB.lcf").read_bytes() == b"B" * 128


def case_preserved_ignores_system_folders(root):
    """Windows writes into System Volume Information / $RECYCLE.BIN whenever it likes (FAT has no permissions):
    that is not the update's doing and must not fail it."""
    sd, cache = make_sd(root), root / "cache"
    (sd / "System Volume Information").mkdir()
    (sd / "System Volume Information/WPSettings.dat").write_bytes(b"old")

    def windows_meddles(out):
        (out / "System Volume Information/WPSettings.dat").write_bytes(b"new, longer")
        (out / "System Volume Information/IndexerVolumeGuid").write_bytes(b"{guid}")
        (out / "$RECYCLE.BIN").mkdir()
        (out / "$RECYCLE.BIN/desktop.ini").write_bytes(b"x")
    install_mocks(cache, side_effect=windows_meddles)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        m.cmd_update(args_for(sd, cache))
    assert "OK: 4 file(s) kept" in buf.getvalue(), buf.getvalue()[-1500:]
    assert not (sd / m.INCOMPLETE_MARK).exists(), "update finished"


def case_cid_from_sysfs_crc(root):
    """sysfs reports the CID's last byte as 01; the CidHash needs the real CRC7 byte (as the DLL computes it)."""
    real = "0941503747454E2010123456780161FD"            # synthetic, valid CRC7 (tests/test_sm_cid.py)
    f = root / "cid"; f.write_text(real[:30].lower() + "01\n")
    cid = m.read_cid(args_for(root, root, cid=None, cid_sysfs=str(f)))
    assert cid.hex == real, cid.hex
    assert cid.cid_hash(m.Secrets().cid_salt) == m.Cid(bytes.fromhex(real)).cid_hash(m.Secrets().cid_salt)
    assert m.cid_from_sysfs(real) == bytes.fromhex(real), "a correct CRC is kept"


REAL_EXTRACT = m.extract_with_progress     # install_mocks replaces it with the fake 7z


def case_extract_progress(root):
    """7z -bsp1 rewrites its percentage in place with backspaces; the helper turns it into rising 1% lines
    (the window's bar) and returns 7z's exit code."""
    fake = root / "fake7z.py"
    fake.write_text("import sys, time\n"
                    "out = sys.stdout.buffer\n"
                    "out.write(b'  0M Scan\\b\\b\\b\\b\\b\\b\\b\\b\\b')\n"
                    "for p in (0, 3, 12, 12, 40, 99, 100):\n"
                    "    out.write(('%3d%% %d - MAP/x\\b\\b\\b\\b\\b\\b\\b\\b\\b\\b\\b\\b\\b\\b' % (p, p // 25)).encode())\n"
                    "    out.flush(); time.sleep(0.02)\n"
                    "sys.exit(int(sys.argv[1]))\n")
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = REAL_EXTRACT([sys.executable, str(fake), "0"])
    lines = [ln for ln in buf.getvalue().splitlines() if "Extraction" in ln]
    pcts = [int(ln.split("Extraction")[1].split("%")[0]) for ln in lines]
    assert rc == 0 and pcts == sorted(set(pcts)) and pcts[-1] == 100 and 40 in pcts, lines
    assert "files" in lines[-1] and "left" in lines[-1], lines[-1]
    with contextlib.redirect_stdout(io.StringIO()):
        assert REAL_EXTRACT([sys.executable, str(fake), "2"]) == 2, "7z's exit code comes back"


def case_test_card_check_no_confirm(root):
    """A plain 'check' on a test card (no --test-card) must not send its license to security/confirm."""
    card, _bk, _lic = _prepare_test_card(root)
    (card / "MAP/m7g.vlf").write_bytes(b"o" * 96)
    install_mocks(root / "cache")
    sent = []
    m.Api.confirm = lambda self, vlf, v: sent.append(v) or True
    m.cmd_check(args_for(card, root / "cache"))
    assert not sent, f"test card license sent to the server: {sent}"


def case_test_card_guards(root):
    card, _backup, lic = _prepare_test_card(root, marker=m.TEST_MARKS[1])   # card marked with the old name
    cache = root / "cache"
    install_mocks(cache)
    before = tree(card)
    try:  # normal update on the test card
        m.cmd_update(args_for(card, cache)); raise AssertionError("normal update on the test card")
    except m.Fail as e:
        assert "TEST CARD" in str(e), e
    real = make_sd(root / "real")
    try:  # --test-card on a card without a marker (the real one)
        m.cmd_update(args_for(real, cache, test_card=True, test_vlf=str(lic / "m7g.lcf")))
        raise AssertionError("--test-card on the real card")
    except m.Fail as e:
        assert "Never use it on the real card" in str(e), e
    other = "0941503747454E2010123456780161FD"
    vlf = root / "v.vlf"; vlf.write_bytes(b"S" * 96)
    try:  # another CID
        m.cmd_update(args_for(card, cache, cid=other, test_card=True, test_vlf=str(vlf)))
        raise AssertionError("a CID other than the prepared one should be refused")
    except m.Fail as e:
        assert "is not the same one" in str(e), e
    no_mark = lambda d: {k: v for k, v in d.items() if k not in m.TEST_MARKS}   # the marker keeps the preparation date
    assert no_mark(tree(card)) == no_mark(before), "test card not changed"
    assert tree(real) == tree(make_sd(root / "real2")), "real card not changed"


if __name__ == "__main__":
    results = []
    for name, fn in [("full update", case_success),
                     ("wrong 7z password -> card untouched", case_wrong_7z_password),
                     ("authentication refused -> card untouched", case_auth_refused),
                     ("CidHash does not match -> card untouched", case_wrong_cid_hash),
                     ("--dry-run changes nothing", case_dry_run),
                     ("MD5 mismatch -> license not written", case_md5_mismatch),
                     ("without --yes it refuses", case_no_yes),
                     ("virtual SD: dry-run only, sizes from its list", case_virtual_sd),
                     ("update that failed midway is REDONE (not 'already up to date')", case_incomplete_update_redone),
                     ("update: AUTOMATIC full backup before deleting", case_update_with_backup),
                     ("update: no space for the backup -> refuses before anything", case_backup_no_space),
                     ("update called by the workflow: backup already made; image vs card wording",
                      case_messages_image_vs_card),
                     ("license: saved off the card, reused on a retry", case_license_saved_and_reused),
                     ("test card: update without the server", case_test_card_update),
                     ("test card: guards (real vs test, old marker name)", case_test_card_guards),
                     ("test card: check never sends its license to confirm", case_test_card_check_no_confirm),
                     ("preserved: a file outside the map changed -> fails", case_preserved_outside_changed),
                     ("preserved: a file outside the map removed -> fails", case_preserved_outside_removed),
                     ("preserved: stray file left in the map folders -> fails", case_preserved_stray_in_map),
                     ("preserved: licenses and other folders kept, logged", case_preserved_ok_logged),
                     ("preserved: Windows system folders are ignored", case_preserved_ignores_system_folders),
                     ("CID from sysfs: CRC7 byte recomputed (kernel reports 01)", case_cid_from_sysfs_crc),
                     ("extraction progress: 7z's in-place percentages become rising lines", case_extract_progress),
                     ("old map removal reports progress (window's bar)", case_removal_progress)]:
        results.append(run_case(name, fn))
    print(f"\n{sum(results)}/{len(results)} cases passed")
    raise SystemExit(0 if all(results) else 1)
