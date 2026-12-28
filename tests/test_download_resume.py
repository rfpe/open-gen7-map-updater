# SPDX-License-Identifier: GPL-3.0-or-later
"""Resumable download and content verification, against a local 'CDN' that supports Range."""
import hashlib, http.server, os, re, shutil, subprocess, sys, tempfile, threading
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from gen7map import core as m  # noqa: E402

m.RETRY_INTERVAL = 0
root = Path(tempfile.mkdtemp())
cdn = root / "cdn" / "cmu007g"; cdn.mkdir(parents=True)
PW = "testPassword1"
SZ = shutil.which("7z")

# a real .7z package, encrypted and split into parts (like Mazda's)
src = root / "src"; (src / "MAP" / "map").mkdir(parents=True); (src / "squashfs").mkdir()
files = {"MAP/map/a.bin": os.urandom(700_000), "MAP/map/b.txt": b"map\n" * 1000, "squashfs/c.img": os.urandom(500_000)}
for k, v in files.items():
    (src / k).write_bytes(v)
subprocess.run([SZ, "a", "-t7z", f"-p{PW}", "-mhe=on", "-mx=0", "-v300k", str(cdn / "EU_1.7z"), "MAP", "squashfs"],
               cwd=src, check=True, capture_output=True)
names = sorted(p.name for p in cdn.iterdir())
parts = {n: (cdn / n).read_bytes() for n in names}
sums = {n: hashlib.md5(b).hexdigest() for n, b in parts.items()}

log = []           # (name, requested range, status)
mode = {}          # name -> "cut" (cuts in the middle once) | "norange" (ignores Range)

class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        name = self.path.rsplit("/", 1)[-1]
        data = parts[name]
        rng = self.headers.get("Range")
        start = int(re.match(r"bytes=(\d+)-", rng).group(1)) if rng else 0
        if mode.get(name) == "norange":
            start = 0; rng = None
        if start >= len(data):
            self.send_response(416); self.end_headers(); log.append((name, rng, 416)); return
        body = data[start:]
        self.send_response(206 if rng else 200)
        self.send_header("Content-Length", str(len(body)))
        if rng:
            self.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")
        self.end_headers()
        log.append((name, rng, 206 if rng else 200))
        if mode.get(name) == "cut":
            mode.pop(name)
            self.wfile.write(body[: len(body) // 2]); self.wfile.flush()
            self.connection.shutdown(2)   # drops the connection in the middle
            return
        self.wfile.write(body)

srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()

class FakeApi: pass
def session(check="parts"):
    s = m.Session.__new__(m.Session)
    s.args = SimpleNamespace(jobs=2, cache=str(root / "cache"), check=check, sevenzip=SZ)
    s.cid_hash, s.new_ver = "h", "v"
    s.catalog = SimpleNamespace(download_url=f"http://127.0.0.1:{srv.server_port}/", archive_checksums=lambda n: sums)
    s.map_node, s.cmu_version, s.archive_base, s.parts = None, "cmu007g", "EU_1.7z", len(names)
    s.secrets = SimpleNamespace(archive_password=lambda: PW)
    s.cid = SimpleNamespace(pid="7GEN")
    s.api = FakeApi()
    return s


m.fetch_file_list = lambda api, cat, node, pid, cache=None: ({}, 0)   # replaced by a real list in 6)

ok = total = 0
def check(name, cond):
    global ok, total; total += 1; ok += bool(cond); print(("PASS  " if cond else "FAIL  ") + name)

d = root / "cache" / "h" / "v"; d.mkdir(parents=True)
# 1) part interrupted in an earlier run (.part with half of it) -> continues with Range
first = names[0]
(d / (first + ".part")).write_bytes(parts[first][:200_000])
# 2) the connection drops in the middle of the 2nd part -> continues with Range on the retry
mode[names[1]] = "cut"
# 3) the server ignores Range on the 3rd (which also has a .part) -> starts over from zero
(d / (names[2] + ".part")).write_bytes(parts[names[2]][:100_000]); mode[names[2]] = "norange"
session().download()
check("all parts downloaded and correct", all((d / n).read_bytes() == parts[n] for n in names))
check("old .part continued with Range from 200000", (first, "bytes=200000-", 206) in log)
r2 = [x for x in log if x[0] == names[1]]
check("drop in the middle: the 2nd attempt asks only for the rest (Range)", len(r2) == 2 and r2[1][1] and r2[1][2] == 206)
check("server without Range: starts over and ends up right", (d / names[2]).read_bytes() == parts[names[2]])
check("no .part left over", not list(d.glob("*.part")))

# 4) second run: saved state -> requests nothing and does not recompute MD5
log.clear()
calls = []
orig = m.md5_file; m.md5_file = lambda p: calls.append(p) or orig(p)
session().download()
m.md5_file = orig
check("2nd run: nothing downloaded and part MD5s not recomputed (saved state)", not log and not calls)

# 5) part corrupted on disk after the download -> the state notices (mtime/size changed) and downloads it again
(d / names[-1]).write_bytes(b"corrupted")
log.clear(); session().download()
check("part changed on disk is detected and downloaded again", [x[0] for x in log] == [names[-1]] and (d / names[-1]).read_bytes() == parts[names[-1]])

# 6) content verification
session("7z").download()
check("check 7z: package OK", True)
session("password").download()
check("check password (default): proves the password without testing every file", True)
bad = session("password")
bad.secrets = SimpleNamespace(archive_password=lambda: "wrong")
try:
    bad.download(); check("check password detects a wrong password", False)
except m.Fail:
    check("check password detects a wrong password", True)
lst = {k: [hashlib.md5(v).hexdigest()] for k, v in files.items()}
m.fetch_file_list = lambda api, cat, node, pid, cache=None: (lst, 0)
session("full").download()
check("check full: the 3 files match the list", True)
lst["MAP/map/b.txt"] = ["0" * 32]
try:
    session("full").download(); check("check full detects a mismatching file", False)
except m.Fail as e:
    check("check full detects a mismatching file", "do not match" in str(e))

# 7) Ctrl+C in the middle: the part in progress stays as .part and the next run continues from it
import time as _t
for n in names:
    (d / n).unlink()
(d / m.STATE_FILE).unlink()
slow = names[0]
orig_write = H.do_GET
def slow_get(self):
    if self.path.endswith(slow) and not self.headers.get("Range"):
        data = parts[slow]
        self.send_response(200); self.send_header("Content-Length", str(len(data))); self.end_headers()
        self.wfile.write(data[:120_000]); self.wfile.flush(); _t.sleep(5)   # stalls in the middle
        try:
            self.wfile.write(data[120_000:])
        except OSError:
            pass
        log.append((slow, None, 200)); return
    return orig_write(self)
H.do_GET = slow_get
orig_ac = m.concurrent.futures.as_completed
def ctrl_c(futs, *a, **k):
    _t.sleep(0.5)
    raise KeyboardInterrupt
m.concurrent.futures.as_completed = ctrl_c
try:
    session().download(); check("Ctrl+C interrupts", False)
except KeyboardInterrupt:
    check("Ctrl+C interrupts the download", True)
m.concurrent.futures.as_completed = orig_ac
partial = (d / (slow + ".part"))
check("part in progress kept as .part (120000 bytes)", partial.exists() and partial.stat().st_size == 120_000)
H.do_GET = orig_write
log.clear(); session().download()
check("after Ctrl+C: continues with Range from where it stopped", (slow, "bytes=120000-", 206) in log
      and all((d / n).read_bytes() == parts[n] for n in names))

print(f"\n{ok}/{total} cases passed  ({len(names)} parts)")
srv.shutdown()
