# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests sm_cid.py against a simulated card (no hardware)."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from gen7map import sm_cid as s  # noqa: E402

CID = bytes.fromhex("0941503747454E2010123456780161FD")  # synthetic (AP, 7GEN, valid CRC7)


class FakeCard(s.RawDevice):
    """SM card: the 5 knock reads in order enable vendor mode."""
    def __init__(self, sig=b"SM2683", vendor=True, cid=CID):
        self.data = {}          # "normal" sectors
        self.hist = []
        self.vendor_on = False
        self.pending_cmd = False
        self.sig, self.vendor, self.cid = sig, vendor, cid
        self.writes = []
        self.data[s.RESP_OFFSET] = b"\x5a" * 512   # user data in sector 0x55AA

    def read_at(self, off):
        self.hist = (self.hist + [off])[-5:]
        if self.pending_cmd and off == s.RESP_OFFSET:
            self.pending_cmd = False
            if self.sig.startswith(b"SM270"):          # variant 6: reversed, the CRC becomes garbage
                return bytes([0x00]) + self.cid[:15][::-1] + bytes(496)
            return self.cid + bytes(496)
        if self.vendor and tuple(self.hist) == s.KNOCK:
            self.vendor_on = True
            r = bytearray(512)
            if self.sig.startswith(b"SM270"):
                r[0:6] = self.sig; r[6:16] = b" VendorCMD"
            else:
                r[8:8 + len(self.sig)] = self.sig
            return bytes(r)
        if off == 0:
            self.vendor_on = False
        return self.data.get(off, bytes(512))

    def write_at(self, off, data):
        self.writes.append(off)
        v6 = self.sig.startswith(b"SM270")
        good = (data[0] == 0x0E and data[1] == 1) if v6 else (data[1] == 0x0A and data[11] == 1)
        if self.vendor_on and off == s.CMD_OFFSET and good:
            self.pending_cmd = True
        else:
            self.data[off] = data  # outside vendor mode: it ruins the data!

    def close(self):
        pass


ok = total = 0
def check(name, cond):
    global ok, total; total += 1
    print(("PASS  " if cond else "FAIL  ") + name); ok += bool(cond)

c = FakeCard(); f, sig, v, _ = s.probe(c)
check("probe detects SM2683 -> variant 2, without writing", f and v == 2 and not c.writes)
for sg, want in ((b"SM2685", 3), (b"SM2702", 4), (b"SM2683", 2)):
    r = bytearray(512); r[8:14] = sg
    check(f"detect {sg.decode()} -> variant {want}", s.detect(bytes(r))[2] == want)
r = bytearray(512); r[0:6] = b"SM2706"
check("detect SM2706 (position 0) -> variant 7", s.detect(bytes(r))[2] == 7)
check("detect without signature -> not found", not s.detect(bytes(512))[0])

c = FakeCard(vendor=False); f, *_ = s.probe(c)
check("ordinary card: probe finds nothing and writes nothing", not f and not c.writes)
try:
    s.read_cid_v123(c); check("ordinary card: read refuses", False)
except s.Fail:
    check("ordinary card: read refuses without writing", not c.writes and c.data[s.RESP_OFFSET] == b"\x5a" * 512)

c = FakeCard(); s.probe(c); got = s.read_cid_v123(c)
check("read returns the right CID", got == CID)
check("read writes only the command sector", c.writes == [s.CMD_OFFSET])
check("user sector 0x55AA intact", c.data[s.RESP_OFFSET] == b"\x5a" * 512)
check("CID passes validation (AP, 7GEN, CRC7)", s.validate_cid(CID) == [])
bad = bytearray(CID); bad[15] ^= 2
check("wrong CRC is detected", any("CRC7" in p for p in s.validate_cid(bytes(bad))))
c = FakeCard(sig=b"SM2707"); f, sig, v, resp = s.probe(c)
check("real SM2707 ('SM2707 VendorCMD') -> variant 6", f and v == 6 and resp[:16] == b"SM2707 VendorCMD")
got, raw_last = s.read_cid(c, v)
check("variant 6: CID un-reversed and CRC recomputed = real CID", got == CID)
check("variant 6: writes only the command sector", c.writes == [s.CMD_OFFSET])
check("variant 6: user sector 0x55AA intact", c.data[s.RESP_OFFSET] == b"\x5a" * 512)
c = FakeCard(vendor=False)
try:
    s.read_cid_v6(c); check("variant 6 without signature: refuses", False)
except s.Fail:
    check("variant 6 without signature: refuses without writing", not c.writes)
try:
    s.read_cid(FakeCard(), 7); check("variant 7: refuses", False)
except s.Fail:
    check("variant 7 (not decoded): refuses", True)
import tempfile
from gen7map import core as core  # noqa: E402
tmp = tempfile.mkdtemp()
card = FakeCard(sig=b"SM2707")
s.open_dev = lambda args, write, out=print: (card, None)
got = s.read_card(drive="D", allow_dismount=True, backup_dir=tmp, out=lambda m: None)
check("read_card (integrated): right CID and sector backup saved", got == CID and len(list(Path(tmp).iterdir())) == 1)
s.default_backup_dir = lambda: Path(tmp)   # never the real ~/mazda-backups
card = FakeCard(sig=b"SM2707")
ns = core.build_parser().parse_args(["--cid-card", "D", "cid"])
c2 = core.read_cid(ns)
check("core --cid-card -> Cid with the same hash as sm_cid", c2.cid_hash(core.Secrets().cid_salt) == s.cid_hash(CID))
card = FakeCard(vendor=False)
try:
    core.read_cid(core.build_parser().parse_args(["--cid-card", "D", "cid"])); check("core: card without SM fails", False)
except core.Fail as e:
    check("core: card without SM -> clear error and nothing written", "NOTHING was written" in str(e) and not card.writes)
print(f"\n{ok}/{total} cases passed")
