# Changelog

Semantic versioning.

## 2.0.0
First public release.
- One-button update on Linux: download and backup at the same time, update on a copy of the card, verify, write with
  read-back, register.
- Journal, resume and automatic recovery; only the right card is written.
- Any SD reader: the card's CID is read from its controller when the reader does not expose it.
- Card profiles: check for a new map and download it without the card.
- Image backups on request, restore from the window, and a limit of backups kept per card.
- Disk space and missing programs are checked before anything starts.
- Settings, "Copy diagnostics" with identifiers masked, and a developer mode.
- The `gen7-map` command line does everything the window does.
- Windows: experimental, in files mode.
