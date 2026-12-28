#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""
extract_keys_from_exe.py: extracts the Mazda Update Toolbox constants STRAIGHT from MapUpdateGlobalAdv.exe,
without ILSpy, .NET or Windows. Standard library only; runs on Linux.

How it works (summary; details in docs/protocol.md, section "Keys"):
  1. Reads the PE and the CLI header and finds the .NET metadata (BSJB) and the #~, #Strings, #US and #Blob streams.
  2. Decodes the metadata tables (ECMA-335 §II.22): TypeDef, Field, MethodDef and FieldRVA.
  3. Walks the IL of every method looking for the patterns the C# compiler emits for
       byte[] x = new byte[N] { ... }   ->  ldc.i4 N; newarr; dup; ldtoken <RVA field>; call InitializeArray
     with the bytes in the RVA field (<PrivateImplementationDetails>). Then comes the destination:
       stsfld/stfld <field>   (plain variable)  or  ldstr "eu" ... callvirt Add  (Dictionary)
     and also  ldstr "..."; stsfld <field>  (string constant).
  4. Selects by field NAME: common.st, common.bDataTmiProd, common.DicAreabDataProd and
     frm010MapUpdate.bData.

Usage:
  python3 tools/extract_keys_from_exe.py MapUpdateGlobalAdv.exe              # shows what it found
  python3 tools/extract_keys_from_exe.py MapUpdateGlobalAdv.exe --write       # rewrites mazda_keys.py
  python3 tools/extract_keys_from_exe.py MapUpdateGlobalAdv.exe --check       # tests decryption with the server SUM
"""
from __future__ import annotations

import argparse
import struct
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent

WANT = {  # (class, field) -> name in mazda_keys
    ("common", "st"): "CID_SALT",
    ("common", "bDataTmiProd"): "TMI_KEY_ENC",
    ("common", "DicAreabDataProd"): "AREA_KEY_ENC",
    ("frm010MapUpdate", "bData"): "ARCHIVE_PW_ENC",
}


class Fail(Exception):
    pass


# ------------------------------------------------------------------ PE
class PE:
    def __init__(self, data: bytes):
        self.d = data
        if data[:2] != b"MZ":
            raise Fail("not a PE executable")
        pe = struct.unpack_from("<I", data, 0x3C)[0]
        if data[pe:pe + 4] != b"PE\0\0":
            raise Fail("PE signature missing")
        nsec = struct.unpack_from("<H", data, pe + 6)[0]
        optsz = struct.unpack_from("<H", data, pe + 20)[0]
        opt = pe + 24
        magic = struct.unpack_from("<H", data, opt)[0]
        dd = opt + (96 if magic == 0x10B else 112)
        self.cli_rva, _ = struct.unpack_from("<II", data, dd + 14 * 8)
        if not self.cli_rva:
            raise Fail("the executable is not .NET (no CLI header)")
        self.secs = []
        s = opt + optsz
        for i in range(nsec):
            vsize, va, rsize, rptr = struct.unpack_from("<IIII", data, s + 40 * i + 8)
            self.secs.append((va, max(vsize, rsize), rptr))

    def off(self, rva: int) -> int:
        for va, size, ptr in self.secs:
            if va <= rva < va + size:
                return rva - va + ptr
        raise Fail(f"RVA {rva:#x} outside the sections")


# ------------------------------------------------------------------ metadata
def cuint(b: bytes, i: int) -> tuple[int, int]:
    """ECMA-335 compressed integer (§II.23.2). Returns (value, next index)."""
    x = b[i]
    if x < 0x80:
        return x, i + 1
    if x & 0xC0 == 0x80:
        return ((x & 0x3F) << 8) | b[i + 1], i + 2
    return ((x & 0x1F) << 24) | (b[i + 1] << 16) | (b[i + 2] << 8) | b[i + 3], i + 4


# schema of tables 0x00..0x1D (everything before FieldRVA, and FieldRVA itself)
# types: 2/4 = fixed integer; 's' string; 'g' guid; 'b' blob; ('t', n) simple index; ('c', name) coded index
CODED = {
    "TypeDefOrRef": (2, [0x02, 0x01, 0x1B]),
    "HasConstant": (2, [0x04, 0x08, 0x17]),
    "HasCustomAttribute": (5, [0x06, 0x04, 0x01, 0x02, 0x08, 0x09, 0x0A, 0x00, 0x0E, 0x17, 0x14, 0x11, 0x1A,
                               0x1B, 0x20, 0x23, 0x26, 0x27, 0x28, 0x2A, 0x2C, 0x2B]),
    "HasFieldMarshal": (1, [0x04, 0x08]),
    "HasDeclSecurity": (2, [0x02, 0x06, 0x20]),
    "MemberRefParent": (3, [0x02, 0x01, 0x1A, 0x06, 0x1B]),
    "HasSemantics": (1, [0x14, 0x17]),
    "MethodDefOrRef": (1, [0x06, 0x0A]),
    "MemberForwarded": (1, [0x04, 0x06]),
    "CustomAttributeType": (3, [0x06, 0x0A]),
    "ResolutionScope": (2, [0x00, 0x1A, 0x23, 0x01]),
}
SCHEMA = {
    0x00: [2, "s", "g", "g", "g"],
    0x01: [("c", "ResolutionScope"), "s", "s"],
    0x02: [4, "s", "s", ("c", "TypeDefOrRef"), ("t", 0x04), ("t", 0x06)],
    0x03: [("t", 0x04)],
    0x04: [2, "s", "b"],
    0x05: [("t", 0x06)],
    0x06: [4, 2, 2, "s", "b", ("t", 0x08)],
    0x07: [("t", 0x08)],
    0x08: [2, 2, "s"],
    0x09: [("t", 0x02), ("c", "TypeDefOrRef")],
    0x0A: [("c", "MemberRefParent"), "s", "b"],
    0x0B: [2, ("c", "HasConstant"), "b"],
    0x0C: [("c", "HasCustomAttribute"), ("c", "CustomAttributeType"), "b"],
    0x0D: [("c", "HasFieldMarshal"), "b"],
    0x0E: [2, ("c", "HasDeclSecurity"), "b"],
    0x0F: [2, 4, ("t", 0x02)],
    0x10: [4, ("t", 0x04)],
    0x11: ["b"],
    0x12: [("t", 0x02), ("t", 0x14)],
    0x13: [("t", 0x14)],
    0x14: [2, "s", ("c", "TypeDefOrRef")],
    0x15: [("t", 0x02), ("t", 0x17)],
    0x16: [("t", 0x17)],
    0x17: [2, "s", "b"],
    0x18: [2, ("t", 0x06), ("c", "HasSemantics")],
    0x19: [("t", 0x02), ("c", "MethodDefOrRef"), ("c", "MethodDefOrRef")],
    0x1A: ["s"],
    0x1B: ["b"],
    0x1C: [2, ("c", "MemberForwarded"), "s", ("t", 0x1A)],
    0x1D: [4, ("t", 0x04)],
}


class Metadata:
    def __init__(self, pe: PE):
        d = pe.d
        cli = pe.off(pe.cli_rva)
        md_rva, _ = struct.unpack_from("<II", d, cli + 8)
        md = pe.off(md_rva)
        if d[md:md + 4] != b"BSJB":
            raise Fail(".NET metadata (BSJB) not found")
        vlen = struct.unpack_from("<I", d, md + 12)[0]
        p = md + 16 + vlen + 2
        nstreams = struct.unpack_from("<H", d, p)[0]
        p += 2
        self.streams = {}
        for _ in range(nstreams):
            off, size = struct.unpack_from("<II", d, p)
            p += 8
            end = d.index(b"\0", p)
            name = d[p:end].decode("ascii")
            p = (end + 4) & ~3
            self.streams[name] = d[md + off: md + off + size]
        self.pe = pe
        self.strings = self.streams["#Strings"]
        self.us = self.streams["#US"]
        self._tables(self.streams.get("#~") or self.streams["#-"])

    def string(self, i: int) -> str:
        return self.strings[i:self.strings.index(b"\0", i)].decode("utf-8")

    def user_string(self, i: int) -> str:
        n, j = cuint(self.us, i)
        return self.us[j:j + n - 1].decode("utf-16-le")

    def _tables(self, t: bytes):
        heap = t[6]
        valid = struct.unpack_from("<Q", t, 8)[0]
        p = 24
        self.rows = {}
        for i in range(64):
            if valid >> i & 1:
                self.rows[i] = struct.unpack_from("<I", t, p)[0]
                p += 4
        if heap & 0x40:   # extra rows (#- format)
            p += 4
        sz = {"s": 4 if heap & 1 else 2, "g": 4 if heap & 2 else 2, "b": 4 if heap & 4 else 2}

        def col_size(c):
            if c in (2, 4):
                return c
            if isinstance(c, str):
                return sz[c]
            if c[0] == "t":
                return 4 if self.rows.get(c[1], 0) >= 1 << 16 else 2
            bits, tabs = CODED[c[1]]
            return 4 if max(self.rows.get(x, 0) for x in tabs) >= 1 << (16 - bits) else 2

        self.tab = {}
        for ti in range(0x1E):
            n = self.rows.get(ti, 0)
            if not n:
                continue
            if ti not in SCHEMA:
                raise Fail(f"table {ti:#x} has no schema")
            cols = [col_size(c) for c in SCHEMA[ti]]
            rs = sum(cols)
            rows = []
            for r in range(n):
                q, vals = p + r * rs, []
                for cs in cols:
                    vals.append(struct.unpack_from("<H" if cs == 2 else "<I", t, q)[0])
                    q += cs
                rows.append(vals)
            self.tab[ti] = rows
            p += n * rs

        # owner of each field: TypeDef.FieldList defines ranges
        self.field_owner = {}
        types = self.tab[0x02]
        nfields = self.rows.get(0x04, 0)
        for i, row in enumerate(types):
            first = row[4]
            last = types[i + 1][4] if i + 1 < len(types) else nfields + 1
            name = self.string(row[1])
            for f in range(first, last):
                self.field_owner[f] = name
        self.field_rva = {row[1]: row[0] for row in self.tab.get(0x1D, [])}

    def field_name(self, idx: int) -> str:
        return self.string(self.tab[0x04][idx - 1][1])

    def method_bodies(self):
        d = self.pe.d
        for row in self.tab.get(0x06, []):
            rva = row[0]
            if not rva:
                continue
            o = self.pe.off(rva)
            h = d[o]
            if h & 3 == 2:                      # tiny header
                yield d[o + 1:o + 1 + (h >> 2)]
            else:                               # fat header
                hsize = (struct.unpack_from("<H", d, o)[0] >> 12) * 4
                code = struct.unpack_from("<I", d, o + 4)[0]
                yield d[o + hsize:o + hsize + code]


# ------------------------------------------------------------------ IL patterns
def ldc_before(code: bytes, i: int) -> tuple[int, int] | None:
    """ldc.i4 right before position i: (value, start)."""
    if i >= 5 and code[i - 5] == 0x20:
        return struct.unpack_from("<i", code, i - 4)[0], i - 5
    if i >= 2 and code[i - 2] == 0x1F:
        return struct.unpack_from("<b", code, i - 1)[0], i - 2
    if i >= 1 and 0x16 <= code[i - 1] <= 0x1E:
        return code[i - 1] - 0x16, i - 1
    return None


def scan(md: Metadata) -> dict:
    """{(class, field): value}. Value: bytes (array), str (ldstr) or {key: bytes} (Dictionary)."""
    found: dict = {}
    for code in md.method_bodies():
        entries = []                                   # (position, dictionary key, bytes)
        i = 0
        while (i := code.find(b"\x8d", i)) >= 0:
            j = i + 5                                  # newarr <type>; dup; ldtoken <field>; call ...
            if code[j:j + 2] == b"\x25\xd0" and code[j + 5:j + 6] == b"\x04" and code[j + 6:j + 7] == b"\x28":
                n = ldc_before(code, i)
                rva = md.field_rva.get(struct.unpack_from("<I", code, j + 2)[0] & 0xFFFFFF)
                if n and rva:
                    length, start = n
                    o = md.pe.off(rva)
                    blob = bytes(md.pe.d[o:o + length])
                    k = j + 11                         # instruction after call InitializeArray
                    op = code[k] if k < len(code) else 0
                    if op in (0x80, 0x7D) and code[k + 4] == 0x04:          # stsfld / stfld <field>
                        f = struct.unpack_from("<I", code, k + 1)[0] & 0xFFFFFF
                        found.setdefault((md.field_owner.get(f), md.field_name(f)), blob)
                    elif op == 0x6F and start >= 5 and code[start - 5] == 0x72:   # ldstr k; ...; callvirt Add
                        key = md.user_string(struct.unpack_from("<I", code, start - 4)[0] & 0xFFFFFF)
                        entries.append((k, key, blob))
            i += 1
        # each entry belongs to the dictionary stored by the first following stsfld
        for pos, key, blob in entries:
            q = pos
            while (q := code.find(b"\x80", q)) >= 0:
                if q + 5 <= len(code) and code[q + 4] == 0x04:
                    f = struct.unpack_from("<I", code, q + 1)[0] & 0xFFFFFF
                    found.setdefault((md.field_owner.get(f), md.field_name(f)), {}).setdefault(key, blob)
                    break
                q += 1
        # ldstr "..."; stsfld <field>
        i = 0
        while (i := code.find(b"\x72", i)) >= 0 and i + 10 <= len(code):
            if code[i + 4] == 0x70 and code[i + 5] == 0x80 and code[i + 9] == 0x04:
                f = struct.unpack_from("<I", code, i + 6)[0] & 0xFFFFFF
                s = md.user_string(struct.unpack_from("<I", code, i + 1)[0] & 0xFFFFFF)
                found.setdefault((md.field_owner.get(f), md.field_name(f)), s)
            i += 1
    return found


def extract(exe: Path) -> dict:
    md = Metadata(PE(exe.read_bytes()))
    found = scan(md)
    out = {}
    for (cls, fld), name in WANT.items():
        v = found.get((cls, fld))
        if v is None:
            raise Fail(f"{cls}.{fld} not found in the executable (did Mazda change the code?). "
                       "See docs/protocol.md, section Keys, to find the new name with ILSpy.")
        out[name] = v
    if not isinstance(out["CID_SALT"], str) or not isinstance(out["AREA_KEY_ENC"], dict):
        raise Fail("unexpected types in the extracted constants")
    return out


# ------------------------------------------------------------------ CLI
def render(keys: dict, exe: Path, version: str) -> str:
    def hexlines(b: bytes, ind: str) -> str:
        h = b.hex()
        return "\n".join(f'{ind}"{h[i:i + 64]}"' for i in range(0, len(h), 64))
    areas = "\n".join(f'    "{a}": bytes.fromhex(\n{hexlines(v, "        ")}\n    ),'
                      for a, v in sorted(keys["AREA_KEY_ENC"].items()))
    return f'''"""
mazda_keys.py: embedded constants of the Mazda Update Toolbox (MapUpdateGlobalAdv {version}).

GENERATED by extract_keys_from_exe.py from {exe.name}; do not edit by hand.
To update when a new version of the official app comes out:
    python3 tools/extract_keys_from_exe.py <new MapUpdateGlobalAdv.exe> --check --write
(see docs/protocol.md, section "Keys").

The API keys and the package password are ENCRYPTED (DES-CBC); the key that opens them is the "SUM"
the server returns from GetToolVersion on every run, as in the official app.
"""

TOOL_VERSION = "{version}"

# common.st: CidHash salt = MD5(CID_SALT + CID in uppercase hex)
CID_SALT = "{keys["CID_SALT"]}"

# common.bDataTmiProd: MapManage x-api-key (api.update-mapnavi.com), encrypted
TMI_KEY_ENC = bytes.fromhex(
{hexlines(keys["TMI_KEY_ENC"], "    ")}
)

# common.DicAreabDataProd: 7G API x-api-key per area (map-update-global.m7g.micdev.jp), encrypted
AREA_KEY_ENC = {{
{areas}
}}

# frm010MapUpdate.bData: password of the map .7z package, encrypted
ARCHIVE_PW_ENC = bytes.fromhex(
{hexlines(keys["ARCHIVE_PW_ENC"], "    ")}
)
'''


def exe_version(exe: Path) -> str:
    """File version (VS_FIXEDFILEINFO) read from the version resource."""
    d = exe.read_bytes()
    i = d.find(b"\xbd\x04\xef\xfe")
    if i < 0:
        return "?"
    ms, ls = struct.unpack_from("<II", d, i + 8)
    return f"{ms >> 16}.{ms & 0xFFFF}.{ls >> 16}"


def check(keys: dict) -> None:
    """Gets the SUM from the server (GetToolVersion, no key) and checks that everything decrypts to text."""
    from . import core
    sec = core.Secrets.from_values(keys["CID_SALT"], keys["TMI_KEY_ENC"], keys["AREA_KEY_ENC"],
                                   keys["ARCHIVE_PW_ENC"])
    core.Api(sec).tool_version("0.10.0.19045")
    tests = [("TMI", sec.tmi_key)] + [(f"area {a}", lambda a=a: sec.area_key(a)) for a in keys["AREA_KEY_ENC"]] \
        + [("package password", sec.archive_password)]
    for name, fn in tests:
        v = fn()
        if not (v and v.isprintable()):
            raise Fail(f"{name}: did not decrypt to text: the server SUM does not open these keys")
        print(f"  OK  {name}: decrypts ({len(v)} characters)")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("exe", help="MapUpdateGlobalAdv.exe of the official app")
    ap.add_argument("--write", action="store_true", help="rewrites mazda_keys.py")
    ap.add_argument("--check", action="store_true", help="checks decryption with the server SUM (network)")
    a = ap.parse_args()
    exe = Path(a.exe)
    try:
        keys = extract(exe)
        ver = exe_version(exe)
        print(f"{exe.name} version {ver}")
        print(f"  CID_SALT: {len(keys['CID_SALT'])} characters")
        print(f"  TMI_KEY_ENC: {len(keys['TMI_KEY_ENC'])} bytes")
        print(f"  AREA_KEY_ENC: " + ", ".join(f"{k}={len(v)}" for k, v in sorted(keys["AREA_KEY_ENC"].items())))
        print(f"  ARCHIVE_PW_ENC: {len(keys['ARCHIVE_PW_ENC'])} bytes")
        if a.check:
            check(keys)
        if a.write:
            (HERE / "mazda_keys.py").write_text(render(keys, exe, ver), encoding="utf-8")
            print("mazda_keys.py written")
    except Fail as e:
        print(f"ERROR: {e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
