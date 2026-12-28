# SPDX-License-Identifier: GPL-3.0-or-later
"""gen7-map: the one command line of the map updater (what the window does, and the fallback when it can't).

Each command is handled by the engine behind it: the one-button flow (update, restore, backup, status) or the
core (check, download, profiles, backups, register, cid, and the files-mode backup and restore). Every option is
in docs/cli.md; `gen7-map <command> -h` lists the options of a command.
"""
from __future__ import annotations

import sys

from . import __version__

FLOW = {   # gen7map.workflow: options after the command
    "update": "update the card end to end: download, backup, update, write, verify, register",
    "restore": "write a backup image back to the card (backs up the card as it is first)",
    "backup": "copy the card to a verified backup image (only reads the card)",
    "status": "the journal of the last update or restore of each card",
}
CORE = {   # gen7map.core: global options (--cid, --profile, -v, ...) go BEFORE the command
    "check": "is there a new map? (with --sd, or without the card from the saved profile)",
    "download": "download and verify the new map (with or without the card)",
    "dry-run": "simulate an update: what would be deleted, downloaded and written; changes nothing",
    "profiles": "known cards and the state of each",
    "backups": "known backups (this app's and the official app's)",
    "register": "register with Mazda an update whose registration did not finish",
    "cid": "show the card's CID and CidHash (no network, card untouched)",
    "backup-files": "files mode (Windows): copy the whole card to a folder, with an MD5 manifest",
    "restore-files": "files mode (Windows): restore a files backup to the card (DESTRUCTIVE)",
}
CORE_NAMES = {"backup-files": ["backup"], "restore-files": ["restore"], "dry-run": ["update", "--dry-run"]}


def usage() -> str:
    lines = [f"gen7-map {__version__}: unofficial map updater for Mazda Connect (7G) navigation SD cards",
             "", "usage: gen7-map <command> [options]      (gen7-map <command> -h for its options)", "",
             "Card (options after the command):"]
    lines += [f"  {k:<14} {v}" for k, v in FLOW.items()]
    lines += ["", "Without changing the card (global options such as --cid or --profile go before the command):"]
    lines += [f"  {k:<14} {v}" for k, v in CORE.items()]
    lines += ["", "The window: gen7-map-gui (or python3 -m gen7map.gui). Advanced tools: tools/ (docs/tools.md)."]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(usage())
        return 0
    if argv[0] in ("--version", "-V"):
        print(f"gen7-map {__version__}")
        return 0
    i = next((n for n, a in enumerate(argv) if a in FLOW or a in CORE), None)
    if i is None:
        print(usage(), file=sys.stderr)
        print(f"\ngen7-map: unknown command: {' '.join(argv)}", file=sys.stderr)
        return 2
    cmd = argv[i]
    if cmd in FLOW:
        if i:
            print(f"gen7-map: the options of '{cmd}' go after it: gen7-map {cmd} {' '.join(argv[:i] + argv[i + 1:])}",
                  file=sys.stderr)
            return 2
        from . import workflow
        return workflow.main(argv) or 0
    from . import core
    return core.main(argv[:i] + CORE_NAMES.get(cmd, [cmd]) + argv[i + 1:]) or 0


if __name__ == "__main__":
    sys.exit(main())
