"""Sweep planning: sample rate, FFT size, RBW and LO hops."""
import pytest

from engine import MAX_FS, MIN_FFT, MAX_FFT, MIN_FS, USABLE, Settings, _rbw_auto, make_plan


def plan(**kw):
    return make_plan(Settings(**kw))


def test_narrow_span_is_single_capture_at_min_rate():
    p = plan(center=100e6, span=200e3)
    assert p.hops == [100e6]
    assert p.fs == MIN_FS


def test_span_sets_sample_rate_with_margin():
    p = plan(center=100e6, span=10e6)
    assert len(p.hops) == 1
    assert p.fs * USABLE >= 10e6
    assert p.fs <= MAX_FS


def test_wide_span_steps_lo_and_covers_band():
    s = Settings(center=2.45e9, span=100e6)
    p = make_plan(s)
    assert p.fs == MAX_FS
    assert len(p.hops) == 5                       # ceil(100 / 24.576)
    start, stop = s.center - s.span / 2, s.center + s.span / 2
    assert p.hops[0] - p.keep_hz / 2 <= start
    assert p.hops[-1] + p.keep_hz / 2 >= stop
    gaps = [b - a for a, b in zip(p.hops, p.hops[1:])]
    assert all(g <= p.keep_hz + 1 for g in gaps)  # adjacent windows touch


@pytest.mark.parametrize("rbw", [1e3, 10e3, 100e3])
def test_manual_rbw_is_within_factor_of_two(rbw):
    p = plan(center=100e6, span=20e6, rbw=rbw)
    assert rbw / 2 <= p.rbw <= rbw * 2 or p.nfft in (MIN_FFT, MAX_FFT)


def test_fft_size_is_clamped_power_of_two():
    for kw in ({"rbw": 1.0}, {"rbw": 50e6}, {}):
        p = plan(center=100e6, span=20e6, **kw)
        assert MIN_FFT <= p.nfft <= MAX_FFT
        assert p.nfft & (p.nfft - 1) == 0
        assert p.buffer >= p.nfft


def test_auto_rbw_follows_1_3_10_sequence():
    assert _rbw_auto(20e6) in (10e3, 30e3, 100e3)
    assert _rbw_auto(1e6) <= 3e3
    assert _rbw_auto(6e9) >= 1e6
