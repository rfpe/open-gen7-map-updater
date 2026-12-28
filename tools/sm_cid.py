#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Advanced tool: read the card's CID from its Silicon Motion controller (probe, read, verify; root) (see docs/tools.md). Same as: python3 -m gen7map.sm_cid"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from gen7map.sm_cid import main  # noqa: E402

sys.exit(main())
