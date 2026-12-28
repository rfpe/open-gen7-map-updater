#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""The image-mode engine, with synthetic FAT32 cards (files, not devices).
Touches no card at all. Mounting (losetup/mount/fsck) only runs on Linux and is not tested here.
Usage: python3 tests/test_disk_image.py
"""
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from gen7map import disk_image  # noqa: E402

REAL_RUN = subprocess.run
BPS, SPC, RSVD, PART_LBA = 512, 8, 32, 2048
CL = BPS * SPC                     # 4 KiB clusters


# ---------------------------------------------------------------- synthetic FAT32 card
def make_card(path: Path, size_mb=48, files=None, mbr=True, volume_id=0x1234ABCD, seed=1):
    """Creates a FAT32 'card' with junk in the free clusters and fragmented files. Returns the geometry."""
    rnd = random.Random(seed)
    size = size_mb << 20
    part_off = PART_LBA * BPS if mbr else 0
    totsec = (size - part_off) // BPS
    fatsz = 1
    for _ in range(3):
        n = (totsec - RSVD - 2 * fatsz) // SPC
        fatsz = ((n + 2) * 4 + BPS - 1) // BPS
    n = (totsec - RSVD - 2 * fatsz) // SPC
    fat_off = part_off + RSVD * BPS
    data_off = fat_off + 2 * fatsz * BPS
    buf = bytearray(rnd.randbytes(size))           # "old data" everywhere
    buf[0:data_off] = bytes(data_off)
    if mbr:
        e = bytearray(16); e[4] = 0x0C
        e[8:12] = PART_LBA.to_bytes(4, "little"); e[12:16] = totsec.to_bytes(4, "little")
        buf[0x1BE:0x1CE] = e; buf[0x1FE:0x200] = b"\x55\xAA"
    bs = bytearray(512)
    bs[0:3] = b"\xEB\x58\x90"; bs[3:11] = b"MSWIN4.1"
    bs[0x0B:0x0D] = BPS.to_bytes(2, "little"); bs[0x0D] = SPC
    bs[0x0E:0x10] = RSVD.to_bytes(2, "little"); bs[0x10] = 2
    bs[0x20:0x24] = totsec.to_bytes(4, "little"); bs[0x24:0x28] = fatsz.to_bytes(4, "little")
    bs[0x2C:0x30] = (2).to_bytes(4, "little"); bs[0x42] = 0x29
    bs[0x43:0x47] = volume_id.to_bytes(4, "little"); bs[0x47:0x52] = b"MAZDA      "; bs[0x52:0x5A] = b"FAT32   "
    bs[0x1FE:0x200] = b"\x55\xAA"
    buf[part_off:part_off + 512] = bs
    fat = [0] * (n + 2)
    fat[0], fat[1], fat[2] = 0x0FFFFFF8, 0x0FFFFFFF, 0x0FFFFFFF          # cluster 2 = root
    root = bytearray(CL)
    files = files if files is not None else default_files()
    nxt, ent = 3, 0
    for name, (data, gap) in files.items():
        nxt += gap                                    # holes between files (fragmentation)
        k = max(1, (len(data) + CL - 1) // CL)
        chain = []
        for i in range(k):
            if i == k // 2 and gap:                   # splits the file in two pieces
                nxt += gap
            chain.append(nxt); nxt += 1
        for a, b in zip(chain, chain[1:] + [None]):
            fat[a] = b if b else 0x0FFFFFFF
        for i, c in enumerate(chain):
            piece = data[i * CL:(i + 1) * CL]
            o = data_off + (c - 2) * CL
            buf[o:o + CL] = piece.ljust(CL, b"\0")
        d = bytearray(32)
        d[0:11] = name.encode().ljust(11)[:11]; d[11] = 0x20
        d[0x14:0x16] = (chain[0] >> 16).to_bytes(2, "little"); d[0x1A:0x1C] = (chain[0] & 0xFFFF).to_bytes(2, "little")
        d[0x1C:0x20] = len(data).to_bytes(4, "little")
        root[32 * ent:32 * ent + 32] = d; ent += 1
    fat[n + 1 - 5] = 0x0FFFFFF7                       # a bad cluster: left out
    fat_b = b"".join(x.to_bytes(4, "little") for x in fat).ljust(fatsz * BPS, b"\0")
    buf[fat_off:fat_off + len(fat_b)] = fat_b
    buf[fat_off + fatsz * BPS:fat_off + fatsz * BPS + len(fat_b)] = fat_b
    buf[data_off:data_off + CL] = root
    path.write_bytes(bytes(buf))
    return {"data_off": data_off, "n": n, "fat_off": fat_off, "fatsz": fatsz, "last": nxt, "size": size}


def default_files():
    r = random.Random(7)
    return {"LCF     DAT": (r.randbytes(128), 0), "MAP1    BIN": (r.randbytes(300_000), 400),
            "MAP2    BIN": (r.randbytes(2_500_000), 600), "VLF     DAT": (r.randbytes(96), 10)}


def read_files(path: Path) -> dict:
    """Minimal FAT32 reader (root only, 8.3 names): proves the file system is readable."""
    d = disk_image.Dev(path)
    try:
        lay = disk_image.read_layout(d)
        bs = d.read(lay.part_offset, 512)
        fat_off = lay.part_offset + disk_image._u16(bs, 0x0E) * disk_image._u16(bs, 0x0B)
        fat = d.read(fat_off, (lay.clusters + 2) * 4 + 511 & ~511)
        nxt = lambda c: int.from_bytes(fat[c * 4:c * 4 + 4], "little") & 0x0FFFFFFF
        root = d.read(lay.data_offset, lay.cluster)
        out = {}
        for i in range(0, len(root), 32):
            e = root[i:i + 32]
            if e[0] == 0:
                break
            c = (disk_image._u16(e, 0x14) << 16) | disk_image._u16(e, 0x1A)
            sz = disk_image._u32(e, 0x1C)
            data = bytearray()
            while c < 0x0FFFFFF8 and len(data) < sz:
                data += d.read(lay.data_offset + (c - 2) * lay.cluster, lay.cluster)
                c = nxt(c)
            out[e[:8].decode().strip()] = bytes(data[:sz])
        return out
    finally:
        d.close()


def rewrite_file(img: Path, name: str, new: bytes) -> None:
    """'Update' without mounting: replaces a file's content in place (same clusters, same size)."""
    d = disk_image.Dev(img, write=True)
    try:
        lay = disk_image.read_layout(d)
        bs = d.read(lay.part_offset, 512)
        fat_off = lay.part_offset + disk_image._u16(bs, 0x0E) * disk_image._u16(bs, 0x0B)
        fat = d.read(fat_off, (lay.clusters + 2) * 4 + 511 & ~511)
        root = d.read(lay.data_offset, lay.cluster)
        for i in range(0, len(root), 32):
            e = root[i:i + 32]
            if e[:8].decode().strip() == name:
                c, pos = (disk_image._u16(e, 0x14) << 16) | disk_image._u16(e, 0x1A), 0
                while c < 0x0FFFFFF8 and pos < len(new):
                    d.write(lay.data_offset + (c - 2) * lay.cluster, new[pos:pos + lay.cluster].ljust(lay.cluster, b"\0"))
                    pos += lay.cluster
                    c = int.from_bytes(fat[c * 4:c * 4 + 4], "little") & 0x0FFFFFFF
                return
        raise AssertionError(name)
    finally:
        d.close()


class Flaky(disk_image.Dev):
    """Device that fails on read number k (card removed) or corrupts a write."""
    def __init__(self, path, write=False, fail_read_at=None, corrupt_write_at=None):
        super().__init__(path, write)
        self.reads, self.fail_read_at, self.corrupt_write_at, self.writes = 0, fail_read_at, corrupt_write_at, 0

    def read(self, off, n):
        self.reads += 1
        if self.fail_read_at and self.reads == self.fail_read_at:
            raise disk_image.Fail("card removed (simulated)")
        return super().read(off, n)

    def write(self, off, data):
        self.writes += 1
        if self.corrupt_write_at and self.writes == self.corrupt_write_at:
            data = bytes([data[0] ^ 0xFF]) + data[1:]
        super().write(off, data)


def covered(ranges, off, n):
    return any(o <= off and off + n <= o + ln for o, ln in ranges)


# ---------------------------------------------------------------- cases
def case_layout(root):
    card = root / "card.bin"
    g = make_card(card)
    d = disk_image.Dev(card)
    lay = disk_image.read_layout(d)
    d.close()
    assert lay.fs == "FAT32" and lay.volume_id == "1234ABCD" and lay.label == "MAZDA", lay
    assert lay.part_offset == PART_LBA * BPS and lay.data_offset == g["data_off"], lay
    files = read_files(card)
    assert files["MAP2"] == default_files()["MAP2    BIN"][0], "test reader ok"
    assert covered(lay.ranges, 0, g["data_off"]), "MBR, boot sector and FATs are included"
    assert lay.used_bytes < 0.25 * g["size"], f"only what is in use: {lay.used_bytes} of {g['size']}"
    far = g["data_off"] + (g["n"] - 200) * CL
    assert not covered(lay.ranges, far, CL), "free cluster at the end is not included"
    bad = g["data_off"] + (g["n"] + 1 - 5 - 2) * CL
    assert not covered(lay.ranges, bad, CL), "bad cluster is not included"


def case_read_and_verify(root):
    card, img = root / "card.bin", root / "bk" / "card.img"
    g = make_card(card)
    d = disk_image.Dev(card)
    meta = disk_image.read_image(d, img, extra={"cid_hash": "ab" * 16})
    d.close()
    meta = disk_image.verify_image(img)
    assert meta["status"] == "verified" and meta["cid_hash"] == "ab" * 16 and meta["volume_id"] == "1234ABCD"
    assert img.stat().st_size == g["size"], "image with the size of the card"
    src, dst = card.read_bytes(), img.read_bytes()
    for off, n, _ in meta["blocks"]:
        assert src[off:off + n] == dst[off:off + n], hex(off)
    far = g["data_off"] + (g["n"] - 200) * CL
    assert dst[far:far + CL] == bytes(CL) != src[far:far + CL], "junk in free clusters is not copied"
    assert read_files(img) == read_files(card), "the image is a complete file system"
    if os.name == "nt":   # really sparse: takes only what was written
        import ctypes
        hi = ctypes.c_ulong(0)
        lo = ctypes.windll.kernel32.GetCompressedFileSizeW(str(img), ctypes.byref(hi))
        alloc = (hi.value << 32) + (lo & 0xFFFFFFFF)
        assert alloc < g["size"] / 2, f"sparse: takes {alloc} of {g['size']}"


def case_resume(root):
    card, img = root / "card.bin", root / "card.img"
    make_card(card, size_mb=160, files={"BIG     BIN": (random.Random(3).randbytes(140 << 20), 0)})
    d = Flaky(card, fail_read_at=5)          # reads 1-3: layout; 4: 1st block; 5: fails
    try:
        disk_image.read_image(d, img); raise AssertionError("should have failed")
    except disk_image.Fail:
        pass
    d.close()
    meta = disk_image.load_meta(img)
    done = [b for b in meta["blocks"] if b[2]]
    assert meta["status"] == "copying" and done, "the first block was recorded"
    d = Flaky(card)
    disk_image.read_image(d, img)
    reads = d.reads
    d.close()
    assert len(done) == 1 and reads == len(meta["blocks"]) - 1, f"resumed without re-reading what it had ({reads})"
    disk_image.verify_image(img)
    assert read_files(img) == read_files(card)


def case_corrupted_image(root):
    card, img = root / "card.bin", root / "card.img"
    make_card(card)
    d = disk_image.Dev(card); disk_image.read_image(d, img); d.close()
    meta = disk_image.load_meta(img)
    off = meta["blocks"][-1][0] + 10
    with open(img, "r+b") as f:
        f.seek(off); b = f.read(1); f.seek(off); f.write(bytes([b[0] ^ 1]))
    try:
        disk_image.verify_image(img); raise AssertionError("corruption not detected")
    except disk_image.Fail as e:
        assert "do not match" in str(e), e


def _updated_image(root):
    card, img = root / "card.bin", root / "card.img"
    make_card(card)
    d = disk_image.Dev(card); disk_image.read_image(d, img); d.close()
    disk_image.verify_image(img)
    work = root / "work.img"
    shutil.copyfile(img, work); shutil.copyfile(disk_image.meta_path(img), disk_image.meta_path(work))
    new = random.Random(99).randbytes(2_500_000)
    rewrite_file(work, "MAP2", new)
    meta = disk_image.rehash_from_image(work)
    meta["status"] = "updated"; disk_image.save_meta(work, meta)
    return card, img, work, new


def case_write(root):
    card, img, work, new = _updated_image(root)
    before = card.read_bytes()
    d = disk_image.Dev(card, write=True)
    disk_image.write_image(work, d)
    d.close()
    files = read_files(card)
    assert files["MAP2"] == new and files["MAP1"] == default_files()["MAP1    BIN"][0], "card with the new map"
    after = card.read_bytes()
    meta = disk_image.load_meta(work)
    outside = [i for i in range(0, len(before), 512) if before[i:i + 512] != after[i:i + 512]
            and not covered([(o, n) for o, n, _ in meta["blocks"]], i, 512)]
    assert not outside, f"wrote outside the blocks in use: {outside[:3]}"
    d = disk_image.Dev(card, write=True)   # putting the backup back also works
    disk_image.write_image(img, d)
    d.close()
    assert read_files(card) == read_files(img), "restored the backup image"


def case_write_error(root):
    card, img, work, _ = _updated_image(root)
    d = Flaky(card, write=True, corrupt_write_at=2)
    try:
        disk_image.write_image(work, d); raise AssertionError("corrupted write not detected")
    except disk_image.Fail as e:
        assert "do not match" in str(e) and "backup image is still intact" in str(e), e
    d.close()
    disk_image.verify_image(img)               # backup intact
    d = disk_image.Dev(card, write=True)       # and writing again fixes it
    disk_image.write_image(work, d)
    d.close()


def case_other_card(root):
    card, img, work, _ = _updated_image(root)
    other = root / "other.bin"
    make_card(other, volume_id=0x0BADF00D)
    before = other.read_bytes()
    d = disk_image.Dev(other, write=True)
    try:
        disk_image.write_image(work, d); raise AssertionError("wrote to another card")
    except disk_image.Fail as e:
        assert "volume serial number differs" in str(e), e
    d.close()
    bigger = root / "bigger.bin"
    make_card(bigger, size_mb=64)
    d = disk_image.Dev(bigger, write=True)
    try:
        disk_image.write_image(work, d); raise AssertionError("wrote to a card of another size")
    except disk_image.Fail as e:
        assert "card size" in str(e), e
    d.close()
    assert other.read_bytes() == before, "the other card was not touched"
    meta = disk_image.load_meta(work)
    meta["status"] = "copying"; disk_image.save_meta(work, meta)
    d = disk_image.Dev(card, write=True)
    try:
        disk_image.write_image(work, d); raise AssertionError("wrote an unverified image")
    except disk_image.Fail as e:
        assert "only a verified image is written" in str(e), e
    d.close()


def case_image_changed_afterwards(root):
    card, img, work, _ = _updated_image(root)
    meta = disk_image.load_meta(work)
    with open(work, "r+b") as f:
        f.seek(meta["blocks"][-1][0] + 5); f.write(b"!")
    d = disk_image.Dev(card, write=True)
    try:
        disk_image.write_image(work, d); raise AssertionError("wrote a changed image")
    except disk_image.Fail as e:
        assert "the image changed" in str(e), e
    d.close()


def case_no_mbr_and_other_fs(root):
    card = root / "floppy.bin"
    g = make_card(card, mbr=False)
    d = disk_image.Dev(card); lay = disk_image.read_layout(d); d.close()
    assert lay.fs == "FAT32" and lay.part_offset == 0 and lay.data_offset == g["data_off"], lay
    ex = root / "exfat.bin"
    b = bytearray(8 << 20); b[0x1FE:0x200] = b"\x55\xAA"
    e = bytearray(16); e[4] = 0x07; e[8:12] = (2048).to_bytes(4, "little"); e[12:16] = (8192).to_bytes(4, "little")
    b[0x1BE:0x1CE] = e; b[2048 * 512 + 3:2048 * 512 + 11] = b"EXFAT   "
    ex.write_bytes(bytes(b))
    d = disk_image.Dev(ex); lay = disk_image.read_layout(d); d.close()
    assert lay.fs == "exFAT" and lay.used_bytes == 8 << 20, "unknown fs: whole device"


def case_deferred_registration(root):
    os.environ["MAZDA_MAP_DATA"] = str(root / "data")
    spec = importlib.util.spec_from_file_location("sim", HERE / "test_simulation.py")
    sim = importlib.util.module_from_spec(spec); spec.loader.exec_module(sim)
    os.environ["MAZDA_MAP_DATA"] = str(root / "data")
    m = sim.m
    from gen7map import card_profile  # noqa: E402
    sd, cache = sim.make_sd(root), root / "cache"
    seen = sim.install_mocks(cache)
    m.cmd_check(sim.args_for(sd, cache))
    h = m.Cid(bytes.fromhex(sim.CID)).cid_hash(m.Secrets().cid_salt)
    pend = root / "pending.json"
    m.cmd_update(sim.args_for(sd, cache, defer_registration=str(pend)))
    assert pend.exists() and ("notify", "UpdateUserData") not in seen, "nothing registered before writing"
    assert card_profile.load(h)["version"] == sim.OLD, "profile still has the card's version"
    info = json.loads(pend.read_text(encoding="utf-8"))
    assert info["version"] == sim.NEW and info["state"]["vlf_md5"] == hashlib.md5(sim.NEW_VLF).hexdigest(), info
    m.main(["register", str(pend)])
    assert ("notify", "UpdateUserData") in seen and card_profile.load(h)["version"] == sim.NEW, seen
    assert not pend.exists() and pend.with_suffix(".done.json").exists(), "registration marked as done"


def case_copy_sparse_progress(root):
    """The working copy (was cp --sparse): same bytes, holes kept, progress lines for the window."""
    src, dst = root / "src.img", root / "dst.img"
    size = 64 << 20
    with open(src, "wb") as f:
        f.truncate(size)
        for off in (0, 20 << 20, size - 4096):
            f.seek(off)
            f.write(os.urandom(4096) * 64 if off + (256 << 10) <= size else os.urandom(4096))
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        disk_image.copy_sparse(src, dst)
    assert dst.stat().st_size == size and dst.read_bytes() == src.read_bytes(), "same content"
    out = buf.getvalue()
    if "reflink" not in out:            # ext4: data regions copied, with progress; the holes stay holes
        assert "Working copy 100%" in out, out
        if hasattr(dst.stat(), "st_blocks"):   # Windows: a plain full copy (image mode is Linux only)
            assert dst.stat().st_blocks * 512 < 8 << 20, f"sparse: {dst.stat().st_blocks * 512} bytes on disk"


def case_run_busy(root):
    """A step with no percentage (fsck) beats 'activity' events while it runs, and returns like subprocess.run."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        r = disk_image.run_busy([sys.executable, "-c", "import time,sys; time.sleep(0.35); print('ok'); "
                                                       "sys.exit(3)"], "File system check", every=0.1)
    assert r.returncode == 3 and r.stdout.strip() == "ok", r
    beats = [json.loads(ln.split("@@", 1)[1]) for ln in buf.getvalue().splitlines() if "@@" in ln]
    assert len(beats) >= 2 and all(b["type"] == "activity" and b["label"] == "File system check" for b in beats)


def case_cli(root):
    card, img = root / "card.bin", root / "cli.img"
    make_card(card)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        assert disk_image.main(["info", str(card)]) == 0
        assert disk_image.main(["read", str(card), "--to", str(img)]) == 0
        assert disk_image.main(["verify", str(img)]) == 0
        assert disk_image.main(["write", str(img), str(card)]) == 1, "without --yes it refuses"
        assert disk_image.main(["speed", str(card), "--mb", "8"]) == 0
    out = buf.getvalue()
    assert "FAT32" in out and "volume 1234ABCD" in out and "Image verified" in out and "MB/s" in out, out


REAL_DIRTY = """fsck.fat 4.2 (2021-01-31)
There are differences between boot sector and its backup.
This is mostly harmless. Differences: (offset:original/backup)
  65:01/00
  Not automatically fixing this.
Dirty bit is set. Fs was not properly unmounted and some data may be corrupt.
 Automatically removing dirty bit.

Leaving filesystem unchanged.
/dev/loop44p1: 100000 files, 600000/900000 clusters
"""


def case_fsck_dirty_flag(root):
    """A card used in the car has the dirty flag set (byte 0x41): that alone passes; anything else still fails."""
    ok = disk_image.fsck_only_harmless
    assert ok(REAL_DIRTY), "the dirty flag alone is harmless"
    assert ok(REAL_DIRTY.replace("  65:01/00\n", "").replace(
        "There are differences between boot sector and its backup.\n", "").replace(
        "This is mostly harmless. Differences: (offset:original/backup)\n", "").replace(
        "  Not automatically fixing this.\n", "")), "dirty flag alone"
    assert not ok("fsck.fat 4.2 (2021-01-31)\n/dev/loop0p1: 3 files, 10/100 clusters\n"), "nothing to excuse"
    assert not ok(REAL_DIRTY.replace("65:01/00", "65:01/00\n  71:41/42")), "another byte differs"
    assert not ok(REAL_DIRTY.replace("65:01/00", "3:4D/53")), "a difference other than the dirty flag"
    assert not ok(REAL_DIRTY + "/MAP/x.bin\n  File size is 10 bytes, cluster chain length is 0 bytes.\n")
    assert not ok(REAL_DIRTY + "Reclaimed 3 unused clusters (12288 bytes) in 1 chain.\n")
    assert not ok(REAL_DIRTY, "Read 512 bytes at 0:Input/output error\n"), "stderr is never harmless"


CASES = [("FAT32 layout: only what is in use", case_layout),
         ("read + verify: sparse, readable image", case_read_and_verify),
         ("interrupted read -> resumes without re-reading", case_resume),
         ("corrupted image -> verification fails", case_corrupted_image),
         ("write only the blocks in use + put the backup back", case_write),
         ("write error -> detected, backup intact", case_write_error),
         ("other card / other size / unverified -> refuses", case_other_card),
         ("image changed after verification -> refuses", case_image_changed_afterwards),
         ("no MBR; exFAT -> whole device", case_no_mbr_and_other_fs),
         ("update on the image: registration only after writing", case_deferred_registration),
         ("working copy: same bytes, sparse, with progress", case_copy_sparse_progress),
         ("step without percentage: activity beats", case_run_busy),
         ("fsck: the card's own dirty flag passes, nothing else", case_fsck_dirty_flag),
         ("command line", case_cli)]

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
