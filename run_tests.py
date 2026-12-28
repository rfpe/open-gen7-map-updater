#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Runs every tests/test_*.py, each in its own isolated interpreter, and prints the total.
All tests are offline and touch no card. Usage: python3 run_tests.py [-v] [name ...]
  -v      show the whole output of a file that fails
  name    only the files whose name contains it (e.g. workflow)
"""
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def main() -> int:
    args = sys.argv[1:]
    verbose = "-v" in args
    names = [a for a in args if a != "-v"]
    files = [f for f in sorted((ROOT / "tests").glob("test_*.py")) if not names or any(n in f.name for n in names)]
    ok = total = 0
    failed = []
    t0 = time.time()
    for f in files:
        r = subprocess.run([sys.executable, "-I", str(f)], capture_output=True, text=True, cwd=ROOT)
        out = (r.stdout + r.stderr).strip()
        last = out.splitlines()[-1] if out else "(no output)"
        m = re.search(r"(\d+)/(\d+) cases passed", last)
        if m:
            ok, total = ok + int(m[1]), total + int(m[2])
        good = r.returncode == 0 and m and m[1] == m[2]
        print(f"{'ok  ' if good else 'FAIL'}  {f.name:<28} {last}")
        if not good:
            failed.append(f.name)
            if verbose:
                print("\n".join("      " + ln for ln in out.splitlines()))
    print(f"\n{ok}/{total} cases passed in {len(files)} files ({time.time() - t0:.0f} s)"
          + (f"; FAILED: {', '.join(failed)}" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
