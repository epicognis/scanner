# Pluto Spectrum Analyzer — Claude Code context

FastAPI spectrum analyzer for an ADALM-PLUTO SDR, running on a Raspberry Pi
(target: 192.168.1.172, port 8800). See README.md for features and the API.

## Architecture
- One engine thread (`engine.Engine._run`) owns the SDR. Every hardware call
  happens on that thread; other code queues closures with `self.cmds.put(fn)`.
  `Engine.capture()` is called from a worker thread and blocks on an Event
  while its job runs on the engine thread.
- `make_plan()` turns settings into sample rate, FFT size, RBW and LO hops.
  Spans ≤ 24.6 MHz (80% of 30.72 MS/s) are one capture; wider spans step the LO.
  Minimum sample rate is 2.5 MS/s (AD9361 is limited to ≥2.083 MS/s without a FIR).
- Sweeps go to the browser as binary WebSocket frames; trace modes (max hold,
  average…), markers and the waterfall are computed client-side.
- Settings persist in `data/state.json`. UI-only state (trigger zone,
  time-domain panel) is kept in the browser's localStorage.

## Develop without hardware
`./run.sh --sim` (or `SA_SIM=1`) uses `sdr.SimSource`: FM stations near
98–102 MHz, an OOK key-fob burst at 433.92 MHz (every 0.5 s, useful for testing
the RF trigger), CW tones, and Wi-Fi-like blocks at 915 MHz and 2.4 GHz.

## Pi deployment
- `setup.sh` installs apt `python3-numpy python3-scipy python3-libiio`, creates a
  `--system-site-packages` venv, and installs `pyadi-iio --no-deps` (Debian's
  python3-libiio provides the `iio` module).
- udev rule `deploy/99-pluto-sa.rules` matches USB 0456:b673, sets
  `SYSTEMD_WANTS=pluto-sa.service`, and creates `/dev/pluto`; the unit has
  `BindsTo=dev-pluto.device`.
