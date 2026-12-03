"""IQ sources: the ADALM-PLUTO (via pyadi-iio / libiio) and a simulator.

Both expose the same small interface and return complex64 samples
normalised so a full-scale tone is 1.0 (0 dBFS).
"""
from __future__ import annotations

import logging
import re
import time

import numpy as np

log = logging.getLogger("sa.sdr")

PLUTO_FULL_SCALE = 2048.0  # AD9363 is 12-bit


def find_pluto_uri() -> str | None:
    """Locate a Pluto: USB first (fastest, no networking), then the
    default RNDIS address."""
    try:
        import iio
        found = [u for u, d in iio.scan_contexts().items() if "pluto" in d.lower()]
        # Prefer direct USB (libusb) over the RNDIS network link: faster, no DHCP.
        found.sort(key=lambda u: not u.startswith("usb:"))
        if found:
            return found[0]
    except Exception as e:  # depends on host libiio
        log.debug("iio scan failed: %s", e)
    try:
        import iio
        iio.Context("ip:192.168.2.1")
        return "ip:192.168.2.1"
    except Exception:
        return None


class PlutoSource:
    name = "pluto"

    def __init__(self, uri: str | None):
        import adi  # pyadi-iio

        uri = uri or find_pluto_uri()
        if not uri:
            raise RuntimeError("No ADALM-PLUTO found (checked USB and ip:192.168.2.1)")
        log.info("Connecting to Pluto at %s", uri)
        self.uri = uri
        self.dev = adi.Pluto(uri)
        self.dev.rx_enabled_channels = [0]
        try:  # receive only: park the transmitter at minimum output
            self.dev.tx_hardwaregain_chan0 = -89.75
        except Exception:
            pass
        self.freq_min, self.freq_max = self._lo_range()
        self.info = self._describe()
        self.lo = int(self.dev.rx_lo)

    def _lo_range(self) -> tuple[int, int]:
        # 325 MHz - 3.8 GHz stock AD9363; 70 MHz - 6 GHz after the AD9364 mod.
        try:
            ch = self.dev._ctrl.find_channel("altvoltage0", True)
            m = re.findall(r"\d+", ch.attrs["frequency_available"].value)
            return int(m[0]), int(m[-1])
        except Exception:
            return 325_000_000, 3_800_000_000

    def _describe(self) -> dict:
        info = {"uri": self.uri, "freq_min": self.freq_min, "freq_max": self.freq_max}
        try:
            for k in ("hw_model", "fw_version", "hw_serial", "ad9361-phy,model"):
                if k in self.dev.ctx.attrs:
                    info[k] = self.dev.ctx.attrs[k]
        except Exception:
            pass
        return info

    def configure(self, sample_rate: int, rf_bw: int, buffer_size: int):
        self.dev.rx_destroy_buffer()
        self.dev.sample_rate = int(sample_rate)
        self.dev.rx_rf_bandwidth = int(rf_bw)
        self.dev.rx_buffer_size = int(buffer_size)
        self.sample_rate = int(self.dev.sample_rate)

    def set_lo(self, hz: int):
        if int(hz) != self.lo:
            self.dev.rx_lo = int(hz)
            self.lo = int(hz)

    def set_gain(self, mode: str, gain_db: float):
        # mode: manual | slow_attack | fast_attack | hybrid
        self.dev.gain_control_mode_chan0 = mode
        if mode == "manual":
            self.dev.rx_hardwaregain_chan0 = float(gain_db)

    def get_gain(self) -> float | None:
        try:
            return float(self.dev.rx_hardwaregain_chan0)
        except Exception:
            return None

    def read(self, fresh: bool) -> np.ndarray:
        """fresh=True discards queued kernel buffers so the samples were
        captured after the last retune."""
        if fresh:
            self.dev.rx_destroy_buffer()
        return (self.dev.rx() / PLUTO_FULL_SCALE).astype(np.complex64)

    def close(self):
        try:
            self.dev.rx_destroy_buffer()
        except Exception:
            pass
        self.dev = None


class SimSource:
    """Synthetic RF environment for development without hardware."""

    name = "sim"
    # (frequency Hz, level dBFS at 40 dB gain, kind)
    SIGNALS = [
        (98_100_000, -30, "fm"), (99_500_000, -45, "fm"), (101_900_000, -38, "fm"),
        (433_920_000, -45, "ook"), (446_000_000, -55, "cw"),
        (915_000_000, -42, "wide"), (1_090_000_000, -60, "cw"),
        (2_412_000_000, -40, "wide"), (2_437_000_000, -48, "wide"),
    ]

    def __init__(self):
        self.lo = 100_000_000
        self.sample_rate = 2_400_000
        self.buffer_size = 4096
        self.gain = 40.0
        self.freq_min, self.freq_max = 70_000_000, 6_000_000_000
        self.info = {"uri": "simulator", "freq_min": self.freq_min, "freq_max": self.freq_max}
        self.rng = np.random.default_rng()
        self.t0 = 0

    def configure(self, sample_rate, rf_bw, buffer_size):
        self.sample_rate, self.buffer_size = int(sample_rate), int(buffer_size)

    def set_lo(self, hz):
        self.lo = int(hz)

    def set_gain(self, mode, gain_db):
        self.gain = 40.0 if mode != "manual" else float(gain_db)

    def get_gain(self):
        return self.gain

    def read(self, fresh: bool) -> np.ndarray:
        n, fs = self.buffer_size, self.sample_rate
        t = (self.t0 + np.arange(n)) / fs
        self.t0 += n
        noise = 10 ** (-95 / 20) * np.sqrt(fs / 1e6)  # ~ -95 dBFS/MHz
        x = (self.rng.standard_normal(n) + 1j * self.rng.standard_normal(n)) * noise / np.sqrt(2)
        g = (self.gain - 40) / 20
        for f, lvl, kind in self.SIGNALS:
            off = f - self.lo
            if abs(off) > fs * 0.6:
                continue
            a = 10 ** (lvl / 20 + g)
            if kind == "cw":
                bb = a
            elif kind == "ook":
                # key-fob style: 40 ms burst every 0.5 s, 2 kbit/s on-off keying
                ph = (time.time() + t - t[0]) % 0.5
                bits = (np.floor(ph * 2000).astype(np.int64) * 2654435761 >> 7) & 1
                bb = a * ((ph < 0.04) & (bits == 1))
            elif kind == "fm":
                bb = a * np.exp(-1j * 75e3 / 1e3 * np.cos(2 * np.pi * 1e3 * t + time.time()))
            else:  # ~16 MHz noise-like block (Wi-Fi-ish)
                bb = a * _shaped_noise(self.rng, n, fs, 16e6)
            x += bb * np.exp(2j * np.pi * off * t)
        time.sleep(n / fs + 0.002)
        return x.astype(np.complex64)

    def close(self):
        pass


def _shaped_noise(rng, n, fs, bw):
    spec = rng.standard_normal(n) + 1j * rng.standard_normal(n)
    f = np.fft.fftfreq(n, 1 / fs)
    spec[np.abs(f) > bw / 2] = 0
    y = np.fft.ifft(spec)
    return y / (np.sqrt(np.mean(np.abs(y) ** 2)) + 1e-12)
