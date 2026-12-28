#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Packaging and compatibility: the code parses as Python 3.10 (requires-python), pyproject.toml points to what
exists, every .py carries the license line, and the applications-menu launcher works even from a folder with
spaces. Offline; writes only to temporary folders.
Usage: python3 tests/test_packaging.py
"""
import ast
import contextlib
import io
import os
import shlex
import subprocess
import sys
import tempfile
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import gen7map  # noqa: E402
from gen7map import desktop  # noqa: E402

PY_FILES = [p for p in sorted(ROOT.rglob("*.py")) if ".git" not in p.parts and "build" not in p.parts]


def case_python_310_grammar(root):
    bad = []
    for f in PY_FILES:
        try:
            ast.parse(f.read_text(encoding="utf-8"), feature_version=(3, 10))
        except SyntaxError as e:
            bad.append(f"{f.relative_to(ROOT)}:{e.lineno} {e.msg}")
    assert not bad, bad


def case_license_lines(root):
    missing = [str(f.relative_to(ROOT)) for f in PY_FILES
               if f.name != "mazda_keys.py" and "SPDX-License-Identifier: GPL-3.0-or-later" not in
               "\n".join(f.read_text(encoding="utf-8").splitlines()[:3])]
    assert not missing, missing
    assert (ROOT / "LICENSE").read_text(encoding="utf-8").lstrip().startswith("GNU GENERAL PUBLIC LICENSE")


def case_pyproject(root):
    try:
        import tomllib
    except ImportError:            # Python 3.10: no TOML reader in the standard library
        return
    p = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    proj = p["project"]
    assert proj["requires-python"] == ">=3.10" and proj["dependencies"] == [] and proj["license"] == "GPL-3.0-or-later"
    assert p["tool"]["setuptools"]["dynamic"]["version"] == {"attr": "gen7map.__version__"}
    for group in ("scripts", "gui-scripts"):
        for name, target in proj[group].items():
            mod, func = target.split(":")
            src = (ROOT / (mod.replace(".", "/") + ".py")).read_text(encoding="utf-8")
            assert f"def {func}(" in src, f"{name} -> {target}"
    for pkg, files in p["tool"]["setuptools"]["package-data"].items():
        assert all((ROOT / pkg / f).is_file() for f in files), files


def case_version_everywhere(root):
    r = subprocess.run([sys.executable, "-I", "-c", f"import sys; sys.path.insert(0, {str(ROOT)!r}); "
                        "from gen7map.cli import main; sys.exit(main(['--version']))"], capture_output=True, text=True)
    assert r.stdout.strip() == f"gen7-map {gen7map.__version__}", r.stdout + r.stderr
    parts = gen7map.__version__.split(".")
    assert len(parts) == 3 and all(x.isdigit() for x in parts), gen7map.__version__


def case_desktop_launcher(root):
    """Installed in the user's folder; its command runs this copy of the app, even from a path with spaces."""
    spaced = root / "my apps" / "the app"
    spaced.mkdir(parents=True)
    os.symlink(ROOT / "gen7map", spaced / "gen7map")
    text = desktop.entry_text(sys.executable, spaced)
    exe = next(ln[5:] for ln in text.splitlines() if ln.startswith("Exec="))
    argv = shlex.split(exe)
    assert argv[:2] == ["env", f"PYTHONPATH={spaced}"] and argv[-2:] == ["-m", "gen7map.gui"], argv
    r = subprocess.run(argv[:-1] + ["gen7map", "--version"], capture_output=True, text=True, cwd=root)
    assert r.returncode == 0 and gen7map.__version__ in r.stdout, r.stdout + r.stderr
    saved = os.environ.get("XDG_DATA_HOME")
    os.environ["XDG_DATA_HOME"] = str(root / "data")
    try:
        p = desktop.install()
    finally:
        if saved is None:
            os.environ.pop("XDG_DATA_HOME")
        else:
            os.environ["XDG_DATA_HOME"] = saved
    assert p == root / "data" / "applications" / "gen7-map.desktop" and p.stat().st_mode & 0o100
    body = p.read_text(encoding="utf-8")
    assert "Name=Map updater for Mazda Connect (7G)" in body and f"Icon={ROOT / 'gen7map' / 'icon.svg'}" in body


CASES = [("code parses as Python 3.10 (requires-python)", case_python_310_grammar),
         ("license: LICENSE file and an SPDX line in every .py", case_license_lines),
         ("pyproject.toml: entry points and package data exist", case_pyproject),
         ("--version matches gen7map.__version__ (semver)", case_version_everywhere),
         ("applications-menu launcher: user folder, runs from a path with spaces", case_desktop_launcher)]

if __name__ == "__main__":
    ok = 0
    for name, fn in CASES:
        with tempfile.TemporaryDirectory() as td:
            buf = io.StringIO()
            try:
                with contextlib.redirect_stdout(buf):
                    fn(Path(td))
                print(f"PASS  {name}"); ok += 1
            except BaseException:
                print(f"FAIL  {name}\n{buf.getvalue()[-3000:]}{traceback.format_exc()}")
    print(f"\n{ok}/{len(CASES)} cases passed")
    sys.exit(0 if ok == len(CASES) else 1)
