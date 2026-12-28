#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Settings: backup retention (which backups may go), deleting a backup, downloaded maps, backups an interrupted
flow still needs, and the Settings window itself (gui.py --self-test-settings; skipped without a display).
Everything in temporary folders: never the user's backups, cache, profiles or configuration.
Usage: python3 tests/test_settings.py
"""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
GUI_MAIN = (f"import sys; sys.path.insert(0, {str(HERE.parent)!r}); "   # the window, as gen7-map-gui runs it
            "from gen7map.gui import main; sys.exit(main())")
os.environ["MAZDA_MAP_DATA"] = tempfile.mkdtemp(prefix="mazda-test-settings-")   # never the real profile
os.environ["MAZDA_MAP_CFG"] = os.path.join(os.environ["MAZDA_MAP_DATA"], "no-cfg.json")
sys.path.insert(0, str(HERE.parent))
from gen7map import card_profile  # noqa: E402
from gen7map import workflow  # noqa: E402

H = "5e1f0c3a9b7d24e68f0a1c2b3d4e5f60"   # synthetic CidHash (never a real card's)
OTHER = "0123456789abcdef0123456789abcdef"


def image(bk: Path, card: str, version: str, stamp: str, status="verified", **meta) -> Path:
    """A synthetic image backup: <bk>/<card>/<version>_<stamp>/card.img(.json)."""
    img = bk / card / f"{version}_{stamp}" / "card.img"
    img.parent.mkdir(parents=True, exist_ok=True)
    img.write_text("x")
    created = f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:8]}T{stamp[9:11]}:{stamp[11:13]}:00"
    Path(str(img) + ".json").write_text(json.dumps({"status": status, "cid_hash": card, "map": version,
                                                     "created": created, "blocks": [[0, 10**9, "h"]], **meta}))
    return img


def plan(bk: Path, keep: int, protect=()) -> list[str]:
    return [Path(b["path"]).parent.name if b["kind"] == "image" else Path(b["path"]).name
            for b in card_profile.prune_plan(card_profile.catalog(None, bk), keep, protect)]


def case_keep_most_recent_verified(root):
    bk = root / "bk"
    image(bk, H, "25Q4", "20260101-0900", test=False)
    image(bk, H, "26Q1", "20260401-0900", test=False)
    image(bk, H, "26Q1", "20260402-0900", test=False)
    assert plan(bk, 2) == ["25Q4_20260101-0900"], plan(bk, 2)
    assert plan(bk, 1) == ["25Q4_20260101-0900", "26Q1_20260401-0900"], plan(bk, 1)
    assert plan(bk, 5) == []
    assert plan(bk, 0) == plan(bk, 1), "keep is at least 1: the newest backup never goes"


def case_test_and_cards_counted_apart(root):
    """The test card's backups never push out the real card's, and two cards are counted apart."""
    bk = root / "bk"
    image(bk, H, "26Q1", "20260401-0900", test=False)
    image(bk, H, "26Q1", "20260501-0900", test=True)
    image(bk, H, "26Q2", "20260601-0900", test=True)
    image(bk, OTHER, "26Q1", "20260301-0900")
    assert plan(bk, 1) == ["26Q1_20260501-0900"], plan(bk, 1)


def case_unverified(root):
    """An unverified backup older than the newest verified one goes; a newer one may be in progress: it stays.
    A card with no verified backup loses nothing."""
    bk = root / "bk"
    image(bk, H, "26Q1", "20260101-0900", status="reading")
    image(bk, H, "26Q1", "20260401-0900")
    image(bk, H, "26Q2", "20260601-0900", status="reading")
    image(bk, OTHER, "26Q1", "20260101-0900", status="reading")
    image(bk, OTHER, "26Q1", "20260201-0900", status="reading")
    assert plan(bk, 1) == ["26Q1_20260101-0900"], plan(bk, 1)


def case_protected_and_official(root):
    """Backups an interrupted update/restore needs are kept; the official app's are never ours to delete."""
    bk = root / "bk"
    old = image(bk, H, "25Q4", "20260101-0900")
    image(bk, H, "26Q1", "20260401-0900")
    assert plan(bk, 1, protect={str(old)}) == []
    assert plan(bk, 1, protect={str(old.parent)}) == []
    items = card_profile.catalog(None, bk) + [{"path": "/x", "source": "official app", "map": "25Q1",
                                               "date": "2025-01-01 00:00", "verified": False, "kind": "files"}]
    assert [b["map"] for b in card_profile.prune_plan(items, 1)] == ["25Q4"]


def case_files_backup(root):
    """Files-mode backups (backup.json) follow the same rule."""
    bk = root / "bk"
    for stamp, ver in (("2026-01-01T09:00:00", "25Q4"), ("2026-04-01T09:00:00", "26Q1")):
        d = bk / H / f"{ver}_x"
        d.mkdir(parents=True)
        (d / "backup.json").write_text(json.dumps({"map": ver, "started": stamp, "status": "complete",
                                                   "verified": True, "cid_hash": H}))
    assert plan(bk, 1) == ["25Q4_x"], plan(bk, 1)


def case_delete_backup(root):
    bk = root / "bk"
    old = image(bk, H, "25Q4", "20260101-0900")
    keep = image(bk, H, "26Q1", "20260401-0900")
    (old.parent / "work.img.registration.done.json").write_text("{}")
    for b in card_profile.prune_plan(card_profile.catalog(None, bk), 1):
        card_profile.delete_backup(b, bk)
    assert not old.parent.exists() and keep.exists() and (bk / H).is_dir()


def case_delete_refuses(root):
    """Only our backups, only inside the backup folder."""
    bk, elsewhere = root / "bk", root / "elsewhere"
    img = image(elsewhere, H, "25Q4", "20260101-0900")
    b = card_profile.catalog(None, elsewhere)[0]
    for bad, where in ((b, bk), (dict(b, source="official app"), elsewhere)):
        try:
            card_profile.delete_backup(bad, where)
            raise AssertionError("should refuse")
        except card_profile.ProfileError:
            pass
    plain = elsewhere / "plain"
    plain.mkdir()
    try:
        card_profile.delete_backup({"path": str(plain), "source": "this app", "kind": "files"}, elsewhere)
        raise AssertionError("a folder without backup.json is not a backup")
    except card_profile.ProfileError:
        pass
    assert img.exists() and plain.exists()


def case_downloads(root):
    cache = root / "cache"
    (cache / H / "26Q2042003").mkdir(parents=True)
    (cache / H / "26Q2042003" / "x.7z.001").write_bytes(b"7" * 5000)
    d = card_profile.downloads(cache)
    assert [(x["card"], x["version"]) for x in d] == [(H, "26Q2042003")] and d[0]["bytes"] >= 5000, d
    assert card_profile.downloads(root / "none") == []


def case_paths_in_use(root):
    jd = card_profile.data_dir() / "journal"
    jd.mkdir(parents=True, exist_ok=True)
    (jd / f"{H}.json").write_text(json.dumps({"kind": "restore", "status": "failed", "image": "/b/i/card.img",
                                              "backup": "/b/c/card.img"}))
    (jd / f"{OTHER}.json").write_text(json.dumps({"status": "done", "backup": "/b/old/card.img"}))
    try:
        assert workflow.paths_in_use() == {"/b/i/card.img", "/b/c/card.img"}, workflow.paths_in_use()
        assert [j.d["image"] for j in workflow.active_journals()] == ["/b/i/card.img"]
    finally:
        for f in jd.glob("*.json"):
            f.unlink()


def case_window(root):
    """The Settings window: what it says, the cleanup it proposes, and the values it saves."""
    bk, cache = root / "bk", root / "cache"
    image(bk, H, "25Q4", "20260101-0900", test=False)
    image(bk, H, "26Q1", "20260401-0900", test=False)
    (cache / H / "26Q2042003").mkdir(parents=True)
    (cache / H / "26Q2042003" / "x.7z.001").write_bytes(b"7" * 5000)
    cfg = root / "cfg.json"
    cfg.write_text(json.dumps({"backup_dir": str(bk), "cache": str(cache)}))
    r = subprocess.run([sys.executable, "-I", "-c", GUI_MAIN, "--self-test", "--standard",
                        "--self-test-settings", "--cards", str(_no_cards(root))],
                       env=dict(os.environ, MAZDA_MAP_CFG=str(cfg)), capture_output=True, text=True, timeout=60)
    if "Could not open the window" in r.stdout or "tkinter is not installed" in r.stdout + r.stderr:
        print("(no display: the window was not opened)")
        return
    out = {ln.split(":", 1)[0]: ln.split(":", 1)[1].strip() for ln in r.stdout.splitlines() if ":" in ln}
    assert out.get("settings_backups", "").startswith("2 backup(s)") and "Nothing to delete" in \
        out["settings_backups"] and out["settings_backups"].endswith("disabled"), r.stdout + r.stderr
    assert "26Q2042003" in out["settings_downloads"] and out["settings_downloads"].endswith("normal"), out
    assert out["prune"] == "-" and out["prune_after_save"] == "2026-01-01 09:00", out
    assert out["test_option_hidden"] == out["test_option_shown"] == out["test_option_hidden_again"] == "True", out
    # the test-card option stays on after developer mode is turned off (that is how it is meant to be used)
    assert json.loads(out["saved"]) == {"keep_backups": 1, "jobs": 5, "dev_mode": False, "allow_test_update": True}, out
    assert (bk / H / "25Q4_20260101-0900").is_dir(), "saving never deletes by itself"


def _no_cards(root: Path) -> Path:
    f = root / "cards.json"
    f.write_text("[]")
    return f


CASES = [("retention: the N most recent verified backups stay", case_keep_most_recent_verified),
         ("retention: test-card backups and other cards counted apart", case_test_and_cards_counted_apart),
         ("retention: unverified backups; a card with none verified loses nothing", case_unverified),
         ("retention: never what an interrupted flow needs, never the official app's", case_protected_and_official),
         ("retention: files-mode backups too", case_files_backup),
         ("delete: the whole backup folder, the others stay", case_delete_backup),
         ("delete: refuses what is not ours or outside the backup folder", case_delete_refuses),
         ("downloaded maps listed with their size", case_downloads),
         ("backups in use by interrupted flows", case_paths_in_use),
         ("Settings window: shows, proposes, saves; test option only under developer mode", case_window)]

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
