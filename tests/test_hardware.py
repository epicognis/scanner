"""Real ADALM-PLUTO checks. Run on the Pi with the Pluto attached:
    PLUTO_HW=1 .venv/bin/pytest -m hardware -v
"""
import os

import numpy as np
import pytest

pytestmark = [pytest.mark.hardware,
              pytest.mark.skipif(os.environ.get("PLUTO_HW") != "1", reason="set PLUTO_HW=1")]


@pytest.fixture(scope="module")
def pluto():
    from sdr import PlutoSource
    src = PlutoSource(os.environ.get("PLUTO_URI") or None)
    yield src
    src.close()


def test_found_and_ranges(pluto):
    assert pluto.uri
    assert pluto.freq_min <= 325e6 and pluto.freq_max >= 3.8e9


def test_configure_and_read(pluto):
    pluto.configure(10_000_000, 9_000_000, 65536)
    pluto.set_gain("manual", 30)
    pluto.set_lo(100_000_000)
    x = pluto.read(fresh=True)
    assert x.dtype == np.complex64 and len(x) == 65536
    p = np.mean(np.abs(x) ** 2)
    assert 0 < p < 1                               # some signal/noise, not clipped
    assert np.max(np.abs(x)) <= 1.01


def test_gain_reported(pluto):
    pluto.set_gain("manual", 25)
    assert pluto.get_gain() == pytest.approx(25, abs=1)


def test_retune_fresh_samples(pluto):
    pluto.configure(5_000_000, 4_000_000, 16384)
    for f in (100e6, 433.92e6, 915e6):
        pluto.set_lo(int(f))
        assert pluto.lo == int(f)
        assert len(pluto.read(fresh=True)) == 16384


def test_engine_sweeps_on_hardware(tmp_path):
    import time
    from engine import Engine
    e = Engine(tmp_path / "s.json", uri=os.environ.get("PLUTO_URI") or None)
    got = []
    e.listeners.append(lambda m: got.append(m) if isinstance(m, bytes) else None)
    e.start()
    try:
        e.update(center=100e6, span=20e6)
        deadline = time.time() + 20
        while len(got) < 5 and time.time() < deadline:
            time.sleep(0.1)
        assert len(got) >= 5, e.error
        d = np.frombuffer(got[-1][21:], "<f4")
        assert np.all(np.isfinite(d)) and d.max() < 5
        cap = e.capture(sample_rate=10_000_000, samples=65536, center=100_000_000)
        assert len(cap["mag"]) == 65536
    finally:
        e.stop()
