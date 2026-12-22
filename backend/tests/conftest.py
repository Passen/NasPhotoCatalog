"""Ensure pytest never creates config.json or library_data inside the repository tree."""
from __future__ import annotations

import atexit
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

_TEST_ROOT = Path(tempfile.mkdtemp(prefix="nas-catalog-pytest-"))
_CFG_PATH = _TEST_ROOT / "config.json"
_CFG_PATH.write_text(json.dumps({"library_dir": str(_TEST_ROOT / "library_data")}), encoding="utf-8")
os.environ["NAS_CATALOG_CONFIG"] = str(_CFG_PATH)
os.environ.pop("NAS_CATALOG_READER", None)
os.environ.pop("AUTOSELECTZP_READER", None)
os.environ.pop("NAS_CATALOG_READONLY", None)
os.environ.pop("NAS_CATALOG_DESKTOP", None)
os.environ.pop("NAS_CATALOG_DESKTOP_TOKEN", None)


@atexit.register
def _remove_test_library():
    # Windows will not remove SQLite files while the restored default connection is open.
    module = sys.modules.get("app.runtime")
    db = getattr(getattr(module, "runtime", None), "_db", None)
    if db is not None and db.library_dir.is_relative_to(_TEST_ROOT):
        db.close()
    shutil.rmtree(_TEST_ROOT, ignore_errors=True)
