# Command line: `gen7-map`

The window is the normal way to use the app. The command line does the same things, for scripts and for when
the window can't help (no display, a remote machine, debugging).

Run it as `gen7-map` (after `pipx install`) or, from the repository folder, as `python3 -m gen7map`.
`gen7-map -h` lists the commands and `gen7-map <command> -h` the options of one.

## Commands
**Changing the card** (options go *after* the command):

| Command | What it does |
|---|---|
| `update` | the whole update: download ‖ backup, update, (image mode) write with read-back, register |
| `restore` | writes a backup image back to the card; backs up the card as it is first |
| `backup` | copies the card to a verified backup image; only reads the card |
| `status` | the journal of the last update or restore of each card |

**Without changing the card** (global options such as `--cid`, `--profile` or `-v` go *before* the command):

| Command | What it does |
|---|---|
| `check` | is there a new map? With `--sd`, reads the card; without it, uses the saved profile |
| `download` | downloads and verifies the new map, with or without the card |
| `dry-run` | simulates an update: what would be deleted, downloaded and written |
| `profiles` | known cards and the state of each |
| `backups` | known backups (this app's and the official app's `BkupData`) |
| `register <file>` | registers with Mazda an update whose registration did not finish (the journal says which file) |
| `cid` | shows the card's CID and CidHash (no network; the card is not touched) |
| `backup-files` | files mode: copies the whole card to a folder, with an MD5 manifest |
| `restore-files` | files mode: restores such a folder to the card (destructive) |

## Typical use
```bash
gen7-map check                          # a new map for the known card? (no card needed)
gen7-map download                       # download it in advance

# Update. Image mode (Linux): the work is done on a copy, then written in one go. It needs root.
sudo "$(command -v gen7-map)" update --sd /media/$USER/CARD --dev /dev/sdb --yes
gen7-map status                         # where it stands; run the same update again to continue
```
`--dev` is the whole card device (`/dev/sdb`, `/dev/mmcblk0`), not the partition. With `--dev` the update runs in
image mode; without it, in files mode (straight on the card, file by file: several hours).

Under `sudo` or `pkexec` the downloads, backups and profiles stay in the calling user's home, and the files are
handed back to that user afterwards. `sudo` needs a terminal for the password; without one, use `pkexec`.

From the repository folder, without installing: `sudo python3 -m gen7map update ...`.

## Options
**Everyday**

| Option | Where | What it does |
|---|---|---|
| `--sd <folder>` | most commands | the card's mounted folder (the one with `MAP/`) |
| `--dev <device>` | `update`, `backup`, `restore` | the whole card device |
| `--mode files\|image` | `update` | override the mode chosen from `--dev` |
| `--image <card.img>` | `restore` | the backup to write (with its `card.img.json`) |
| `--cid <hex>` | all | the card's CID (32 hex characters), when the reader does not expose it |
| `--profile <start>` | `check`, `download` | a known card (start of its CidHash), without the card |
| `--yes` | `update`, `restore`, `restore-files` | confirms |
| `--backup-dir`, `--cache` | all | backups (`~/mazda-backups`) and downloads (`~/.cache/mazda-map`) |
| `--jobs <n>` | `update`, `download` | parts downloaded at a time (1–6, default 3) |
| `--7z <exe>` | `update`, `download` | the 7-Zip program (default `7z`) |
| `--check parts\|password\|7z\|full` | `download` | how much to verify after downloading (default `password`) |
| `--keep-cache` | `dry-run`, files-mode update | keeps the downloaded parts afterwards (image mode always keeps them) |
| `--to <folder>`, `--exact` | `backup-files` | destination; `--exact` resumes into that exact folder |
| `--from <folder>` | `restore-files` | the files backup to restore (also the official app's `BkupData`) |
| `--no-verify` | `backup-files`, `restore-files` | skips the read-back (faster, less safe) |
| `--match <CidHash>` | `cid` | checks the CID against a known CidHash |
| `-v` | global | more detail in the log |

**Rarely needed, at your own risk:**
- `--no-backup` (`restore-files`, files-mode update): no backup before changing the card;
- `--clean` (`restore-files`): erases the card first;
- `--no-cid` (`update`): write to a card whose CID cannot be read (the card is still identified by size and volume serial number);
- `--force`: reapplies the same version;
- `--secrets <file>`: keys other than the embedded ones;
- `--expect-hash <CidHash>`: stops if the computed CidHash differs;
- `--cid-card <dev>`: reads the CID from the card's controller (root);
- `--cid-sysfs <file>`: another sysfs `cid` file;
- `--os-version`: the `ov` value sent to the server.

**Development (test card only):** `--test-vlf <m7g.vlf>` (`update`) and `--test-card` (`dry-run`): update a test card
without asking the server for a license. From the window, use Settings > Developer mode > "Allow updating a TEST
card" instead. See [development.md](development.md).

**Internal (used by `update`; do not type them):** `--defer-registration <file>`, `--backup-done <path>` and
`--on-image` of the core's update.

**The window** (`gen7-map-gui`, or `python3 -m gen7map.gui`): `--dev` opens the developer window (card list, every
action, live log), as does Settings > Developer mode; `--standard` forces the simple window on Windows. The tests
use `--self-test`, `--self-test-flow`, `--self-test-settings` and `--cards <json>` (simulated cards).
