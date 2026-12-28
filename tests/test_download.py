# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests the parallel download against a local HTTP server (no internet)."""
import hashlib, http.server, os, sys, tempfile, threading, time
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from gen7map import core as m  # noqa: E402

m.RETRY_INTERVAL = 0
root = Path(tempfile.mkdtemp()); srv_dir = root / "cdn" / "cmu007g"; srv_dir.mkdir(parents=True)
N = 9
parts = {f"EU_1.7z.{i:03d}": os.urandom(300_000 + i) for i in range(1, N + 1)}
for n, b in parts.items():
    (srv_dir / n).write_bytes(b)
sums = {n: hashlib.md5(b).hexdigest() for n, b in parts.items()}
active, peak, hits, fail_once = 0, 0, {}, {"EU_1.7z.004"}
lk = threading.Lock()

class H(http.server.SimpleHTTPRequestHandler):
    def __init__(s, *a, **k): super().__init__(*a, directory=str(root / "cdn"), **k)
    def log_message(s, *a): pass
    def do_GET(s):
        global active, peak
        name = s.path.rsplit("/", 1)[-1]
        with lk:
            active += 1; peak = max(peak, active); hits[name] = hits.get(name, 0) + 1
            corrupt = name in fail_once and hits[name] == 1
        try:
            time.sleep(0.15)
            if corrupt:
                s.send_response(200); s.send_header("Content-Length", "5"); s.end_headers(); s.wfile.write(b"junk!")
            else:
                super().do_GET()
        finally:
            with lk: active -= 1

srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()

def session(jobs):
    s = m.Session.__new__(m.Session)
    s.args = SimpleNamespace(jobs=jobs, cache=str(root)); s.cid_hash, s.new_ver = "h", "v"

    s.catalog = SimpleNamespace(download_url=f"http://127.0.0.1:{srv.server_port}/",
                                archive_checksums=lambda node: sums)
    s.map_node, s.cmu_version, s.archive_base, s.parts = None, "cmu007g", "EU_1.7z", N
    s.file_list = lambda: {}          # the official .lst is not part of this test
    return s

ok = total = 0
def check(name, cond):
    global ok, total; total += 1; ok += bool(cond); print(("PASS  " if cond else "FAIL  ") + name)

t = time.time(); d = session(3).download(); el = time.time() - t
check("all parts downloaded and identical", all((d / n).read_bytes() == b for n, b in parts.items()))
check(f"up to 3 at once (peak {peak})", peak == 3)
check("corrupted part was downloaded again", hits["EU_1.7z.004"] == 2)
check("no .part left over", not list(d.glob("*.part")))
(d / "EU_1.7z.007").unlink(); (d / "EU_1.7z.002").write_bytes(b"truncated")
hits.clear(); session(3).download()
check("resume: downloads only what is missing/wrong", sorted(hits) == ["EU_1.7z.002", "EU_1.7z.007"])
peak = 0; hits.clear(); [p.unlink() for p in d.iterdir()]; session(1).download()
check(f"--jobs 1 is sequential (peak {peak})", peak == 1)
print(f"\n{ok}/{total} cases passed  (3 in parallel: {el:.1f}s)")
srv.shutdown()
