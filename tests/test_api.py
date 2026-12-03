"""End-to-end against the simulator: REST, WebSocket sweeps, captures."""
import json
import struct
import time

import numpy as np
import pytest
from fastapi.testclient import TestClient

import main


@pytest.fixture(scope="module")
def client():
    with TestClient(main.app) as c:
        deadline = time.time() + 10
        while not c.get("/api/status").json()["connected"]:
            assert time.time() < deadline, "simulator never connected"
            time.sleep(0.1)
        yield c


def settings(client, **kw):
    r = client.post("/api/settings", json=kw)
    assert r.status_code == 200, r.text
    return r.json()


def next_sweeps(client, n=2, after_change=True):
    """Receive n sweeps. When after_change, skip sweeps begun before the
    last settings change took effect (ws frames carry start/stop)."""
    st = client.get("/api/status").json()["settings"]
    want = (st["center"] - st["span"] / 2, st["center"] + st["span"] / 2)
    out = []
    with client.websocket_connect("/ws") as ws:
        deadline = time.time() + 30
        while len(out) < n:
            assert time.time() < deadline, "no sweeps received"
            m = ws.receive()
            if m.get("bytes"):
                b = m["bytes"]
                kind, a, z, seq = struct.unpack("<BddI", b[:21])
                assert kind == 1
                if after_change and (abs(a - want[0]) > 1 or abs(z - want[1]) > 1):
                    continue
                out.append((a, z, seq, np.frombuffer(b[21:], "<f4")))
    return out


def peak_freq(a, z, d):
    return a + (np.argmax(d) + 0.5) / len(d) * (z - a)


def test_index_page(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "Pluto Spectrum Analyzer" in r.text and "td-plot" in r.text


def test_status_shape(client):
    st = client.get("/api/status").json()
    assert st["connected"] and st["source"]["uri"] == "simulator"
    assert set(st["options"]["detectors"]) == {"peak", "average", "sample", "min"}
    assert st["plan"]["nfft"] > 0


def test_fm_station_found_at_right_frequency(client):
    settings(client, start=97e6, stop=99.2e6, rbw=0, detector="peak", points=1001)
    a, z, _, d = next_sweeps(client)[-1]
    assert (a, z) == (97e6, 99.2e6)
    assert len(d) == 1001 and np.all(np.isfinite(d))
    assert abs(peak_freq(a, z, d) - 98.1e6) < 150e3          # WFM, +-75 kHz deviation
    assert d.max() - np.median(d) > 40                        # well above the noise floor


def test_cw_level_calibrated(client):
    # Simulated 1090 MHz CW at -60 dBFS (gain 40); flat-top for amplitude accuracy.
    settings(client, center=1090e6, span=1e6, window="flattop", detector="peak", gain_mode="manual", gain=40)
    a, z, _, d = next_sweeps(client)[-1]
    assert abs(peak_freq(a, z, d) - 1090e6) < 5e3
    assert d.max() == pytest.approx(-60, abs=1.0)


def test_gain_changes_level(client):
    settings(client, center=1090e6, span=1e6, window="flattop", gain_mode="manual", gain=40)
    hi = next_sweeps(client)[-1][3].max()
    settings(client, gain=20)
    lo = next_sweeps(client, after_change=False)[-1][3].max()
    # first sweeps after a gain change may predate it: take a few
    lo = min(lo, *[s[3].max() for s in next_sweeps(client, 3, after_change=False)])
    assert hi - lo == pytest.approx(20, abs=1.5)
    settings(client, gain=40)


def test_stepped_sweep_stitches_wide_span(client):
    settings(client, start=2.39e9, stop=2.46e9, window="blackmanharris", detector="peak")
    st = client.get("/api/status").json()
    assert st["plan"]["hops"] >= 3
    a, z, _, d = next_sweeps(client)[-1]
    assert np.all(np.isfinite(d))
    f = a + (np.arange(len(d)) + 0.5) / len(d) * (z - a)
    floor = np.median(d[f < 2.40e9])
    # Wi-Fi-like blocks centred 2412 / 2437 MHz, 16 MHz wide: both visible
    for fc in (2412e6, 2437e6):
        assert d[np.abs(f - fc) < 6e6].mean() > floor + 15


def test_settings_validation(client):
    bad = [{"detector": "nope"}, {"window": "boxcar"}, {"gain_mode": "auto"},
           {"sweep": "sometimes"}, {"start": 5e8, "stop": 4e8}]
    for b in bad:
        assert client.post("/api/settings", json=b).status_code == 400, b


def test_settings_are_clamped(client):
    r = settings(client, center=10e6, span=1e3, points=5)
    assert r["center"] >= 70e6 and r["span"] >= 1e3 and r["points"] >= 101
    r = settings(client, center=100e6, span=20e6, points=1001)
    assert r["center"] == 100e6


def test_settings_persist(client):
    settings(client, ref_level=-15, db_div=5, ref_offset=3.5)
    saved = json.loads((main.DATA / "state.json").read_text())
    assert saved["ref_level"] == -15 and saved["db_div"] == 5 and saved["ref_offset"] == 3.5
    settings(client, ref_level=0, db_div=10, ref_offset=0)


def test_single_and_hold(client):
    settings(client, center=100e6, span=20e6)
    assert client.post("/api/sweep/single").status_code == 200
    deadline = time.time() + 5
    while client.get("/api/status").json()["running"]:
        assert time.time() < deadline, "single sweep never stopped"
        time.sleep(0.05)
    assert client.post("/api/sweep/run").status_code == 200
    time.sleep(0.3)
    assert client.get("/api/status").json()["running"]
    assert client.post("/api/sweep/bogus").status_code == 404


# ── time-domain capture ────────────────────────────────────────────────────
def capture(client, **body):
    r = client.post("/api/capture", json=body)
    assert r.status_code == 200, r.text
    meta = json.loads(r.headers["X-Capture"])
    mag = np.frombuffer(r.content, "<f4")
    assert len(mag) == meta["samples"] == body.get("samples", 65536)
    return meta, mag


def db(x):
    return 20 * np.log10(np.maximum(x, 1e-10))


def test_capture_free_run(client):
    meta, mag = capture(client, center=1090e6, sample_rate=5e6, samples=16384)
    assert meta["triggered"] is None and meta["pretrigger"] == 0
    assert meta["sample_rate"] == 5_000_000
    assert np.median(db(mag)) == pytest.approx(-60, abs=2)     # CW at -60 dBFS


def test_capture_wideband_level_trigger(client):
    meta, mag = capture(client, center=433.92e6, sample_rate=5e6, samples=131072,
                        trigger=-60, pretrigger=0.1)
    assert meta["triggered"] is True
    pre = meta["pretrigger"]
    assert pre == 13107
    assert db(mag[pre:pre + 500]).max() > -60
    assert np.median(db(mag[:pre - 50])) < -70


def test_capture_rf_band_trigger(client):
    # OOK bursts at 433.92 MHz; trigger only on that 40 kHz band.
    meta, mag = capture(client, band=[433.90e6, 433.94e6], trigger=-55, sample_rate=5e6,
                        samples=131072, pretrigger=0.2)
    assert meta["triggered"] is True and meta["filtered"] is True
    assert meta["band"] == [433.90e6, 433.94e6]
    # LO placed off the band so the band avoids DC
    assert abs(meta["center"] - 433.92e6) >= 0.15 * meta["sample_rate"]
    pre = meta["pretrigger"]
    # Rising edge exactly at the trigger point
    assert db(mag[pre - 1]) < -55 <= db(mag[pre])
    assert db(mag[pre:pre + 2000]).max() > -50          # burst at about -45 dBFS
    # Band filtering removes out-of-band noise: floor far below the trigger level
    # (pre-trigger can include earlier OOK bits of the same burst, so use a low percentile)
    assert np.percentile(db(mag[:pre]), 10) < -90


def test_capture_rf_band_unfiltered_plot(client):
    meta, _ = capture(client, band=[433.90e6, 433.94e6], trigger=-55, sample_rate=5e6,
                      samples=16384, filtered=False)
    assert meta["triggered"] is True and meta["filtered"] is False


def test_capture_rf_band_times_out_when_quiet(client):
    t = time.time()
    meta, _ = capture(client, band=[446.5e6, 446.6e6], trigger=-60, sample_rate=5e6, samples=16384)
    assert meta["triggered"] is False
    assert 4 < time.time() - t < 15


def test_capture_validation(client):
    cases = [
        ({"band": [430e6, 440e6], "trigger": -50, "sample_rate": 5e6}, "wider"),
        ({"center": 1e6, "sample_rate": 5e6}, "center"),
        ({"center": 100e6, "sample_rate": 1e6}, "sample rate"),
        ({"center": 100e6, "sample_rate": 5e6, "samples": 10}, "samples"),
        ({"band": [433.94e6, 433.94e6], "trigger": -50}, "empty"),
    ]
    for body, word in cases:
        r = client.post("/api/capture", json=body)
        assert r.status_code == 400, body
        assert word in r.json()["detail"], r.json()


def test_capture_csv(client):
    meta, mag = capture(client, center=1090e6, sample_rate=5e6, samples=4096)
    r = client.get("/api/capture/last.csv")
    assert r.status_code == 200
    lines = r.text.strip().splitlines()
    assert lines[0].startswith("# center_hz=1090000000")
    assert lines[1] == "time_s,magnitude,magnitude_dbfs"
    assert len(lines) == 2 + 4096
    t, m, d = map(float, lines[2 + 100].split(","))
    assert t == pytest.approx(100 / 5e6) and m == pytest.approx(float(mag[100]), rel=1e-4)


def test_sweep_resumes_after_capture(client):
    settings(client, center=100e6, span=20e6, sweep="continuous")
    capture(client, center=1090e6, sample_rate=10e6, samples=4096)
    a, z, _, d = next_sweeps(client)[-1]
    assert (a, z) == (90e6, 110e6) and np.all(np.isfinite(d))


def test_commands_interrupt_long_stepped_sweep(client):
    # 300 MHz span = 13 LO steps; with the simulator's pacing a sweep takes a
    # while, but a settings change must not wait for it to finish.
    settings(client, start=2.2e9, stop=2.5e9, rbw=0)
    time.sleep(0.2)                      # let a sweep get under way
    t = time.time()
    settings(client, center=100e6, span=2e6)
    assert time.time() - t < 1.0
    a, z, _, _ = next_sweeps(client)[-1]
    assert (a, z) == (99e6, 101e6)
