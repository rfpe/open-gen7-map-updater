#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Image mode: backup, update and writing of the card as a disk image.

Why: the SD card writes fast sequentially and very slowly across thousands of small files.
Here the heavy work (deleting, extracting, checking 100 thousand files) happens on a copy on the SSD;
the card only receives sequential writes, once.

Steps (each one is a command; the one-button flow is gen7map.workflow):
  read      card -> sparse image (only the FAT32 clusters in use), hash per block, resumable
  verify    recomputes the image hashes
  update    (Linux, root) mounts a COPY of the image, runs the update on it, fsck, unmounts
  write     image -> card (only the blocks in use), reads it back and compares; only then registers the update

Write guards: the device size, the volume serial number (FAT32) and, when it can be read, the CID
must match the image's; the device must be removable and must not be mounted.
Reading works on Linux and Windows (administrator); writing, mounting and updating only on Linux.

Format: <name>.img (sparse, size of the card) + <name>.img.json (ranges, hashes, source).
"""
from __future__ import annotations

import argparse
import datetime as dt
import errno
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent

SECTOR = 512
CHUNK = 4 << 20            # read/write in 4 MiB chunks
BLOCK = 64 << 20           # hash/resume unit: up to 64 MiB
GAP = 1 << 20              # holes smaller than 1 MiB between used ranges are copied along (fewer seeks)
META_VERSION = 1


class Fail(Exception):
    pass


def log(msg: str) -> None:
    try:
        from . import core
        core.log(msg)
    except ImportError:  # pragma: no cover
        print(msg, flush=True)


def _now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


# ======================================================================
# Devices
# ======================================================================
class Dev:
    """Regular file (an image, or a test 'device')."""
    is_block = False

    def __init__(self, path: str | Path, write: bool = False):
        self.path = str(path)
        self.f = open(path, "r+b" if write else "rb", buffering=0)
        self.f.seek(0, os.SEEK_END)
        self.size = self.f.tell()

    def read(self, off: int, n: int) -> bytes:
        self.f.seek(off)
        out = bytearray()
        while len(out) < n:
            b = self.f.read(n - len(out))
            if not b:
                raise Fail(f"short read at {off + len(out):#x} ({self.path})")
            out += b
        return bytes(out)

    def write(self, off: int, data: bytes) -> None:
        self.f.seek(off)
        mv = memoryview(data)
        while mv:
            n = self.f.write(mv)
            mv = mv[n:]

    def flush(self) -> None:
        self.f.flush()
        os.fsync(self.f.fileno())

    def close(self) -> None:
        self.f.close()


if os.name != "nt":
    import mmap

    class LinuxBlock(Dev):
        """Block device with O_DIRECT (bypasses the cache: the verification read really reads the card).
        Writing opens with O_EXCL, which the kernel refuses if any partition is mounted."""
        is_block = True

        def __init__(self, path: str, write: bool = False):
            self.path = path
            flags = (os.O_RDWR | os.O_EXCL if write else os.O_RDONLY) | getattr(os, "O_DIRECT", 0)
            try:
                self.fd = os.open(path, flags)
            except PermissionError:
                raise Fail(f"no permission for {path} (needs root: sudo/pkexec)")
            except OSError as e:
                raise Fail(f"could not open {path}: {e} (mounted? unmount it first)")
            self.size = os.lseek(self.fd, 0, os.SEEK_END)
            self.buf = mmap.mmap(-1, CHUNK)

        def read(self, off: int, n: int) -> bytes:
            out = bytearray()
            while len(out) < n:
                k = min(CHUNK, n - len(out))
                os.lseek(self.fd, off + len(out), os.SEEK_SET)
                got = os.readv(self.fd, [memoryview(self.buf)[:k]])
                if got != k:
                    raise Fail(f"short read at {off + len(out):#x}")
                out += self.buf[:k]
            return bytes(out)

        def write(self, off: int, data: bytes) -> None:
            pos = 0
            while pos < len(data):
                k = min(CHUNK, len(data) - pos)
                self.buf[:k] = data[pos:pos + k]
                os.lseek(self.fd, off + pos, os.SEEK_SET)
                if os.writev(self.fd, [memoryview(self.buf)[:k]]) != k:
                    raise Fail(f"short write at {off + pos:#x}")
                pos += k

        def flush(self) -> None:
            os.fsync(self.fd)

        def close(self) -> None:
            os.close(self.fd)

else:
    import ctypes
    from ctypes import wintypes

    class WinDisk(Dev):
        """\\\\.\\PhysicalDriveN, read-only (administrator). Writing on Windows is not supported in image mode."""
        is_block = True

        def __init__(self, disk: int, write: bool = False):
            if write:
                raise Fail("writing an image to the card is Linux-only (on Windows use files mode: 'update')")
            from . import sm_cid
            self.path = f"\\\\.\\PhysicalDrive{disk}"
            self.k32 = sm_cid.k32
            self.h = sm_cid._open(self.path, sm_cid.GENERIC_READ, 0x20000000)   # FILE_FLAG_NO_BUFFERING
            out = sm_cid._ioctl(self.h, 0x7405C, 8)                              # IOCTL_DISK_GET_LENGTH_INFO
            self.size = int.from_bytes(out[:8], "little")
            self.k32.VirtualAlloc.restype = ctypes.c_void_p
            self.buf = self.k32.VirtualAlloc(None, CHUNK, 0x3000, 0x04)

        def read(self, off: int, n: int) -> bytes:
            out = bytearray()
            while len(out) < n:
                k = min(CHUNK, n - len(out))
                if not self.k32.SetFilePointerEx(self.h, off + len(out), None, 0):
                    raise Fail(f"seek failed: error {ctypes.get_last_error()}")
                got = wintypes.DWORD()
                if not self.k32.ReadFile(self.h, self.buf, k, ctypes.byref(got), None) or got.value != k:
                    raise Fail(f"read at {off + len(out):#x} failed: error {ctypes.get_last_error()}")
                out += ctypes.string_at(self.buf, k)
            return bytes(out)

        def write(self, off, data):  # pragma: no cover
            raise Fail("writing is not supported on Windows")

        def flush(self) -> None:
            pass

        def close(self) -> None:
            self.k32.CloseHandle(self.h)


def open_device(spec: str, write: bool = False) -> Dev:
    """'E:' / 'E' / 'PhysicalDrive3' on Windows; '/dev/sdb' or '/dev/mmcblk0' on Linux; otherwise a file."""
    if os.name == "nt":
        s = spec.rstrip("\\/")
        if len(s) <= 2 and s[:1].isalpha() and (len(s) == 1 or s[1] == ":"):
            from . import sm_cid
            return WinDisk(sm_cid.disk_number(s[0].upper()), write)
        if s.lower().startswith(("physicaldrive", "\\\\.\\physicaldrive")):
            return WinDisk(int(s.lower().rsplit("physicaldrive", 1)[1]), write)
        return Dev(spec, write)
    p = Path(spec)
    if p.exists() and p.is_block_device():
        if write:
            check_removable(spec)
        return LinuxBlock(spec, write)
    return Dev(spec, write)


def _sysfs_block(dev: str) -> Path:
    return Path("/sys/class/block") / Path(os.path.realpath(dev)).name


def check_removable(dev: str) -> None:
    """Refuses system disks: only cards (mmcblk*) or removable devices, never partitions."""
    sysd = _sysfs_block(dev)
    if (sysd / "partition").exists():
        raise Fail(f"{dev} is a PARTITION; use the whole device (e.g. /dev/sdb, /dev/mmcblk0)")
    name = sysd.name
    removable = (sysd / "removable").read_text().strip() == "1" if (sysd / "removable").exists() else False
    if not (name.startswith("mmcblk") or removable):
        raise Fail(f"{dev} is neither a card nor a removable device; refused (protection against writing the wrong disk)")
    with open("/proc/mounts", encoding="utf-8") as f:
        mounted = [ln.split()[0] for ln in f if os.path.realpath(ln.split()[0]).startswith(os.path.realpath(dev))]
    if mounted:
        raise Fail(f"{dev} is mounted ({', '.join(mounted)}); unmount it first (umount)")


def device_cid(dev: str) -> str | None:
    """Card CID from sysfs (internal reader, no root). USB readers do not expose it: returns None."""
    if os.name == "nt":
        return None
    p = _sysfs_block(dev) / "device" / "cid"
    if not p.exists():
        return None
    from . import core
    return core.cid_from_sysfs(p.read_text()).hex().upper()   # with the real CRC7 byte (sysfs reports 01)


# ======================================================================
# Layout: what is in use on the card (FAT32)
# ======================================================================
@dataclass
class Layout:
    size: int
    fs: str
    part_offset: int = 0
    part_size: int = 0
    cluster: int = 0
    data_offset: int = 0
    clusters: int = 0
    volume_id: str = ""
    label: str = ""
    ranges: list = field(default_factory=list)   # [(offset, length)] absolute on the device

    @property
    def used_bytes(self) -> int:
        return sum(n for _, n in self.ranges)


def _u16(b, o): return int.from_bytes(b[o:o + 2], "little")
def _u32(b, o): return int.from_bytes(b[o:o + 4], "little")


def _bpb_fat32(bs: bytes) -> bool:
    bps, spc = _u16(bs, 0x0B), bs[0x0D]
    return (bs[0x1FE:0x200] == b"\x55\xAA" and bps in (512, 1024, 2048, 4096) and spc and not spc & (spc - 1)
            and _u16(bs, 0x16) == 0 and _u32(bs, 0x24) > 0 and bs[0x10] in (1, 2) and _u16(bs, 0x11) == 0)


def read_layout(dev: Dev) -> Layout:
    mbr = dev.read(0, SECTOR)
    part_off = part_size = 0
    if _bpb_fat32(mbr):                                  # "superfloppy": file system without a partition
        part_off, part_size = 0, dev.size
    elif mbr[0x1FE:0x200] == b"\x55\xAA":
        for i in range(4):
            e = mbr[0x1BE + 16 * i: 0x1CE + 16 * i]
            if e[4] in (0x0B, 0x0C, 0x07, 0x06, 0x0E) and _u32(e, 8):
                part_off, part_size = _u32(e, 8) * SECTOR, _u32(e, 12) * SECTOR
                break
    bs = dev.read(part_off, SECTOR) if part_size else b""
    if not bs or not _bpb_fat32(bs):
        fs = "exFAT" if bs[3:11] == b"EXFAT   " else ("NTFS" if bs[3:11] == b"NTFS    " else "unknown")
        log(f"File system {fs}: the FAT is not read, the image will hold the whole device")
        return Layout(size=dev.size, fs=fs, part_offset=part_off, part_size=part_size,
                      ranges=_blocks_of([(0, dev.size)]))
    bps, spc = _u16(bs, 0x0B), bs[0x0D]
    rsvd, nfats, fatsz = _u16(bs, 0x0E), bs[0x10], _u32(bs, 0x24)
    totsec = _u32(bs, 0x20) or _u16(bs, 0x13)
    fat_off = part_off + rsvd * bps
    data_off = fat_off + nfats * fatsz * bps
    cl = spc * bps
    n = (totsec * bps - (data_off - part_off)) // cl
    fat = dev.read(fat_off, min(fatsz * bps, (n + 2) * 4 + bps - 1) // bps * bps)
    runs, start, prev = [], None, None
    for c in range(2, n + 2):
        o = c * 4
        e = int.from_bytes(fat[o:o + 4], "little") & 0x0FFFFFFF if o + 4 <= len(fat) else 0
        used = e != 0 and e != 0x0FFFFFF7          # free or bad: left out
        if used and start is None:
            start = c
        elif not used and start is not None:
            runs.append((start, c - start)); start = None
    if start is not None:
        runs.append((start, n + 2 - start))
    ranges = [(0, data_off)] + [(data_off + (c - 2) * cl, k * cl) for c, k in runs]
    merged = []
    for off, ln in ranges:
        if merged and off - (merged[-1][0] + merged[-1][1]) < GAP:
            o0, l0 = merged[-1]
            merged[-1] = (o0, off + ln - o0)
        else:
            merged.append((off, ln))
    return Layout(size=dev.size, fs="FAT32", part_offset=part_off, part_size=part_size, cluster=cl,
                  data_offset=data_off, clusters=n, volume_id=f"{_u32(bs, 0x43):08X}",
                  label=bs[0x47:0x52].decode("ascii", "replace").strip(), ranges=merged)


def _blocks_of(ranges) -> list:
    out = []
    for off, ln in ranges:
        while ln > 0:
            k = min(BLOCK, ln)
            out.append((off, k))
            off, ln = off + k, ln - k
    return out


# ======================================================================
# Image: metadata, read, verify, write
# ======================================================================
def meta_path(img: Path) -> Path:
    return Path(str(img) + ".json")


def load_meta(img: Path) -> dict:
    p = meta_path(img)
    if not p.exists():
        raise Fail(f"{p} does not exist: not an image made by this app")
    return json.loads(p.read_text(encoding="utf-8"))


def save_meta(img: Path, meta: dict) -> None:
    p = meta_path(img)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(meta, indent=1, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, p)


def _sparse_create(img: Path, size: int) -> None:
    """Creates the sparse file with the card's size (only what gets written takes disk space)."""
    with open(img, "wb") as f:
        if os.name != "nt":
            f.truncate(size)            # ext4/btrfs/xfs: whatever is not written becomes a hole
            return
        # NTFS: mark as sparse and extend with SetEndOfFile (Python's truncate really writes zeros)
        import msvcrt
        from . import sm_cid
        k32 = sm_cid.k32
        h = msvcrt.get_osfhandle(f.fileno())
        ret = wintypes.DWORD()
        if not k32.DeviceIoControl(h, 0x900C4, None, 0, None, 0, ctypes.byref(ret), None):   # FSCTL_SET_SPARSE
            log("warning: the disk did not accept a sparse file; the image will take the full size of the card")
        k32.SetEndOfFile.argtypes = [wintypes.HANDLE]
        if not (k32.SetFilePointerEx(h, size, None, 0) and k32.SetEndOfFile(h)):
            raise Fail(f"could not create the {size}-byte image: error {ctypes.get_last_error()}")


def image_id(blocks: list) -> str:
    return hashlib.sha256("".join(b[2] or "-" for b in blocks).encode()).hexdigest()


class _Prog:
    def __init__(self, total: int, what: str):
        self.total, self.what, self.done, self.t0, self.last = total, what, 0, time.time(), 0.0

    def add(self, n: int) -> None:
        self.done += n
        now = time.time()
        if now - self.last >= 10 or self.done >= self.total:
            self.last = now
            el = max(now - self.t0, 1e-6)
            rate = self.done / el
            eta = (self.total - self.done) / rate if rate else 0
            log(f"{self.what} {100 * self.done / max(self.total, 1):3.0f}%  {self.done / 1e9:.2f}/"
                f"{self.total / 1e9:.2f} GB  {rate / 1e6:.1f} MB/s  ~{int(eta // 60)}m{int(eta % 60):02d}s left")


def read_image(dev: Dev, img: Path, extra: dict | None = None) -> dict:
    """Card -> image. Resumable: blocks already copied (with a hash) are skipped."""
    img = Path(img)
    if meta_path(img).exists() and img.exists():
        meta = load_meta(img)
        if meta.get("size") != dev.size:
            raise Fail(f"{img} exists and belongs to another device (different size); pick another name")
        log(f"Resuming the image {img}")
    else:
        lay = read_layout(dev)
        free = shutil.disk_usage(img.parent if img.parent.exists() else Path.cwd()).free
        if lay.used_bytes > free:
            raise Fail(f"No space for the image: needs {lay.used_bytes / 1e9:.1f} GB, free {free / 1e9:.1f} GB")
        img.parent.mkdir(parents=True, exist_ok=True)
        _sparse_create(img, dev.size)
        meta = {"format": META_VERSION, "size": dev.size, "fs": lay.fs, "partition": lay.part_offset,
                "cluster": lay.cluster, "volume_id": lay.volume_id, "label": lay.label,
                "source": dev.path, "device_cid": device_cid(dev.path) if dev.is_block else None,
                "created": _now(), "status": "copying",
                "blocks": [[o, n, None] for o, n in _blocks_of(lay.ranges)], **(extra or {})}
        save_meta(img, meta)
        log(f"Image: {lay.fs}, volume {lay.volume_id or '-'}, {lay.used_bytes / 1e9:.2f} GB in use of "
            f"{dev.size / 1e9:.2f} GB -> {img}")
    blocks = meta["blocks"]
    todo = sum(n for _, n, h in blocks if not h)
    prog = _Prog(todo, "Card read")
    last_save = time.time()
    with open(img, "r+b") as out:
        try:
            for b in blocks:
                if b[2]:
                    continue
                data = dev.read(b[0], b[1])
                out.seek(b[0])
                out.write(data)
                b[2] = hashlib.sha256(data).hexdigest()
                prog.add(b[1])
                if time.time() - last_save > 5:
                    out.flush(); os.fsync(out.fileno())
                    save_meta(img, meta); last_save = time.time()
        finally:   # interrupted (card removed, Ctrl+C): keep what was already copied, to resume
            out.flush(); os.fsync(out.fileno())
            save_meta(img, meta)
    meta.update(status="read", id=image_id(blocks), read_at=_now())
    save_meta(img, meta)
    return meta


def verify_image(img: Path) -> dict:
    """Recomputes the hash of every block from the image file."""
    meta = load_meta(img)
    bad = []
    prog = _Prog(sum(n for _, n, _ in meta["blocks"]), "Image verification")
    with open(img, "rb") as f:
        for off, n, h in meta["blocks"]:
            f.seek(off)
            if h is None or hashlib.sha256(f.read(n)).hexdigest() != h:
                bad.append(off)
            prog.add(n)
    if bad:
        raise Fail(f"{len(bad)} image block(s) do not match (e.g. offset {bad[0]:#x}); the image cannot be trusted")
    meta.update(verified_at=_now(), status="verified" if meta.get("status") == "read" else meta["status"])
    save_meta(img, meta)
    log(f"Image verified: {len(meta['blocks'])} blocks, id {meta['id'][:16]}…")
    return meta


def rehash_from_image(img: Path) -> dict:
    """After changing the image (update), rebuilds ranges and hashes from the image itself."""
    meta = load_meta(img)
    d = Dev(img)
    try:
        lay = read_layout(d)
        todo = list(_blocks_of(lay.ranges))
        prog = _Prog(sum(n for _, n in todo), "Image hashes")
        blocks = []
        for o, n in todo:
            blocks.append([o, n, hashlib.sha256(d.read(o, n)).hexdigest()])
            prog.add(n)
    finally:
        d.close()
    meta.update(blocks=blocks, id=image_id(blocks), fs=lay.fs, volume_id=lay.volume_id, modified_at=_now())
    save_meta(img, meta)
    return meta


def identity_check(dev: Dev, meta: dict, allow_no_cid: bool = False) -> None:
    """Is the connected card the same one the image came from?"""
    if dev.size != meta["size"]:
        raise Fail(f"card size ({dev.size}) differs from the image's ({meta['size']}): another card")
    want = meta.get("device_cid")
    got = device_cid(dev.path) if dev.is_block else None
    if want and got and want.upper() != got.upper():
        raise Fail(f"card CID ({got}) differs from the image's ({want}): another card")
    cid_ok = bool(want and got)
    if meta.get("fs") == "FAT32":
        try:
            cur = read_layout(dev).volume_id
        except Fail:
            cur = ""
        if cur != meta.get("volume_id"):
            if not cid_ok:
                raise Fail(f"volume serial number differs (card {cur or 'unreadable'}, image "
                           f"{meta.get('volume_id')}): another card or a reformatted card")
            log("warning: the card header is different/unreadable (interrupted write?); the CID matches, continuing")
    if want and not got and not allow_no_cid:
        raise Fail("could not read this card's CID to check it (USB reader?); "
                   "use --no-cid to rely only on the size and the volume serial number")


def write_image(img: Path, dev: Dev, allow_no_cid: bool = False) -> dict:
    """Image -> card, only the blocks in use; then reads everything back from the card and compares."""
    meta = load_meta(img)
    if meta.get("status") not in ("verified", "updated"):
        raise Fail(f"the image is '{meta.get('status')}'; only a verified image is written (run 'verify')")
    identity_check(dev, meta, allow_no_cid)
    blocks = meta["blocks"]
    total = sum(n for _, n, _ in blocks)
    log(f"Writing {total / 1e9:.2f} GB to the card {dev.path} (only the blocks in use)...")
    prog = _Prog(total, "Write")
    with open(img, "rb") as f:
        for off, n, h in blocks:
            f.seek(off)
            data = f.read(n)
            if hashlib.sha256(data).hexdigest() != h:
                raise Fail(f"the image changed in block {off:#x} since it was verified; write interrupted")
            dev.write(off, data)
            prog.add(n)
    dev.flush()
    log("Reading back from the card to verify...")
    prog = _Prog(total, "Card verification")
    bad = []
    for off, n, h in blocks:
        if hashlib.sha256(dev.read(off, n)).hexdigest() != h:
            bad.append(off)
        prog.add(n)
    if bad:
        raise Fail(f"{len(bad)} written block(s) do not match (e.g. {bad[0]:#x}). Write again; if it repeats, "
                   "the card may be faulty. The backup image is still intact.")
    meta.update(written_at=_now(), written_to=dev.path)
    save_meta(img, meta)
    log("Card written and verified.")
    return meta


def read_speed(dev: Dev, mb: int = 256) -> float:
    """Sequential read speed (read-only)."""
    n = min(mb << 20, dev.size) // CHUNK * CHUNK
    t0 = time.time()
    for off in range(0, n, CHUNK):
        dev.read(off, CHUNK)
    return n / max(time.time() - t0, 1e-6)


# ======================================================================
# Linux: mount the copy, update, fsck
# ======================================================================
def _run(cmd: list[str], check: bool = True) -> subprocess.CompletedProcess:
    r = subprocess.run(cmd, capture_output=True, text=True)
    if check and r.returncode != 0:
        raise Fail(f"{' '.join(cmd)} failed ({r.returncode}): {r.stderr.strip() or r.stdout.strip()}")
    return r


class Mounted:
    """with Mounted(img) as mp: ...  (losetup + mount; undoes everything at the end, even on error)."""

    def __init__(self, img: Path, readonly: bool = False):
        self.img, self.ro = Path(img), readonly
        self.loop = self.part = self.mp = None

    def __enter__(self) -> Path:
        if os.name == "nt":
            raise Fail("mounting an image is Linux-only")
        if os.geteuid() != 0:
            raise Fail("mounting the image needs root (sudo/pkexec)")
        meta = load_meta(self.img)
        self.loop = _run(["losetup", "--find", "--show", "--partscan"] + (["--read-only"] if self.ro else [])
                         + [str(self.img)]).stdout.strip()
        self.part = self.loop + "p1" if meta.get("partition") else self.loop
        for _ in range(50):
            if Path(self.part).exists():
                break
            time.sleep(0.1)
        self.mp = Path(tempfile.mkdtemp(prefix="mazda-img-"))
        opts = "ro" if self.ro else "rw"
        _run(["mount", "-t", "vfat", "-o", f"{opts},utf8,shortname=mixed", self.part, str(self.mp)])
        return self.mp

    def __exit__(self, *exc) -> None:
        if self.mp:
            subprocess.run(["sync"])
            _run(["umount", str(self.mp)], check=False)
            try:
                self.mp.rmdir()
            except OSError:
                pass
        if self.loop:
            _run(["losetup", "-d", self.loop], check=False)


def run_busy(cmd: list[str], label: str, every: float = 5.0) -> subprocess.CompletedProcess:
    """Runs a command that reports no progress, telling the window it is alive: an 'activity' event with the
    elapsed time every few seconds (the window shows a moving bar)."""
    t0 = time.time()
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    done = threading.Event()

    def beat():
        while not done.wait(every):
            el = int(time.time() - t0)
            log("@@" + json.dumps({"type": "activity", "label": label, "elapsed": el}))
    th = threading.Thread(target=beat, daemon=True)
    th.start()
    try:
        out, err = proc.communicate()
    finally:
        done.set()
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


FICLONE = 0x40049409          # ioctl: reflink the whole file (btrfs, xfs): instant, no extra space


def copy_sparse(src: Path, dst: Path) -> None:
    """cp --sparse=always --reflink=auto, with progress: a reflink when the file system can; otherwise only
    the data regions of src are copied (holes stay holes)."""
    size = src.stat().st_size
    with open(src, "rb") as fi, open(dst, "wb") as fo:
        try:
            import fcntl
            fcntl.ioctl(fo.fileno(), FICLONE, fi.fileno())
            log("Working copy: reflink (instant)")
            return
        except (OSError, ImportError):
            pass
        fo.truncate(size)
        extents, pos = [], 0
        try:
            while pos < size:
                try:
                    start = os.lseek(fi.fileno(), pos, os.SEEK_DATA)
                except OSError as e:
                    if e.errno == errno.ENXIO:          # only a hole after pos
                        break
                    raise
                end = os.lseek(fi.fileno(), start, os.SEEK_HOLE)
                extents.append((start, end))
                pos = end
        except (OSError, AttributeError):               # no SEEK_DATA here (or Windows): copy everything
            extents = [(0, size)]
        prog = _Prog(sum(b - a for a, b in extents), "Working copy")
        for a, b in extents:
            off = a
            while off < b:
                n = min(64 << 20, b - off)
                try:
                    k = os.copy_file_range(fi.fileno(), fo.fileno(), n, off, off)
                except (OSError, AttributeError):       # no copy_file_range (or Windows)
                    fi.seek(off); fo.seek(off)
                    k = fo.write(fi.read(n))
                if k <= 0:
                    raise Fail(f"copy of {src.name} stopped at {off}")
                off += k
                prog.add(k)
        fo.flush()
        os.fsync(fo.fileno())


def fsck_image(img: Path) -> str:
    """fsck.vfat -n (check only) on the image partition. Returns the report; fails if there is an error."""
    meta = load_meta(img)
    loop = _run(["losetup", "--find", "--show", "--partscan", "--read-only", str(img)]).stdout.strip()
    try:
        part = loop + "p1" if meta.get("partition") else loop
        for _ in range(50):
            if Path(part).exists():
                break
            time.sleep(0.1)
        r = run_busy(["fsck.vfat", "-n", part], "File system check")
    finally:
        _run(["losetup", "-d", loop], check=False)
    if r.returncode != 0 and not fsck_only_harmless(r.stdout, r.stderr):
        raise Fail(f"fsck found problems in the image:\n{r.stdout[-2000:]}{r.stderr[-1000:]}")
    if r.returncode != 0:
        log("  fsck: only the volume's dirty flag (byte 0x41 of the boot sector), as on the card itself; "
            "left as it was")
    return r.stdout


# What fsck.vfat -n prints, and exits 1 for, when the only finding is the "dirty" flag (byte 0x41 of the
# FAT32 boot sector). Cards come out of the car with it set (the car's Linux leaves it; the kernel only clears it on
# unmount when it was clear at mount), so the image copied from the card has it too. Only the primary boot
# sector carries it, hence the difference at offset 65 against the backup boot sector. Harmless; we keep the
# card as it was instead of "fixing" it. Any other line is a real finding.
_FSCK_HARMLESS = ("There are differences between boot sector and its backup.",
                  "This is mostly harmless. Differences: (offset:original/backup)",
                  "Not automatically fixing this.",
                  "Dirty bit is set. Fs was not properly unmounted and some data may be corrupt.",
                  "Automatically removing dirty bit.",
                  "Leaving filesystem unchanged.")


def fsck_only_harmless(stdout: str, stderr: str = "") -> bool:
    """True when fsck.vfat -n reported nothing but the dirty flag (and the boot-sector backup differing in
    that byte alone)."""
    if stderr.strip():
        return False
    dirty = False
    for ln in (x.strip() for x in stdout.splitlines()):
        if not ln or ln.startswith("fsck.fat ") or ln in _FSCK_HARMLESS:
            dirty |= ln.startswith("Dirty bit is set.")
            continue
        if re.fullmatch(r"65:0[01]/0[01]", ln):         # offset 65 = 0x41, the dirty flag byte
            continue
        if re.fullmatch(r"\S+: \d+ files, \d+/\d+ clusters", ln):
            continue
        return False
    return dirty or "differences between boot sector" in stdout


def update_image(src: Path, work: Path, update_argv: list[str], extra: list[str] | None = None,
                 session=None, pending: Path | None = None) -> dict:
    """Copies the backup image (src) to work, mounts work, runs the update on it (no file backup,
    no registration with the server), fsck, and rebuilds the hashes. src is not changed.
    pending: where the deferred registration goes (the workflow's journal names it); default next to work."""
    from . import core
    src, work = Path(src), Path(work)
    meta = load_meta(src)
    if meta.get("status") != "verified":
        raise Fail("the source image must be verified")
    log(f"Copying {src.name} -> {work.name} (working copy; the backup stays untouched)...")
    copy_sparse(src, work)
    shutil.copyfile(meta_path(src), meta_path(work))
    wmeta = load_meta(work)
    wmeta.update(status="updating", base=str(src))
    save_meta(work, wmeta)
    pend = Path(pending) if pending else Path(str(work) + ".registration.json")
    with Mounted(work) as mp:
        rc = core.main(update_argv + ["update", "--sd", str(mp), "--yes", "--backup-done", str(src), "--on-image",
                                      "--keep-cache",
                                      "--defer-registration", str(pend)] + (extra or []), session=session)
        if rc != 0:
            raise Fail("the update on the image failed; the card was not touched and the backup is intact")
    log("fsck of the updated image...")
    fsck_image(work)
    meta2 = rehash_from_image(work)
    meta2.update(status="updated", updated_at=_now(), pending_registration=str(pend) if pend.exists() else None)
    save_meta(work, meta2)
    log(f"Image updated and verified: {work}")
    return meta2


# ======================================================================
# CLI
# ======================================================================
def _gb(n): return f"{n / 1e9:.2f} GB"


def cmd_info(a) -> int:
    dev = open_device(a.dev)
    try:
        lay = read_layout(dev)
    finally:
        dev.close()
    print(f"device      : {a.dev}  ({_gb(lay.size)})")
    print(f"file system : {lay.fs}  partition at {lay.part_offset:#x}  volume {lay.volume_id or '-'}  "
          f"label {lay.label or '-'}")
    if lay.cluster:
        print(f"clusters    : {lay.clusters} of {lay.cluster // 1024} KiB; data at {lay.data_offset:#x}")
    print(f"in use      : {_gb(lay.used_bytes)} in {len(lay.ranges)} range(s)")
    return 0


def cmd_read(a) -> int:
    dev = open_device(a.dev)
    try:
        read_image(dev, Path(a.to))
    finally:
        dev.close()
    verify_image(Path(a.to))
    return 0


def cmd_verify(a) -> int:
    verify_image(Path(a.img))
    return 0


def cmd_update(a) -> int:
    argv = []
    for k in ("cid", "cache", "secrets"):
        if getattr(a, k):
            argv += [f"--{k}", getattr(a, k)]
    extra = ["--test-card", "--test-vlf", a.test_vlf] if a.test_vlf else []
    update_image(Path(a.img), Path(a.out), argv, extra)
    return 0


def cmd_write(a) -> int:
    if not a.yes:
        raise Fail("write OVERWRITES the card. Check and run again with --yes.")
    dev = open_device(a.dev, write=True)
    try:
        meta = write_image(Path(a.img), dev, allow_no_cid=a.no_cid)
    finally:
        dev.close()
    pend = meta.get("pending_registration")
    if pend and Path(pend).exists():
        from . import core
        core.main((["--secrets", a.secrets] if a.secrets else []) + ["register", pend])
    return 0


def cmd_speed(a) -> int:
    dev = open_device(a.dev)
    try:
        print(f"sequential read: {read_speed(dev, a.mb) / 1e6:.1f} MB/s")
    finally:
        dev.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("info", help="layout of the card/image: file system and how much is in use (read-only)")
    s.add_argument("dev"); s.set_defaults(f=cmd_info)
    s = sub.add_parser("read", help="card -> sparse image, verified (card read-only; resumable)")
    s.add_argument("dev"); s.add_argument("--to", required=True); s.set_defaults(f=cmd_read)
    s = sub.add_parser("verify", help="recomputes the image hashes")
    s.add_argument("img"); s.set_defaults(f=cmd_verify)
    s = sub.add_parser("update", help="(Linux, root) update on a copy of the image")
    s.add_argument("img"); s.add_argument("--out", required=True, help="working image (copy)")
    s.add_argument("--cid"); s.add_argument("--cache"); s.add_argument("--secrets")
    s.add_argument("--test-vlf", help="TEST card: vlf to write (like update --test-card)")
    s.set_defaults(f=cmd_update)
    s = sub.add_parser("write", help="(Linux, root) image -> card, with verification; OVERWRITES the card")
    s.add_argument("img"); s.add_argument("dev"); s.add_argument("--yes", action="store_true")
    s.add_argument("--no-cid", action="store_true", help="accept a card without a readable CID (USB reader)")
    s.add_argument("--secrets"); s.set_defaults(f=cmd_write)
    s = sub.add_parser("speed", help="measures the sequential read (read-only)")
    s.add_argument("dev"); s.add_argument("--mb", type=int, default=256); s.set_defaults(f=cmd_speed)
    a = p.parse_args(argv)
    try:
        return a.f(a)
    except Fail as e:
        log(f"ERROR: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
