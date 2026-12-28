#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Builds a manifest (path, size, MD5) of the whole card, READ-ONLY, and compares it
with the official MD5 list (.lst) of the installed version.

- Resumable: every finished file goes to <output>/manifest.partial.tsv right away.
  If interrupted, running again skips what was already done (same path, size and mtime).
- Progress: prints a "PROGRESS ..." line every ~1% or 60 s, with speed and ETA.

Usage: python3 sd_manifest.py <card root> <output folder> [mapInfo.xml pid]
       e.g. python3 sd_manifest.py D:/ manifest-out mapInfo.xml 7GEN
"""
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from gen7map import core as m  # noqa: E402

SKIP = {"System Volume Information"}


def fmt_t(s: float) -> str:
    s = int(s)
    return f"{s // 3600}h{s % 3600 // 60:02d}m" if s >= 3600 else f"{s // 60}m{s % 60:02d}s"


def main() -> int:
    if len(sys.argv) < 3 or sys.argv[1] in ("-h", "--help"):
        print("usage: sd_manifest.py <card mount point> <manifest.tsv>   (read-only, resumable MD5 manifest)")
        return 0 if len(sys.argv) > 1 and sys.argv[1] in ("-h", "--help") else 2
    sd, out = Path(sys.argv[1]), Path(sys.argv[2])
    out.mkdir(parents=True, exist_ok=True)
    partial = out / "manifest.partial.tsv"

    # 1) quick inventory (metadata only)
    files = []
    for root, dirs, names in os.walk(sd):
        dirs[:] = sorted(d for d in dirs if d not in SKIP)
        for fn in sorted(names):
            p = Path(root) / fn
            st = p.stat()
            files.append((p.relative_to(sd).as_posix(), st.st_size, int(st.st_mtime)))
    total_bytes = sum(f[1] for f in files)
    print(f"INVENTORY {len(files)} files, {total_bytes / 1e9:.2f} GB", flush=True)

    # 2) resume what was already done
    done: dict[str, tuple[int, int, str]] = {}
    if partial.exists():
        for line in partial.read_text(encoding="utf-8").splitlines():
            parts = line.split("\t")
            if len(parts) == 4:
                done[parts[0]] = (int(parts[1]), int(parts[2]), parts[3])
    cur = {f[0]: f for f in files}
    done = {k: v for k, v in done.items() if k in cur and cur[k][1] == v[0] and cur[k][2] == v[1]}
    done_bytes = sum(v[0] for v in done.values())
    if done:
        print(f"RESUMING {len(done)} files already done ({done_bytes / 1e9:.2f} GB)", flush=True)

    # 3) MD5 of the rest, saving each result right away
    t0, last_print, last_pct = time.time(), 0.0, -1
    session_bytes = 0
    with open(partial, "a", encoding="utf-8") as f:
        for rel, size, mtime in files:
            if rel in done:
                continue
            md5 = m.md5_file(sd / rel)
            f.write(f"{rel}\t{size}\t{mtime}\t{md5}\n")
            f.flush()
            done[rel] = (size, mtime, md5)
            done_bytes += size
            session_bytes += size
            now = time.time()
            pct = int(100 * done_bytes / total_bytes) if total_bytes else 100
            if pct != last_pct or now - last_print >= 60:
                speed = session_bytes / max(now - t0, 1e-6)
                eta = (total_bytes - done_bytes) / speed if speed else 0
                print(f"PROGRESS {pct:3d}%  {len(done)}/{len(files)} files  "
                      f"{done_bytes / 1e9:.2f}/{total_bytes / 1e9:.2f} GB  {speed / 1e6:.1f} MB/s  ETA {fmt_t(eta)}",
                      flush=True)
                last_print, last_pct = now, pct

    # 4) final manifest
    with open(out / "manifest.tsv", "w", encoding="utf-8") as f:
        f.write("path\tsize\tmd5\n")
        for rel, size, _mt in files:
            f.write(f"{rel}\t{size}\t{done[rel][2]}\n")
    print(f"MANIFEST {len(files)} files, {total_bytes / 1e9:.2f} GB -> {out / 'manifest.tsv'}", flush=True)

    # 5) comparison with the official list
    if len(sys.argv) >= 5:
        cat = m.MapCatalog(Path(sys.argv[3]).read_text(encoding="utf-8-sig"))
        ver = m.read_map_version(sd)
        node = next((mp for mp in cat.area_node.findall("CMU/YEAR/QUARTER/MAP")
                     if mp.findtext("MAP_VERSION") == ver), None)
        if node is None:
            print(f"VERIFICATION skipped: version {ver!r} is not in mapInfo.xml", flush=True)
            return 0
        sums, _ = m.fetch_file_list(m.Api(None), cat, node, sys.argv[4])
        have = {rel.upper(): done[rel][2] for rel, _s, _t in files}
        official = {n.replace("\\", "/").upper() for n in sums}
        bad = [n for n, s in sums.items() if have.get(n.replace("\\", "/").upper()) not in s]
        extra = sorted(set(have) - official)
        with open(out / "verification.txt", "w", encoding="utf-8") as f:
            f.write(f"version={ver}\nofficial_list={len(sums)} files\nmd5_mismatch_or_missing={len(bad)}\n")
            f.writelines(f"MISMATCH {b}\n" for b in bad)
            f.write(f"files_not_in_list={len(extra)}\n")
            f.writelines(f"EXTRA {e}\n" for e in extra)
        print(f"VERIFICATION version {ver}: {len(sums)} in the official list, {len(bad)} mismatching/missing, "
              f"{len(extra)} not in the list", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
