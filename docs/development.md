# Development

## Layout
Everything is in the package `gen7map/`, standard library only (plus the `7z` program). Version in
`gen7map/__init__.py`.

| Module | Role |
|---|---|
| `core.py` | Engine: CID/CidHash, Mazda's APIs (MapManage and 7G), DES, parallel resumable download, update, files-mode backup and restore, register, profiles |
| `workflow.py` | The one-button flow: prepare → [download ‖ backup] → update → (write) → register; journal, resume, recovery, lock; image backup and restore |
| `disk_image.py` | Image mode: FAT32 layout, sparse image with a hash per block, `losetup`/`mount`/`fsck`, write with read-back |
| `card_profile.py` | Card profiles, backup catalog and retention, downloaded maps |
| `card_detect.py` | Finds the SD cards without root (sysfs, mounts) and identifies them |
| `sm_cid.py` | Reads the CID through the Silicon Motion vendor protocol |
| `gui.py` | tkinter window: standard (`StandardApp`), developer (`App`), Settings |
| `cli.py` | The `gen7-map` command: sends each command to `workflow` or `core` |
| `config.py` | `~/.config/mazda-map/config.json` |
| `system.py`, `diagnostics.py`, `desktop.py` | Missing programs and the apt line; "Copy diagnostics"; the applications-menu launcher |
| `extract_keys.py`, `mazda_keys.py` | Key extraction from Mazda's `.exe`, and the extracted keys |

`tools/` has thin launchers for the advanced tools ([tools.md](tools.md)).

**The window has no logic**: it runs the engine as a separate process (`gui.engine_cmd(...)`, an isolated
`python3 -I -c ...`, the same under `pkexec`) and reads its output: `@@{json}` events (step, activity, end) and
progress lines (`[hh:mm:ss] label NN%  rest`). Everything the window does can be done with `gen7-map`.

Runtime data: profiles and journal in `~/.local/share/mazda-map/` (`MAZDA_MAP_DATA` overrides it), settings in
`~/.config/mazda-map/config.json` (`MAZDA_MAP_CFG`), backups in `~/mazda-backups/`, downloads in
`~/.cache/mazda-map/`.

## Tests
```bash
python3 run_tests.py            # every tests/test_*.py in its own isolated process
python3 run_tests.py -v gui     # only the files whose name contains "gui"; -v shows a failure's output
python3 tests/test_workflow.py  # any file also runs on its own
```
All tests are offline and touch no card: Mazda's server, the card and the privileged steps are simulated. The
window tests open real tkinter windows (they are skipped without a display). Profiles and settings go to temporary
folders.

- Every new feature gets tests; there are no dependencies to install, and none may be added.
- Test data is **synthetic**: never a real CID, CidHash, license or volume serial number. `tests/test_privacy.py`
  fails if an identifier of a card known on the machine running it appears in a tracked file.
- `tests/test_packaging.py` keeps the code parseable as Python 3.10 (the declared minimum) and checks
  `pyproject.toml` and the license lines.

## Trying it on a card without risk
Mazda's cards are sold by dealers only. Never test writes on one: use a **test card**, any 32 GB SD card with a
copy of a Mazda card's contents and a marker file `.mazda_test_card.json` at its root (`{"cid": "<the CID of the
card it was copied from>", "cid_hash": "..."}`). With the marker:

- the update never asks the server for a license nor registers anything; the card keeps the license it carries;
- a test card's backup is never written to a real card, nor the reverse.

To update it from the window: Settings > tick "Developer mode" > tick "Allow updating a TEST card" > untick
"Developer mode" > Save. The standard window then offers "Update the test card", through the same path as the real
card. From the command line: `gen7-map update ... --test-vlf <m7g.vlf> --force`.

## Releases
Semantic versioning; tags `vX.Y.Z`. The version is in `gen7map/__init__.py`, and [CHANGELOG.md](../CHANGELOG.md)
says what changed.

## When Mazda releases a new app
The window shows a notice when the server reports a newer official app. Follow [protocol.md](protocol.md), "Keys",
to extract and check the new keys, then run the tests and a `gen7-map check`.
