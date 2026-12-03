# Pluto Spectrum Analyzer

Web-based spectrum analyzer and RF-triggered time-domain capture for an
**ADALM-PLUTO** SDR, served from a **Raspberry Pi** on port **8800**.
It follows the same FastAPI + single-page-UI pattern as `media_server`.

```
http://192.168.1.172:8800/
```

## Features

**Spectrum view**
- Center / span / start / stop entry with units (`433.92M`, `2.4G`, `500k`), CF step, zoom, full span, band presets
- RBW (auto or 10 Hz – 1 MHz), FFT window (flat-top / Blackman-Harris / Hann), detector (peak / average / sample / min), sweep points, video averaging
- Reference level, dB/div, reference offset (calibrate dBFS → dBm), RF gain (manual or AGC)
- Continuous / single / hold sweep
- 3 traces: clear-write, max hold, min hold, average, view, blank
- 4 markers: peak search, next peak, next left/right, delta, peak track, marker → center
- Waterfall
- Spans wider than ~24 MHz are measured by stepping the LO and stitching captures. The range is whatever the Pluto reports: 325 MHz – 3.8 GHz stock (the unit on .172), 70 MHz – 6 GHz with the AD9364 mod. On the Pi 3: 13 ms per sweep up to 24 MHz span, ~0.3 s for 100 MHz, ~7 s for the full range

**Time-domain view** (magnitude only)
- Captures up to 1 M samples at 2.5 – 61.44 MS/s, plotted as |x| in dBFS or linear
- Triggers: free run, wideband level, or **RF band**: draw a zone (frequency range + threshold) on the spectrum and capture when power *in that band* crosses the threshold. The capture is tuned to keep the band away from DC, and the IQ is digitally filtered to the band before the trigger test
- Pre-trigger, zoom/pan, peak/mean/RMS/crest stats, CSV download

## Files

| File | Purpose |
|---|---|
| `main.py` | FastAPI app: page, REST API, WebSocket sweep stream |
| `engine.py` | Analyzer engine thread: sweep planning, FFT, detectors, stepped sweeps, triggered capture |
| `sdr.py` | `PlutoSource` (pyadi-iio) and `SimSource` (simulated signals for development) |
| `templates/index.html` | The whole UI (vanilla JS, canvas, no build step) |
| `tests/` | pytest suite (simulator; `-m hardware` for the real Pluto) |
| `run.sh` | Launch the server on port 8800 (`--sim` for no hardware) |
| `setup.sh` | One-time Pi setup: apt packages, venv, udev rule, systemd service |
| `deploy.sh` | Copy the project to the Pi over SSH and run `setup.sh` |
| `deploy/99-pluto-sa.rules` | udev: USB permissions + start the service when the Pluto is plugged in |
| `deploy/pluto-sa.service` | systemd unit, bound to the Pluto device |

## Install on the Raspberry Pi

From this machine (needs SSH access to the Pi):
```bash
./deploy.sh                      # defaults to pi@192.168.1.172, installs to ~/pluto-sa
PI=user@host ./deploy.sh         # another Pi or user
```
Or by hand on the Pi:
```bash
cd ~/pluto-sa && ./setup.sh
```

### Auto-start
`setup.sh` installs a udev rule matching the Pluto's USB ID (`0456:b673`).
When the Pluto is plugged in, or is already attached at boot, udev creates
`/dev/pluto` and starts `pluto-sa.service`. The service has
`BindsTo=dev-pluto.device`, so unplugging the Pluto stops it.

```bash
systemctl status pluto-sa         # state
journalctl -u pluto-sa -f         # logs
```

## Run manually
```bash
./run.sh            # with the Pluto
./run.sh --sim      # simulator, no hardware (also works on a dev PC)
PORT=9000 ./run.sh
PLUTO_URI=ip:192.168.2.1 ./run.sh
```

## Tests
```bash
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest -v                        # unit + end-to-end against the simulator
PLUTO_HW=1 .venv/bin/pytest -m hardware -v # on the Pi, with the Pluto attached
```
- `tests/test_plan.py`: sweep planning (sample rate, FFT size/RBW, LO step coverage)
- `tests/test_dsp.py`: level calibration (full-scale tone = 0 dBFS), noise floor, frequency accuracy, detectors
- `tests/test_api.py`: REST + WebSocket end to end, stepped sweeps, gain, single/hold, persistence, free/level/RF-band triggered captures, CSV, validation
- `tests/test_hardware.py`: real Pluto: discovery, LO range, gain, retune, engine sweep and capture

## API
| Method | Path | |
|---|---|---|
| GET | `/api/status` | settings, sweep plan (fs, FFT size, RBW, steps), device info |
| POST | `/api/settings` | partial update: `center`, `span`, `start`+`stop`, `rbw`, `points`, `detector`, `window`, `frames`, `gain_mode`, `gain`, `ref_level`, `db_div`, `ref_offset`, `sweep` |
| POST | `/api/sweep/{run,stop,single}` | sweep control |
| POST | `/api/capture` | `{sample_rate, samples, center \| band:[lo,hi], trigger, filtered, pretrigger, bandwidth}` → float32 magnitude, metadata in `X-Capture` header |
| GET | `/api/capture/last.csv` | last capture as CSV |
| WS | `/ws` | JSON status + binary sweeps (`<u8 1><f64 start><f64 stop><u32 seq><f32 dBFS × points>`) |

## Notes
- Levels are **dBFS** (0 dBFS = ADC full scale). The Pluto is not calibrated; use *Ref offset* against a known source to read approximate dBm at a fixed gain.
- Use manual gain for measurements. AGC changes the gain between sweeps.
- The RF trigger compares the band-filtered envelope power with the threshold. For signals narrower than the RBW this equals the level shown on the spectrum. Wideband signals show lower per-RBW levels on the spectrum than their in-band total.
- Each sample buffer is gap-free, but there are gaps between buffers. A triggered capture keeps reading buffers until it sees a rising crossing or 5 s pass.
- The sweep pauses during a capture and resumes automatically.
- No authentication. Keep it on the LAN.
