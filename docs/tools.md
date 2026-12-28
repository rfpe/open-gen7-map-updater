# Advanced tools

Small command-line tools for what the window and `gen7-map` do inside, one step at a time. They are for checks,
investigations and recovery by hand; the normal update never needs them. Each lives in `tools/` and `-h` explains it.

## `tools/disk_image.py`: the card as a disk image
```bash
python3 tools/disk_image.py info /dev/sdb                    # file system, clusters in use (read-only)
python3 tools/disk_image.py speed /dev/sdb                   # sequential read speed of the card and reader
sudo python3 tools/disk_image.py read /dev/sdb --to ~/mazda-backups/card.img     # image backup, verified
python3 tools/disk_image.py verify ~/mazda-backups/card.img  # recompute the hashes of an image
sudo python3 tools/disk_image.py update ~/mazda-backups/card.img --out ~/mazda-backups/new.img
sudo python3 tools/disk_image.py write ~/mazda-backups/new.img /dev/sdb --yes    # write, read back
```
An image is `<name>.img` (sparse, the size of the card, only the FAT32 clusters in use) plus `<name>.img.json`
(ranges in use, a hash per block, the source card's size, volume serial number and CID). `write` refuses another
card (size, volume serial number and, where readable, CID), non-removable disks and mounted devices.

## `tools/sm_cid.py`: the card's CID, from its controller
Mazda's app reads the CID with a vendor command of the card's Silicon Motion controller (`RdCIDinfo.dll`). This is
the same protocol, so it works on any reader. It needs root, and the card must not be mounted.
```bash
sudo python3 tools/sm_cid.py probe --dev /dev/sdb     # read-only: does the card answer? which variant?
sudo umount /dev/sdb1
sudo python3 tools/sm_cid.py read --dev /dev/sdb      # reads the CID (see below)
sudo python3 tools/sm_cid.py verify --dev /dev/sdb    # sector 0x55AA unchanged? (read-only)
```
`read` **writes** a command sector to the card, exactly as the official app does: only after the controller
answers with its signature, and only for the fully decoded variants (1, 2, 3 and 6; Mazda's 7GEN cards seen so far
are SM2707, variant 6). The sector it touches (LBA 0x55AA) is saved in `~/mazda-backups/sector55AA/` first and
checked afterwards. The window's "Identify the card" runs this once per card.
On Windows: `probe --drive D`, and `read --drive D --allow-dismount` (locks and dismounts D: for a moment).

## `tools/card_detect.py`: what the window sees
Prints every removable SD card it finds and how it classifies it (known, new, test card, not mounted, …). No root,
read-only.

## `tools/extract_keys_from_exe.py`: Mazda's keys from a new installer
When Mazda releases a new version of its app and the embedded keys stop working:
```bash
python3 tools/extract_keys_from_exe.py MapUpdateGlobalAdv.exe --check --write
```
It reads the .NET program directly (no ILSpy, .NET or Windows), checks the keys against the server and only then
rewrites `gen7map/mazda_keys.py`. Details, and what to do if it fails: [protocol.md](protocol.md), "Keys".

## `tools/sd_manifest.py`: an MD5 list of the card
```bash
python3 tools/sd_manifest.py /media/$USER/CARD ~/card-manifest.tsv
```
Read-only and resumable. Useful to compare a card with Mazda's file list or with another card.
