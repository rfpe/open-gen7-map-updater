#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Window of the Mazda 7G map updater.

Standard mode (default): connect the card, confirm the update, wait. The card is detected by itself
(card_detect.py); one main button whose action follows the state; backups. Nothing about modes, devices or
options.
Developer mode (Settings > Developer mode): the full window, with the card list, every action and the live log.
On Windows the window opens in developer mode: card detection is Linux only (--standard forces the simple one).

Standard library only (tkinter). On Ubuntu: sudo apt install python3-tk
Usage: python3 -m gen7map.gui [--dev | --standard]

The window has no logic of its own: each button calls the same engine as the command line
(gen7map.core, or gen7map.workflow for the update) and shows the log live. If the window
misbehaves, the CLI does everything.
"""
from __future__ import annotations

import os
import json
import queue
import re
import shutil
import subprocess
import sys
import threading
from pathlib import Path

HERE = Path(__file__).resolve().parent
from . import core
from . import workflow
from . import config
from . import card_profile
from . import card_detect
from . import __version__
from . import desktop
from . import diagnostics
from . import system

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, simpledialog, ttk
    from tkinter.scrolledtext import ScrolledText
except ImportError:  # pragma: no cover
    sys.exit("tkinter is not installed. On Ubuntu: sudo apt install python3-tk")


def _fmt(ts: str | None) -> str:
    return (ts or "-")[:16].replace("T", " ")


class App:
    quiet = False      # True: no bell/raise when a background command ends (standard mode's automatic checks)

    def __init__(self, root: tk.Tk):
        self.root = root
        self.cfg = config.load()
        self.q: queue.Queue = queue.Queue()
        self.busy = False
        self.card_sd: str | None = None
        self.proc: subprocess.Popen | None = None
        self.profiles: list[dict] = []
        root.title("Map updater for Mazda Connect (7G): developer")
        root.minsize(720, 520)
        self._build()
        self.refresh()
        root.after(150, self._poll)

    # ------------------------------------------------------------ layout
    def _build(self) -> None:
        r = self.root
        pad = {"padx": 8, "pady": 4}
        top = ttk.Frame(r)
        top.pack(fill="x", **pad)
        ttk.Label(top, text="Card:").pack(side="left")
        self.combo = ttk.Combobox(top, state="readonly", width=48)
        self.combo.pack(side="left", padx=6)
        self.combo.bind("<<ComboboxSelected>>", lambda e: self.show())
        self.b_read = ttk.Button(top, text="Read card…", command=self.read_card)
        self.b_read.pack(side="left")

        self.status = ttk.Label(r, text="", font=("TkDefaultFont", 13, "bold"))
        self.status.pack(fill="x", **pad)

        grid = ttk.Frame(r)
        grid.pack(fill="x", **pad)
        self.fields = {}
        for i, (k, label) in enumerate((("version", "Map on the card"), ("available", "Available version"),
                                        ("deadline", "Updates allowed until"), ("last_read", "Last card read"),
                                        ("last_check", "Last check"), ("cid_hash", "CidHash"))):
            ttk.Label(grid, text=label + ":").grid(row=i // 2, column=(i % 2) * 2, sticky="w", padx=(0, 6))
            v = ttk.Label(grid, text="-")
            v.grid(row=i // 2, column=(i % 2) * 2 + 1, sticky="w", padx=(0, 24))
            self.fields[k] = v

        btns = ttk.Frame(r)
        btns.pack(fill="x", **pad)
        self.b_check = ttk.Button(btns, text="Check for updates", command=self.check)
        self.b_down = ttk.Button(btns, text="Download now", command=self.download)
        self.b_bk = ttk.Button(btns, text="Backups…", command=self.backups)
        self.b_up = ttk.Button(btns, text="Update the card", command=self.update)
        self.b_set = ttk.Button(btns, text="Settings…", command=self.settings)
        for b in (self.b_up, self.b_check, self.b_down, self.b_bk, self.b_set):
            b.pack(side="left", padx=(0, 6))
        self.hint = ttk.Label(btns, text="", foreground="#555")
        self.hint.pack(side="left", padx=8)

        # progress panel (shown during the update)
        self.pan = ttk.LabelFrame(r, text="Progress")
        self.steps_frame = ttk.Frame(self.pan)
        self.steps_frame.pack(fill="x", padx=8, pady=4)
        self.step_labels: dict[str, ttk.Label] = {}
        bars = ttk.Frame(self.pan)
        bars.pack(fill="x", padx=8, pady=(0, 6))
        self.bars = {}
        for i, (k, t) in enumerate((("download", "Download"), ("card", "Card / backup"))):
            ttk.Label(bars, text=t + ":").grid(row=i, column=0, sticky="w")
            pb = ttk.Progressbar(bars, maximum=100, length=360)
            pb.grid(row=i, column=1, sticky="we", padx=6, pady=2)
            lb = ttk.Label(bars, text="", foreground="#555")
            lb.grid(row=i, column=2, sticky="w")
            self.bars[k] = (pb, lb)
        bars.columnconfigure(1, weight=1)

        self.log = ScrolledText(r, height=14, state="disabled", font=("TkFixedFont", 9))
        self.log.pack(fill="both", expand=True, **pad)
        foot = f"Keys: {core.Secrets().source}   Profiles: {card_profile.data_dir() / 'cards'}"
        ttk.Label(r, text=foot, foreground="#777").pack(fill="x", padx=8, pady=(0, 6))

    # ------------------------------------------------------------ state
    def current(self) -> dict | None:
        i = self.combo.current()
        return self.profiles[i] if 0 <= i < len(self.profiles) else None

    def refresh(self) -> None:
        sel = (self.current() or {}).get("cid_hash")
        self.profiles = card_profile.all_profiles()
        self.combo["values"] = [f"{p['cid_hash'][:8]}  {p.get('nickname') or p.get('product', '').strip()}"
                                f"  (map {p.get('version') or '?'})" for p in self.profiles]
        idx = next((i for i, p in enumerate(self.profiles) if p["cid_hash"] == sel), 0)
        if self.profiles:
            self.combo.current(idx)
        self.show()

    def show(self) -> None:
        p = self.current()
        pend = self.pending(p)
        if pend:
            self.status["text"] = f"There is an INCOMPLETE update ({pend}). Connect the card and click Update."
            self._enable(True, True)
            return
        if p is None:
            self.status["text"] = "No known card. Connect the card and click \"Read card…\"."
            for v in self.fields.values():
                v["text"] = "-"
        else:
            self.status["text"] = card_profile.status_line(p)
            for k, v in self.fields.items():
                val = p.get(k)
                v["text"] = _fmt(val) if k.startswith("last_") else (val or "-")
        has_update = bool(p and p.get("available") and p.get("available") != p.get("version"))
        self._enable(p is not None, has_update)

    @staticmethod
    def pending(p: dict | None) -> str:
        if not p:
            return ""
        d = workflow.Journal(p["cid_hash"]).d
        if d.get("status") in ("running", "failed", "registration_pending"):
            return f"{d.get('from')} -> {d.get('to')}: {d.get('status')}"
        return ""

    def _enable(self, known: bool, has_update: bool) -> None:
        st = lambda ok: "normal" if ok and not self.busy else "disabled"
        self.b_read["state"] = st(True)
        self.b_check["state"] = st(known)
        self.b_down["state"] = st(known and has_update)
        self.b_bk["state"] = st(True)
        self.b_up["state"] = st(True)
        self.b_set["state"] = st(True)
        self.hint["text"] = "working…" if self.busy else (
            "You can download without the card; the update uses whatever is already in the cache." if has_update else "")

    # ------------------------------------------------------------ engine
    def _base(self) -> list[str]:
        c = self.cfg
        argv = ["--cache", c.get("cache") or "~/.cache/mazda-map",
                "--backup-dir", c.get("backup_dir") or "~/mazda-backups", "--jobs", str(c.get("jobs", 3))]
        if c.get("secrets") and Path(c["secrets"]).exists():
            argv = ["--secrets", c["secrets"]] + argv
        return argv

    def run(self, argv: list[str], title: str) -> None:
        if self.busy:
            return
        self.busy = True
        self.show()
        self._write(f"\n=== {title} ===\n")

        def work():
            sink = lambda line: self.q.put(("log", line))
            core.LOG_SINKS.append(sink)
            try:
                rc = core.main(argv)
            except Exception as e:  # unexpected error: show it and free the window
                self.q.put(("log", f"Unexpected ERROR: {e!r}"))
                rc = 2
            finally:
                core.LOG_SINKS.remove(sink)
            self.q.put(("end", rc))
        threading.Thread(target=work, daemon=True).start()

    def _poll(self) -> None:
        try:
            while True:
                kind, val = self.q.get_nowait()
                if kind == "log":
                    self._write(val + "\n")
                elif kind == "line":
                    self.handle_line(val)
                elif kind == "call":           # a worker thread asks the window to run something
                    val()
                elif kind == "proc_end":
                    self.busy = False
                    for pb, _ in self.bars.values():
                        if str(pb["mode"]) == "indeterminate":   # stop() also zeroes the value
                            pb.stop()
                    self.proc = None
                    self.refresh()
                    if self.prune_after:
                        self.prune_after = False
                        self.offer_prune()
                elif kind == "end":
                    self.busy = False
                    self._write("=== done ===\n" if val == 0 else f"=== finished with an error ({val}) ===\n")
                    self.refresh()
                    if not self.quiet:
                        self.root.bell()
                        self.root.lift()
        except queue.Empty:
            pass
        self.root.after(150, self._poll)

    def _write(self, text: str) -> None:
        m = self.MAZDA_APP.search(text)
        if m:
            self.mazda_app = m.group(1)
        self.log["state"] = "normal"
        self.log.insert("end", text)
        self.log.see("end")
        self.log["state"] = "disabled"

    # ------------------------------------------------------------ one-button flow
    activity_seen = False
    prune_after = False
    PROG = re.compile(r"^\[\d\d:\d\d:\d\d\] (?P<label>[^\d@\[][^%]*?)\s+(?P<pct>\d+(?:\.\d+)?)%\s+(?P<rest>.*)$")

    def handle_line(self, line: str) -> None:
        """One line from the flow process: an @@json event, progress (bars) or log."""
        if "@@{" in line:
            try:
                ev = json.loads(line.split("@@", 1)[1])
            except ValueError:
                ev = None
            if ev and ev.get("type") == "step":
                lb = self.step_labels.get(ev["step"])
                icon = {"running": "▶", "ok": "✓", "error": "✗"}.get(ev["state"], "○")
                if lb is not None:
                    err = (ev.get("error") or "").strip().splitlines() if ev["state"] == "error" else []
                    lb["text"] = f"{icon} {ev['name']}" + (f": {err[0][:80]}" if err else "")  # details: the log
                    lb["foreground"] = {"ok": "#1a7f37", "error": "#c62828", "running": "#0b57d0"}.get(ev["state"], "")
                return
            if ev and ev.get("type") == "activity":   # a step with no percentage (fsck): a moving bar
                self.activity_seen = True
                pb, lb = self.bars["card"]
                if str(pb["mode"]) != "indeterminate":
                    pb.configure(mode="indeterminate")
                    pb.start(15)
                el = int(ev.get("elapsed", 0))
                lb["text"] = f"{ev.get('label', '')}…  {el // 60}m{el % 60:02d}s"
                return
            if ev and ev.get("type") == "end":
                self.flow_end = ev
                self._write(f"=== {ev.get('msg')} ===\n")
                self.root.bell()
                self.root.lift()
                title = {"restore": "Restore", "backup": "Backup"}.get(getattr(self, "flow_kind", ""), "Update")
                (messagebox.showinfo if ev.get("ok") else messagebox.showwarning)(title, ev.get("msg", ""))
                self.prune_after = bool(ev.get("ok"))    # offered when the process has ended (proc_end)
                return
        m = self.PROG.match(line)
        if m:
            label, pct = m["label"].strip(), float(m["pct"])
            k = "download" if label.startswith("Download") else "card"
            pb, lb = self.bars[k]
            if str(pb["mode"]) == "indeterminate":
                pb.stop()
                pb.configure(mode="determinate")
            pb["value"] = pct
            lb["text"] = self._bar_text(label, pct, m["rest"])
            return
        self._write(line + "\n")

    def _mode(self, sd: str) -> tuple[str, str | None]:
        """Linux with the card on an identifiable device and the tools available: image; otherwise files."""
        if os.name == "nt":
            return "files", None
        dev = workflow.device_of_mount(sd)
        tools = all(shutil.which(t) for t in ("losetup", "mount", "fsck.vfat"))
        if dev and tools and (_is_root() or shutil.which("pkexec")):
            return "image", dev
        return "files", None

    def update(self) -> None:
        if self.busy:
            return
        sd = self.card_sd or filedialog.askdirectory(title="Root folder of the card (the one that has MAP/)")
        if not sd:
            return
        if not (Path(sd) / "MAP").is_dir():
            messagebox.showerror("Card", f"{sd} has no MAP folder. Pick the root of the navigation card.")
            return
        p = self.current()
        mode, dev = self._mode(sd)
        bdir = str(Path(self.cfg.get("backup_dir") or "~/mazda-backups").expanduser())
        from_to = f"from {p.get('version')} to {p.get('available')}" if p and p.get("available") else ""
        if not messagebox.askokcancel(
                "Update the card",
                f"Update the card in {sd} {from_to}?\n\n"
                f"Everything is automatic: download and full backup (in {bdir}) at the same time, update, "
                f"verification{' and write' if mode == 'image' else ''}. If anything goes wrong, the card goes back "
                f"to its original state.\n\nMode: {mode}{' (' + dev + ')' if dev else ''}. "
                f"Do not remove the card until the end."):
            return
        cmd = [*engine_cmd(), "update", "--sd", sd, "--yes",
               "--cache", str(Path(self.cfg.get("cache") or "~/.cache/mazda-map").expanduser()),
               "--backup-dir", bdir, "--jobs", str(self.cfg.get("jobs", 3)),
               "--7z", self.cfg.get("sevenzip") or "7z", "--mode", mode]
        if dev:
            cmd += ["--dev", dev]
        if os.name == "nt" or not dev or not Path(dev).name.startswith("mmcblk"):   # no CID in sysfs (USB)
            cid = (p or {}).get("cid") or self.cfg.get("cid")
            if cid:
                cmd += ["--cid", cid]
        if mode == "image" and not _is_root():
            cmd = ["pkexec", "env", f"MAZDA_MAP_DATA={card_profile.data_dir()}"] + cmd
        self.start_flow(cmd, workflow.steps(mode))

    def _show_progress(self) -> None:
        self.pan.pack(fill="x", padx=8, pady=4, before=self.log)

    @staticmethod
    def _bar_text(label: str, pct: float, rest: str) -> str:
        return f"{label} {pct:.0f}%  {rest[:60]}"

    def start_flow(self, cmd: list[str], steps: list[str], names: dict | None = None, title: str = "Automatic update") -> None:
        for w in self.steps_frame.winfo_children():
            w.destroy()
        self.step_labels = {}
        for e in steps:
            lb = ttk.Label(self.steps_frame, text=f"○ {(names or workflow.NAMES)[e]}")
            lb.pack(anchor="w")
            self.step_labels[e] = lb
        for pb, lb in self.bars.values():
            if str(pb["mode"]) == "indeterminate":
                pb.stop()
                pb.configure(mode="determinate")
            pb["value"] = 0
            lb["text"] = ""
        self._show_progress()
        self.busy = True
        self.show()
        self._write(f"\n=== {title} ===\n")
        env = dict(os.environ, MAZDA_MAP_DATA=str(card_profile.data_dir()))

        def work():
            try:
                self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                             encoding="utf-8", errors="replace", env=env, bufsize=1)
                for line in self.proc.stdout:
                    self.q.put(("line", line.rstrip("\n")))
                self.proc.wait()
            except OSError as e:
                self.q.put(("log", f"ERROR starting the update: {e}"))
            self.q.put(("proc_end", None))
        threading.Thread(target=work, daemon=True).start()

    # ------------------------------------------------------------ actions
    def check(self) -> None:
        p = self.current()
        self.run(self._base() + ["--profile", p["cid_hash"], "check"], "Checking for updates (without the card)")

    def download(self) -> None:
        p = self.current()
        self.run(self._base() + ["--profile", p["cid_hash"], "download", "--7z", self.cfg.get("sevenzip") or "7z"],
                 f"Downloading {p.get('available')} into the cache")

    def read_card(self) -> None:
        d = filedialog.askdirectory(title="Root folder of the card (the one that has MAP/)")
        if not d:
            return
        if not (Path(d) / "MAP").is_dir():
            messagebox.showerror("Card", f"{d} has no MAP folder. Pick the root of the navigation card.")
            return
        if core.test_marker(Path(d)) is not None:
            messagebox.showerror("Card", "This is a TEST CARD; it is not read as the real card.")
            return
        argv = self._base()
        if os.name == "nt":   # on Windows the CID does not come from the system; reading it from the card needs admin
            p = self.current()
            cid = (p or {}).get("cid") or self.cfg.get("cid") or simpledialog.askstring(
                "CID", "Card CID (32 hex). To read it from the card: python tools/sm_cid.py read --drive D "
                       "(as administrator).")
            if not cid:
                return
            argv += ["--cid", cid]
            self._write("(CID from the profile/configuration; on Windows this window does not read it from the card)\n")
        self.card_sd = d
        self.run(argv + ["check", "--sd", d], f"Reading the card in {d}")

    def backups(self) -> None:
        p = self.current()
        items = card_profile.catalog(p["cid_hash"] if p else None,
                                     Path(self.cfg.get("backup_dir") or "~/mazda-backups").expanduser())
        w = tk.Toplevel(self.root)
        w.title("Card backups")
        w.minsize(760, 260)
        cols = ("date", "map", "source", "size", "state", "path")
        tv = ttk.Treeview(w, columns=cols, show="headings")
        for c, wd in zip(cols, (130, 100, 90, 70, 90, 380)):
            tv.heading(c, text=c.capitalize())
            tv.column(c, width=wd, anchor="w")
        for b in items:
            size = f"{b['bytes'] / 1e9:.1f} GB" if b["bytes"] else ""
            st = "verified" if b["verified"] else ("incomplete" if b["status"] != "complete" else "")
            tv.insert("", "end", values=(b["date"], b["map"], b["source"], size, (st + " " + b["note"]).strip(),
                                         b["path"]))
        tv.pack(fill="both", expand=True, padx=8, pady=8)
        ttk.Label(w, text=f"{len(items)} backup(s). To restore one: the standard window (Backups… → Restore) or "
                          "gen7-map restore.", foreground="#555").pack(fill="x", padx=8, pady=(0, 8))

    # ------------------------------------------------------------ system tools, notices, diagnostics
    mazda_app = ""      # a newer official app seen on Mazda's server in this session (its keys may differ)
    MAZDA_APP = re.compile(r"WARNING: Mazda published app (\S+?);")

    def need_tools(self, tools: list[str], what: str) -> bool:
        """False (after saying what to install) if any of the tools is missing."""
        miss = system.missing(tools, self.cfg.get("sevenzip") or "7z")
        if miss:
            messagebox.showerror(what, f"{what} needs programs that are not installed:\n\n{system.describe(miss)}"
                                       "\n\nInstall them and try again.")
        return not miss

    def notice(self) -> str:
        if not self.mazda_app:
            return ""
        return (f"Mazda released a new version of its app ({self.mazda_app}). If checking or updating fails, the "
                "keys must be extracted from the new installer (docs/troubleshooting.md).")

    def card_line(self) -> str:
        return ""

    def copy_diagnostics(self, parent=None) -> None:
        """Settings > Copy diagnostics: the text goes to the clipboard and is shown, so it can be checked first."""
        text = diagnostics.collect(self.card_line(), self.log.get("1.0", "end"))
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        w = tk.Toplevel(parent or self.root)
        w.title("Diagnostics (copied)")
        box = ScrolledText(w, height=20, width=100, font=("TkFixedFont", 9))
        box.insert("1.0", text)
        box["state"] = "disabled"
        box.pack(fill="both", expand=True, padx=8, pady=8)
        ttk.Label(w, text="Copied to the clipboard. The card's identity, serial numbers and your home folder are "
                          "masked. Paste it in the bug report.", foreground="#555", wraplength=640).pack(
            fill="x", padx=8, pady=(0, 8))
        self.diag_text = text

    # ------------------------------------------------------------ settings
    def backup_dir(self) -> Path:
        return Path(self.cfg.get("backup_dir") or "~/mazda-backups").expanduser()

    def cache_dir(self) -> Path:
        return Path(self.cfg.get("cache") or "~/.cache/mazda-map").expanduser()

    def keep(self) -> int:
        try:
            return max(1, int(self.cfg.get("keep_backups", card_profile.DEFAULT_KEEP)))
        except (TypeError, ValueError):
            return card_profile.DEFAULT_KEEP

    def prune_candidates(self, backup_dir: Path | None = None, keep: int | None = None) -> list[dict]:
        bdir = backup_dir or self.backup_dir()
        return card_profile.prune_plan(card_profile.catalog(None, bdir), keep or self.keep(),
                                       protect=workflow.paths_in_use())

    def prune(self, items: list[dict], backup_dir: Path, parent=None, keep: int | None = None) -> bool:
        """Asks, then deletes the given backups. True if anything was deleted."""
        if not items or self.busy:
            return False
        lines = "\n".join(f"  {b['date']}  map {b['map']}" + ("  (test card)" if b.get("test") else "")
                          + ("" if b["verified"] else "  (not verified)") for b in items)
        gb = sum(b["bytes"] or 0 for b in items) / 1e9
        if not messagebox.askyesno(
                "Delete old backups",
                f"Delete {len(items)} old backup(s), {gb:.1f} GB?\n\n{lines}\n\n"
                f"The {keep or self.keep()} most recent backup(s) of each card stay.", parent=parent or self.root):
            return False
        errors = []
        for b in items:
            try:
                card_profile.delete_backup(b, backup_dir)
                self._write(f"Deleted the backup {card_profile.backup_folder(b)}\n")
            except (OSError, card_profile.ProfileError) as e:
                errors.append(f"{b['date']}: {e}")
        if errors:
            messagebox.showerror("Delete old backups", "Some backups could not be deleted:\n\n" + "\n".join(errors),
                                 parent=parent or self.root)
        return True

    def offer_prune(self) -> None:
        """After an update, a backup or a restore: more backups than the setting keeps? Ask (never silently)."""
        if self.busy:
            return
        self.prune(self.prune_candidates(), self.backup_dir())

    def settings(self) -> None:
        if self.busy:
            return
        w = tk.Toplevel(self.root)
        w.title("Settings")
        w.minsize(560, 300)
        w.transient(self.root)
        self.settings_win = w
        v = {"backup_dir": tk.StringVar(value=str(self.backup_dir())),
             "cache": tk.StringVar(value=str(self.cache_dir())),
             "keep_backups": tk.IntVar(value=self.keep()),
             "jobs": tk.IntVar(value=int(self.cfg.get("jobs", 3))),
             "dev_mode": tk.BooleanVar(value=bool(self.cfg.get("dev_mode"))),
             "allow_test_update": tk.BooleanVar(value=bool(self.cfg.get("allow_test_update")))}
        self.settings_vars = v
        pad = {"padx": 12, "pady": 4}

        def folder_row(frame, row, key, title):
            ttk.Label(frame, text="Folder:").grid(row=row, column=0, sticky="w")
            ttk.Entry(frame, textvariable=v[key], width=44).grid(row=row, column=1, sticky="we", padx=6)

            def pick():
                d = filedialog.askdirectory(title=title, initialdir=v[key].get(), parent=w)
                if d:
                    v[key].set(d)
                    info()
            ttk.Button(frame, text="Change…", command=pick).grid(row=row, column=2)

        bk = ttk.LabelFrame(w, text="Backups")
        bk.pack(fill="x", **pad)
        folder_row(bk, 0, "backup_dir", "Folder for the card backups")
        row = ttk.Frame(bk)
        row.grid(row=1, column=0, columnspan=3, sticky="w", pady=4)
        ttk.Label(row, text="Keep the").pack(side="left")
        ttk.Spinbox(row, from_=1, to=10, width=3, textvariable=v["keep_backups"], command=lambda: info()).pack(
            side="left", padx=4)
        ttk.Label(row, text="most recent backups of each card").pack(side="left")
        bk_info = ttk.Label(bk, text="", foreground="#555")
        bk_info.grid(row=2, column=0, columnspan=2, sticky="w")
        b_prune = ttk.Button(bk, text="Delete old backups…")
        b_prune.grid(row=2, column=2, sticky="e", pady=(0, 6))
        bk.columnconfigure(1, weight=1)

        dl = ttk.LabelFrame(w, text="Downloads")
        dl.pack(fill="x", **pad)
        folder_row(dl, 0, "cache", "Folder for the downloaded maps")
        row = ttk.Frame(dl)
        row.grid(row=1, column=0, columnspan=3, sticky="w", pady=4)
        ttk.Label(row, text="Download").pack(side="left")
        ttk.Spinbox(row, from_=1, to=8, width=3, textvariable=v["jobs"]).pack(side="left", padx=4)
        ttk.Label(row, text="parts at a time").pack(side="left")
        dl_info = ttk.Label(dl, text="", foreground="#555")
        dl_info.grid(row=2, column=0, columnspan=2, sticky="w")
        b_dl = ttk.Button(dl, text="Delete downloaded maps…")
        b_dl.grid(row=2, column=2, sticky="e", pady=(0, 6))
        dl.columnconfigure(1, weight=1)

        adv = ttk.LabelFrame(w, text="Advanced")
        adv.pack(fill="x", **pad)
        ttk.Checkbutton(adv, text="Developer mode: the full window, with every option (next time the window opens)",
                        variable=v["dev_mode"]).pack(anchor="w", padx=6, pady=4)
        # Only seen while developer mode is ticked: turn it on, untick developer mode, save. Nobody finds it by
        # accident, and there is no command-line flag for it.
        test_opt = ttk.Checkbutton(adv, text="Allow updating a TEST card (development; keeps the card's own license)",
                                   variable=v["allow_test_update"])

        def show_test_opt(*_):
            test_opt.pack(anchor="w", padx=24, pady=(0, 4)) if v["dev_mode"].get() else test_opt.pack_forget()
        v["dev_mode"].trace_add("write", show_test_opt)
        show_test_opt()
        self.settings_test_opt = test_opt

        ttk.Button(adv, text="Copy diagnostics…", command=lambda: self.copy_diagnostics(w)).pack(
            anchor="w", padx=6, pady=(0, 6))

        about = ttk.LabelFrame(w, text="About")
        about.pack(fill="x", **pad)
        ttk.Label(about, text=f"gen7map {__version__}. Free software (GNU GPL v3 or later). Unofficial: not affiliated "
                              "with or endorsed by Mazda Motor Corporation.", foreground="#555", wraplength=520).pack(
            anchor="w", padx=6, pady=4)

        def add_menu():
            try:
                path = desktop.install()
            except OSError as e:
                messagebox.showerror("Applications menu", f"Could not add it: {e}", parent=w)
                return
            self._write(f"Added to the applications menu: {path}\n")
            messagebox.showinfo("Applications menu", "Added: look for \"Map updater for Mazda Connect (7G)\" in "
                                                     "the applications menu.", parent=w)
        ttk.Button(about, text="Add to the applications menu", command=add_menu).pack(anchor="w", padx=6, pady=(0, 6))

        def keep_val() -> int:
            try:
                return max(1, int(v["keep_backups"].get()))
            except (tk.TclError, ValueError):
                return card_profile.DEFAULT_KEEP

        def info():
            bdir = Path(v["backup_dir"].get()).expanduser()
            items = [b for b in card_profile.catalog(None, bdir) if b["source"] == "this app"]
            used = sum(b["bytes"] or 0 for b in items) / 1e9
            try:
                free = f", {shutil.disk_usage(bdir).free / 1e9:.0f} GB free on that disk"
            except OSError:
                free = ""
            cand = self.prune_candidates(bdir, keep_val())
            bk_info["text"] = (f"{len(items)} backup(s), {used:.1f} GB{free}. " +
                               (f"{len(cand)} older than the ones kept." if cand else "Nothing to delete."))
            b_prune["state"] = "normal" if cand and not self.busy else "disabled"
            b_prune["command"] = lambda: self.prune(cand, bdir, parent=w, keep=keep_val()) and info()
            downs = card_profile.downloads(Path(v["cache"].get()))
            pending = bool(workflow.active_journals())
            dl_info["text"] = ("Downloaded: " + ", ".join(f"{d['version']} ({d['bytes'] / 1e9:.1f} GB)" for d in downs)
                               if downs else "No downloaded map.") + (
                " Kept while an update is unfinished." if downs and pending else "")
            b_dl["state"] = "normal" if downs and not pending and not self.busy else "disabled"
            b_dl["command"] = lambda: delete_downloads(downs)

        def delete_downloads(downs):
            gb = sum(d["bytes"] for d in downs) / 1e9
            if not messagebox.askyesno("Delete downloaded maps",
                                       f"Delete the downloaded map(s) {', '.join(d['version'] for d in downs)} "
                                       f"({gb:.1f} GB)?\n\nThey are downloaded again if an update needs them.",
                                       parent=w):
                return
            for d in downs:
                shutil.rmtree(d["path"], ignore_errors=True)
                self._write(f"Deleted the downloaded map {d['path']}\n")
            info()

        def save():
            try:
                jobs = min(8, max(1, int(v["jobs"].get())))
            except (tk.TclError, ValueError):
                jobs = 3
            self.cfg.update({"backup_dir": v["backup_dir"].get().strip() or "~/mazda-backups",
                             "cache": v["cache"].get().strip() or "~/.cache/mazda-map",
                             "keep_backups": keep_val(), "jobs": jobs, "dev_mode": bool(v["dev_mode"].get()),
                             "allow_test_update": bool(v["allow_test_update"].get())})
            config.save(self.cfg)
            w.destroy()
            self.show()

        btns = ttk.Frame(w)
        btns.pack(fill="x", padx=12, pady=12)
        ttk.Button(btns, text="Save", command=save).pack(side="right")
        ttk.Button(btns, text="Cancel", command=w.destroy).pack(side="right", padx=6)
        self.settings_save, self.settings_labels, self.settings_buttons = save, (bk_info, dl_info), (b_prune, b_dl)
        info()


# ======================================================================
# Standard mode
# ======================================================================
KIND_ORDER = ("known", "new", "needs_id", "test", "not_mounted", "not_navigation")


class StandardApp(App):
    """The standard window: the card is detected, the state is said in plain words, one main action."""
    SCAN_MS = 2000
    RECHECK_HOURS = 12
    quiet = True

    def __init__(self, root: tk.Tk, scanner=card_detect.scan, auto: bool = True):
        self.scanner, self.auto = scanner, auto
        self.ident: card_detect.Identity | None = None
        self.cards_key: tuple = ()
        self.checked: set = set()         # cards (by key) already checked with the server since inserted
        self.auto_checked = False         # check without the card already done in this session
        self.checking = False
        self.identifying = False
        self.cids: dict = {}              # CIDs read from the controller in this session, by (partition, uuid)
        self.last_error = ""
        self.action = None
        self.flow_end: dict | None = None   # last flow's end event, shown until another card state appears
        self.flow_kind = "update"
        super().__init__(root)
        root.title("Map updater for Mazda Connect (7G)")
        root.minsize(560, 300)
        self.scan()

    # ------------------------------------------------------------ layout
    def _build(self) -> None:
        r = self.root
        box = ttk.Frame(r, padding=16)
        box.pack(fill="both", expand=False)
        self.status = ttk.Label(box, text="", font=("TkDefaultFont", 15, "bold"), wraplength=520)
        self.status.pack(anchor="w")
        self.detail = ttk.Label(box, text="", wraplength=520, foreground="#444")
        self.detail.pack(anchor="w", pady=(6, 12))
        row = ttk.Frame(box)
        row.pack(fill="x")
        self.b_main = ttk.Button(row, text="", command=lambda: self.action and self.action())
        self.b_main.pack(side="left")
        self.b_bk = ttk.Button(row, text="Backups…", command=self.backups)
        self.b_bk.pack(side="left", padx=8)
        self.b_set = ttk.Button(row, text="Settings…", command=self.settings)
        self.b_set.pack(side="left")
        self.show_log = tk.BooleanVar(value=False)
        ttk.Checkbutton(row, text="Show details", variable=self.show_log,
                        command=self._toggle_log).pack(side="right")
        # progress panel (shown during the update) and the log (hidden unless "Show details")
        self.pan = ttk.LabelFrame(r, text="Progress")
        self.steps_frame = ttk.Frame(self.pan)
        self.steps_frame.pack(fill="x", padx=8, pady=4)
        self.step_labels: dict[str, ttk.Label] = {}
        bars = ttk.Frame(self.pan)
        bars.pack(fill="x", padx=8, pady=(0, 6))
        self.bars, self.bar_rows = {}, {}
        for i, (k, t) in enumerate((("download", "Download"), ("card", "Card"))):
            name = ttk.Label(bars, text=t + ":")
            name.grid(row=2 * i, column=0, sticky="w")
            pb = ttk.Progressbar(bars, maximum=100, length=200)       # grows with the window, never widens it
            pb.grid(row=2 * i, column=1, sticky="we", padx=6, pady=(2, 0))
            lb = ttk.Label(bars, text="", foreground="#555")          # under the bar: short text
            lb.grid(row=2 * i + 1, column=1, sticky="w", padx=6, pady=(0, 2))
            self.bars[k] = (pb, lb)
            self.bar_rows[k] = (name, pb, lb)
        bars.columnconfigure(1, weight=1)
        self.log = ScrolledText(r, height=12, state="disabled", font=("TkFixedFont", 9))

    @staticmethod
    def _bar_text(label: str, pct: float, rest: str) -> str:
        return f"{pct:.0f}%  {rest[:48]}"           # the step's name is already in the list above

    def _show_progress(self) -> None:
        for w in self.bar_rows["download"]:          # a restore downloads nothing
            w.grid() if self.flow_kind == "update" else w.grid_remove()
        if self.show_log.get():               # the log is on screen ("Show details"): the panel goes above it
            self.pan.pack(fill="x", padx=8, pady=4, before=self.log)
        else:
            self.pan.pack(fill="x", padx=8, pady=4)

    def _toggle_log(self) -> None:
        if self.show_log.get():
            self.log.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        else:
            self.log.pack_forget()

    def _write(self, text: str) -> None:
        if "ERROR: " in text:
            self.last_error = text.split("ERROR: ", 1)[1].strip()
        super()._write(text)

    # ------------------------------------------------------------ card detection
    def scan(self) -> None:
        if not self.busy:
            try:
                cards = self.scanner()
            except Exception as e:  # noqa: BLE001  (detection must never break the window)
                cards = []
                self._write(f"(card detection failed: {e!r})\n")
            key = tuple(c.key for c in cards)
            if key != self.cards_key:
                self.cards_key = key
                ids = [card_detect.identify(c, cids=self.cids) for c in cards]
                ids.sort(key=lambda i: KIND_ORDER.index(i.kind))
                self.ident = ids[0] if ids else None
                self.last_error = ""
                if self.ident and self.ident.kind != "not_mounted":
                    self.flow_end = None
                if self.ident:
                    self._write(f"Card: {self.ident.card.dev} ({self.ident.card.reader}) -> {self.ident.kind} "
                                f"{self.ident.version}\n")
                self.refresh()
            self._auto()
        self.root.after(self.SCAN_MS, self.scan)

    def _auto(self) -> None:
        """Talks to the server by itself: once per inserted card, and once per session without the card."""
        if not self.auto or self.busy:
            return
        i = self.ident
        if i and i.kind in ("known", "new") and i.card.key not in self.checked:
            self.checked.add(i.card.key)
            self.check_card()
        elif i is None and not self.auto_checked:
            self.auto_checked = True
            p = self.current()
            if p and _hours_since(p.get("last_check")) >= self.RECHECK_HOURS:
                self.check()

    # ------------------------------------------------------------ state
    def current(self) -> dict | None:
        """The card in front of us, or the most recently read one."""
        if self.ident and self.ident.cid_hash:
            return card_profile.load(self.ident.cid_hash) or self.ident.profile
        profs = card_profile.all_profiles()
        return max(profs, key=lambda p: p.get("last_read") or "") if profs else None

    def refresh(self) -> None:
        self.show()

    def card_line(self) -> str:
        i = self.ident
        if not i:
            return ""
        return f"{i.kind}, {i.card.reader} reader, {i.card.size / 1e9:.0f} GB, map {i.version or '?'}"

    def show(self) -> None:
        title, detail, button, action = self.describe()
        if self.notice():
            detail = f"{detail}\n\n{self.notice()}".strip()
        self.status["text"], self.detail["text"] = title, detail
        self.action = action
        self.b_main["text"] = button or ""
        if button:
            self.b_main.pack(side="left", before=self.b_bk)
        else:
            self.b_main.pack_forget()
        st = "disabled" if self.busy else "normal"
        self.b_main["state"], self.b_bk["state"], self.b_set["state"] = st, st, st

    def describe(self) -> tuple[str, str, str | None, object]:
        """(title, detail, main button text, its action) for the current state."""
        i, p = self.ident, self.current()
        if self.identifying:
            return ("Identifying the card…", "Reading the card's identity from its controller. Do not remove the "
                    "card.", None, None)
        if self.checking:
            return "Reading the card…", "Checking with Mazda's server whether there is a new map.", None, None
        if self.busy and self.flow_kind == "backup":
            return "Backing up the card…", "The card is only read. Do not remove it until the end (about 10 minutes).", None, None
        if self.busy and self.flow_kind == "restore":
            return "Restoring the backup…", "Do not remove the card until the end. This takes about 20 minutes.", None, None
        if self.busy:
            return "Updating the card…", "Do not remove the card until the end. This takes about 45 minutes.", None, None
        end = self.flow_end
        if end and end.get("ok") and self.flow_kind != "backup" and (i is None or i.kind == "not_mounted"):
            return ("Done: the card was written and verified.", f"{end.get('msg', '')} You can remove the card and "
                    "take it to the car.", None, None)
        pend = self.pending(p)
        if pend and workflow.Journal(p["cid_hash"]).kind == "restore":
            if i is None:
                return ("A restore did not finish.", "Connect the card: the app will finish it. Both the chosen "
                        "backup and the backup of the card as it was are intact.", None, None)
            return ("A restore did not finish.", "Click Continue: the app finishes writing the chosen backup.",
                    "Continue restoring", self.resume_restore)
        if pend and (i is None or i.kind == "known"):
            if i is None:
                return ("An update did not finish.",
                        "Connect the card: the app will continue where it stopped. The card is safe either way.",
                        None, None)
            return ("An update did not finish.", "Click Continue: the app picks up where it stopped.",
                    "Continue the update", self.update)
        if i is None:
            if p is None:
                return ("Connect the navigation SD card.", "Insert it in any SD card reader.", None, None)
            cur, avail = p.get("version") or "?", p.get("available")
            if avail and avail != cur:
                return (f"New map available: {avail}",
                        f"Your card has {cur}. You can download it now, without the card; then connect the card "
                        "to update it.", "Download now", self.download)
            if avail:
                return (f"Your card is up to date ({cur}).",
                        f"Last checked {_fmt(p.get('last_check'))}. Connect the card to update it when a new map "
                        "comes out.", "Check again", self.check)
            return (f"Your card has map {cur}.", self.last_error or "Updates were not checked yet.",
                    "Check for updates", self.check)
        if i.kind == "not_mounted":
            return ("Card connected.", "Click Open to read it (the system did not open it by itself).",
                    "Open the card", self.open_card)
        if i.kind == "not_navigation":
            return ("This is not the navigation map card.", "It has no MAP folder.", None, None)
        if i.kind == "test" and self.test_updates():
            avail = (p or {}).get("available")
            if pend:
                return ("TEST card: an update did not finish.", "Click Continue: the app picks up where it stopped.",
                        "Continue the update", self.update)
            if avail and avail != i.version:
                return (f"TEST card: {i.version or '?'} → {avail}",
                        "Test updates are allowed in Settings. Mazda's server is not asked for a license, notified "
                        "or told about the update; the card keeps its own license.", "Update the test card",
                        self.update)
            return (f"TEST card: map {i.version or '?'}.", "Nothing to update (the available map comes from the real "
                    "card's last check).", None, None)
        if i.kind == "test":
            return ("This is a test card.",
                    f"Map {i.version or '?'}. Updates on a test card only in developer mode (Settings > Developer mode); "
                    "its own backups can be restored here (Backups…).", None, None)
        if i.kind == "needs_id":
            return ("First time with this card.",
                    self.last_error or "The app reads the card's identity from its controller, as Mazda's app "
                    "does. The card is closed for a moment and your password is asked once.",
                    "Identify the card", self.identify_card)
        cur = i.version or (p or {}).get("version") or "?"
        avail = (p or {}).get("available")
        if self.last_error and not avail:
            return (f"Your card has map {cur}.", self.last_error, "Check again", self.check_card)
        if avail and avail != cur:
            return (f"New map available: {cur} → {avail}",
                    "Everything is automatic and takes about 45 minutes: download, backup of the card, update and "
                    "verification. Do not remove the card until the end.", "Update the card", self.update)
        if avail:
            return (f"Your card is up to date ({cur}).", "You can remove the card.", None, None)
        return (f"Your card has map {cur}.", "Checking for updates…", None, None)

    # ------------------------------------------------------------ actions
    def check_card(self) -> None:
        i = self.ident
        if not i or not i.card.mount:
            return
        cid = i.card.cid or (i.profile or {}).get("cid")   # from the system, sm_cid or the matched profile
        if not cid:
            return
        argv = self._base() + ["--cid", cid]
        self.checking, self.last_error = True, ""
        self.run(argv + ["check", "--sd", i.card.mount], "Reading the card")

    def _poll(self) -> None:
        if self.checking and not self.busy:
            self.checking = False
            self.ident = card_detect.identify(self.ident.card, cids=self.cids) if self.ident else None
            self.show()
        super()._poll()

    def identify_card(self) -> None:
        """A reader without the CID in sysfs, a card without a profile: read the CID from the card's controller
        (sm_cid.py read, as root: it writes a command sector and checks that sector is intact afterwards). The
        card is unmounted for it and mounted again; the next scan finds it 'new' and the check creates the
        profile."""
        i = self.ident
        if self.busy or not i or i.kind != "needs_id":
            return
        if not self.need_tools(["udisksctl"] + ([] if _is_root() else ["pkexec"]), "Identify the card"):
            return
        if not messagebox.askokcancel(
                "Identify the card",
                "The app will read the card's identity (CID) from its controller, the way Mazda's app does. "
                "This is done once per card; the map is not touched.\n\nYour password will be asked."):
            return
        card = i.card
        self.busy = self.identifying = True
        self.last_error = ""
        self.show()

        def say(text):
            self.q.put(("log", text))

        def work():
            cid, err = None, ""
            try:
                if card.mount:
                    r = subprocess.run(["udisksctl", "unmount", "-b", card.part], capture_output=True, text=True)
                    say((r.stdout + r.stderr).strip())
                    if r.returncode != 0:
                        raise RuntimeError("the card is in use by another program; close it and try again")
                cmd = module_cmd("sm_cid", "read", "--dev", card.dev)
                if not _is_root():
                    cmd = ["pkexec"] + cmd
                r = subprocess.run(cmd, capture_output=True, text=True)
                say(r.stdout.strip() + r.stderr.strip())
                found = re.search(r"^CID=([0-9A-F]{32})$", r.stdout, re.M)
                if r.returncode != 0 or not found:
                    errs = [ln.split("ERROR: ", 1)[1] for ln in r.stdout.splitlines() if "ERROR: " in ln]
                    raise RuntimeError(errs[-1] if errs else "the password was not given, or the reader did not "
                                                             "answer; try again or use another card reader")
                cid = found[1]
            except Exception as e:  # noqa: BLE001
                err = f"Could not identify the card: {e}"
            finally:
                r = subprocess.run(["udisksctl", "mount", "-b", card.part], capture_output=True, text=True)
                say((r.stdout + r.stderr).strip())

            def done():
                self.busy = self.identifying = False
                if cid:
                    self.cids[(card.part, card.uuid)] = cid
                    self.cards_key = ()          # identify again on the next scan
                else:
                    self.last_error = err
                    self._write(f"ERROR: {err}\n")
                self.show()
            self.q.put(("call", done))
        threading.Thread(target=work, daemon=True).start()

    # ------------------------------------------------------------ backups and restore
    def restorable(self) -> list[dict]:
        """Verified image backups of this card that fit the card connected now (same size and volume serial
        number). A real card never gets a test-card backup; a test card never gets one tagged as a real card's."""
        i = self.ident
        test = bool(i and i.kind == "test")
        h = i.cid_hash if test else (self.current() or {}).get("cid_hash")
        if not h:
            return []
        items = card_profile.catalog(h, Path(self.cfg.get("backup_dir") or "~/mazda-backups").expanduser())
        items = [b for b in items if b.get("kind") == "image" and b["verified"]
                 and (b.get("test") is not False if test else not b.get("test"))]
        if i and i.kind in ("known", "test"):
            vol = (i.card.uuid or "").replace("-", "").upper()
            items = [b for b in items if b.get("size") == i.card.size and (not vol or b.get("volume_id") == vol)]
        return items

    def card_ready(self) -> bool:
        """A card we can back up or restore to: identified, open, and nothing else running."""
        i = self.ident
        return bool(i and i.kind in ("known", "test") and i.card.mount and not self.busy)

    def backups(self) -> None:
        items = self.restorable()
        ready = self.card_ready()
        w = tk.Toplevel(self.root)
        w.title("Backups of the card")
        w.minsize(480, 240)
        tv = ttk.Treeview(w, columns=("date", "map", "size"), show="headings", selectmode="browse", height=8)
        for c, t, wd in (("date", "Date", 160), ("map", "Map", 140), ("size", "Size", 100)):
            tv.heading(c, text=t)
            tv.column(c, width=wd, anchor="w")
        for n, b in enumerate(items):
            tv.insert("", "end", iid=str(n), values=(b["date"], b["map"], f"{b['bytes'] / 1e9:.1f} GB"))
        tv.pack(fill="both", expand=True, padx=12, pady=(12, 6))
        if items:
            tv.selection_set("0")
        note = ("" if items else "No backup of this card yet. The app makes one before every update. ") + (
            "" if ready else "Connect the card to restore a backup.")
        ttk.Label(w, text=note, foreground="#555", wraplength=440).pack(fill="x", padx=12)

        def go():
            sel = tv.selection()
            if sel:
                b = items[int(sel[0])]
                w.destroy()
                self.restore(b)
        row = ttk.Frame(w)
        row.pack(fill="x", padx=12, pady=12)

        def now():
            w.destroy()
            self.backup_now()
        ttk.Button(row, text="Back up now", command=now, state="normal" if ready else "disabled").pack(side="left")
        ttk.Button(row, text="Restore", command=go, state="normal" if (items and ready) else "disabled").pack(
            side="right")

    def restore(self, b: dict) -> None:
        i, p = self.ident, self.current()
        cid = i.card.cid if i and i.kind == "test" else (p or {}).get("cid")
        if self.busy or not i or i.kind not in ("known", "test") or not cid:
            return
        cur = i.version or (p or {}).get("version") or "?"
        if not self.need_tools(list(system.IMAGE_MODE) + ([] if _is_root() else ["pkexec"]), "Restore a backup"):
            return
        if not messagebox.askokcancel(
                "Restore a backup",
                f"Put map {b['map']} (backup of {b['date']}) back on the card?\n\n"
                f"First the app backs up the card as it is now (map {cur}), so you can come back to it. "
                "Then it writes the chosen backup and verifies the card. It takes about 20 minutes.\n\n"
                "Your password will be asked once. Do not remove the card until the end."):
            return
        self._restore_flow(b["path"], i.card.dev, i.card.mount or "", cid)

    def backup_now(self) -> None:
        """A verified image of the card, on request. Only reads the card (it is unmounted while copied, then
        mounted again)."""
        i, p = self.ident, self.current()
        cid = i.card.cid if i and i.kind == "test" else (p or {}).get("cid")
        if self.busy or not i or i.kind not in ("known", "test") or not i.card.mount or not cid:
            return
        if not self.need_tools(["udisksctl"] + ([] if _is_root() else ["pkexec"]), "Back up the card"):
            return
        if not messagebox.askokcancel(
                "Back up the card",
                f"Copy the card (map {i.version or '?'}) to a backup on this computer?\n\n"
                "The card is only read. It is closed while it is copied and opened again at the end; it takes "
                "about 10 minutes and about 20 GB of disk space.\n\nYour password will be asked once."):
            return
        bdir = str(Path(self.cfg.get("backup_dir") or "~/mazda-backups").expanduser())
        cmd = [*engine_cmd(), "backup", "--dev", i.card.dev,
               "--sd", i.card.mount, "--cid", cid, "--backup-dir", bdir]
        if not _is_root():
            cmd = ["pkexec", "env", f"MAZDA_MAP_DATA={card_profile.data_dir()}"] + cmd
        self.flow_kind = "backup"
        self.start_flow(cmd, workflow.BACKUP_STEPS, workflow.BACKUP_NAMES, "Back up the card")

    def handle_line(self, line: str) -> None:
        super().handle_line(line)
        if self.flow_kind == "backup" and '"type": "end"' in line and self.ident:   # open the card again
            part = self.ident.card.part
            threading.Thread(target=lambda: subprocess.run(["udisksctl", "mount", "-b", part],
                                                           capture_output=True), daemon=True).start()

    def resume_restore(self) -> None:
        p, i = self.current(), self.ident
        cid = (i.card.cid if i else None) or (p or {}).get("cid")
        if self.busy or not p or not i or not cid:
            return
        img = workflow.Journal(p["cid_hash"]).d.get("image")
        if img:
            self._restore_flow(img, i.card.dev, i.card.mount or "", cid)

    def _restore_flow(self, img: str, dev: str, sd: str, cid: str) -> None:
        bdir = str(Path(self.cfg.get("backup_dir") or "~/mazda-backups").expanduser())
        cmd = [*engine_cmd(), "restore", "--image", img, "--dev", dev,
               "--sd", sd, "--cid", cid, "--backup-dir", bdir, "--yes"]
        if not _is_root():
            cmd = ["pkexec", "env", f"MAZDA_MAP_DATA={card_profile.data_dir()}"] + cmd
        self.flow_kind = "restore"
        self.start_flow(cmd, workflow.RESTORE_STEPS, workflow.RESTORE_NAMES, "Restore a backup")

    def open_card(self) -> None:
        """Mounts the card the way the desktop does (udisksctl, no root); the next scan identifies it."""
        i = self.ident
        if not i or not shutil.which("udisksctl"):
            return
        r = subprocess.run(["udisksctl", "mount", "-b", i.card.part], capture_output=True, text=True)
        self._write((r.stdout + r.stderr).strip() + "\n")
        if r.returncode != 0:
            self.detail["text"] = "Could not open the card. Remove it and insert it again."

    def test_updates(self) -> bool:
        """Settings > Developer mode > "Allow updating a TEST card" (kept when developer mode is turned off)."""
        return bool(self.cfg.get("allow_test_update"))

    def update(self) -> None:
        i, p = self.ident, self.current()
        test = bool(i and i.kind == "test" and self.test_updates())
        if self.busy or not i or not (i.kind == "known" or test) or not i.card.mount or not p:
            return
        sd, dev = i.card.mount, i.card.dev
        if not self.need_tools(["7z"], "Update the card"):
            return
        mode = "image"
        if os.name == "nt":
            mode = "files"
        else:
            miss = system.missing(list(system.IMAGE_MODE) + ([] if _is_root() else ["pkexec"]))
            if miss:
                if not messagebox.askyesno(
                        "Update the card",
                        "The fast, safe way (image mode: the update is made on a copy, then written in one go) needs "
                        f"programs that are not installed:\n\n{system.describe(miss)}\n\nCancel, install them "
                        "and try again (recommended)? Or go on in files mode, which writes the card file by file and "
                        "takes several hours?\n\nGo on in files mode?", default="no"):
                    return
                mode = "files"
        if mode == "image" and workflow.device_of_mount(sd) != dev:   # the device written is the one mounted there
            messagebox.showerror("Update the card", f"The card's folder ({sd}) is not on {dev} any more. Remove the "
                                 "card, insert it again and wait for the window to show it.")
            return
        bdir = str(Path(self.cfg.get("backup_dir") or "~/mazda-backups").expanduser())
        if not messagebox.askokcancel(
                "Update the TEST card" if test else "Update the card",
                ("This is the TEST card: the server is not asked for a license; the card keeps its own.\n\n"
                 if test else "") +
                f"Update the card from {i.version or p.get('version')} to {p.get('available')}?\n\n"
                "The app downloads the map and makes a full backup of the card, updates a copy, verifies it and "
                "only then writes the card. If anything goes wrong, the card goes back to how it was.\n\n"
                f"Backup folder: {bdir}\n"
                "Your password will be asked once, to write the card. Do not remove the card until the end."):
            return
        cmd = [*engine_cmd(), "update", "--sd", sd, "--yes",
               "--cache", str(Path(self.cfg.get("cache") or "~/.cache/mazda-map").expanduser()),
               "--backup-dir", bdir, "--jobs", str(self.cfg.get("jobs", 3)),
               "--7z", self.cfg.get("sevenzip") or "7z", "--mode", mode, "--cid", i.card.cid if test else p["cid"]]
        if test:   # the license written at the end: the one already on the test card (copied before it changes)
            vlf = card_profile.data_dir() / "test-card" / "m7g.vlf"
            on_card = core.sd_file(Path(sd), "MAP") / "m7g.vlf"
            vlf.parent.mkdir(parents=True, exist_ok=True)
            if on_card.is_file():
                shutil.copyfile(on_card, vlf)
            elif not vlf.is_file():   # a resume after the card lost it: the copy from the first attempt
                messagebox.showerror("Update the TEST card", "The test card has no MAP/m7g.vlf to keep.")
                return
            cmd += ["--test-vlf", str(vlf)]
        if mode == "image":
            cmd += ["--dev", dev]
            if not _is_root():
                cmd = ["pkexec", "env", f"MAZDA_MAP_DATA={card_profile.data_dir()}"] + cmd
        self.flow_kind = "update"
        self.start_flow(cmd, workflow.steps(mode))


ROOT = HERE.parent      # the folder that holds the gen7map package (a checkout, or site-packages)


def module_cmd(module: str, *args: str) -> list[str]:
    """Runs gen7map.<module>.main() in a separate, isolated interpreter (-I: no PYTHON* variables, no user site):
    the same from a checkout or an install, and under pkexec, which clears the environment."""
    code = f"import sys; sys.path.insert(0, {str(ROOT)!r}); from gen7map.{module} import main; sys.exit(main())"
    return [sys.executable, "-I", "-u", "-c", code, *args]


def engine_cmd(*args: str) -> list[str]:
    """The command line (gen7-map), e.g. engine_cmd("update", "--sd", ...)."""
    return module_cmd("cli", *args)


def _is_root() -> bool:
    """Linux: running as root (no pkexec needed). Windows has no geteuid and no pkexec."""
    return os.name != "nt" and os.geteuid() == 0


def _hours_since(ts: str | None) -> float:
    import datetime as dt
    if not ts:
        return float("inf")
    try:
        return (dt.datetime.now() - dt.datetime.fromisoformat(ts)).total_seconds() / 3600
    except ValueError:
        return float("inf")


def _fake_scanner(path: str):
    """(tests) Cards described in a JSON file instead of the real system."""
    def scan():
        return [card_detect.Card(**c) for c in json.loads(Path(path).read_text(encoding="utf-8"))]
    return scan


def main() -> int:
    if "-h" in sys.argv[1:] or "--help" in sys.argv[1:]:
        print("usage: gen7-map-gui [--dev | --standard]      (or python3 -m gen7map.gui)\n\n"
              "  --dev       the developer window: card list, every action, live log\n"
              "  --standard  the simple window, also on Windows\n\n"
              "The command line: gen7-map -h (or python3 -m gen7map -h)")
        return 0
    if "--version" in sys.argv[1:]:
        print(f"gen7-map-gui {__version__}")
        return 0
    try:
        root = tk.Tk()
    except tk.TclError as e:
        print(f"Could not open the window ({e}). Use the command line: python3 -m gen7map -h")
        return 1
    # Windows: no automatic card detection (card_detect is Linux only), so the standard window could never see the
    # card; the full window (folder picker, files mode) is the default there. --standard forces the simple one.
    dev_mode = ("--dev" in sys.argv or bool(config.load().get("dev_mode"))
                or (os.name == "nt" and "--standard" not in sys.argv))
    if not dev_mode:
        cards = sys.argv[sys.argv.index("--cards") + 1] if "--cards" in sys.argv else None
        app = StandardApp(root, scanner=_fake_scanner(cards) if cards else card_detect.scan,
                          auto="--self-test" not in sys.argv)
        if "--self-test" in sys.argv:   # builds the window, shows the state and closes (used by the tests)
            root.withdraw()
            root.update()
            print("status:", app.status["text"])
            print("detail:", app.detail["text"])
            print("button:", app.b_main["text"] if app.b_main.winfo_manager() else "-", app.b_main["state"])
            print("backups:", ",".join(b["map"] for b in app.restorable()) or "-")
            print("card_ready:", app.card_ready())
            if "--self-test-settings" in sys.argv:   # opens Settings, shows what it says, saves new values
                app.settings()
                root.update()
                print("settings_backups:", app.settings_labels[0]["text"], app.settings_buttons[0]["state"])
                print("settings_downloads:", app.settings_labels[1]["text"], app.settings_buttons[1]["state"])
                print("prune:", ",".join(b["date"] for b in app.prune_candidates()) or "-")
                print("test_option_hidden:", not app.settings_test_opt.winfo_manager())
                app.settings_vars["dev_mode"].set(True)
                root.update()
                print("test_option_shown:", bool(app.settings_test_opt.winfo_manager()))
                app.settings_vars["allow_test_update"].set(True)
                app.settings_vars["dev_mode"].set(False)
                root.update()
                print("test_option_hidden_again:", not app.settings_test_opt.winfo_manager())
                app.settings_vars["keep_backups"].set(1)
                app.settings_vars["jobs"].set(5)
                app.settings_save()
                print("prune_after_save:", ",".join(b["date"] for b in app.prune_candidates()) or "-")
                print("saved:", json.dumps({k: config.load().get(k) for k in ("keep_backups", "jobs", "dev_mode", "allow_test_update")}))
            if "--self-test-flow" in sys.argv:   # a harmless flow through the real panel (log hidden)
                app.flow_kind = "restore"
                err = json.dumps({"type": "step", "step": "backup", "name": "y", "state": "error",
                                  "error": "fsck found problems in the image:\nThere are differences"})
                app.start_flow([sys.executable, "-c", "print('[00:00:00] @@{\"type\": \"step\", \"step\": "
                                "\"prepare\", \"name\": \"x\", \"state\": \"ok\"}');"
                                f"print({'[00:00:00] @@' + err!r});"
                                "print('[00:00:01] @@{\"type\": \"activity\", \"label\": \"File system check\", "
                                "\"elapsed\": 65}', flush=True); import time; time.sleep(0.5);"
                                "print('[00:00:02] Map check  40%  4/10 files  ~0m01s left')"],
                               workflow.RESTORE_STEPS, workflow.RESTORE_NAMES, "Restore a backup")
                for _ in range(100):
                    root.update()
                    if not app.busy:
                        break
                    root.after(50)
                root.update()
                print("flow:", app.step_labels["prepare"]["text"])
                print("flow_error:", app.step_labels["backup"]["text"].replace("\n", "|"))
                print("activity_seen:", app.activity_seen)
                pb, lb = app.bars["card"]
                print("card_bar:", str(pb["mode"]), pb["value"], lb["text"])
            root.destroy()
            return 0
        root.mainloop()
        return 0
    app = App(root)
    if "--self-test" in sys.argv:   # builds the window, shows the state and closes (used by the tests)
        root.withdraw()
        root.update()
        print("status:", app.status["text"])
        print("buttons:", app.b_check["state"], app.b_down["state"])
        if "--self-test-flow" in sys.argv:   # feeds the panel with the lines of a simulated flow
            app.start_flow([sys.executable, "-c", "print('[00:00:00] @@{\"type\": \"step\", \"step\": "
                            "\"prepare\", \"name\": \"Check the card and the server\", \"state\": \"ok\"}');"
                            "print('[00:00:01] Download  45.0%  1.00/2.00 GB  3/154 parts  9.0 MB/s');"
                            "print('[00:00:02] Card read  30%  0.50/1.00 GB  20.0 MB/s  ~1m00s left')"],
                           workflow.steps("image"))
            for _ in range(100):
                root.update()
                if not app.busy:
                    break
                root.after(50)
            root.update()
            print("step:", app.step_labels["prepare"]["text"])
            print("bars:", app.bars["download"][0]["value"], app.bars["card"][0]["value"])
        root.destroy()
        return 0
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
