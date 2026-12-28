#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""One-button flow, journal, resume and automatic recovery.
Image mode with simulated operations (an in-memory "card"); files mode end to end with the
simulated server and 7z from test_simulation. Touches no card at all.
Usage: python3 tests/test_workflow.py
"""
import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("sim", HERE / "test_simulation.py")
sim = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sim)
sys.path.insert(0, str(HERE.parent))
from gen7map import workflow  # noqa: E402
from gen7map import card_profile  # noqa: E402

workflow.core = sim.m        # the flow uses the same module the mocks change
m = sim.m
OLD, NEW = "25Q4101518", "26Q1032523"


class FakeOps(workflow.Ops):
    """In-memory card. failures = {"download": n, "write": n, ...}: how many times each step fails."""
    def __init__(self, root, version=OLD, failures=None):
        self.root, self.card = root, {"version": version, "readable": True}
        self.failures = dict(failures or {})
        self.calls, self.spans, self.lock = [], {}, threading.Lock()
        self.interrupt_write = False

    def _f(self, name):
        with self.lock:
            self.calls.append(name)
            if self.failures.get(name, 0) > 0:
                self.failures[name] -= 1
                raise workflow.Fail(f"{name} failed (simulated)")

    def card_used(self, o):
        return self.card.get("used", 0)        # never the disk the tests run on

    def prepare(self, o):
        self._f("prepare")
        if not self.card["readable"]:
            raise workflow.Fail("card unreadable")
        return {"cid_hash": "c1" * 16, "from": self.card["version"], "to": NEW}

    def _slow(self, name):
        t0 = time.time(); threading.Event().wait(0.3); self.spans[name] = (t0, time.time())

    def download(self, o, info):
        self._f("download"); self._slow("download")

    def unmount(self, o):
        self.calls.append("unmount")

    def backup(self, o, info, dest):
        self._f("backup"); self._slow("backup")
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "card.img").write_text(self.card["version"])
        return dest / "card.img"

    def update(self, o, info, backup, work, pending):
        self._f("update")
        work.write_text(NEW); pending.write_text("{}")

    def write(self, o, img):
        self._f("write")
        if self.interrupt_write:
            self.interrupt_write = False
            self.card["readable"] = False                # stopped midway: incomplete card
            raise KeyboardInterrupt
        self.card.update(version=img.read_text(), readable=True)

    def restore(self, o, backup):
        self._f("restore")
        self.card.update(version=backup.read_text(), readable=True)

    def register(self, o, pending):
        self._f("register")

    def give_back(self, o, paths):
        pass


def opts(root, mode="image"):
    return workflow.Options(sd=str(root / "sd"), dev="/dev/fake", mode=mode, backup_dir=str(root / "bk"),
                            cache=str(root / "cache"))


def run(o, ops):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        r = workflow.run(o, ops)
    return r, buf.getvalue()


def events(out):
    return [json.loads(l.split("@@", 1)[1]) for l in out.splitlines() if "@@" in l]


def setup(root):
    os.environ["MAZDA_MAP_DATA"] = str(root / "data")


# ---------------------------------------------------------------- image mode (simulated)
def case_happy(root):
    setup(root); ops = FakeOps(root)
    r, out = run(opts(root), ops)
    assert r["status"] == "done" and ops.card["version"] == NEW, (r, ops.card)
    assert [c for c in ops.calls if c not in ("unmount",)] == \
           ["prepare", "download", "backup", "update", "write", "register"] or \
           [c for c in ops.calls if c not in ("unmount",)] == \
           ["prepare", "backup", "download", "update", "write", "register"], ops.calls
    (a0, a1), (b0, b1) = ops.spans["download"], ops.spans["backup"]
    assert a0 < b1 and b0 < a1, "download and backup at the same time"
    ev = events(out)
    assert ev[-1]["type"] == "end" and ev[-1]["ok"] and "All went well" in ev[-1]["msg"], ev[-1]
    assert {e["step"] for e in ev if e["type"] == "step" and e["state"] == "ok"} == set(workflow.steps("image"))
    d = workflow.Journal("c1" * 16).d
    assert d["status"] == "done" and not Path(d["work"]).exists(), "working copy deleted"
    assert Path(d["backup"]).exists(), "the backup stays"


def case_up_to_date(root):
    setup(root); ops = FakeOps(root, version=NEW)
    r, out = run(opts(root), ops)
    assert r["status"] == "up_to_date" and ops.calls == ["prepare"], ops.calls
    assert "already on the latest version" in events(out)[-1]["msg"]


def case_force(root):
    setup(root); ops = FakeOps(root, version=NEW)
    o = opts(root); o.force = True
    r, _ = run(o, ops)
    assert r["status"] == "done" and "write" in ops.calls and o.test_args() == ["--force"], (r, ops.calls)


def case_download_fails_and_resumes(root):
    setup(root); ops = FakeOps(root, failures={"download": 1})
    r, out = run(opts(root), ops)
    assert r["status"] == "failed" and ops.card["version"] == OLD, r
    assert "update" not in ops.calls and "write" not in ops.calls, ops.calls
    assert "Nothing was changed on the card" in events(out)[-1]["msg"]
    ops.calls.clear()
    r, out = run(opts(root), ops)
    assert r["status"] == "done" and ops.card["version"] == NEW, r
    assert "backup" not in ops.calls and "Continuing the interrupted update" in out, ops.calls
    done = [(e["step"], e["state"]) for e in events(out) if e["type"] == "step"]
    assert done.index(("backup", "ok")) < done.index(("download", "running")), f"resume shows the backup done: {done}"
    st = json.loads(workflow.Journal("c1" * 16).path.read_text(encoding="utf-8"))["steps"]["download"]
    assert st["state"] == "ok" and "error" not in st, f"the first attempt's error does not linger: {st}"


def case_write_fails_once(root):
    setup(root); ops = FakeOps(root, failures={"write": 1})
    r, _ = run(opts(root), ops)
    assert r["status"] == "done" and ops.calls.count("write") == 2 and "restore" not in ops.calls


def case_write_always_fails(root):
    setup(root); ops = FakeOps(root, failures={"write": 9})
    r, out = run(opts(root), ops)
    assert r["status"] == "restored" and ops.calls.count("write") == workflow.WRITE_ATTEMPTS, ops.calls
    assert ops.card["version"] == OLD and "register" not in ops.calls, "backup put back, nothing registered"
    assert "back in its original state" in events(out)[-1]["msg"]


def case_faulty_card(root):
    setup(root); ops = FakeOps(root, failures={"write": 9, "restore": 1})
    r, out = run(opts(root), ops)
    assert r["status"] == "card_problem" and "may be faulty" in events(out)[-1]["msg"], r


def case_interrupted_while_writing(root):
    setup(root); ops = FakeOps(root)
    ops.interrupt_write = True
    try:
        run(opts(root), ops); raise AssertionError("Ctrl+C should interrupt")
    except KeyboardInterrupt:
        pass
    d = workflow.Journal("c1" * 16).d
    assert d["steps"]["write"]["state"] == "running" and not ops.card["readable"], d
    ops.calls.clear()
    r, out = run(opts(root), ops)          # unreadable card: resumes with the write
    assert r["status"] == "done" and ops.card == {"version": NEW, "readable": True}, (r, ops.card)
    assert "backup" not in ops.calls and "update" not in ops.calls, ops.calls
    assert "the previous write was interrupted" in out


def case_registration_pending(root):
    setup(root); ops = FakeOps(root, failures={"register": 1})
    r, out = run(opts(root), ops)
    assert r["status"] == "registration_pending" and ops.card["version"] == NEW, r
    assert "already updated and verified" in events(out)[-1]["msg"]
    ops.calls.clear()
    r, _ = run(opts(root), ops)            # the card is already NEW, but the registration was pending
    assert r["status"] == "done" and [c for c in ops.calls if c != "unmount"] == ["prepare", "register"], ops.calls


def case_lock(root):
    setup(root)
    lock = card_profile.data_dir() / "workflow.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text(str(os.getpid()))
    try:
        workflow.run(opts(root), FakeOps(root)); raise AssertionError("two flows at the same time")
    except workflow.Fail as e:
        assert "already running" in str(e), e
    lock.write_text("999999")             # process that no longer exists: a stale lock is ignored
    r, _ = run(opts(root), FakeOps(root))
    assert r["status"] == "done" and not lock.exists()


# ---------------------------------------------------------------- files mode (end to end)
def _files(root, corrupt=None):
    setup(root)
    sd, cache = sim.make_sd(root), root / "cache"
    seen = sim.install_mocks(cache, corrupt=corrupt)
    o = workflow.Options(sd=str(sd), mode="files", cid=sim.CID, cache=str(cache), backup_dir=str(root / "bk"),
                         secrets=str(sim.HERE / "secrets.json"))
    return sd, o, seen


def case_files_end_to_end(root):
    sd, o, seen = _files(root)
    r, out = run(o, workflow.Ops())
    assert r["status"] == "done", out[-3000:]
    t = sim.tree(sd)
    for rel, data in sim.NEW_FILES.items():
        assert t[rel] == sim.hashlib.md5(data).hexdigest(), rel
    h = m.Cid(bytes.fromhex(sim.CID)).cid_hash(m.Secrets().cid_salt)
    assert card_profile.load(h)["version"] == NEW, "profile updated by the registration"
    upd = [i for i, x in enumerate(seen) if x == ("notify", "UpdateUserData")]
    assert len(upd) == 1, seen
    info = json.loads((Path(r["backup"]) / "backup.json").read_text(encoding="utf-8"))
    assert info["cid_hash"] == h and info["map"] == OLD and info["verified"], info


def case_files_failure_restores(root):
    sd, o, seen = _files(root, corrupt="MAP/map/region1.dat")
    before = sim.tree(sd)
    r, out = run(o, workflow.Ops())
    assert r["status"] == "restored", out[-3000:]
    assert sim.tree(sd) == before, "card restored exactly as it was"
    assert ("notify", "UpdateUserData") not in seen and "restored as it was" in events(out)[-1]["msg"]


def case_cli_status(root):
    setup(root)
    run(opts(root), FakeOps(root, failures={"register": 1}))
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        assert workflow.main(["status"]) == 0
        assert workflow.main(["update", "--sd", "x"]) == 1, "without --yes it refuses"
    assert "registration_pending" in buf.getvalue() and "write:ok" in buf.getvalue(), buf.getvalue()


def case_test_card_download_unmounted(root):
    """Image mode unmounts the card before the download starts: the test-card download must not read it."""
    setup(root)
    card, _bk, _lic = sim._prepare_test_card(root)
    cache = root / "cache"
    seen = sim.install_mocks(cache)
    vlf = root / "snap.vlf"; vlf.write_bytes(b"S" * 96)
    o = workflow.Options(sd=str(card), mode="image", dev="/dev/null", cid=sim.CID, cache=str(cache),
                         backup_dir=str(root / "bk"), secrets=str(sim.HERE / "secrets.json"), test_vlf=str(vlf))
    ops = workflow.Ops()
    with contextlib.redirect_stdout(io.StringIO()):
        info = ops.prepare(o)
        card.rename(root / "unmounted")          # what Ops.unmount does to the mount point
        ops.download(o, info)
    assert any(cache.rglob("*.001")), "parts downloaded with the card unmounted"
    assert not [x for x in seen if x[0] in ("notify", "security")], f"test card: no server calls: {seen}"


def _count_server_calls():
    """Wraps the (mocked) server methods and counts each call."""
    n = {}
    for name in ("tool_version", "auth", "info", "sd_info", "map_info", "security", "_request"):
        fn = getattr(m.Api, name)

        def wrapped(self, *a, _fn=fn, _name=name, **kw):
            n[_name] = n.get(_name, 0) + 1
            return _fn(self, *a, **kw)
        setattr(m.Api, name, wrapped)
    return n


def case_update_reuses_session(root):
    """The update reuses the check made by prepare: one server round, plus a fresh auth for /security."""
    sd, o, seen = _files(root)
    n = _count_server_calls()
    r, out = run(o, workflow.Ops())
    assert r["status"] == "done", out[-3000:]
    assert n.get("info") == 1 and n.get("map_info") == 1 and n.get("sd_info") == 1, n
    assert n.get("auth") == 2, f"prepare + a fresh token right before /security: {n}"
    assert n.get("security") == 1 and n.get("_request") == 1, f"the .lst is fetched once: {n}"
    assert "no new server round" in out, out[-2000:]


def case_test_card_update_one_round(root):
    setup(root)
    card, _bk, _lic = sim._prepare_test_card(root)
    cache = root / "cache"
    seen = sim.install_mocks(cache)
    vlf = root / "snap.vlf"; vlf.write_bytes(b"S" * 96)
    o = workflow.Options(sd=str(card), mode="files", cid=sim.CID, cache=str(cache), backup_dir=str(root / "bk"),
                         secrets=str(sim.HERE / "secrets.json"), test_vlf=str(vlf), force=True)
    n = _count_server_calls()
    r, out = run(o, workflow.Ops())
    assert r["status"] == "done", out[-3000:]
    assert n.get("auth") == 1 and n.get("info") == 1 and not n.get("security"), n
    assert (card / "MAP/m7g.vlf").read_bytes() == b"S" * 96


def case_adopt_refuses_other_card(root):
    sd, o, seen = _files(root)
    ops = workflow.Ops()
    with contextlib.redirect_stdout(io.StringIO()):
        ops.prepare(o)
    other = sim.make_sd(root / "other")
    (other / "MAP/m7g.lcf").write_bytes(b"Z" * 128)          # another card's license
    before = sim.tree(other)
    args = m.build_parser().parse_args(["--cid", sim.CID, "--cache", str(root / "cache"), "update",
                                        "--sd", str(other), "--yes", "--no-backup"])
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            m.cmd_update(args, session=ops.session)
        raise AssertionError("should refuse")
    except m.Fail as e:
        assert "is not the card that was checked" in str(e), e
    assert sim.tree(other) == before, "nothing changed on the other card"


SYN_CID = "0941503747454E2010123456780161FD"   # synthetic, valid CRC7
RH = m.Cid(bytes.fromhex(SYN_CID)).cid_hash(m.Secrets().cid_salt)


class FakeRestoreOps(FakeOps):
    """FakeOps plus what restore needs. A backup 'image' is a text file with its map version; its metadata
    lives next to it as <image>.json."""
    def identify(self, o):
        self._f("identify")
        if not self.card["readable"]:
            raise workflow.Fail("card unreadable")
        return {"cid_hash": RH, "from": self.card["version"], "test": self.card.get("test", False)}

    def backup_meta(self, img):
        return json.loads(Path(str(img) + ".json").read_text())

    def check_fits(self, o, meta):
        self._f("check_fits")
        if meta.get("size") != 31:
            raise workflow.Fail("card size differs from the image's")

    def verify_backup(self, img):
        self._f("verify")

    def record_restore(self, cid_hash, version):
        self.calls.append(("record", version))


def old_image(root, version="25Q4101423", **meta):
    img = root / "bk" / (RH) / f"{version}_20260101-000000" / "card.img"
    img.parent.mkdir(parents=True, exist_ok=True)
    img.write_text(version)
    Path(str(img) + ".json").write_text(json.dumps({"status": "verified", "cid_hash": RH, "map": version,
                                                     "size": 31, "created": "2026-01-01T00:00:00", **meta}))
    return img


def restore(o, ops, img):
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            r = workflow.restore(o, img, ops)
    except workflow.Fail as e:
        r = {"status": "refused", "error": str(e)}
    return r, buf.getvalue()


def case_restore_happy(root):
    setup(root); ops = FakeRestoreOps(root)
    r, out = restore(opts(root), ops, old_image(root))
    assert r["status"] == "done" and ops.card["version"] == "25Q4101423", (r, ops.card, out[-1500:])
    seq = [c for c in ops.calls if c != "unmount"]
    assert seq == ["identify", "check_fits", "verify", "backup", "write", ("record", "25Q4101423")], seq
    assert Path(r["backup"]).read_text() == OLD, "the card as it was is backed up first"
    ev = events(out)
    assert ev[-1]["ok"] and "map 25Q4101423 again" in ev[-1]["msg"], ev[-1]
    assert [e["name"] for e in ev if e["type"] == "step"][0] == workflow.RESTORE_NAMES["prepare"]


def case_restore_refusals(root):
    setup(root)
    for meta, expect in (({"cid_hash": "zz" * 16}, "another card"), ({"test": True}, "test card"),
                         ({"size": 62}, "not an image of the connected card"), ({"status": "updating"}, "not verified")):
        ops = FakeRestoreOps(root)
        r, out = restore(opts(root), ops, old_image(root, **meta))
        assert r["status"] == "refused" and expect in r["error"], (meta, r)
        assert not {"backup", "write", "restore"} & set(ops.calls) and ops.card["version"] == OLD, ops.calls
    ops = FakeRestoreOps(root); ops.card["test"] = True                  # test card <- real card's backup
    r, out = restore(opts(root), ops, old_image(root, test=False))
    assert r["status"] == "refused" and "never written to the test card" in r["error"], r
    r, out = restore(opts(root), ops, old_image(root, test=True))        # test card <- its own backup: fine
    assert r["status"] == "done", r


def case_restore_write_fails(root):
    setup(root); ops = FakeRestoreOps(root, failures={"write": 99})
    r, out = restore(opts(root), ops, old_image(root))
    assert r["status"] == "restored" and ops.card["version"] == OLD, (r, ops.card)
    assert ops.calls.count("write") == workflow.WRITE_ATTEMPTS and "restore" in ops.calls


def case_restore_interrupted_resumes(root):
    setup(root); ops = FakeRestoreOps(root)
    ops.interrupt_write = True
    img = old_image(root)
    try:
        restore(opts(root), ops, img)
        raise AssertionError("Ctrl+C expected")
    except KeyboardInterrupt:
        pass
    assert not ops.card["readable"]
    o = opts(root); o.cid = SYN_CID      # the card cannot be read: the CID is given
    ops.calls.clear()
    r, out = restore(o, ops, img)
    assert r["status"] == "done" and ops.card["version"] == "25Q4101423", (r, out[-1500:])
    assert "backup" not in ops.calls and "check_fits" not in ops.calls, f"resumed, not redone: {ops.calls}"
    assert ("backup", "ok") in [(e["step"], e["state"]) for e in events(out) if e["type"] == "step"], out[-1500:]


def case_restore_real_identify(root):
    """The real Ops.identify (no device needed): CID given, map read from the card, test marker seen."""
    setup(root)
    sd = sim.make_sd(root)
    o = workflow.Options(str(sd), "/dev/null", "image", SYN_CID)
    info = workflow.Ops().identify(o)
    assert info == {"cid_hash": RH, "from": m.read_map_version(sd), "test": False}, info
    (sd / m.TEST_MARK).write_text("{}")
    assert workflow.Ops().identify(o)["test"] is True


def case_restore_backup_tagged_test(root):
    """The backup a restore makes of a test card is tagged as a test-card backup (no --test-vlf in restore)."""
    setup(root)
    seen = {}

    class Ops(FakeRestoreOps):
        def backup(self, o, info, dest):
            seen["test"] = bool(o.test_vlf or info.get("test"))   # what the real Ops.backup records
            return super().backup(o, info, dest)
    ops = Ops(root); ops.card["test"] = True
    r, out = restore(opts(root), ops, old_image(root, test=True))
    assert r["status"] == "done" and seen["test"] is True, (r, seen)


def case_restore_test_card_profile_and_journal(root):
    """A test card shares the real card's CID: its restore leaves the profile alone, and an interrupted restore
    of one card is never continued on the other."""
    setup(root)
    ops = FakeRestoreOps(root); ops.card["test"] = True
    r, out = restore(opts(root), ops, old_image(root, test=True))
    assert r["status"] == "done" and not [c for c in ops.calls if isinstance(c, tuple)], ops.calls
    ops = FakeRestoreOps(root); ops.card["test"] = True; ops.interrupt_write = True
    img = old_image(root, test=True)
    try:
        restore(opts(root), ops, img)
    except KeyboardInterrupt:
        pass
    real = FakeRestoreOps(root)                       # now the real card is connected
    r, out = restore(opts(root), real, img)
    assert r["status"] == "refused" and "test card" in r["error"] and "write" not in real.calls, (r, real.calls)


def backup_now(o, ops):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        r = workflow.backup(o, ops)
    return r, buf.getvalue()


def case_backup_now(root):
    setup(root); ops = FakeRestoreOps(root)
    r, out = backup_now(opts(root), ops)
    assert r["status"] == "done" and Path(r["backup"]).read_text() == OLD, r
    assert Path(r["backup"]).parent.parent.name == RH and Path(r["backup"]).parent.name.startswith(OLD + "_")
    assert not {"write", "restore"} & set(ops.calls) and ops.card["version"] == OLD, ops.calls
    ev = events(out)
    assert ev[-1]["ok"] and "only read" in ev[-1]["msg"], ev[-1]
    assert [e["name"] for e in ev if e["type"] == "step"][0] == workflow.BACKUP_NAMES["prepare"]


def case_backup_now_failures(root):
    setup(root); ops = FakeRestoreOps(root); ops.card["readable"] = False
    r, out = backup_now(opts(root), ops)
    assert r["status"] == "failed" and "backup" not in ops.calls, (r, ops.calls)

    class Ops(FakeRestoreOps):          # dies midway through the copy
        def backup(self, o, info, dest):
            dest.mkdir(parents=True, exist_ok=True)
            (dest / "card.img").write_text("partial")
            raise workflow.Fail("read error")
    ops = Ops(root)
    r, out = backup_now(opts(root), ops)
    assert r["status"] == "failed" and "only read" in events(out)[-1]["msg"], r
    left = list((root / "bk").rglob("card.img")) if (root / "bk").exists() else []
    assert not left, f"the incomplete copy is removed: {left}"


def case_restore_cli_needs_yes(root):
    setup(root)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        assert workflow.main(["restore", "--image", "x", "--dev", "/dev/null"]) == 1
    assert "--yes" in buf.getvalue()


def case_catalog_images(root):
    setup(root)
    old_image(root)
    (root / "bk" / (RH) / "25Q4101423_20260101-000000" / "card.img.json").write_text(json.dumps(
        {"status": "verified", "cid_hash": RH, "map": "25Q4101423", "created": "2026-01-01T00:00:00",
         "blocks": [[0, 10, "h"], [10, 5, "h"]], "size": 31, "volume_id": "1A2B3C4D", "test": True}))
    items = card_profile.catalog(RH, root / "bk")
    assert len(items) == 1 and items[0]["kind"] == "image" and items[0]["bytes"] == 15, items
    assert items[0]["test"] and items[0]["volume_id"] == "1A2B3C4D" and items[0]["path"].endswith("card.img")
    assert card_profile.catalog("dd" * 16, root / "bk") == [], "another card's backups are not listed"


def case_sudo_home(root):
    import types
    f = workflow.core.use_invoking_user_home
    if os.name == "nt":   # Windows: no sudo/pkexec; never touches HOME
        env = {"HOME": "/root", "SUDO_UID": "1000"}
        assert f(env, euid=0) is None and env["HOME"] == "/root", env
        return
    pw = lambda uid: types.SimpleNamespace(pw_dir=f"/home/u{uid}")
    env = {"HOME": "/root", "SUDO_UID": "1000", "XDG_DATA_HOME": "/root/.local/share"}
    assert f(env, euid=0, getpw=pw) == "/home/u1000" and env["HOME"] == "/home/u1000", env
    assert "XDG_DATA_HOME" not in env, env
    env = {"HOME": "/root", "PKEXEC_UID": "1001", "SUDO_UID": "1000"}
    assert f(env, euid=0, getpw=pw) == "/home/u1001", env           # pkexec wins
    for env, euid in (({"HOME": "/home/x", "SUDO_UID": "1000"}, 1000),   # not root: untouched
                      ({"HOME": "/root"}, 0),                            # real root login: untouched
                      ({"HOME": "/root", "SUDO_UID": "0"}, 0)):          # sudo from root: untouched
        before = dict(env)
        assert f(env, euid=euid, getpw=pw) is None and env == before, env


def case_image_update_uses_journal_pending(root):
    """The real image update leaves the registration where the journal looks (otherwise the
    registration is skipped silently); a missing file is an error, never a silent 'ok'."""
    setup(root)
    from gen7map import disk_image  # noqa: E402
    seen = {}
    orig = disk_image.update_image
    disk_image.update_image = lambda src, work, argv, extra=None, session=None, pending=None: seen.update(
        pending=pending)
    try:
        o = opts(root)
        workflow.Ops().update(o, {}, root / "card.img", root / "work.img", root / "pending_registration.json")
    finally:
        disk_image.update_image = orig
    assert seen["pending"] == root / "pending_registration.json", seen

    class NoPending(FakeOps):
        def update(self, o, info, backup, work, pending):
            self._f("update"); work.write_text(NEW)          # forgets the registration file
    ops = NoPending(root)
    r, out = run(opts(root), ops)
    assert r["status"] == "registration_pending" and "register" not in ops.calls, (r, ops.calls)
    assert "is missing" in r["error"], r


def case_device_of_mount(root):
    """Mount point -> whole device, read from a simulated /proc/mounts and /sys/class/block (the window checks it
    before writing: the card's folder must be on the device it writes)."""
    if os.name == "nt":
        return
    sysfs = root / "sys"
    for disk, parts in (("sdc", ["sdc1"]), ("mmcblk0", ["mmcblk0p1"]), ("sdd", [])):
        d = sysfs / "devices" / "usb" / disk
        d.mkdir(parents=True)
        (sysfs / "class").mkdir(exist_ok=True)
        (sysfs / "class" / disk).symlink_to(d)
        for pt in parts:
            (d / pt).mkdir()
            (d / pt / "partition").write_text("1")
            (sysfs / "class" / pt).symlink_to(d / pt)
    mnt = {k: root / "media" / k for k in ("CARD", "MY CARD", "SLOT", "WHOLE", "TMP")}
    for v in mnt.values():
        v.mkdir(parents=True)
    (root / "link").symlink_to(mnt["CARD"])
    (root / "mounts").write_text(
        f"/dev/sda2 / ext4 rw 0 0\n"
        f"/dev/sdc1 {mnt['CARD']} vfat rw 0 0\n"
        f"/dev/sdx1 {str(mnt['MY CARD']).replace(' ', chr(92) + '040')} vfat rw 0 0\n"
        f"/dev/mmcblk0p1 {mnt['SLOT']} vfat rw 0 0\n"
        f"/dev/sdd {mnt['WHOLE']} vfat rw 0 0\n"
        f"tmpfs {mnt['TMP']} tmpfs rw 0 0\n")
    (sysfs / "class" / "sdx1").symlink_to(sysfs / "devices" / "usb" / "sdc" / "sdc1")   # another name, same card
    saved = workflow.PROC_MOUNTS, workflow.SYS_BLOCK
    workflow.PROC_MOUNTS, workflow.SYS_BLOCK = str(root / "mounts"), str(sysfs / "class")
    try:
        got = {k: workflow.device_of_mount(str(v)) for k, v in mnt.items()}
        assert got == {"CARD": "/dev/sdc", "MY CARD": "/dev/sdc", "SLOT": "/dev/mmcblk0", "WHOLE": "/dev/sdd",
                       "TMP": None}, got
        assert workflow.device_of_mount(str(root / "link")) == "/dev/sdc", "a symlinked folder is resolved"
        assert workflow.device_of_mount(str(root / "media")) is None, "a folder that is not a mount point"
        workflow.PROC_MOUNTS = str(root / "no-such-file")
        assert workflow.device_of_mount(str(mnt["CARD"])) is None, "no /proc/mounts: None, no exception"
    finally:
        workflow.PROC_MOUNTS, workflow.SYS_BLOCK = saved


class SizedOps(FakeOps):
    """prepare also says how much the card uses and how much is left to download (as the real Ops does)."""
    def __init__(self, root, used, download, **kw):
        super().__init__(root, **kw)
        self.used, self.dl = used, download

    def prepare(self, o):
        info = super().prepare(o)
        return dict(info, card_used=self.used, download_needed=self.dl)


def case_space_shortfall(root):
    """The check itself: per file system, a folder that does not exist yet counts on its parent."""
    free = workflow.shutil.disk_usage(root).free
    assert workflow.space_shortfall([(root / "a" / "b", 10**6, "backup")]) is None
    msg = workflow.space_shortfall([(root / "x", free // 2, "backup"), (root, free // 2 + 10**6, "working image")])
    assert msg and msg.startswith("Not enough disk space; nothing was changed.") and "backup" in msg \
        and "working image" in msg and "Settings" in msg, msg
    assert workflow.space_shortfall([(root, 0, "download"), (root, -5, "x")]) is None


def case_no_space_stops_before_anything(root):
    """Not enough space for the backup and the working image: the flow stops after prepare, the card untouched
    (not even unmounted), with a plain message; with the space, the same flow goes through."""
    setup(root)
    free = workflow.shutil.disk_usage(root).free
    ops = SizedOps(root, used=free, download=10**6)
    r, out = run(opts(root), ops)
    assert r["status"] == "no_space" and "Not enough disk space" in r["error"], r
    assert ops.calls == ["prepare"], ops.calls
    end = [e for e in events(out) if e["type"] == "end"][-1]
    assert not end["ok"] and end["status"] == "no_space", end
    ops = SizedOps(root, used=10**6, download=10**6)          # space freed: the same update resumes and ends well
    r, out = run(opts(root), ops)
    assert r["status"] == "done" and "download" in ops.calls and "write" in ops.calls, (r, ops.calls)


def case_no_space_backup_and_restore(root):
    """A backup on request, and the restore's backup of the card as it is, also check the space first."""
    setup(root)
    huge = workflow.shutil.disk_usage(root).free * 2
    ops = FakeRestoreOps(root); ops.card["used"] = huge
    r, out = backup_now(opts(root), ops)
    assert r["status"] == "no_space" and "backup" not in ops.calls and "unmount" not in ops.calls, (r, ops.calls)
    ops = FakeRestoreOps(root); ops.card["used"] = huge
    r, out = restore(opts(root), ops, old_image(root))
    assert r["status"] == "no_space" and "write" not in ops.calls and "backup" not in ops.calls, (r, ops.calls)
    assert ops.card["version"] == OLD and "Not enough disk space" in events(out)[-1]["msg"]


CASES = [("image: happy path, download and backup in parallel", case_happy),
         ("already up to date: does nothing", case_up_to_date),
         ("--force: reapplies the same version (tests)", case_force),
         ("download fails -> card untouched; resumes without redoing the backup", case_download_fails_and_resumes),
         ("write fails once -> writes again", case_write_fails_once),
         ("write always fails -> backup put back", case_write_always_fails),
         ("write and restore fail -> reports a faulty card", case_faulty_card),
         ("Ctrl+C while writing -> resumes with the card unreadable", case_interrupted_while_writing),
         ("registration fails -> pending, redone later", case_registration_pending),
         ("image: registration file where the journal looks; missing -> pending", case_image_update_uses_journal_pending),
         ("lock: one flow at a time", case_lock),
         ("files: end to end (simulated server)", case_files_end_to_end),
         ("files: update fails twice -> restores the backup", case_files_failure_restores),
         ("command line: status and --yes", case_cli_status),
         ("sudo/pkexec: HOME points back to the calling user", case_sudo_home),
         ("image, test card: download after the card was unmounted", case_test_card_download_unmounted),
         ("update reuses the prepared session (one server round)", case_update_reuses_session),
         ("test card: one server round, no license", case_test_card_update_one_round),
         ("reused session refuses another card", case_adopt_refuses_other_card),
         ("restore: checks, backs up the card first, writes, records", case_restore_happy),
         ("restore refuses: other card, test<->real, other device, unverified", case_restore_refusals),
         ("restore: write always fails -> card back as it was", case_restore_write_fails),
         ("restore: interrupted write resumes without redoing the backup", case_restore_interrupted_resumes),
         ("restore: real card identification (CID, map, test marker)", case_restore_real_identify),
         ("restore: the backup of a test card is tagged test", case_restore_backup_tagged_test),
         ("restore on a test card: profile untouched, never resumed on the real one",
          case_restore_test_card_profile_and_journal),
         ("restore: command line needs --yes", case_restore_cli_needs_yes),
         ("backup on request: reads, verifies, never writes", case_backup_now),
         ("backup on request: unreadable card / failure midway removes the copy", case_backup_now_failures),
         ("catalog lists image backups (size, volume, test flag)", case_catalog_images),
         ("device_of_mount: mount point -> whole device (simulated /proc/mounts, sysfs)", case_device_of_mount),
         ("disk space: added per file system, plain message", case_space_shortfall),
         ("disk space short: stops before touching the card; resumes once freed", case_no_space_stops_before_anything),
         ("disk space short: backup on request and the restore's backup stop first", case_no_space_backup_and_restore)]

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
