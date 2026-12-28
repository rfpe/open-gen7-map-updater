# SPDX-License-Identifier: GPL-3.0-or-later
"""Card profiles and backup catalog.

The profile keeps what the app needs to check for and download updates WITHOUT the card: the CID,
the installed version and the licenses (m7g*.lcf, used for authentication). It is refreshed on every
read of the real card and on every update. Test cards and virtual SDs never write a profile.

Location: ~/.local/share/mazda-map/cards/<cidhash>.json (Windows: %LOCALAPPDATA%\\mazda-map),
or $MAZDA_MAP_DATA/cards (tests).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
from pathlib import Path

LCF_NAMES = ("m7g.lcf", "m7gB.lcf", "m7gC.lcf")
OFFICIAL_BACKUP_ROOTS = (Path("C:/MazdaMapdata"), Path.home() / "MazdaMapdata")
BEFORE_RESTORE = "before-restore"   # same as core.BEFORE_RESTORE


class ProfileError(Exception):
    pass


def data_dir() -> Path:
    if os.environ.get("MAZDA_MAP_DATA"):
        return Path(os.environ["MAZDA_MAP_DATA"])
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local") / "mazda-map"
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "mazda-map"


def _dir() -> Path:
    return data_dir() / "cards"


def _now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def load(cid_hash: str) -> dict | None:
    p = _dir() / f"{cid_hash}.json"
    try:
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None
    except ValueError:
        return None


def save(prof: dict) -> Path:
    d = _dir()
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{prof['cid_hash']}.json"
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(prof, indent=1, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, p)
    return p


def all_profiles() -> list[dict]:
    out = []
    for p in sorted(_dir().glob("*.json")) if _dir().is_dir() else []:
        try:
            out.append(json.loads(p.read_text(encoding="utf-8")))
        except ValueError:
            pass
    return sorted(out, key=lambda x: x.get("last_read", ""), reverse=True)


def find(prefix: str | None = None) -> dict:
    """The profile by the start of the CidHash (or by nickname); without a prefix, the only existing profile."""
    profs = all_profiles()
    if prefix:
        hits = [p for p in profs if p["cid_hash"].startswith(prefix.lower()) or p.get("nickname") == prefix]
    else:
        hits = profs
    if len(hits) == 1:
        return hits[0]
    if not hits:
        raise ProfileError("No known card" + (f" matching '{prefix}'" if prefix else "") +
                           ". Connect the card once (check --sd ...) so the app saves its profile.")
    raise ProfileError("More than one known card; pick one with --profile <start of the CidHash>: " +
                       ", ".join(p["cid_hash"][:8] + (f" ({p['nickname']})" if p.get("nickname") else "")
                                 for p in hits))


def _md5(p: Path) -> str | None:
    return hashlib.md5(p.read_bytes()).hexdigest() if p.is_file() else None


def card_state(map_dir: Path) -> dict:
    """Fingerprint of the card's licenses (MAP/)."""
    lcf = {n: _md5(map_dir / n) for n in LCF_NAMES if (map_dir / n).is_file()}
    return {"lcf_md5": lcf, "vlf_md5": _md5(map_dir / "m7g.vlf"), "par_md5": _md5(map_dir / "m7g.par")}


def update_from_card(*, cid_hex: str, cid_hash: str, product: str, area: str, version: str,
                     lcfs: list[bytes], map_dir: Path) -> tuple[dict, list[str]]:
    """Updates (or creates) the profile with what is on the card now. Returns (profile, changes since the
    last read). Unexpected changes mean someone touched the card outside this app."""
    old = load(cid_hash) or {}
    state = card_state(map_dir)
    changes = []
    if old:
        if old.get("version") != version:
            changes.append(f"map version: {old.get('version') or '?'} -> {version or '?'}")
        if old.get("lcf_md5") != state["lcf_md5"]:
            changes.append("license m7g.lcf changed")
        if old.get("vlf_md5") != state["vlf_md5"]:
            changes.append("license m7g.vlf changed")
    prof = dict(old)
    prof.update({"cid": cid_hex.upper(), "cid_hash": cid_hash, "product": product, "area": area,
                 "version": version, "lcfs": [b.hex() for b in lcfs], "last_read": _now(), **state})
    prof.setdefault("created", prof["last_read"])
    save(prof)
    return prof, changes


def record_check(cid_hash: str, *, available: str, limit: str) -> None:
    prof = load(cid_hash)
    if prof is None:
        return
    prof.update({"available": available, "deadline": limit, "last_check": _now()})
    save(prof)


def record_update(cid_hash: str, *, version: str, lcfs: list[bytes], map_dir: Path | None = None,
                  state: dict | None = None) -> None:
    prof = load(cid_hash)
    if prof is None:
        return
    prof.update({"version": version, "lcfs": [b.hex() for b in lcfs], "updated": _now(),
                 "last_read": _now(), **(state if state is not None else card_state(map_dir))})
    prof.setdefault("history", []).append({"version": version, "at": prof["updated"]})
    save(prof)


def record_restore(cid_hash: str, *, version: str) -> None:
    """A backup was written back: the card has that map again. The license fingerprints are refreshed at the
    next read of the card."""
    prof = load(cid_hash)
    if prof is None:
        return
    prof.update({"version": version, "updated": _now()})
    prof.setdefault("history", []).append({"version": version, "at": prof["updated"], "restored": True})
    save(prof)


def status_line(prof: dict) -> str:
    cur, avail = prof.get("version") or "?", prof.get("available")
    if not avail:
        return f"map {cur}; updates not checked yet"
    when = (prof.get("last_check") or "")[:16].replace("T", " ")
    if avail == cur:
        return f"map {cur}; up to date (checked {when})"
    return f"map {cur}; UPDATE AVAILABLE: {avail} (checked {when})"


# --------------------------------------------------------------------------
# Backup catalog
# --------------------------------------------------------------------------
def _ts(s: str) -> str:
    """'20260102030405' or '20260102-030405' -> '2026-01-02 03:04'."""
    d = s.replace("-", "")
    if len(d) >= 12 and d[:12].isdigit():
        return f"{d[:4]}-{d[4:6]}-{d[6:8]} {d[8:10]}:{d[10:12]}"
    return s


def catalog(cid_hash: str | None, backup_dir: Path) -> list[dict]:
    """Known backups of one card (or of all): ours (image card.img.json, or files backup.json) and the official
    app's. 'kind': image (restorable from the window, Linux) or files."""
    out = []
    if backup_dir.is_dir():
        for info_p in sorted(backup_dir.glob("*/*/backup.json")):
            owner = info_p.parent.parent.name
            try:
                info = json.loads(info_p.read_text(encoding="utf-8"))
            except ValueError:
                continue
            own = info.get("cid_hash") or owner
            if cid_hash and not cid_hash.startswith(own) and own != cid_hash:
                if owner != BEFORE_RESTORE:
                    continue
            out.append({"path": str(info_p.parent), "source": "this app", "map": info.get("map") or "?", "card": own,
                        "date": (info.get("started") or "")[:16].replace("T", " "),
                        "bytes": info.get("bytes", 0), "files": info.get("files", 0),
                        "status": info.get("status", "?"), "verified": bool(info.get("verified")),
                        "note": "made before a restore" if owner == BEFORE_RESTORE else "", "kind": "files"})
        for meta_p in sorted(backup_dir.glob("*/*/card.img.json")):   # image backups (Linux, image mode)
            try:
                meta = json.loads(meta_p.read_text(encoding="utf-8"))
            except ValueError:
                continue
            own = meta.get("cid_hash") or meta_p.parent.parent.name
            if cid_hash and own != cid_hash:
                continue
            out.append({"path": str(meta_p.with_suffix("")), "source": "this app", "map": meta.get("map") or "?",
                        "card": own,
                        "date": (meta.get("created") or "")[:16].replace("T", " "),
                        "bytes": sum(b[1] for b in meta.get("blocks", [])), "files": None,
                        "status": meta.get("status", "?"), "verified": meta.get("status") == "verified",
                        "note": "test card" if meta.get("test") else "", "kind": "image",
                        "size": meta.get("size"), "volume_id": meta.get("volume_id") or "",
                        "test": meta.get("test")})     # True / False / None (older, untagged)
    for root in OFFICIAL_BACKUP_ROOTS:
        base = root / "MapUpdateGlobalAdv" / "BkupData"
        if not base.is_dir():
            continue
        for d in sorted(base.glob("*/*")):
            if not (d / "MAP").is_dir() or (cid_hash and d.parent.name != cid_hash):
                continue
            ver, _, stamp = d.name.partition("_")
            out.append({"path": str(d), "source": "official app", "map": ver, "date": _ts(stamp),
                        "bytes": None, "files": None, "status": "complete", "verified": False, "note": "",
                        "kind": "files"})
    return sorted(out, key=lambda b: b["date"], reverse=True)


# --------------------------------------------------------------------------
# Retention (Settings): how many backups to keep, which ones may go
# --------------------------------------------------------------------------
DEFAULT_KEEP = 2


def _same(a: str, b: str) -> bool:
    try:
        return Path(a).resolve() == Path(b).resolve()
    except OSError:
        return a == b


def prune_plan(items: list[dict], keep: int, protect=()) -> list[dict]:
    """Backups that may be deleted: per card, and separately for the test card's (tag test=True), the `keep`
    most recent VERIFIED backups stay; older ones go, and so do unverified ones older than the newest verified
    (a newer unverified one may be in progress: it stays). Never the official app's, never a path in `protect`
    (an interrupted update or restore still needs it), and nothing at all for a card with no verified backup."""
    keep = max(1, int(keep))
    groups: dict = {}
    for b in items:
        if b.get("source") == "this app":
            groups.setdefault((b.get("card"), b.get("test") is True), []).append(b)
    out = []
    for group in groups.values():
        group = sorted(group, key=lambda b: b["date"], reverse=True)
        verified = [b for b in group if b["verified"]]
        if not verified:
            continue
        kept = verified[:keep]
        newest = verified[0]["date"]
        for b in group:
            if b in kept or (not b["verified"] and b["date"] >= newest):
                continue
            if any(_same(b["path"], p) or _same(backup_folder(b), p) for p in protect):
                continue
            out.append(b)
    return sorted(out, key=lambda b: b["date"])


def backup_folder(b: dict) -> str:
    """The folder that holds one backup: an image's (…/<map>_<date>/card.img) or a files backup itself."""
    return str(Path(b["path"]).parent) if b.get("kind") == "image" else b["path"]


def delete_backup(b: dict, backup_dir: Path) -> None:
    """Deletes one of OUR backups, the whole folder. Refuses anything that is not ours or not inside backup_dir."""
    import shutil
    folder = Path(backup_folder(b)).resolve()
    root = Path(backup_dir).expanduser().resolve()
    ours = (folder / "card.img.json").is_file() or (folder / "backup.json").is_file()
    if b.get("source") != "this app" or not ours or root not in folder.parents:
        raise ProfileError(f"not a backup made by this app inside {root}: {folder}")
    shutil.rmtree(folder)


def downloads(cache_dir: Path) -> list[dict]:
    """Map packages kept in the download cache (<cache>/<cid_hash>/<version>/): version, folder, bytes on disk."""
    out = []
    base = Path(cache_dir).expanduser()
    for d in sorted(base.glob("*/*")) if base.is_dir() else []:
        if d.is_dir():
            size = sum(f.stat().st_blocks * 512 if hasattr(os.stat_result, "st_blocks") else f.stat().st_size
                       for f in d.rglob("*") if f.is_file())
            out.append({"card": d.parent.name, "version": d.name, "path": str(d), "bytes": size})
    return out
