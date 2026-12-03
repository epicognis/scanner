"""Spectrum math: level calibration, frequency accuracy, detectors."""
import numpy as np
import pytest

from engine import Engine, make_plan, Settings


@pytest.fixture
def eng(tmp_path):
    e = Engine(tmp_path / "state.json", simulate=True)
    return e


def setup_plan(e, **kw):
    from scipy import signal
    from engine import WINDOWS
    e.s = Settings(**kw)
    e.plan = make_plan(e.s)
    e.window = signal.get_window(WINDOWS[e.s.window][0], e.plan.nfft).astype(np.float32)
    e.win_norm = float(np.sum(e.window)) ** 2
    return e.plan


def tone(p, f_off, amp=1.0, noise=0.0, seed=0):
    n = p.buffer
    t = np.arange(n) / p.fs
    x = amp * np.exp(2j * np.pi * f_off * t)
    if noise:
        r = np.random.default_rng(seed)
        x = x + noise * (r.standard_normal(n) + 1j * r.standard_normal(n)) / np.sqrt(2)
    return x.astype(np.complex64)


def test_full_scale_tone_reads_0_dbfs_with_flattop(eng):
    p = setup_plan(eng, center=100e6, span=2e6, window="flattop")
    for off in (123_456.0, -333_333.0):
        pw = eng._capture_psd(tone(p, off), "peak")
        assert 10 * np.log10(pw.max()) == pytest.approx(0.0, abs=0.1)


def test_tone_level_tracks_amplitude(eng):
    p = setup_plan(eng, center=100e6, span=2e6, window="flattop")
    for db in (-20, -40, -60):
        pw = eng._capture_psd(tone(p, 200e3, 10 ** (db / 20)), "average")
        assert 10 * np.log10(pw.max()) == pytest.approx(db, abs=0.2)


def test_tone_lands_on_correct_frequency_after_point_reduction(eng):
    p = setup_plan(eng, center=100e6, span=2e6, points=1001)
    off = 437_500.0
    pw = eng._capture_psd(tone(p, off), "peak")
    f = 100e6 + (np.arange(p.nfft) - p.nfft // 2) * p.fs / p.nfft
    start, stop = 99e6, 101e6
    m = (f >= start) & (f <= stop)
    trace = eng._to_points(f[m], pw[m], start, stop)
    f_pk = start + (np.argmax(trace) + 0.5) / len(trace) * (stop - start)
    assert abs(f_pk - (100e6 + off)) <= max(p.rbw, (stop - start) / len(trace))


def test_detectors_order_peak_ge_average_ge_min(eng):
    p = setup_plan(eng, center=100e6, span=2e6, frames=8)
    x = tone(p, 0, 0.0, noise=1e-3)
    peak = eng._capture_psd(x, "peak")
    avg = eng._capture_psd(x, "average")
    mn = eng._capture_psd(x, "min")
    assert np.all(peak >= avg - 1e-12) and np.all(avg >= mn - 1e-12)
    assert np.median(10 * np.log10(peak / mn)) > 3      # noise spreads the detectors


def test_to_points_fills_gaps_when_fewer_bins_than_points(eng):
    setup_plan(eng, points=1001)
    f = np.linspace(0, 1e6, 50)
    pw = np.full(50, 1e-6)
    for det in ("peak", "average", "sample", "min"):
        eng.s.detector = det
        out = eng._to_points(f, pw, 0, 1e6)
        assert len(out) == 1001
        assert np.all(np.isfinite(out))
        assert np.allclose(out, -60, atol=1e-3)


def test_noise_floor_is_independent_of_detector_scaling(eng):
    """Average detector on white noise: per-bin power = total/nfft."""
    p = setup_plan(eng, center=100e6, span=2e6, window="hann", frames=16)
    x = tone(p, 0, 0.0, noise=1.0, seed=3)
    pw = eng._capture_psd(x, "average")
    from engine import WINDOWS
    enbw = WINDOWS["hann"][1]
    expected = 10 * np.log10(enbw / p.nfft)
    assert 10 * np.log10(np.median(pw)) == pytest.approx(expected, abs=1.5)
