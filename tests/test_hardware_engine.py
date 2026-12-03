"""Engine end to end on a real ADALM-PLUTO (separate module so the
PlutoSource fixture in test_hardware.py has released the USB interface).
    PLUTO_HW=1 .venv/bin/pytest -m hardware -v
"""
import os
import time

import numpy as np
import pytest

pytestmark = [pytest.mark.hardware,
              pytest.mark.skipif(os.environ.get("PLUTO_HW") != "1", reason="set PLUTO_HW=1")]


def test_engine_sweeps_on_hardware(tmp_path):
    from engine import Engine
    e = Engine(tmp_path / "s.json", uri=os.environ.get("PLUTO_URI") or None)
    got = []
    e.listeners.append(lambda m: got.append(m) if isinstance(m, bytes) else None)
    e.start()
    try:
        e.update(center=433.92e6, span=20e6)
        got.clear()
        deadline = time.time() + 20
        while len(got) < 5 and time.time() < deadline:
            time.sleep(0.1)
        assert len(got) >= 5, e.error
        d = np.frombuffer(got[-1][21:], "<f4")
        assert np.all(np.isfinite(d)) and d.max() < 5
        assert e.src.freq_min <= e.s.center <= e.src.freq_max
        cap = e.capture(sample_rate=10_000_000, samples=65536, center=433_920_000)
        assert len(cap["mag"]) == 65536 and cap["triggered"] is None
        # RF-band trigger path runs on hardware (may time out if the band is quiet)
        cap = e.capture(sample_rate=5_000_000, samples=16384, band=(433.90e6, 433.94e6),
                        trigger=-30, timeout=1.0)
        assert cap["triggered"] in (True, False) and cap["filtered"]
        # The sweep resumes after captures
        n = len(got)
        deadline = time.time() + 10
        while len(got) < n + 3 and time.time() < deadline:
            time.sleep(0.1)
        assert len(got) >= n + 3
    finally:
        e.stop()
