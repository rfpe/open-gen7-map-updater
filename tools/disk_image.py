#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Advanced tool: the card as a disk image: info, speed, read, update, write, verify (see docs/tools.md). Same as: python3 -m gen7map.disk_image"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from gen7map.disk_image import main  # noqa: E402

sys.exit(main())
