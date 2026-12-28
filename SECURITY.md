# Security

This app runs a few steps as root (through `pkexec`): reading and writing the card's device and mounting the
working image. It talks to Mazda's servers over HTTPS with the official app's public keys.

If you find a way to make it write to the wrong device, skip the backup, leak a card's identity or licenses, or run
something as root that it should not, please report it privately to the maintainer (a private security advisory
on the repository's hosting site) instead of a public issue.

Never include a card's CID, CidHash, licenses or backups in a report.
