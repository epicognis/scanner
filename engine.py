"""Spectrum analyzer engine.

Owns the SDR on a dedicated thread. Each sweep:
  * spans that fit in the Pluto's instantaneous bandwidth are one capture;
  * wider spans are stepped: the LO hops across the band and the usable
    centre of each capture is stitched together.
FFT bins are then reduced to the requested number of sweep points with the
selected detector and pushed to listeners.
"""
from __future__ import annotations

import json
import logging
import math
import queue
import struct
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable

import numpy as np
from scipy import signal

from sdr import PlutoSource, SimSource

log = logging.getLogger("sa.engine")

MIN_FS = 2_500_000            # stay above the AD9361 no-FIR minimum (2.083 MS/s)
MAX_FS = 30_720_000           # per-capture sample rate for wide/stepped spans
USABLE = 0.80                 # fraction of each capture kept (analog filter roll-off)
MIN_FFT, MAX_FFT = 64, 65536
MAX_SPAN = 6_000_000_000
CAPTURE_MAX_FS = 61_440_000   # one contiguous DMA buffer can run at the full AD9361 rate
CAPTURE_MAX_SAMPLES = 1 << 20

WINDOWS = {  # name -> (scipy window spec, ENBW in bins)
    "flattop": ("flattop", 3.77),
    "blackmanharris": ("blackmanharris", 2.00),
    "hann": ("hann", 1.50),
}
DETECTORS = ("peak", "average", "sample", "min")
GAIN_MODES = ("manual", "slow_attack", "fast_attack", "hybrid")

MSG_SWEEP = 1
RBW_STEPS = [1, 3, 10]  # 1-3-10 sequence, like a bench analyzer


@dataclass
class Settings:
    center: int = 100_000_000
    span: int = 20_000_000
    rbw: float = 0.0              # 0 = auto
    points: int = 1001
    detector: str = "peak"
    window: str = "blackmanharris"
    frames: int = 4               # FFT frames combined per capture (video averaging)
    gain_mode: str = "manual"
    gain: float = 40.0
    ref_level: float = 0.0        # display only (top of graticule)
    db_div: float = 10.0          # display only
    ref_offset: float = 0.0       # added to dBFS readings (calibration to dBm)
    sweep: str = "continuous"     # continuous | single


@dataclass
class Plan:
    fs: int
    nfft: int
    rbw: float
    hops: list
    keep_hz: float
    buffer: int


def clamp_freqs(d: dict, fmin: int, fmax: int) -> dict:
    """Keep center/span inside the device's tuning range."""
    d["span"] = int(min(max(1_000, float(d["span"])), fmax - fmin))
    half = d["span"] / 2
    d["center"] = int(min(max(float(d["center"]), fmin + half), fmax - half))
    return d


def _rbw_auto(span: float) -> float:
    target = span / 1000
    exp = 10 ** math.floor(math.log10(max(target, 1)))
    for m in RBW_STEPS + [30]:
        if m * exp >= target:
            return m * exp
    return 10 * exp


def make_plan(s: Settings) -> Plan:
    span = max(1_000, s.span)
    if span <= MAX_FS * USABLE:
        fs = int(min(MAX_FS, max(MIN_FS, math.ceil(span / USABLE / 1000) * 1000)))
        hops = [s.center]
        keep = span
    else:
        fs = MAX_FS
        keep = fs * USABLE
        n = math.ceil(span / keep)
        start = s.center - span / 2
        hops = [int(start + keep * (i + 0.5)) for i in range(n)]
    enbw = WINDOWS[s.window][1]
    want = s.rbw or _rbw_auto(span)
    nfft = 2 ** round(math.log2(fs * enbw / want))
    nfft = int(min(MAX_FFT, max(MIN_FFT, nfft)))
    frames = max(1, min(s.frames, (1 << 18) // nfft))
    skip = 1024  # discard the first samples after a retune
    return Plan(fs=fs, nfft=nfft, rbw=fs * enbw / nfft, hops=hops, keep_hz=keep,
                buffer=nfft * frames + skip)


class Engine:
    def __init__(self, state_path: Path, uri: str | None = None, simulate: bool = False):
        self.state_path = state_path
        self.uri = uri
        self.simulate = simulate
        self.s = self._load()
        self.cmds: queue.Queue = queue.Queue()
        self.listeners: list[Callable] = []
        self.src = None
        self.error: str | None = None
        self.running = False
        self.paused = False
        self.plan: Plan | None = None
        self.dirty = True
        self.seq = 0
        self.sweep_ms = 0.0
        self.thread: threading.Thread | None = None

    # ── persistence ──────────────────────────────────────────────────────
    def _load(self) -> Settings:
        try:
            d = json.loads(self.state_path.read_text())
            return Settings(**{k: v for k, v in d.items() if k in Settings.__dataclass_fields__})
        except FileNotFoundError:
            return Settings()
        except Exception as e:
            log.warning("Bad state file %s (%s); using defaults", self.state_path, e)
            return Settings()

    def save(self):
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(self.s), indent=2))
        tmp.replace(self.state_path)

    # ── lifecycle ────────────────────────────────────────────────────────
    def start(self):
        self.running = True
        self.thread = threading.Thread(target=self._run, name="sa", daemon=True)
        self.thread.start()

    def stop(self):
        self.running = False
        if self.thread:
            self.thread.join(timeout=5)
        if self.src:
            self.src.close()

    def _run(self):
        while self.running:
            if self.src is None:
                try:
                    self.src = SimSource() if self.simulate else PlutoSource(self.uri)
                    self.s = Settings(**clamp_freqs(asdict(self.s), self.src.freq_min, self.src.freq_max))
                    self.src.set_gain(self.s.gain_mode, self.s.gain)
                    self.dirty = True
                    self.error = None
                    log.info("SDR ready: %s", self.src.info)
                    self._emit(self.status())
                except Exception as e:
                    self.src = None
                    self.error = f"SDR unavailable: {e}"
                    log.error(self.error)
                    self._emit(self.status())
                    time.sleep(3)
                    continue
            self._drain_cmds()
            if self.paused:
                time.sleep(0.05)
                continue
            try:
                if self.dirty:
                    self._apply_plan()
                t0 = time.perf_counter()
                result = self._sweep()
                if result is None:
                    continue
                start, stop, trace = result
                self.sweep_ms = (time.perf_counter() - t0) * 1000
            except Exception as e:
                self.error = f"SDR error: {e}"
                log.exception("sweep failed")
                try:
                    self.src.close()
                except Exception:
                    pass
                self.src = None
                continue
            self.seq += 1
            hdr = struct.pack("<BddI", MSG_SWEEP, start, stop, self.seq)
            self._emit(hdr + trace.astype("<f4").tobytes())
            if self.seq % 4 == 0 or self.sweep_ms > 250:
                self._emit(self.status())
            if self.s.sweep == "single":
                self.paused = True
                self._emit(self.status())
            # Cap the update rate at ~25 sweeps/s.
            time.sleep(max(0.0, 0.04 - self.sweep_ms / 1000))

    def _emit(self, msg):
        for fn in list(self.listeners):
            try:
                fn(msg)
            except Exception:
                log.exception("listener failed")

    def _apply_plan(self):
        p = make_plan(self.s)
        self.src.configure(p.fs, int(min(56e6, p.fs * 0.9)), p.buffer)
        self.plan = p
        self.dirty = False
        self.window = signal.get_window(WINDOWS[self.s.window][0], p.nfft).astype(np.float32)
        self.win_norm = float(np.sum(self.window)) ** 2
        log.info("plan: fs=%.3f MS/s nfft=%d rbw=%.1f Hz hops=%d", p.fs / 1e6, p.nfft, p.rbw, len(p.hops))
        self._emit(self.status())

    # ── measurement ──────────────────────────────────────────────────────
    def _capture_psd(self, x: np.ndarray, detector: str) -> np.ndarray:
        p = self.plan
        x = x[-(len(x) // p.nfft) * p.nfft:]          # drop retune samples at the start
        frames = x.reshape(-1, p.nfft) * self.window
        pw = np.abs(np.fft.fft(frames, axis=1)) ** 2 / self.win_norm
        if detector == "peak":
            pw = pw.max(axis=0)
        elif detector == "min":
            pw = pw.min(axis=0)
        elif detector == "sample":
            pw = pw[0]
        else:
            pw = pw.mean(axis=0)
        return np.fft.fftshift(pw)

    def _sweep(self):
        p, s = self.plan, self.s
        start, stop = s.center - s.span / 2, s.center + s.span / 2
        bin_hz = p.fs / p.nfft
        offs = (np.arange(p.nfft) - p.nfft // 2) * bin_hz
        freqs, powers = [], []
        multi = len(p.hops) > 1
        for lo in p.hops:
            if multi and not self.cmds.empty():
                return None   # a setting change or capture is waiting: abandon this sweep
            lo = int(min(max(lo, self.src.freq_min), self.src.freq_max))
            self.src.set_lo(lo)
            x = self.src.read(fresh=multi or self._lo_changed)
            self._lo_changed = False
            pw = self._capture_psd(x, s.detector)
            keep = np.abs(offs) <= p.keep_hz / 2
            f = lo + offs[keep]
            m = (f >= start) & (f <= stop)
            freqs.append(f[m])
            powers.append(pw[keep][m])
        f = np.concatenate(freqs)
        pw = np.concatenate(powers)
        return start, stop, self._to_points(f, pw, start, stop)

    def _to_points(self, f, pw, start, stop):
        n = self.s.points
        idx = np.clip(((f - start) / (stop - start) * n).astype(np.int64), 0, n - 1)
        det = self.s.detector
        if det == "peak":
            out = np.full(n, -np.inf)
            np.maximum.at(out, idx, pw)
        elif det == "min":
            out = np.full(n, np.inf)
            np.minimum.at(out, idx, pw)
        elif det == "average":
            cnt = np.bincount(idx, minlength=n)
            out = np.bincount(idx, weights=pw, minlength=n) / np.maximum(cnt, 1)
            out[cnt == 0] = np.nan
        else:  # sample: first bin landing in each point
            out = np.full(n, np.nan)
            out[idx[::-1]] = pw[::-1]
        out = np.where(np.isfinite(out), out, np.nan)
        # Fewer bins than points (narrow span): interpolate the gaps.
        bad = np.isnan(out)
        if bad.any() and (~bad).any():
            x = np.arange(n)
            out[bad] = np.interp(x[bad], x[~bad], out[~bad])
        return 10 * np.log10(np.maximum(out, 1e-20))

    # ── time-domain capture ──────────────────────────────────────────────
    def capture(self, sample_rate: int, samples: int, center: int | None = None,
                bandwidth: int = 0, trigger: float | None = None,
                band: tuple[float, float] | None = None, filtered: bool = True,
                pretrigger: float = 0.1, timeout: float = 5.0) -> dict:
        """Grab a magnitude record (blocking; call from a worker thread). The
        sweep pauses for the capture and resumes afterwards.

        band:     (lo_hz, hi_hz) RF trigger band. The LO is placed so the band
                  sits clear of DC, the IQ is digitally filtered to the band,
                  and the trigger/plot use that band's envelope (unless
                  filtered=False, which plots the full-bandwidth magnitude).
        trigger:  level in dBFS. The record starts `pretrigger` (fraction of
                  the record) before the first rising crossing. None = free run.
        """
        if self.src is None:
            raise RuntimeError(self.error or "SDR not connected")
        fmin, fmax = self.src.freq_min, self.src.freq_max
        if not MIN_FS <= sample_rate <= CAPTURE_MAX_FS:
            raise ValueError(f"sample rate must be {MIN_FS/1e6:g}-{CAPTURE_MAX_FS/1e6:g} MS/s")
        if not 256 <= samples <= CAPTURE_MAX_SAMPLES:
            raise ValueError(f"samples must be 256-{CAPTURE_MAX_SAMPLES}")
        if band is not None:
            blo, bhi = sorted(float(b) for b in band)
            bbw, bc = bhi - blo, (blo + bhi) / 2
            if bbw <= 0:
                raise ValueError("trigger band is empty")
            if bbw > sample_rate * USABLE:
                raise ValueError(f"trigger band ({bbw/1e6:.3f} MHz) is wider than "
                                 f"{USABLE:.0%} of the sample rate; raise the sample rate")
            # Keep narrow bands off the DC/LO-leakage spike.
            center = int(bc - 0.2 * sample_rate) if bbw < 0.4 * sample_rate else int(bc)
            if center < fmin:      # near the bottom of the range: offset upward instead
                center = int(bc + 0.2 * sample_rate) if bbw < 0.4 * sample_rate else int(bc)
        if center is None or not fmin <= center <= fmax:
            raise ValueError(f"center must be {fmin/1e6:g}-{fmax/1e6:g} MHz")
        bw = int(bandwidth or min(56e6, sample_rate * 0.9))
        done = threading.Event()
        box: dict = {}

        def band_mag(x: np.ndarray, fs: int) -> np.ndarray:
            off = bc - center
            y = x * np.exp(-2j * np.pi * off / fs * np.arange(len(x)))
            ntaps = int(min(4095, max(63, 4 * fs / bbw))) | 1
            h = signal.firwin(ntaps, bbw / 2, fs=fs)
            return np.abs(signal.oaconvolve(y, h, mode="same")).astype(np.float32)

        def job():
            try:
                pre = int(samples * pretrigger) if trigger is not None else 0
                # With a trigger, read a longer buffer so a crossing late in
                # it still leaves a full record after it.
                nbuf = samples if trigger is None else min(CAPTURE_MAX_SAMPLES, samples * 2)
                self.src.configure(sample_rate, bw, nbuf)
                self.src.set_lo(center)
                fs = int(self.src.sample_rate)
                fresh, attempts = True, 0
                deadline = time.time() + timeout
                while True:
                    x = self.src.read(fresh=fresh)
                    fresh, attempts = False, attempts + 1
                    det = band_mag(x, fs) if band is not None else np.abs(x)
                    out = det if (band is not None and filtered) else np.abs(x)
                    if trigger is None:
                        box.update(mag=out[:samples], triggered=None)
                        break
                    above = det >= 10 ** (trigger / 20)
                    rising = np.flatnonzero(above[1:] & ~above[:-1]) + 1
                    rising = rising[(rising >= pre) & (rising - pre + samples <= len(x))]
                    if len(rising):
                        i0 = rising[0] - pre
                        box.update(mag=out[i0:i0 + samples], triggered=True, pre=pre)
                        break
                    if time.time() > deadline:
                        box.update(mag=out[:samples], triggered=False)
                        break
                box.update(fs=fs, attempts=attempts)
            except Exception as e:
                box["error"] = e
            finally:
                self.dirty = True          # restore the analyzer configuration
                self._lo_changed = True
                done.set()

        self.cmds.put(job)
        if not done.wait(timeout + 10):
            raise TimeoutError("capture timed out")
        if "error" in box:
            raise box["error"]
        return {"mag": box["mag"].astype(np.float32), "center": int(center),
                "sample_rate": box["fs"], "bandwidth": bw,
                "band": [blo, bhi] if band is not None else None,
                "filtered": bool(band is not None and filtered),
                "trigger": trigger, "triggered": box["triggered"],
                "pretrigger": box.get("pre", 0), "attempts": box["attempts"],
                "time": time.time()}

    # ── commands ─────────────────────────────────────────────────────────
    _lo_changed = True

    def _drain_cmds(self):
        while True:
            try:
                fn = self.cmds.get_nowait()
            except queue.Empty:
                return
            try:
                fn()
            except Exception as e:
                self.error = str(e)
                log.exception("command failed")

    def update(self, **kw) -> dict:
        """Validate and queue a settings change; returns the accepted values."""
        s = self.s
        fmin = self.src.freq_min if self.src else 70_000_000
        fmax = self.src.freq_max if self.src else 6_000_000_000
        new = asdict(s)
        for k, v in kw.items():
            if k not in new or v is None:
                continue
            new[k] = v
        if "start" in kw and "stop" in kw and kw["start"] is not None and kw["stop"] is not None:
            a, b = float(kw["start"]), float(kw["stop"])
            if b <= a:
                raise ValueError("stop must be above start")
            new["center"], new["span"] = (a + b) / 2, b - a
        new = clamp_freqs(new, fmin, fmax)
        new["points"] = int(min(max(101, int(new["points"])), 8001))
        new["frames"] = int(min(max(1, int(new["frames"])), 64))
        new["rbw"] = max(0.0, float(new["rbw"]))
        new["gain"] = float(min(max(-3, float(new["gain"])), 71))
        if new["detector"] not in DETECTORS:
            raise ValueError(f"detector must be one of {DETECTORS}")
        if new["window"] not in WINDOWS:
            raise ValueError(f"window must be one of {tuple(WINDOWS)}")
        if new["gain_mode"] not in GAIN_MODES:
            raise ValueError(f"gain_mode must be one of {GAIN_MODES}")
        if new["sweep"] not in ("continuous", "single"):
            raise ValueError("sweep must be continuous or single")

        def apply():
            old = asdict(self.s)
            self.s = Settings(**new)
            if (old["gain_mode"], old["gain"]) != (new["gain_mode"], new["gain"]) and self.src:
                self.src.set_gain(new["gain_mode"], new["gain"])
            if any(old[k] != new[k] for k in ("center", "span", "rbw", "points", "window", "frames")):
                self.dirty = True
                self._lo_changed = True
            if new["sweep"] == "continuous":
                self.paused = False
            self.save()
            self._emit(self.status())
        self._run_cmd(apply)
        return new

    def _run_cmd(self, fn, wait: float = 10.0):
        """Queue fn for the engine thread and wait until it has run, so API
        callers see their change applied. Runs inline if no SDR is attached."""
        if self.src is None or self.thread is None or not self.thread.is_alive():
            fn()
            return
        done = threading.Event()

        def wrapped():
            try:
                fn()
            finally:
                done.set()
        self.cmds.put(wrapped)
        done.wait(wait)

    def single(self):
        def f():
            self.s.sweep = "single"
            self.paused = False
            self.save()
        self._run_cmd(f)

    def run_stop(self, run: bool):
        def f():
            if run:
                self.s.sweep = "continuous"
            self.paused = not run
            self.save()
            self._emit(self.status())
        self._run_cmd(f)

    # ── status ───────────────────────────────────────────────────────────
    def status(self) -> dict:
        p = self.plan
        return {
            "type": "status",
            "connected": self.src is not None,
            "source": self.src.info if self.src else None,
            "error": self.error,
            "settings": asdict(self.s),
            "running": not self.paused,
            "plan": None if p is None else {
                "fs": p.fs, "nfft": p.nfft, "rbw": p.rbw, "hops": len(p.hops)},
            "sweep_ms": round(self.sweep_ms, 1),
            "hw_gain": self.src.get_gain() if self.src else None,
            "options": {"detectors": DETECTORS, "windows": list(WINDOWS), "gain_modes": GAIN_MODES},
        }
