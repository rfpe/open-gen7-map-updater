#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""One-button flow: from "Update" to "all went well", on its own.

Steps: prepare -> [download || backup] -> update -> (write) -> register
  image mode (Linux): backup = image of the card; the update runs on a copy; write = image -> card
  files mode (Windows/dev): backup = file-by-file copy; the update runs straight on the card

Guarantee: the card ends up either in its original state or in the new one, verified. Every step is
recorded in a journal (<data>/journal/<cidhash>.json); closing the app, a power cut or pulling the card
loses nothing: the next run continues where it stopped. Automatic recovery:
  failure before touching the card (prepare, download, backup; update in image mode): nothing was changed
  failure writing the image: writes again (up to 3 times); if that does not work, puts the backup image back
  failure in the files-mode update: tries again; if that does not work, restores the backup
  failure only in the registration: the card is already new; the registration stays pending and is redone next time

Events for the window: "@@{json}" lines in the log (type: step, end). Command-line usage:
  gen7-map update --sd /media/$USER/CARD [--dev /dev/mmcblk0] [--mode image|files]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shutil
import sys
import threading
from pathlib import Path

HERE = Path(__file__).resolve().parent
from . import core
from . import card_profile

WRITE_ATTEMPTS = 3
NAMES = {"prepare": "Check the card and the server", "download": "Download the new map",
         "backup": "Full backup of the card", "update": "Update the map",
         "write": "Write and verify the card", "register": "Register the update"}


class Fail(Exception):
    pass


def event(kind: str, **data) -> None:
    core.log("@@" + json.dumps({"type": kind, **data}, ensure_ascii=False))


def _now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


RESTORE_STEPS = ["prepare", "backup", "write", "register"]
RESTORE_NAMES = {"prepare": "Check the card and the chosen backup", "backup": "Back up the card as it is now",
                 "write": "Write the chosen backup and verify the card", "register": "Record the restored map"}


BACKUP_STEPS = ["prepare", "backup"]
BACKUP_NAMES = {"prepare": "Check the card", "backup": "Copy the card and verify the copy"}


def steps(mode: str) -> list[str]:
    base = ["prepare", "download", "backup", "update"]
    return base + (["write"] if mode == "image" else []) + ["register"]


# ======================================================================
# Journal
# ======================================================================
class Journal:
    def __init__(self, cid_hash: str):
        self.path = card_profile.data_dir() / "journal" / f"{cid_hash}.json"
        self.lock = threading.RLock()      # download and backup finish in different threads
        self.d = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}

    def new(self, mode: str, source: str, target: str, kind: str = "update", **extra) -> None:
        names = RESTORE_STEPS if kind == "restore" else steps(mode)
        self.d = {"kind": kind, "mode": mode, "from": source, "to": target, "status": "running", "created": _now(),
                  "steps": {e: {"state": "pending"} for e in names}, **extra}
        self.save()

    @property
    def kind(self) -> str:
        return self.d.get("kind", "update")

    def save(self) -> None:
        with self.lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.d, indent=1, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.path)

    def state(self, e: str) -> str:
        return self.d["steps"][e]["state"]

    def mark(self, e: str, state: str, **info) -> None:
        with self.lock:
            st = self.d["steps"][e]
            if state != "error":
                st.pop("error", None)          # an old attempt's error must not linger on a step that went on
            if state == "running":
                st.pop("finished", None)
            st.update(state=state, **info)
            st["started" if state == "running" else "finished"] = _now()
            self.save()
        name = (RESTORE_NAMES if self.kind == "restore" else NAMES)[e]
        event("step", step=e, name=name, state=state, **{k: v for k, v in info.items() if k == "error"})

    def replay(self) -> None:
        """On resume: tells the window which steps were already done in an earlier run (they are skipped, so
        no event would show them as done)."""
        names = RESTORE_NAMES if self.kind == "restore" else NAMES
        for e, st in self.d.get("steps", {}).items():
            if st.get("state") == "ok" and e in names:
                event("step", step=e, name=names[e], state="ok")

    def active(self) -> bool:
        return bool(self.d) and self.d.get("status") in ("running", "failed", "registration_pending")


def active_journals() -> list[Journal]:
    """Interrupted (or running) flows of every card."""
    d = card_profile.data_dir() / "journal"
    out = []
    for p in sorted(d.glob("*.json")) if d.is_dir() else []:
        try:
            j = Journal(p.stem)
        except (OSError, ValueError):
            continue
        if j.active():
            out.append(j)
    return out


def paths_in_use() -> set[str]:
    """Backups an interrupted update or restore still needs (its backup of the card, the image to restore):
    the Settings cleanup never deletes them."""
    return {str(j.d[k]) for j in active_journals() for k in ("backup", "image") if j.d.get(k)}


# ======================================================================
# Lock: one flow at a time
# ======================================================================
class FlowLock:
    def __init__(self):
        self.path = card_profile.data_dir() / "workflow.lock"

    @staticmethod
    def _alive(pid: int) -> bool:
        if pid == os.getpid():
            return True
        if os.name == "nt":
            import ctypes
            h = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)   # PROCESS_QUERY_LIMITED_INFORMATION
            if h:
                ctypes.windll.kernel32.CloseHandle(h)
            return bool(h)
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            try:
                pid = int(self.path.read_text().strip() or 0)
            except ValueError:
                pid = 0
            if pid and self._alive(pid):
                raise Fail(f"an update is already running (process {pid}); wait for it to finish")
        self.path.write_text(str(os.getpid()))
        return self

    def __exit__(self, *exc):
        try:
            self.path.unlink()
        except OSError:
            pass


# ======================================================================
# Options and real operations
# ======================================================================
class Options:
    def __init__(self, sd: str, dev: str | None = None, mode: str | None = None, cid: str | None = None,
                 cache: str = "~/.cache/mazda-map", backup_dir: str = "~/mazda-backups", secrets: str | None = None,
                 jobs: int = 3, sevenzip: str = "7z", no_cid: bool = False, test_vlf: str | None = None,
                 force: bool = False):
        self.sd, self.dev, self.cid, self.secrets = sd, dev, cid, secrets
        self.cache = str(Path(cache).expanduser())
        self.backup_dir = Path(backup_dir).expanduser()
        self.jobs, self.sevenzip, self.no_cid, self.test_vlf = jobs, sevenzip, no_cid, test_vlf
        self.force = force          # reapply the same version (tests on the generic card that is already updated)
        self.mode = mode or ("image" if os.name != "nt" and dev else "files")

    def argv(self) -> list[str]:
        a = ["--cache", self.cache, "--backup-dir", str(self.backup_dir), "--jobs", str(self.jobs)]
        a += ["--secrets", self.secrets] if self.secrets else []
        a += ["--cid", self.cid] if self.cid else []
        return a

    def test_args(self) -> list[str]:
        return (["--test-card", "--test-vlf", self.test_vlf] if self.test_vlf else []) + (["--force"] if self.force else [])


def _main(argv: list[str], session=None) -> None:
    if core.main(argv, session=session) != 0:
        cmds = {"check", "download", "update", "register", "restore"}
        raise Fail(f"{next((a for a in argv if a in cmds), 'command')} failed (see the log above)")


class Ops:
    """The real actions. The tests replace them with simulated versions."""

    session = None   # the session prepare authenticated (card mounted): reused by download and update

    def prepare(self, o: Options) -> dict:
        sub = ["download", "--sd", o.sd, "--7z", o.sevenzip, "--check", "password"] + (["--force"] if o.force else [])
        s = core.Session(core.build_parser().parse_args(o.argv() + sub))
        s.prepare()
        self.session = s
        return {"cid_hash": s.cid_hash, "from": s.cur_ver, "to": s.new_ver,
                "card_version": core.read_map_version(Path(o.sd)),
                "card_used": self.card_used(o), "download_needed": s.download_bytes_needed()}

    def download(self, o: Options, info: dict) -> None:
        """Downloads with the session prepare authenticated: no second server round, and no card needed
        (image mode has already unmounted it)."""
        if self.session is None:   # only when prepare could not read the card (resumed write): fall back
            if o.test_vlf:
                raise Fail("test card: no prepared session to download with (run the update again)")
            _main(o.argv() + ["--profile", info["cid_hash"], "download", "--7z", o.sevenzip, "--check", "password"])
            return
        if not o.test_vlf:
            self.session.api.notify("StartDataDownload", [("cid", info["cid_hash"])])
        self.session.download()

    def unmount(self, o: Options) -> None:
        if o.mode != "image" or os.name == "nt":
            return
        import subprocess
        with open(PROC_MOUNTS, encoding="utf-8") as f:
            parts = [ln.split()[0] for ln in f if os.path.realpath(ln.split()[0]).startswith(os.path.realpath(o.dev))]
        for p in parts:
            r = subprocess.run(["umount", p], capture_output=True, text=True)
            if r.returncode != 0:
                raise Fail(f"could not unmount {p}: {r.stderr.strip()} (close whatever is using the card)")
        core.log(f"Card unmounted ({', '.join(parts) or 'it already was'}): only this app touches it now")

    def backup(self, o: Options, info: dict, dest: Path) -> Path:
        if o.mode == "image":
            from . import disk_image
            img = dest / "card.img"
            dev = disk_image.open_device(o.dev)
            try:
                disk_image.read_image(dev, img, extra={"cid_hash": info["cid_hash"], "map": info["from"],
                                                       "test": bool(o.test_vlf or info.get("test"))})
            finally:
                dev.close()
            disk_image.verify_image(img)
            return img
        core.full_backup(Path(o.sd), dest, extra={"cid_hash": info["cid_hash"]})
        return dest

    def update(self, o: Options, info: dict, backup: Path, work: Path, pending: Path) -> None:
        if o.mode == "image":
            from . import disk_image
            disk_image.update_image(backup, work, o.argv(), o.test_args(), session=self.session, pending=pending)
            return
        _main(o.argv() + ["update", "--sd", o.sd, "--yes", "--backup-done", str(backup), "--7z", o.sevenzip,
                          "--defer-registration", str(pending)] + o.test_args(), session=self.session)

    def write(self, o: Options, img: Path) -> None:
        from . import disk_image
        dev = disk_image.open_device(o.dev, write=True)
        try:
            disk_image.write_image(img, dev, allow_no_cid=o.no_cid)
        finally:
            dev.close()

    def restore(self, o: Options, backup: Path) -> None:
        if o.mode == "image":
            self.write(o, backup)
        else:
            core.restore_backup(backup, Path(o.sd), clean=True)

    def register(self, o: Options, pending: Path) -> None:
        _main(o.argv() + ["register", str(pending)])

    # ---- restore
    def card_used(self, o: Options) -> int:
        """Bytes in use on the mounted card (about the size of an image backup); 0 if it is not mounted."""
        try:
            return shutil.disk_usage(o.sd).used if o.sd and core.sd_file(Path(o.sd), "MAP").is_dir() else 0
        except OSError:
            return 0

    def identify(self, o: Options) -> dict:
        """Which card is this, without the server: CID (--cid or sysfs) and the map on it, if readable."""
        args = core.build_parser().parse_args(o.argv() + ["check", "--sd", o.sd or ""])
        cid = core.read_cid(args)
        sd = Path(o.sd) if o.sd else None
        ver = core.read_map_version(sd) if sd and core.sd_file(sd, "MAP").is_dir() else ""
        return {"cid_hash": cid.cid_hash(core.Secrets(Path(o.secrets) if o.secrets else None).cid_salt),
                "from": ver, "test": bool(sd and core.test_marker(sd) is not None)}

    def backup_meta(self, img: Path) -> dict:
        from . import disk_image
        return disk_image.load_meta(img)

    def check_fits(self, o: Options, meta: dict) -> None:
        """Read-only, before anything is written: is the chosen backup an image of the card connected now
        (size, volume serial number, CID when the reader shows it)? Raises otherwise."""
        from . import disk_image
        dev = disk_image.open_device(o.dev)
        try:
            disk_image.identity_check(dev, meta, allow_no_cid=True)
        finally:
            dev.close()

    def verify_backup(self, img: Path) -> None:
        from . import disk_image
        disk_image.verify_image(img)

    def record_restore(self, cid_hash: str, version: str) -> None:
        card_profile.record_restore(cid_hash, version=version)

    def give_back(self, o: Options, paths: list) -> None:
        """Running as root via pkexec/sudo: hands the created files (cache, backups, profile) back to the user."""
        uid = os.environ.get("PKEXEC_UID") or os.environ.get("SUDO_UID")
        if os.name == "nt" or os.geteuid() != 0 or not uid:
            return
        import pwd
        gid = pwd.getpwuid(int(uid)).pw_gid
        for p in paths:
            p = Path(p)
            if not p.exists():
                continue
            for r, ds, fs in os.walk(p):
                for x in [r] + [os.path.join(r, n) for n in ds + fs]:
                    try:
                        os.chown(x, int(uid), gid)
                    except OSError:
                        pass


PROC_MOUNTS, SYS_BLOCK = "/proc/mounts", "/sys/class/block"   # the tests point them at a simulated system


def device_of_mount(mp: str) -> str | None:
    """(Linux) Mount point -> whole card device (/media/x/CARD -> /dev/mmcblk0)."""
    if os.name == "nt":
        return None
    try:
        real = os.path.realpath(mp)
        with open(PROC_MOUNTS, encoding="utf-8") as f:
            part = next((ln.split()[0] for ln in f if os.path.realpath(ln.split()[1].replace("\\040", " ")) == real),
                        None)
        if not part or not part.startswith("/dev/"):
            return None
        sysd = Path(SYS_BLOCK) / Path(os.path.realpath(part)).name
        if (sysd / "partition").exists():
            return "/dev/" + Path(os.path.realpath(sysd)).parent.name
        return part
    except OSError:
        return None


# ======================================================================
# The flow
# ======================================================================
SPACE_MARGIN = 1 << 30             # 1 GiB to spare on each disk
WORK_EXTRA = 2 << 30               # the working image grows while the new map is extracted over the old one


def space_shortfall(needs: list[tuple[Path, int, str]]) -> str | None:
    """needs: (folder, bytes, what). Adds them per file system (folders that do not exist yet count on their
    nearest existing parent) and compares with the free space. None if everything fits, else a plain message."""
    by_fs: dict = {}
    for folder, n, what in needs:
        if n <= 0:
            continue
        p = Path(folder).expanduser()
        while not p.exists() and p != p.parent:
            p = p.parent
        e = by_fs.setdefault(p.stat().st_dev, [p, 0, []])
        e[1] += n
        e[2].append(f"{what} {n / 1e9:.1f} GB")
    short = []
    for p, n, whats in by_fs.values():
        free = shutil.disk_usage(p).free
        if n + SPACE_MARGIN > free:
            short.append(f"{p} needs {(n + SPACE_MARGIN) / 1e9:.1f} GB ({', '.join(whats)}, 1 GB to spare) and has "
                         f"{free / 1e9:.1f} GB free")
    if not short:
        return None
    return ("Not enough disk space; nothing was changed. " + "; ".join(short) +
            ". Free some space (Settings: delete old backups or downloaded maps) and try again.")


def run(o: Options, ops: Ops | None = None) -> dict:
    ops = ops or Ops()
    with FlowLock():
        try:
            return _run(o, ops)
        finally:
            ops.give_back(o, [o.cache, o.backup_dir, card_profile.data_dir()])


def _resume_without_read(o: Options, err: BaseException) -> dict:
    """The card could not be read. If an image write was interrupted (incomplete card), the new image
    is ready and verified: the flow can go straight on with the write."""
    jd = card_profile.data_dir() / "journal"
    cands = []
    for f in sorted(jd.glob("*.json")) if jd.is_dir() else []:
        d = json.loads(f.read_text(encoding="utf-8"))
        st = d.get("steps", {})
        if (d.get("kind", "update") == "update" and d.get("mode") == "image" == o.mode
                and d.get("status") in ("running", "failed")
                and st.get("update", {}).get("state") == "ok" and st.get("write", {}).get("state") != "ok"):
            cands.append((f.stem, d))
    if len(cands) != 1:
        raise err
    h, d = cands[0]
    core.log(f"The card could not be read ({err}); the previous write was interrupted. "
             f"Continuing with the write of the already verified {d['to']} image.")
    return {"cid_hash": h, "from": d["from"], "to": d["to"]}


def _run(o: Options, ops: Ops) -> dict:
    core.log(f"=== Automatic update ({o.mode} mode) ===")
    try:
        info = ops.prepare(o)
    except Exception as e:  # noqa: BLE001
        info = _resume_without_read(o, e)
    j = Journal(info["cid_hash"])
    resuming = j.active() and j.kind == "update" and j.d.get("to") == info["to"] and j.d.get("mode") == o.mode
    if resuming:
        core.log(f"Continuing the interrupted update to {info['to']} (journal from {j.d['created']})")
        j.replay()
    elif info["from"] == info["to"] and not o.force:
        event("end", ok=True, status="up_to_date", msg=f"The card is already on the latest version ({info['to']}).")
        return {"status": "up_to_date"}
    else:
        j.new(o.mode, info["from"], info["to"])
    j.mark("prepare", "ok")
    d = j.d
    if not d.get("backup_dir"):
        d["backup_dir"] = str(o.backup_dir / info["cid_hash"] / f"{info['from']}_{dt.datetime.now():%Y%m%d-%H%M%S}")
        d["work"] = str(Path(d["backup_dir"]) / "work.img")
        d["pending"] = str(Path(d["backup_dir"]) / "pending_registration.json")
        j.save()
    bdir, work, pend = Path(d["backup_dir"]), Path(d["work"]), Path(d["pending"])

    needs = []                       # what the steps still to run will store, checked before any of them starts
    if info.get("card_used"):
        if j.state("backup") != "ok":
            needs.append((bdir, info["card_used"], "backup"))
        if o.mode == "image" and j.state("update") != "ok":
            needs.append((bdir, info["card_used"] + WORK_EXTRA, "working image"))
    if info.get("download_needed") and j.state("download") != "ok":
        needs.append((o.cache, info["download_needed"], "download"))
    short = space_shortfall(needs)
    if short:
        core.log(f"ERROR: {short}")
        j.mark("prepare", "error", error=short)
        j.d["status"] = "failed"
        j.save()
        event("end", ok=False, status="no_space", msg=short, error=short)
        return {"status": "no_space", "error": short}

    def failed(step: str, e: Exception, msg: str, status: str = "failed") -> dict:
        j.mark(step, "error", error=str(e))
        j.d["status"] = status
        j.save()
        event("end", ok=False, status=status, msg=msg, error=str(e))
        return {"status": status, "error": str(e)}

    # --- download || backup (network and card reader work at the same time) --------------------
    if j.state("download") != "ok" or j.state("backup") != "ok":
        if j.state("backup") != "ok":
            ops.unmount(o)
        errors: dict[str, Exception] = {}

        def do(step, fn):
            if j.state(step) == "ok":
                return
            j.mark(step, "running")
            try:
                r = fn()
                if step == "backup":
                    j.d["backup"] = str(r)
                j.mark(step, "ok")
            except BaseException as e:  # noqa: BLE001 (includes Ctrl+C: the journal records it)
                errors[step] = e
                j.mark(step, "error", error=str(e))
        ts = [threading.Thread(target=do, args=("download", lambda: ops.download(o, info)), daemon=True),
              threading.Thread(target=do, args=("backup", lambda: ops.backup(o, info, bdir)), daemon=True)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        if errors:
            step, e = next(iter(errors.items()))
            return failed(step, e, "Nothing was changed on the card. Run again: whatever was already downloaded "
                                   "or copied is reused.")
    backup = Path(j.d["backup"])

    # --- update ---------------------------------------------------------------------------------
    if j.state("update") != "ok":
        attempts = 2 if o.mode == "files" else 1
        for n in range(1, attempts + 1):
            j.mark("update", "running", attempt=n)
            try:
                if o.mode == "image" and work.exists():
                    work.unlink()
                ops.update(o, info, backup, work, pend)
                j.mark("update", "ok")
                break
            except Exception as e:  # noqa: BLE001  (not Ctrl+C: it interrupts and the journal stays "running")
                if o.mode == "image":
                    return failed("update", e, "Nothing was changed on the card (the update ran on a copy). "
                                               "Run again.")
                core.log(f"The update on the card failed (attempt {n}): {e}")
                if n == attempts:
                    core.log("Restoring the backup to leave the card as it was...")
                    try:
                        ops.restore(o, backup)
                    except Exception as e2:  # noqa: BLE001
                        return failed("update", e2, f"The update failed and so did the restore. The backup is "
                                                    f"intact in {backup}; restore it from the menu (Tools).",
                                      "card_problem")
                    return failed("update", e, "The update failed; the card was restored as it was.",
                                  "restored")

    # --- write (image mode) -----------------------------------------------------------------------
    if o.mode == "image" and j.state("write") != "ok":
        last = None
        for n in range(1, WRITE_ATTEMPTS + 1):
            j.mark("write", "running", attempt=n)
            try:
                ops.unmount(o)
                ops.write(o, work)
                j.mark("write", "ok")
                last = None
                break
            except Exception as e:  # noqa: BLE001
                last = e
                core.log(f"Write failed (attempt {n} of {WRITE_ATTEMPTS}): {e}")
        if last is not None:
            core.log("Putting the backup image back on the card...")
            try:
                ops.restore(o, backup)
            except Exception as e2:  # noqa: BLE001
                return failed("write", e2, f"The card did not accept the write, not even the backup's. It may be "
                                           f"faulty. The backup is intact in {backup}.", "card_problem")
            return failed("write", last, "The write failed; the card is back in its original state (backup).",
                          "restored")

    # --- register ---------------------------------------------------------------------------------
    j.mark("register", "running")
    try:
        if pend.exists():
            ops.register(o, pend)
        elif not pend.with_suffix(".done.json").exists():
            # the update always leaves this file; without it the server and the profile would never hear
            # of the new map
            raise Fail(f"the registration file {pend} is missing")
    except Exception as e:  # noqa: BLE001
        return failed("register", e, "The card is already updated and verified. Only the registration with the "
                                     "server is pending; it is redone the next time you open the app.",
                      "registration_pending")
    j.mark("register", "ok")
    j.d.update(status="done", done_at=_now())
    j.save()
    if o.mode == "image" and work.exists():
        work.unlink()                      # the working copy does not need to stay; the backup does
        for x in (Path(str(work) + ".json"),):
            if x.exists():
                x.unlink()
    event("end", ok=True, status="done",
          msg=f"All went well: card updated from {info['from']} to {info['to']} and verified. "
              f"Backup of the previous map in {bdir}.")
    return {"status": "done", "backup": str(backup)}


# ======================================================================
# Backup on request (image mode): only reads the card
# ======================================================================
def backup(o: Options, ops: Ops | None = None) -> dict:
    ops = ops or Ops()
    with FlowLock():
        try:
            return _backup(o, ops)
        finally:
            ops.give_back(o, [o.backup_dir, card_profile.data_dir()])


def _backup(o: Options, ops: Ops) -> dict:
    core.log("=== Back up the card (image mode) ===")
    if o.mode != "image" or not o.dev:
        raise Fail("a backup image needs image mode (Linux) and the card device (--dev)")

    def step(e: str, state: str, **extra) -> None:
        event("step", step=e, name=BACKUP_NAMES[e], state=state, **extra)

    step("prepare", "running")
    try:
        info = ops.identify(o)
    except Exception as e:  # noqa: BLE001
        step("prepare", "error", error=str(e))
        event("end", ok=False, status="failed", msg=f"Could not read the card: {e}. Nothing was copied.",
              error=str(e))
        return {"status": "failed", "error": str(e)}
    short = space_shortfall([(o.backup_dir, ops.card_used(o), "backup")])
    if short:
        core.log(f"ERROR: {short}")
        step("prepare", "error", error=short)
        event("end", ok=False, status="no_space", msg=short, error=short)
        return {"status": "no_space", "error": short}
    step("prepare", "ok")
    step("backup", "running")
    dest = o.backup_dir / info["cid_hash"] / f"{info['from'] or 'unknown'}_{dt.datetime.now():%Y%m%d-%H%M%S}"
    try:
        ops.unmount(o)
        img = ops.backup(o, info, dest)
    except Exception as e:  # noqa: BLE001
        if dest.exists():                 # created by this run: an incomplete copy only takes space
            shutil.rmtree(dest, ignore_errors=True)
        step("backup", "error", error=str(e))
        event("end", ok=False, status="failed", msg=f"The backup failed: {e}. The card was only read; it is as "
                                                    "it was.", error=str(e))
        return {"status": "failed", "error": str(e)}
    step("backup", "ok")
    event("end", ok=True, status="done", msg=f"Backup of map {info['from'] or '?'} done and verified, in "
                                             f"{Path(img).parent}. The card was only read.")
    return {"status": "done", "backup": str(img)}


# ======================================================================
# Restore a backup image (image mode)
# ======================================================================
def restore(o: Options, img: Path, ops: Ops | None = None) -> dict:
    ops = ops or Ops()
    with FlowLock():
        try:
            return _restore(o, Path(img), ops)
        finally:
            ops.give_back(o, [o.backup_dir, card_profile.data_dir()])


def _restore(o: Options, img: Path, ops: Ops) -> dict:
    core.log("=== Restore a backup (image mode) ===")
    if o.mode != "image" or not o.dev:
        raise Fail("restoring a backup image needs image mode (Linux) and the card device (--dev)")
    meta = ops.backup_meta(img)
    if meta.get("status") != "verified":
        raise Fail(f"the backup {img} is not verified ({meta.get('status')}); it cannot be restored")
    target = meta.get("map") or "?"
    try:
        info = ops.identify(o)
    except Exception as e:  # noqa: BLE001  (a card left unreadable by an interrupted restore)
        if not o.cid:
            raise
        core.log(f"The card could not be read ({e}); continuing with the CID given")
        info = {"cid_hash": core.Cid(bytes.fromhex(o.cid)).cid_hash(core.Secrets().cid_salt), "from": ""}
    if meta.get("cid_hash") and meta["cid_hash"] != info["cid_hash"]:
        raise Fail("this backup belongs to another card; nothing was changed")
    if meta.get("test") and not info.get("test"):
        raise Fail("this is a backup of a test card; it is never written to a real card")
    if info.get("test") and meta.get("test") is False:
        raise Fail("this is a backup of a real card; it is never written to the test card")
    j = Journal(info["cid_hash"])
    resuming = j.active() and j.kind == "restore" and j.d.get("image") == str(img)
    if resuming and info.get("test") is not None and bool(j.d.get("test")) != bool(info["test"]) and info["from"]:
        raise Fail("the interrupted restore was on the " + ("test" if j.d.get("test") else "real") +
                   " card, not on this one; connect that card to finish it")
    if resuming:   # the journal already tied this card to this backup (the card may be unreadable now)
        core.log(f"Continuing the interrupted restore of {target} (journal from {j.d['created']})")
        j.replay()
        info["from"] = j.d.get("from") or info["from"]
    else:
        try:
            ops.check_fits(o, meta)
        except Exception as e:  # noqa: BLE001
            raise Fail(f"this backup is not an image of the connected card ({e}); nothing was changed") from e
        j.new("image", info["from"], target, kind="restore", image=str(img), test=bool(info.get("test")))

    def failed(step: str, e: Exception, msg: str, status: str = "failed") -> dict:
        j.mark(step, "error", error=str(e))
        j.d["status"] = status
        j.save()
        event("end", ok=False, status=status, msg=msg, error=str(e))
        return {"status": status, "error": str(e)}

    # --- check the chosen backup before anything touches the card ---------------------------------
    if j.state("prepare") != "ok":
        j.mark("prepare", "running")
        try:
            ops.verify_backup(img)
        except Exception as e:  # noqa: BLE001
            return failed("prepare", e, "The chosen backup did not pass verification; nothing was changed on the "
                                        "card.")
        j.mark("prepare", "ok")

    # --- back up the card as it is now (invariant 3) -------------------------------------------
    if j.state("backup") != "ok":
        j.mark("backup", "running")
        dest = o.backup_dir / info["cid_hash"] / f"{info['from'] or 'unknown'}_{dt.datetime.now():%Y%m%d-%H%M%S}"
        short = space_shortfall([(o.backup_dir, ops.card_used(o), "backup of the card as it is")])
        if short:
            return failed("backup", Fail(short), short, "no_space")
        try:
            ops.unmount(o)
            j.d["backup"] = str(ops.backup(o, info, dest))
        except Exception as e:  # noqa: BLE001
            return failed("backup", e, "Could not back up the card as it is now, so nothing was changed on it.")
        j.mark("backup", "ok")
    current = Path(j.d["backup"])

    # --- write the chosen backup ----------------------------------------------------------------
    if j.state("write") != "ok":
        last = None
        for n in range(1, WRITE_ATTEMPTS + 1):
            j.mark("write", "running", attempt=n)
            try:
                ops.unmount(o)
                ops.write(o, img)
                j.mark("write", "ok")
                last = None
                break
            except Exception as e:  # noqa: BLE001
                last = e
                core.log(f"Write failed (attempt {n} of {WRITE_ATTEMPTS}): {e}")
        if last is not None:
            core.log("Putting the card back as it was...")
            try:
                ops.restore(o, current)
            except Exception as e2:  # noqa: BLE001
                return failed("write", e2, f"The card did not accept the write, not even of how it was. It may be "
                                           f"faulty. Both backups are intact: {img} and {current}.", "card_problem")
            return failed("write", last, "The write failed; the card is back as it was.", "restored")

    # --- record ---------------------------------------------------------------------------------
    j.mark("register", "running")
    if info.get("test"):      # its CID is the real card's: the real card's profile must not change
        core.log("Test card: the profile is not changed")
    else:
        ops.record_restore(info["cid_hash"], target)
    j.mark("register", "ok")
    j.d.update(status="done", done_at=_now())
    j.save()
    event("end", ok=True, status="done",
          msg=f"The card has map {target} again (from the backup of {(meta.get('created') or '')[:10]}). "
              f"The map it had ({info['from'] or '?'}) was backed up in {current.parent}.")
    return {"status": "done", "backup": str(current)}


# ======================================================================
# CLI
# ======================================================================
def main(argv: list[str] | None = None) -> int:
    core.use_invoking_user_home()   # sudo/pkexec: cache, backups and profile stay in the user's home
    p = argparse.ArgumentParser(prog="gen7-map", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("update", help="updates the card end to end (with backup and recovery)")
    a.add_argument("--sd", required=True, help="root folder of the mounted card (the one that has MAP/)")
    a.add_argument("--dev", help="(Linux, image mode) card device, e.g. /dev/mmcblk0")
    a.add_argument("--mode", choices=("image", "files"))
    a.add_argument("--cid"); a.add_argument("--secrets")
    a.add_argument("--cache", default="~/.cache/mazda-map"); a.add_argument("--backup-dir", default="~/mazda-backups")
    a.add_argument("--jobs", type=int, default=3); a.add_argument("--7z", dest="sevenzip", default="7z")
    a.add_argument("--no-cid", action="store_true", help="(USB reader) accept a card without a readable CID when writing")
    a.add_argument("--test-vlf", help="TEST card: vlf to write")
    a.add_argument("--force", action="store_true", help="reapply even if already on the latest version (tests)")
    a.add_argument("--yes", action="store_true", help="confirm: update the card")
    r = sub.add_parser("restore", help="writes a backup image back to the card (backs up the card as it is first)")
    r.add_argument("--image", required=True, help="backup image (card.img, with its card.img.json)")
    r.add_argument("--dev", required=True, help="card device, e.g. /dev/sdb")
    r.add_argument("--sd", default="", help="mount point of the card, if mounted (to read its current map)")
    r.add_argument("--cid", help="card CID (needed when the reader does not expose it)")
    r.add_argument("--secrets")
    r.add_argument("--backup-dir", default="~/mazda-backups")
    r.add_argument("--yes", action="store_true", help="confirm: overwrite the card")
    b = sub.add_parser("backup", help="copies the card to a verified backup image (only reads the card)")
    b.add_argument("--dev", required=True, help="card device, e.g. /dev/sdb")
    b.add_argument("--sd", required=True, help="mount point of the card (to read its map and identity)")
    b.add_argument("--cid", help="card CID (needed when the reader does not expose it)")
    b.add_argument("--secrets")
    b.add_argument("--backup-dir", default="~/mazda-backups")
    sub.add_parser("status", help="shows the journal of the last update of each card")
    args = p.parse_args(argv)
    if args.cmd == "backup":
        o = Options(args.sd, args.dev, "image", args.cid, backup_dir=args.backup_dir, secrets=args.secrets)
        try:
            r = backup(o)
        except (Fail, core.Fail) as e:
            event("end", ok=False, status="failed", msg=str(e), error=str(e))
            return 1
        return 0 if r["status"] == "done" else 1
    if args.cmd == "restore":
        if not args.yes:
            print("This overwrites the card with the backup (after backing up the card as it is). "
                  "Run again with --yes.")
            return 1
        # no_cid: the backup may come from another reader; the card was already checked (profile CID, size and
        # volume serial number) before anything is written
        o = Options(args.sd, args.dev, "image", args.cid, backup_dir=args.backup_dir, secrets=args.secrets,
                    no_cid=True)
        try:
            r = restore(o, Path(args.image).expanduser())
        except (Fail, core.Fail) as e:
            event("end", ok=False, status="failed", msg=str(e), error=str(e))
            return 1
        return 0 if r["status"] == "done" else 1
    if args.cmd == "status":
        jd = card_profile.data_dir() / "journal"
        for f in sorted(jd.glob("*.json")) if jd.is_dir() else []:
            d = json.loads(f.read_text(encoding="utf-8"))
            print(f"{f.stem[:8]}  {d.get('from')} -> {d.get('to')}  {d.get('status')}  "
                  + "  ".join(f"{e}:{v['state']}" for e, v in d.get("steps", {}).items()))
        return 0
    if not args.yes:
        print("This updates the card (with an automatic backup). Run again with --yes.")
        return 1
    o = Options(args.sd, args.dev, args.mode, args.cid, args.cache, args.backup_dir, args.secrets, args.jobs,
                args.sevenzip, args.no_cid, args.test_vlf, args.force)
    try:
        r = run(o)
    except (Fail, core.Fail) as e:
        event("end", ok=False, status="failed", msg=str(e), error=str(e))
        return 1
    return 0 if r["status"] in ("done", "up_to_date") else 1


if __name__ == "__main__":
    sys.exit(main())
