"""Pluto Spectrum Analyzer — web UI for an ADALM-PLUTO SDR on a Raspberry Pi.

Run:  ./run.sh            (or: uvicorn main:app --host 0.0.0.0 --port 8800)
Env:  PLUTO_URI      libiio URI (usb:1.3.5, ip:192.168.2.1, ...); auto-detect if unset
      SA_SIM=1       use the built-in signal simulator instead of hardware
      SA_DATA        directory for state.json (default ./data)
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

import numpy as np
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, Response, StreamingResponse
from fastapi.templating import Jinja2Templates

from engine import Engine

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

BASE = Path(__file__).resolve().parent
DATA = Path(os.environ.get("SA_DATA", BASE / "data"))
DATA.mkdir(parents=True, exist_ok=True)

engine = Engine(DATA / "state.json",
                uri=os.environ.get("PLUTO_URI") or None,
                simulate=os.environ.get("SA_SIM") == "1")


class Client:
    """A websocket subscriber. The engine thread pushes into a small queue;
    a slow client just misses sweeps (oldest dropped)."""

    def __init__(self, loop: asyncio.AbstractEventLoop):
        self.loop = loop
        self.q: asyncio.Queue = asyncio.Queue(maxsize=8)

    def push(self, msg):
        self.loop.call_soon_threadsafe(self._put, msg)

    def _put(self, msg):
        if self.q.full():
            self.q.get_nowait()
        self.q.put_nowait(msg)


@asynccontextmanager
async def lifespan(app: FastAPI):
    engine.start()
    yield
    engine.stop()


app = FastAPI(title="Pluto Spectrum Analyzer", lifespan=lifespan)
templates = Jinja2Templates(directory=str(BASE / "templates"))


@app.get("/", response_class=HTMLResponse)
async def home(request: Request):
    return templates.TemplateResponse(request, "index.html")


@app.get("/api/status")
async def status():
    return engine.status()


@app.post("/api/settings")
async def settings(body: dict):
    """Partial update. Keys: center, span, start+stop, rbw (0=auto), points,
    detector, window, frames, gain_mode, gain, ref_level, db_div,
    ref_offset, sweep."""
    try:
        return await asyncio.to_thread(engine.update, **body)
    except (ValueError, TypeError) as e:
        raise HTTPException(400, str(e))


@app.post("/api/sweep/{action}")
async def sweep(action: str):
    if action not in ("single", "run", "stop"):
        raise HTTPException(404, "action must be single, run or stop")
    if action == "single":
        await asyncio.to_thread(engine.single)
    else:
        await asyncio.to_thread(engine.run_stop, action == "run")
    return {"ok": True}


# ── time-domain capture ────────────────────────────────────────────────────
last_capture: dict | None = None


@app.post("/api/capture")
async def capture(body: dict):
    """Body: sample_rate (S/s), samples, center (Hz; ignored when band is set),
    bandwidth (analog, 0=auto), trigger (dBFS or null = free run),
    band [lo_hz, hi_hz] (RF trigger band from the spectrum view),
    filtered (plot the band-filtered envelope, default true), pretrigger (0-0.9),
    timeout (s to wait for a trigger, 0.5-120, default 5).
    Returns float32 little-endian magnitude (linear, 1.0 = full scale);
    metadata JSON is in the X-Capture header."""
    global last_capture
    try:
        trig, band = body.get("trigger"), body.get("band")
        cap = await asyncio.to_thread(
            engine.capture,
            sample_rate=int(float(body.get("sample_rate", 10e6))),
            samples=int(body.get("samples", 65536)),
            center=int(float(body["center"])) if body.get("center") is not None else None,
            bandwidth=int(float(body.get("bandwidth") or 0)),
            trigger=None if trig is None or trig == "" else float(trig),
            band=tuple(band) if band else None,
            filtered=bool(body.get("filtered", True)),
            pretrigger=min(0.9, max(0.0, float(body.get("pretrigger", 0.1)))),
            timeout=min(120.0, max(0.5, float(body.get("timeout", 5.0)))),
        )
    except (ValueError, TypeError, KeyError) as e:
        raise HTTPException(400, str(e))
    except (RuntimeError, TimeoutError) as e:
        raise HTTPException(503, str(e))
    mag = cap.pop("mag").astype("<f4")
    cap["samples"] = len(mag)
    last_capture = cap | {"mag": mag}
    return Response(mag.tobytes(), media_type="application/octet-stream",
                    headers={"X-Capture": json.dumps(cap)})


@app.get("/api/capture/last.csv")
async def capture_csv():
    if last_capture is None:
        raise HTTPException(404, "no capture yet")
    c = last_capture
    fs = c["sample_rate"]

    def rows():
        yield (f"# center_hz={c['center']} sample_rate={fs} pretrigger={c['pretrigger']} "
               f"band={c['band']} filtered={c['filtered']} trigger_dbfs={c['trigger']}\n"
               "time_s,magnitude,magnitude_dbfs\n")
        mag = c["mag"]
        for i0 in range(0, len(mag), 8192):
            chunk = mag[i0:i0 + 8192]
            t = (np.arange(i0, i0 + len(chunk)) - c["pretrigger"]) / fs
            db = 20 * np.log10(np.maximum(chunk, 1e-10))
            yield "".join(f"{a:.9f},{b:.6g},{d:.2f}\n" for a, b, d in zip(t, chunk, db))

    return StreamingResponse(rows(), media_type="text/csv",
                             headers={"Content-Disposition": "attachment; filename=capture.csv"})


@app.websocket("/ws")
async def ws(websocket: WebSocket):
    """Text frames: JSON status. Binary frames: <u8 type=1><f64 start Hz>
    <f64 stop Hz><u32 seq> then float32 dBFS x points."""
    await websocket.accept()
    client = Client(asyncio.get_running_loop())
    engine.listeners.append(client.push)
    reader = None
    try:
        await websocket.send_text(json.dumps(engine.status()))
        async def drain():  # returns when the client disconnects
            while (await websocket.receive())["type"] != "websocket.disconnect":
                pass
        reader = asyncio.create_task(drain())
        while not reader.done():
            try:
                msg = await asyncio.wait_for(client.q.get(), timeout=1.0)
            except asyncio.TimeoutError:
                continue
            if isinstance(msg, dict):
                await websocket.send_text(json.dumps(msg))
            else:
                await websocket.send_bytes(msg)
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        if reader:
            reader.cancel()
        engine.listeners.remove(client.push)
