#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""
sm_cid.py: reimplementation of RdCIDinfo.dll (reads the CID with a Silicon Motion vendor
command, answered by the SD card's own controller). Standard library only.

Commands:
  probe  READ-ONLY. Does the "knock" (5 sector reads) and shows whether the card answered with
         the "SM2..." signature and which variant it is. Writes nothing, locks nothing, dismounts
         nothing. It is exactly the beginning of what the official DLL does.
  read   Reads the CID. WRITES a command sector to the card (like the DLL). Safeguards:
         - only runs on a fully decoded variant (1, 2, 3, 6);
         - checks the signature right before writing;
         - saves sector 0x55AA before and checks afterwards that it is unchanged;
         - validates the CID: OEM 'AP', Mazda product, CRC7 and (optionally) the expected CidHash;
         - Windows: needs --allow-dismount (locks/dismounts the volume, like the DLL);
           Linux: refuses if the card is mounted.

Needs administrator (Windows) or root (Linux).
  Windows: python3 tools/sm_cid.py probe --drive D
  Linux:   sudo python3 tools/sm_cid.py probe --dev /dev/sdb      (or /dev/mmcblk0)
"""
from __future__ import annotations

import argparse
import hashlib
import os
import sys
import time
from pathlib import Path

SECTOR = 512
KNOCK = (0x15400, 0x1540000, 0xAA00, 0xAA0000, 0xAB5400)  # byte offsets, in this order
CMD_OFFSET = 0xAB5400                                    # = LBA 0x55AA
RESP_OFFSET = 0x55AA * SECTOR                            # = 0xAB5400
SUPPORTED = {1, 2, 3, 6}
def _cid_salt() -> str:
    """CidHash salt (common.st of the official app), embedded in mazda_keys.py."""
    from . import mazda_keys
    return mazda_keys.CID_SALT


class Fail(Exception):
    pass


# ------------------------------------------------------------------ raw disk access
class RawDevice:
    def read_at(self, offset: int) -> bytes: ...
    def write_at(self, offset: int, data: bytes) -> None: ...
    def close(self) -> None: ...


if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    k32.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                                    wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                                    wintypes.LPVOID]
    k32.SetFilePointerEx.argtypes = [wintypes.HANDLE, ctypes.c_longlong, ctypes.c_void_p, wintypes.DWORD]
    k32.ReadFile.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                             ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
    k32.WriteFile.argtypes = k32.ReadFile.argtypes
    k32.VirtualAlloc.restype = ctypes.c_void_p
    k32.VirtualAlloc.argtypes = [ctypes.c_void_p, ctypes.c_size_t, wintypes.DWORD, wintypes.DWORD]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    INVALID = wintypes.HANDLE(-1).value
    GENERIC_READ, GENERIC_WRITE = 0x80000000, 0x40000000
    SHARE_RW, OPEN_EXISTING = 3, 3
    NO_BUFFERING_WRITE_THROUGH = 0xA0000000
    IOCTL_STORAGE_GET_DEVICE_NUMBER = 0x2D1080
    FSCTL_LOCK_VOLUME, FSCTL_DISMOUNT_VOLUME = 0x90018, 0x90020

    def _open(path: str, access: int, flags: int = 0) -> int:
        h = k32.CreateFileW(path, access, SHARE_RW, None, OPEN_EXISTING, flags, None)
        if h == INVALID or h is None:
            err = ctypes.get_last_error()
            hint = " (run as ADMINISTRATOR)" if err == 5 else ""
            raise Fail(f"could not open {path}: error {err}{hint}")
        return h

    def _ioctl(h: int, code: int, outsize: int = 0) -> bytes:
        out = ctypes.create_string_buffer(outsize) if outsize else None
        ret = wintypes.DWORD()
        if not k32.DeviceIoControl(h, code, None, 0, out, outsize, ctypes.byref(ret), None):
            raise Fail(f"DeviceIoControl 0x{code:X} failed: error {ctypes.get_last_error()}")
        return out.raw[:ret.value] if out else b""

    def disk_number(letter: str) -> int:
        h = _open(f"\\\\.\\{letter}:", 0)  # access 0: query only, locks nothing
        try:
            data = _ioctl(h, IOCTL_STORAGE_GET_DEVICE_NUMBER, 12)
            return int.from_bytes(data[4:8], "little")
        finally:
            k32.CloseHandle(h)

    class WinDevice(RawDevice):
        def __init__(self, disk: int, write: bool):
            self.h = _open(f"\\\\.\\PhysicalDrive{disk}", GENERIC_READ | (GENERIC_WRITE if write else 0),
                           NO_BUFFERING_WRITE_THROUGH)
            self.buf = k32.VirtualAlloc(None, 4096, 0x3000, 0x04)  # aligned (required by NO_BUFFERING)

        def _seek(self, off: int) -> None:
            if not k32.SetFilePointerEx(self.h, off, None, 0):
                raise Fail(f"seek {off:#x} failed: error {ctypes.get_last_error()}")

        def read_at(self, off: int) -> bytes:
            self._seek(off)
            n = wintypes.DWORD()
            if not k32.ReadFile(self.h, self.buf, SECTOR, ctypes.byref(n), None) or n.value != SECTOR:
                raise Fail(f"read at {off:#x} failed: error {ctypes.get_last_error()}")
            return ctypes.string_at(self.buf, SECTOR)

        def write_at(self, off: int, data: bytes) -> None:
            assert len(data) == SECTOR
            ctypes.memmove(self.buf, data, SECTOR)
            self._seek(off)
            n = wintypes.DWORD()
            if not k32.WriteFile(self.h, self.buf, SECTOR, ctypes.byref(n), None) or n.value != SECTOR:
                raise Fail(f"write at {off:#x} failed: error {ctypes.get_last_error()}")

        def close(self) -> None:
            k32.CloseHandle(self.h)

    class VolumeLock:
        """Locks and dismounts the volume (like the DLL). Unlocks on close; Windows remounts it by itself."""
        def __init__(self, letter: str):
            self.h = _open(f"\\\\.\\{letter}:", GENERIC_READ | GENERIC_WRITE)
            for code, what in ((FSCTL_LOCK_VOLUME, "lock"), (FSCTL_DISMOUNT_VOLUME, "dismount")):
                for _ in range(20):
                    try:
                        _ioctl(self.h, code)
                        break
                    except Fail:
                        time.sleep(0.1)
                else:
                    k32.CloseHandle(self.h)
                    raise Fail(f"could not {what} {letter}: (files open on the card?)")

        def close(self) -> None:
            k32.CloseHandle(self.h)

else:
    import mmap

    class LinuxDevice(RawDevice):
        def __init__(self, path: str, write: bool):
            flags = (os.O_RDWR if write else os.O_RDONLY) | getattr(os, "O_DIRECT", 0) | getattr(os, "O_SYNC", 0)
            try:
                self.fd = os.open(path, flags)
            except PermissionError:
                raise Fail(f"no permission for {path} (use sudo)")
            self.buf = mmap.mmap(-1, 4096)  # page-aligned (required by O_DIRECT)

        def read_at(self, off: int) -> bytes:
            os.lseek(self.fd, off, os.SEEK_SET)
            if os.readv(self.fd, [memoryview(self.buf)[:SECTOR]]) != SECTOR:
                raise Fail(f"short read at {off:#x}")
            return bytes(self.buf[:SECTOR])

        def write_at(self, off: int, data: bytes) -> None:
            self.buf[:SECTOR] = data
            os.lseek(self.fd, off, os.SEEK_SET)
            if os.writev(self.fd, [memoryview(self.buf)[:SECTOR]]) != SECTOR:
                raise Fail(f"short write at {off:#x}")

        def close(self) -> None:
            os.close(self.fd)

    def mounted_parts(dev: str) -> list[str]:
        base = os.path.realpath(dev)
        with open("/proc/mounts", encoding="utf-8") as f:
            return [ln.split()[0] for ln in f if os.path.realpath(ln.split()[0]).startswith(base)]


# ------------------------------------------------------------------ protocol
def knock(dev: RawDevice) -> bytes:
    buf = b""
    for off in KNOCK:
        buf = dev.read_at(off)
    return buf  # answer to the 5th read


def detect(b: bytes) -> tuple[bool, bytes, int]:
    """Logic of 0x100014F8..0x10001715: signature and variant."""
    found, sig = False, b""
    if b[8:11] == b"SM2":
        found, sig = True, b[8:14]
    elif b[9:12] == b"SM2":
        found, sig = True, b[9:15]
    elif b[0:4] == b"SM27" and b[4:5] == b"0" and b[5:6] in (b"5", b"6", b"7"):
        found, sig = True, b[0:6]
    v = 1
    if b[8:12] == b"SM26" and b[12:13] == b"8":
        v = {b"3": 2, b"5": 3}.get(b[13:14], v)
    elif b[8:12] == b"SM27" and b[12:13] == b"0" and b[13:14] == b"2":
        v = 4
    if b[9:13] == b"SM26" and b[13:14] == b"8" and b[14:15] == b"9":
        v = 5
    if b[0:4] == b"SM27" and b[4:5] == b"0":
        if b[5:6] in (b"5", b"7"):
            v = 6
        elif b[5:6] == b"6":
            v = 7
    return found, sig, v


def probe(dev: RawDevice) -> tuple[bool, bytes, int, bytes]:
    """Up to 4 attempts, like the DLL; always ends by reading sector 0 (leaves vendor mode)."""
    resp = b""
    try:
        for attempt in range(4):
            resp = knock(dev)
            found, sig, v = detect(resp)
            if found:
                return True, sig, v, resp
            dev.read_at(0)
            time.sleep(0.01)
        return False, b"", 0, resp
    finally:
        dev.read_at(0)


def crc7(data: bytes) -> int:
    crc = 0
    for byte in data:
        for i in range(8):
            bit = ((byte >> (7 - i)) & 1) ^ ((crc >> 6) & 1)
            crc = ((crc << 1) & 0x7F) ^ (0x09 if bit else 0)
    return crc


def validate_cid(cid: bytes) -> list[str]:
    problems = []
    if cid[1:3] != b"AP":
        problems.append(f"OEM {cid[1:3]!r} != b'AP'")
    pnm = cid[3:8]
    if not (pnm.startswith((b"7G", b"m3", b"m7g")) or cid[3:7] in (b"M-cn", b"F-cn")):
        problems.append(f"product {pnm!r} is not a Mazda card")
    if ((crc7(cid[:15]) << 1) | 1) != cid[15]:
        problems.append(f"CRC7 does not match (expected {(crc7(cid[:15]) << 1) | 1:02X}, got {cid[15]:02X})")
    return problems


def read_cid_v123(dev: RawDevice) -> bytes:
    """Path 0x10001752 (variants 1-3): knocks again, checks 'SM', writes the command, reads the answer."""
    for _ in range(4):  # the DLL also tries at most 4 times (counter 5, decremented before the test)
        resp = knock(dev)
        if resp[8:10] == b"SM":
            break
    else:
        raise Fail("signature 'SM' not confirmed before the command; NOTHING was written")
    cmd = bytearray(SECTOR)
    cmd[1] = 0x0A
    cmd[11] = 0x01
    dev.write_at(CMD_OFFSET, bytes(cmd))
    return dev.read_at(RESP_OFFSET)[:16]


def read_cid_v6(dev: RawDevice) -> tuple[bytes, int]:
    """Path 0x10002306 (variant 6, SM2705/SM2707).
    The DLL does not re-check the signature here (flag inherited from detection); we require it."""
    for _ in range(4):
        resp = knock(dev)
        if resp[0:5] == b"SM270" and resp[5:6] in (b"5", b"7"):
            break
    else:
        raise Fail("signature 'SM2705/7' not confirmed before the command; NOTHING was written")
    cmd = bytearray(SECTOR)
    cmd[0], cmd[1] = 0x0E, 0x01
    dev.write_at(CMD_OFFSET, bytes(cmd))
    raw = dev.read_at(RESP_OFFSET)[:16]
    cid = bytearray(raw[::-1])           # 0x1000266c: cid[i] = resp[15 - i]
    raw_last = cid[15]
    cid[15] = (crc7(bytes(cid[:15])) << 1) | 1   # 0x10002721: the DLL recomputes the CRC
    return bytes(cid), raw_last


def read_cid(dev: RawDevice, variant: int) -> tuple[bytes, int | None]:
    if variant in (1, 2, 3):
        return read_cid_v123(dev), None
    if variant == 6:
        return read_cid_v6(dev)
    raise Fail(f"variant {variant} not decoded yet; NOTHING was written")


# ------------------------------------------------------------------ CLI
def open_dev(args, write: bool, out=print) -> tuple[RawDevice, object]:
    if os.name == "nt":
        if not args.drive:
            raise Fail("give --drive (e.g. D)")
        letter = args.drive[0].upper()
        disk = disk_number(letter)
        out(f"Drive {letter}: = PhysicalDrive{disk}")
        lock = None
        if write:
            if not args.allow_dismount:
                raise Fail("the read command must lock/dismount the volume. Close everything that uses the card "
                           "and run again with --allow-dismount.")
            out(f"Locking and dismounting {letter}: (comes back by itself at the end)...")
            lock = VolumeLock(letter)
        return WinDevice(disk, write), lock
    if not args.dev:
        raise Fail("give --dev (e.g. /dev/sdb or /dev/mmcblk0)")
    if write and mounted_parts(args.dev):
        raise Fail(f"{args.dev} is mounted ({', '.join(mounted_parts(args.dev))}); unmount it first (umount).")
    return LinuxDevice(args.dev, write), None


def cmd_probe(args) -> int:
    dev, _ = open_dev(args, write=False)
    try:
        found, sig, v, resp = probe(dev)
    finally:
        dev.close()
    print(f"Answer to the 5th read (first 16 bytes): {resp[:16].hex(' ').upper()}")
    if not found:
        print("No Silicon Motion signature: this card/reader does not answer the protocol. Nothing was written.")
        return 1
    print(f"Signature: {sig.decode('ascii', 'replace')!r}  ->  variant {v}  "
          f"({'supported' if v in SUPPORTED else 'NOT decoded yet'})")
    print("Nothing was written.")
    return 0


def default_backup_dir() -> Path:
    """Where sector 0x55AA is saved before every read (computed at call time: under sudo/pkexec, main() first
    points HOME back to the calling user)."""
    return Path.home() / "mazda-backups" / "sector55AA"


def _give_back(path: Path) -> None:
    """Running as root via pkexec/sudo: the saved sector (and its folders) belong to the calling user."""
    uid = os.environ.get("PKEXEC_UID") or os.environ.get("SUDO_UID")
    if os.name == "nt" or os.geteuid() != 0 or not uid:
        return
    import pwd
    gid = pwd.getpwuid(int(uid)).pw_gid
    home = Path.home()
    for q in [path, *path.parents]:
        if q == home or home not in q.parents:
            break
        try:
            os.chown(q, int(uid), gid)
        except OSError:
            pass


def read_card(drive: str | None = None, dev: str | None = None, allow_dismount: bool = False,
              backup_dir: Path | str | None = None, out=print) -> bytes:
    """Reads the card CID with the vendor protocol, with every safeguard.
    Returns the 16 CID bytes; raises Fail on any problem."""
    args = argparse.Namespace(drive=drive, dev=dev, allow_dismount=allow_dismount)
    devh, lock = open_dev(args, write=True, out=out)
    try:
        before = devh.read_at(RESP_OFFSET)  # normal content of sector 0x55AA (outside vendor mode)
        backup = Path(backup_dir or default_backup_dir()) / f"sector_55AA_{time.strftime('%Y%m%d-%H%M%S')}.bin"
        backup.parent.mkdir(parents=True, exist_ok=True)
        backup.write_bytes(before)
        _give_back(backup)
        out(f"Sector 0x55AA saved to {backup}")
        found, sig, v, _ = probe(devh)
        if not found:
            raise Fail("no Silicon Motion signature; NOTHING was written")
        out(f"Signature {sig.decode('ascii', 'replace')!r}, variant {v}")
        if v not in SUPPORTED:
            raise Fail(f"variant {v} not decoded yet; NOTHING was written")
        cid, raw_last = read_cid(devh, v)
        if raw_last is not None and raw_last != cid[15]:
            out(f"(info: raw last byte {raw_last:02X}; the DLL replaces it with the CRC7 {cid[15]:02X})")
        for _ in range(3):  # leaves vendor mode and reads the normal sector again
            devh.read_at(0)
            after = devh.read_at(RESP_OFFSET)
            if after == before:
                break
            time.sleep(0.2)
        else:
            raise Fail(f"ATTENTION: sector 0x55AA read now differs from the one saved in {backup}. It may just be "
                       f"vendor mode still active: remove and reinsert the card and run 'verify'. "
                       f"Do not write anything to the card until it checks out.")
        out("Sector 0x55AA intact after the command.")
    finally:
        devh.close()
        if lock:
            lock.close()
    problems = validate_cid(cid)
    if problems:
        raise Fail(f"CID read ({cid.hex().upper()}) failed validation: " + "; ".join(problems))
    return cid


def cid_hash(cid: bytes) -> str:
    return hashlib.md5((_cid_salt() + cid.hex().upper()).encode("ascii")).hexdigest()


def cmd_read(args) -> int:
    cid = read_card(args.drive, args.dev, args.allow_dismount, args.backup_dir)
    print(f"CID={cid.hex().upper()}")
    print(f"PRODUCT={cid[3:8].decode('ascii', 'replace')!r}")
    h = cid_hash(cid)
    print(f"CidHash={h}")
    if args.expect:
        print("OK: matches the expected one" if h == args.expect.lower() else "does NOT match the expected one")
        if h != args.expect.lower():
            return 1
    return 0


def cmd_verify(args) -> int:
    dev, _ = open_dev(args, write=False)
    try:
        dev.read_at(0)
        now = dev.read_at(RESP_OFFSET)
    finally:
        dev.close()
    saved = Path(args.backup).read_bytes()
    if now == saved:
        print("OK: sector 0x55AA is identical to the backup.")
        return 0
    print("DIFFERENT from the backup. Restoring it is not implemented yet; ask for help before writing anything.")
    return 1


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    for name, fn in (("probe", cmd_probe), ("read", cmd_read)):
        sp = sub.add_parser(name)
        sp.add_argument("--drive", help="Windows: drive letter of the card (e.g. D)")
        sp.add_argument("--dev", help="Linux: card device (e.g. /dev/sdb)")
        if name == "read":
            sp.add_argument("--allow-dismount", action="store_true",
                            help="Windows: allows locking/dismounting the volume during the read")
            sp.add_argument("--expect", help="expected CidHash (from Windows/progres.csv)")
            sp.add_argument("--backup-dir", default=None, help="default: ~/mazda-backups/sector55AA")
        sp.set_defaults(func=fn)
    sp = sub.add_parser("verify", help="checks sector 0x55AA against a backup (read-only)")
    sp.add_argument("--drive"); sp.add_argument("--dev")
    sp.add_argument("backup", help="sector_55AA_*.bin file saved by read")
    sp.set_defaults(func=cmd_verify)
    args = p.parse_args()
    if os.name != "nt":
        from .core import use_invoking_user_home
        use_invoking_user_home()     # sudo/pkexec: the saved sector goes to the calling user's home
    try:
        return args.func(args)
    except Fail as e:
        print(f"ERROR: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
