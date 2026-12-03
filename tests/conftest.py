import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# main.py builds its Engine at import time from these, so set them first.
# Hardware runs (PLUTO_HW=1) leave SA_SIM unset.
if os.environ.get("PLUTO_HW") != "1":
    os.environ.setdefault("SA_SIM", "1")
os.environ.setdefault("SA_DATA", tempfile.mkdtemp(prefix="pluto-sa-test-"))
