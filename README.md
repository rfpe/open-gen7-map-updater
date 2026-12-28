# open-gen7-map-updater

Update the navigation map on the SD card of **Mazda Connect (7G)** from **Linux**, with a simple window,
a full backup before anything changes, and a way back if anything fails.

**Why it exists:** I wrote this app because there is no officially published map updater for Linux.

It is an independent reimplementation of the official Mazda Update Toolbox 2.1.1 (Windows only), written
in Python with the standard library alone. It talks to the same Mazda servers, downloads the same map packages
and leaves the card exactly as the official app would.

> **Unofficial, use at your own risk.** Not affiliated with or endorsed by Mazda Motor Corporation. Mazda and
> Mazda Connect are trademarks of Mazda Motor Corporation. Free software under the GNU GPL v3 or later
> ([LICENSE](LICENSE)). Your card's data (CID, licenses) never leaves your computer except to Mazda's own servers,
> as with the official app.

## What you need
- Linux (tested on Ubuntu 26.04; needs Python 3.10 or newer). Windows works in an experimental files mode.
- Any SD card reader: a built-in slot or a USB one.
- About **60 GB** free during the first update: the download (16 GB), the backup (20 GB) and a working copy of the
  card (22 GB). Afterwards, each backup kept takes about 20 GB (the app keeps the last 2 per card).
- The programs below (the window names whatever is missing, with this same line):
  ```bash
  sudo apt install python3-tk 7zip dosfstools udisks2 mount pkexec
  ```
  On Ubuntu 22.04 the 7-Zip package is `p7zip-full`. On other distributions, install the equivalent packages (not
  tested).

## Install
```bash
git clone https://github.com/rfpe/open-gen7-map-updater.git
cd open-gen7-map-updater
python3 -m gen7map.gui            # opens the window; nothing else to install
```
Then, in **Settings > About**, "Add to the applications menu" puts it in the menu.
To have the `gen7-map` and `gen7-map-gui` commands, install it with [pipx](https://pipx.pypa.io):
`pipx install .` in that same folder.

## Update the map
1. Open the window and insert the card. It finds the card by itself and says what to do.
2. The first time, with most USB readers, it offers **"Identify the card"**: it reads the card's identity from
   the card's own controller, as Mazda's app does, and asks for your password. After that the card is
   recognised by itself.
3. **"Update the card"**. It asks for your password once and then, with no more questions:
   downloads the map (about 16 GB) and makes a full backup of the card at the same time, updates a copy of the
   card on your disk, checks every file against Mazda's list, writes the card, reads it back to compare, and only
   then registers the update with Mazda.
4. When it says the card is ready, put it back in the car.

The whole run takes about 1 to 1.5 hours with a fast USB 3 reader; the card's write speed sets the pace. It can be
interrupted: the next "Continue the update" goes on from where it stopped. If something fails halfway, the card is
put back as it was.

**Without the card:** the window remembers the card. On a later day it can check for a new map and download it
in advance ("Download now"), so the update itself only needs the card for the backup and the write.

## Backups
Every update, and every restore, first makes a full backup of the card, verified, in `~/mazda-backups/`.
**Backups…** lists the backups of the connected card, restores one or makes a new one ("Back up now", which only
reads the card). A backup is only ever written back to the card it came from. **Settings…** sets how many backups
to keep per card and frees space (old backups, downloaded maps).

## Where things are
| What | Where |
|---|---|
| Downloaded maps | `~/.cache/mazda-map/` |
| Backups | `~/mazda-backups/<card>/<map>_<date>/` |
| The card's profile, the update journal | `~/.local/share/mazda-map/` |
| Settings | `~/.config/mazda-map/config.json` |

## More
- [docs/how-it-works.md](docs/how-it-works.md): the steps, the safety order and the guarantees.
- [docs/cli.md](docs/cli.md): the command line (`gen7-map`), for scripts and for when the window can't help.
- [docs/troubleshooting.md](docs/troubleshooting.md): what the messages mean and what to do.
- [docs/tools.md](docs/tools.md): advanced tools (disk images, the card's CID, key extraction).
- [docs/development.md](docs/development.md): code layout, tests, the test card.
- [docs/protocol.md](docs/protocol.md): Mazda's protocol and the reverse-engineering notes, including how to
  extract the keys when Mazda releases a new app.
- [CHANGELOG.md](CHANGELOG.md): what changed in each version.

## Known limitations
- A card that lost its license file (`m7g.lcf`) cannot be repaired by the server here (the official app's
  "restore" is not implemented); restore it from one of this app's backups.
- Windows: experimental. No automatic card detection and no image mode; the update writes file by file
  (several hours).
- Only Mazda Connect 7G cards (the `7GEN` SD cards sold by Mazda dealers) are supported.
