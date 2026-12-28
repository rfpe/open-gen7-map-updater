#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Advanced tool: extract the keys from a new MapUpdateGlobalAdv.exe into gen7map/mazda_keys.py (see docs/tools.md). Same as: python3 -m gen7map.extract_keys"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from gen7map.extract_keys import main  # noqa: E402

sys.exit(main())
