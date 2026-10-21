# SPDX-License-Identifier: LGPL-3.0-or-later
"""The workspace root does not install cprf-storage (it is not a dependency of the root project); put its sources on the path."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
