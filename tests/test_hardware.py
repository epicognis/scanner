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


def in_range(pluto, hz):
    return int(min(max(hz, pluto.freq_min + 10e6), pluto.freq_max - 10e6))


def test_configure_and_read(pluto):
    pluto.configure(10_000_000, 9_000_000, 65536)
    pluto.set_gain("manual", 30)
    pluto.set_lo(in_range(pluto, 433.92e6))
    x = pluto.read(fresh=True)
    assert x.dtype == np.complex64 and len(x) == 65536
    p = np.mean(np.abs(x) ** 2)
    assert 0 < p < 1                               # some signal/noise, not clipped
    assert np.max(np.abs(x)) <= 1.01


def test_gain_reported(pluto):
    pluto.set_gain("manual", 25)
    assert pluto.get_gain() == pytest.approx(25, abs=1)


def test_out_of_range_lo_rejected(pluto):
    if pluto.freq_min <= 70e6:
        pytest.skip("AD9364-modded Pluto: 70 MHz is in range")
    with pytest.raises(OSError):
        pluto.set_lo(70_000_000)
    pluto.lo = None   # force the next set_lo to write


def test_retune_fresh_samples(pluto):
    pluto.configure(5_000_000, 4_000_000, 16384)
    for f in (pluto.freq_min + 10e6, 433.92e6, 915e6, pluto.freq_max - 10e6):
        f = in_range(pluto, f)
        pluto.set_lo(f)
        assert pluto.lo == f
        assert len(pluto.read(fresh=True)) == 16384
