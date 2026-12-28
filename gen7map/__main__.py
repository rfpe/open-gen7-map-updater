# SPDX-License-Identifier: GPL-3.0-or-later
"""python3 -m gen7map ...: the command line (gen7-map)."""
import sys

from .cli import main

sys.exit(main())
