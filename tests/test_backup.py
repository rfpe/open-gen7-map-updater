# SPDX-License-Identifier: GPL-3.0-or-later
"""Full backup and restore, in temporary folders (no card)."""
import hashlib, os, shutil, sys, tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from gen7map import core as m  # noqa: E402

ok = total = 0
def check(name, cond):
    global ok, total; total += 1; ok += bool(cond); print(("PASS  " if cond else "FAIL  ") + name)

def tree(root, skip=(m.BACKUP_MANIFEST, m.BACKUP_INFO)):
    return {p.relative_to(root).as_posix(): hashlib.md5(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file() and p.name not in skip
            and "System Volume Information" not in p.parts}

root = Path(tempfile.mkdtemp())
card = root / "card"
files = {"MAP/m7g.lcf": b"L" * 128, "MAP/m7g.vlf": b"V" * 96,
         "MAP/map/baseversion.properties": b"majorVersion=26Q1\nminorVersion=20260325230702\n",
         "squashfs/index_1.sfs": os.urandom(300_000), "telenav_resources/tasdk/tmc.db": os.urandom(5000),
         "$TXRAJNL.DAT": b"$TXRAJNL" + bytes(1000), "System Volume Information/IndexerVolumeGuid": b"x"}
for k, v in files.items():
    (card / k).parent.mkdir(parents=True, exist_ok=True); (card / k).write_bytes(v)
orig = tree(card)

# 1) full backup
dest = root / "bk" / "one"
m.full_backup(card, dest)
check("backup has ALL folders (MAP, squashfs, telenav, journal) and no system folder", tree(dest) == orig)
man = m.read_manifest(dest / m.BACKUP_MANIFEST)
check("manifest with the MD5 of every file", len(man) == len(orig) and all(man[k][1] == v for k, v in orig.items()))

# 2) resume: lose one file and its manifest line -> only that one is copied again
lines = (dest / m.BACKUP_MANIFEST).read_text(encoding="utf-8").splitlines()
(dest / m.BACKUP_MANIFEST).write_text("\n".join(l for l in lines if "index_1" not in l) + "\n", encoding="utf-8")
(dest / "squashfs/index_1.sfs").unlink()
copied = []
real = m.copy_hash; m.copy_hash = lambda a, b: copied.append(a.name) or real(a, b)
m.full_backup(card, dest)
m.copy_hash = real
check("resume copies only what was missing", copied == ["index_1.sfs"] and tree(dest) == orig)

# 3) verification detects a corrupted backup
try:
    # pretend the file was already copied (same size) but with wrong content
    (dest / "telenav_resources/tasdk/tmc.db").write_bytes(b"\0" * 5000)
    m.full_backup(card, dest); check("backup verification detects a corrupted file", False)
except m.Fail as e:
    check("backup verification detects a corrupted file", "do not match" in str(e))

# 4) full restore onto an empty card
new = root / "new"; new.mkdir(); (new / "System Volume Information").mkdir()
m.full_backup(card, root / "bk" / "two")
m.restore_backup(root / "bk" / "two", new)
check("restore leaves the card identical to the original", tree(new) == orig)

# 5) --clean deletes what is not in the backup; restoring an official app backup (no manifest)
(new / "junk.txt").write_bytes(b"junk"); (new / "MAP/map/old.dat").write_bytes(b"v")
official = root / "BkupData" / "24Q4"
shutil.copytree(card, official, ignore=shutil.ignore_patterns("System Volume Information"))
m.restore_backup(official, new, clean=True)
check("restore --clean + official backup (no manifest): identical card", tree(new) == orig)
check("system folder kept by --clean", (new / "System Volume Information").is_dir())

# 6) restore verification detects a write error on the card
real = m.copy_hash
def bad_copy(a, b):
    h = real(a, b)
    if a.name == "index_1.sfs":
        b.write_bytes(b"\0" * a.stat().st_size)   # the "card" wrote it wrong
    return h
m.copy_hash = bad_copy
try:
    m.restore_backup(root / "bk" / "two", new, clean=True); check("restore detects a bad write on the card", False)
except m.Fail as e:
    check("restore detects a bad write on the card", "differ from the backup" in str(e))
m.copy_hash = real

# 7) not enough space is detected before copying
real_du = m.shutil.disk_usage
m.shutil.disk_usage = lambda p: real_du(p)._replace(free=10)
try:
    m.full_backup(card, root / "bk" / "three"); check("lack of space detected before copying", False)
except m.Fail as e:
    check("lack of space detected before copying", "not enough space" in str(e))
m.shutil.disk_usage = real_du
# 8) restore makes an automatic backup of the current card before overwriting it
import argparse
target = root / "target"; shutil.copytree(card, target)
(target / "MAP/map/only_on_target.dat").write_bytes(b"data that would be lost")
bkdir = root / "autobk"
m.cmd_restore(argparse.Namespace(sd=str(target), from_=str(root / "bk" / "two"), yes=True, clean=True,
                                 no_verify=False, no_backup=False, backup_dir=str(bkdir)))
(auto,) = list((bkdir / m.BEFORE_RESTORE).iterdir())
check("restore: automatic backup of the card BEFORE overwriting it",
      (auto / "MAP/map/only_on_target.dat").read_bytes() == b"data that would be lost" and tree(target) == orig)
print(f"\n{ok}/{total} cases passed")
