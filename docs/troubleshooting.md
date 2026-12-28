# Troubleshooting

First, the window's **Settings > Copy diagnostics…** gathers what is needed to understand a problem (versions,
missing programs, the journal, the last log lines), with the card's identity, serial numbers and your home folder
masked. Paste it in a bug report.

`gen7-map status` shows where the last update stopped.

## "… needs programs that are not installed"
The message gives the exact `sudo apt install …` line. Without the image-mode programs (`losetup`, `mount`,
`fsck.vfat`, `pkexec`) the update can still run in files mode, which takes several hours; installing them is better.

## "Not enough disk space; nothing was changed."
The update needs room for a backup (about the size of the card's contents, ~20 GB), the working copy (the same,
plus 2 GB) and the parts still to download. Settings > "Delete old backups…" or "Delete downloaded maps…", then
"Continue the update".

## The window does not show the card
- Wait a few seconds after inserting it; the window scans every few seconds.
- The card must be mounted (the desktop usually does it). A card that is not mounted is shown as such.
- `python3 tools/card_detect.py` prints what the detection sees.

## "Identify the card"
Most USB readers do not expose the card's CID. The app reads it from the card's controller (asks for the password).
It is done once per card. If it fails, a built-in SD slot exposes the CID without this step.

## Mazda's server answers with errors
Right after a new map is released the servers are overloaded (HTTP 500, `result_code=2999`). The app waits and
retries; if it still fails, try again some hours later. Nothing on the card has changed at that point.

## "Mazda released a new version of its app"
Usually nothing to do. If checking or downloading starts failing (403 Forbidden, "the package password does not
work"), Mazda changed its keys: follow [protocol.md](protocol.md), section "Keys".

## The update stopped halfway
Open the window: it offers **"Continue the update"**. Done steps are not repeated (the download, the backup, the
license already issued). If the card was being written when it stopped, it is written again from the start.

## A step failed and the card was restored
The card is as it was before. The message says which step failed; the backup is kept. Fix the cause (space, reader,
cable) and update again.

## The registration with Mazda failed
The card is updated and works; only the registration is pending. Open the window again with the card and
"Continue the update": the done steps are skipped and the registration is redone.

## Restoring a backup
Backups… > pick one > Restore. The card is backed up as it is first. A backup is only written to the card it came
from; a backup of a test card is never written to a real one, nor the reverse.

## `sudo` asks for a password and nothing happens
`sudo` needs a terminal. From a script or an editor without one, use `pkexec`, which shows a password dialog.

## GNOME mounts the card read-write as soon as it is inserted
That is normal and harmless for the update. For sessions where the card must not be written at all:
`gsettings set org.gnome.desktop.media-handling automount false` before inserting it (and `true` afterwards); a
FAT32 card can be mounted read-only without root with `udisksctl mount -b /dev/sdX1 -o ro`.
