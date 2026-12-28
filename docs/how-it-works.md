# How it works

## What is on the card
A Mazda Connect 7G map card (`7GEN`, FAT32, 32 GB) holds about 100,000 files:

- `MAP/`: the map itself and the licenses. `m7g.lcf` identifies the card to Mazda's server; `m7g.vlf` is the
  license for the installed map version, issued by the server for this card; `m7g.par` comes from the server too.
- `squashfs/` and `telenav_resources/`: the navigation engine. The update leaves them as they are.

The licenses are tied to the card's **CID**, a serial number in the card's controller. The server knows the card
by its CidHash (an MD5 of the CID). Licenses only work on the card they were issued for, and so do backups.

## The steps of an update
1. **Prepare.** Reads the card (map version, licenses), asks Mazda's server what is available for it and checks
   the disk space. Nothing is changed yet.
2. **Download ‖ backup**, at the same time:
   - the map package (about 16 GB, ~155 parts of 100 MB), each part checked against the MD5 Mazda publishes, with
     a quick check of the package password;
   - a full backup of the card: an image of the clusters in use, with a hash per block, read back and verified.
3. **Update** a copy of the backup image, mounted on the computer: delete the old map (keeping `m7g.lcf` and
   `m7g.par`), extract the new one, check the MD5 of every one of the ~100,000 files against Mazda's list, ask the
   server for the new license (`m7g.vlf`), `fsck`.
4. **Write** the new image to the card (only the blocks in use, sequentially), then **read it all back** and
   compare.
5. **Register** the update with Mazda's server, and in the card's profile.

A journal (`~/.local/share/mazda-map/journal/`) records every step. If the run stops (power cut, card removed,
window closed), the next run continues from the last finished step. If the write fails, the card is written back
from the backup.

## The guarantees
1. **The card is in one of two states:** as it was (identical to the backup) or the new, verified one.
2. **Nothing touches the card before everything is ready and verified:** download, license, backup, new image.
3. **Every operation that writes to the card has a verified backup first.**
4. **Only the right card is written.** Its exact size and FAT32 volume serial number must match the image's, and
   where the system exposes the CID (a built-in SD slot), the CID too. The window also matches the card's
   licenses. The write refuses system disks, mounted devices and other sizes.
5. **The license is confirmed with the server only after** the card has been written and verified.
6. **Everything can be resumed.**

## Image mode and files mode
SD cards write large sequential blocks fast and thousands of small files very slowly. So on Linux the update is
done on a copy of the card on the computer's disk (**image mode**), and the card gets one sequential write.

**Files mode** (Windows, or when the image-mode programs are missing) does what the official app does: deletes
and extracts straight on the card. Same result, several hours instead of about one.

| | Image mode | Files mode |
|---|---|---|
| Backup | image of the card's clusters in use | file-by-file copy with an MD5 manifest |
| Update | on a mounted copy, on the computer's disk | straight on the card |
| Write | sequential, read back | ~100,000 small writes |
| Time | ~45 min to ~1 h 10 min | several hours |
| Needs | root for the device steps (`pkexec`), `losetup`, `mount`, `fsck.vfat` | only 7-Zip |

## The card's identity (CID)
A built-in SD slot (`/dev/mmcblk0`) exposes the CID to the system. Most USB readers do not. For those, "Identify
the card" reads it the way Mazda's own app does, with a Silicon Motion vendor command answered by the card's
controller (see [tools.md](tools.md), `sm_cid`). It is read once and saved in the card's profile; after that the
card is recognised by its licenses.

## What the app remembers
Each card it has read has a **profile** in `~/.local/share/mazda-map/cards/`: CID, installed map, licenses, the
last check. With it the app can check for and download a new map without the card. If the card is changed
elsewhere (by the official app, at a dealer), the next read notices and updates the profile.

## Mazda's servers
The same calls as the official app, with its keys, which are the same for everyone and are embedded in
`gen7map/mazda_keys.py`. When Mazda releases a new version of its app, the window says so; if the keys change, they
can be extracted from the new installer ([protocol.md](protocol.md), "Keys"). Right after a map release the
servers are often overloaded; the app waits and retries.
