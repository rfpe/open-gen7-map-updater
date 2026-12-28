# Contributing

Thank you for helping. A few rules keep the app safe for everyone's card:

- **Never test writes on a real Mazda card.** Use a test card ([docs/development.md](docs/development.md)).
- **Standard library only.** No new dependencies; the `7z` program is the one external tool, plus the Ubuntu
  packages named in the README.
- **Every change gets tests**, offline, with synthetic data only (no real CID, CidHash, license or serial number).
  `python3 run_tests.py` must pass.
- A full, verified backup comes before anything that changes the card. Do not add a path that skips it.
- Code, messages and docs are in English. Keep the window plain: one main button, words a driver understands.
- Python 3.10 is the minimum (`tests/test_packaging.py` checks it).

Bug reports: please include the output of Settings > "Copy diagnostics…" (identifiers are masked; check it before
posting). Never post your card's CID, licenses (`m7g.lcf`, `m7g.vlf`) or backups.
