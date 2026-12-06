# SPDX-License-Identifier: GPL-3.0-only
"""Isolate the tests from the real dashboard data before any dashboard module is imported."""

import os
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DATA = Path(tempfile.mkdtemp(prefix="mesh-dashboard-tests-"))
os.environ["MESH_DASHBOARD_DATA"] = str(DATA)
os.environ["MESH_DASHBOARD_PORT"] = "18799"
os.environ.pop("MESH_DASHBOARD_TOKEN", None)
os.environ.pop("MESH_DASHBOARD_ALLOWED_HOSTS", None)
os.environ.pop("MESH_DASHBOARD_DISTRIBUTION", None)
