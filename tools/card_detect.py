#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Advanced tool: what the automatic card detection sees (read-only) (see docs/tools.md). Same as: python3 -m gen7map.card_detect"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from gen7map.card_detect import main  # noqa: E402

sys.exit(main())
