#!/usr/bin/env python3
"""
Microscope control app: live camera + stage motors (pan X/Y, focus Z) in one web page.

Run:   ~/microscope-control/run.sh          then open http://localhost:8000
Phone/laptop on the same network:  ./run.sh --host 0.0.0.0   (anyone on that network can then use it)

Camera: opens the AmScope camera directly with the ToupTek SDK in ~/pi. If that fails
(for example amscope_loopback.py is already holding the camera) it shows /dev/video10 instead.
Motors: talks to the Arduino Nano running stage_controller.ino over USB serial.
"""
import argparse
import asyncio
import glob
import json
import re
import sys
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

import cv2
import numpy as np
import serial
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, Response, StreamingResponse
from pydantic import BaseModel

# ---------------------------------------------------------------- settings
SDK_DIR = Path.home() / "pi"            # toupcam.py + libtoupcam.so live here
LOOPBACK_DEVICE = "/dev/video10"        # fallback video source
# Live view modes, picked on the page. Measured top speeds of this camera:
#   resolution 0 = 3488x2616: 2.4 fps     1 = 1744x1308: 8 fps     2 = 872x654: 25 fps
# max_ms: auto exposure may not expose longer than this (1000 / ms = the most fps it allows);
# when the image is still dim it raises the gain (grainier picture) instead.
MODES = {
    "smooth": {"resolution": 2, "max_ms": 40},    # up to 25 fps
    "sharp": {"resolution": 1, "max_ms": 120},    # up to 8 fps, 4x the pixels
}
BINNING = 1                             # 1 = off (sharpest). n adds n x n pixels: smaller but brighter
# How bright auto exposure makes the picture (camera default 120, which washed out the highlights).
BRIGHTNESS_DEFAULT, BRIGHTNESS_MIN, BRIGHTNESS_MAX = 90, 30, 180
CAMERA_FILE = Path(__file__).parent / "camera_settings.json"  # remembers mode + brightness
# White balance only runs when the button is pressed (aim at a plain white/grey area first).
# The result is remembered here and reused at startup; "Reset colors" goes back to the default.
WB_FILE = Path(__file__).parent / "white_balance.json"
JPEG_QUALITY = 92
LIGHT_WIDTH, LIGHT_QUALITY = 872, 40      # smaller pictures for watching over the internet
SNAPSHOT_DIR = Path.home() / "Pictures" / "microscope"
SNAPSHOT_RESOLUTION = 0                 # Snapshot button takes a still at 0 = 3488x2616 (full sensor)
BAUD = 115200
# Flip an axis here if its motor turns the wrong way for the buttons.
INVERT = {"X": False, "Y": False, "Z": False}
# Starting speeds (steps/s). With 1/16 microstepping a motor turn is 3200 steps.
DEFAULT_SPEED = {"X": 1600, "Y": 1600, "Z": 800}
# Autofocus: steps searched on each side of the current focus (3200 steps = 1 motor turn).
AF_RANGES = {"small": 200, "medium": 800, "large": 3200}
AF_POINTS = 9          # pictures per pass (a coarse pass, then a fine one around the best)
AF_BACKLASH = 200      # steps; every position is approached moving up, so gear slack cancels out
AF_MIN_STEP = 4
AF_FINE_STEP = 25      # keep doing finer passes until pictures are at most this many steps apart

sys.path.insert(0, str(SDK_DIR))


def sharpness(rgb):
    """Focus score of the middle of the picture: higher = sharper. Brightness doesn't change it."""
    g = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    h, w = g.shape
    g = g[h // 4: 3 * h // 4, w // 4: 3 * w // 4]
    g = cv2.GaussianBlur(g, (3, 3), 0)  # ignore single-pixel noise from high gain
    lap = cv2.Laplacian(g, cv2.CV_32F)
    return float(lap.var()) / max(float(g.mean()), 1.0) ** 2 * 1000


# ---------------------------------------------------------------- camera
class Camera:
    def __init__(self):
        self.lock = threading.Lock()
        self.jpeg = None
        self.rgb = None
        self.seq = 0
        self.source = "starting"
        self.error = ""
        self.cam = None
        self.running = True
        self.awb_request = threading.Event()
        self.wb_reset = threading.Event()
        self.wb_manual = None  # (temp, tint) from the sliders, applied by the camera thread
        self.frame_times = []
        self.still_request = None  # set by snapshot(), served by the camera thread
        self.mode, self.brightness = "smooth", BRIGHTNESS_DEFAULT
        self.reopen = threading.Event()              # mode changed: open the camera again
        self.brightness_changed = threading.Event()
        try:
            saved = json.loads(CAMERA_FILE.read_text())
            if saved["mode"] in MODES:
                self.mode = saved["mode"]
            self.brightness = max(BRIGHTNESS_MIN, min(BRIGHTNESS_MAX, int(saved["brightness"])))
        except (OSError, ValueError, KeyError, TypeError):
            pass  # nothing saved yet

    def _save_settings(self):
        CAMERA_FILE.write_text(json.dumps({"mode": self.mode, "brightness": self.brightness}))

    def set_mode(self, mode):
        if mode not in MODES:
            raise RuntimeError("unknown live view mode")
        if self.cam is None:
            raise RuntimeError("the camera is not ready")
        if self.still_request is not None:
            raise RuntimeError("wait until the snapshot is saved")
        if mode != self.mode:
            self.mode = mode
            self._save_settings()
            self.reopen.set()

    def set_brightness(self, value):
        self.brightness = max(BRIGHTNESS_MIN, min(BRIGHTNESS_MAX, int(value)))
        self._save_settings()
        self.brightness_changed.set()

    def _apply_brightness(self, cam):
        import toupcam
        cam.put_AutoExpoTarget(max(toupcam.TOUPCAM_AETARGET_MIN, self.brightness // BINNING ** 2))

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()

    def _publish(self, rgb):
        ok, jpg = cv2.imencode(".jpg", cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR),
                               [cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY])
        if ok:
            with self.lock:
                self.rgb = rgb
                self.jpeg = jpg.tobytes()
                self.seq += 1
                now = time.monotonic()
                self.frame_times = [t for t in self.frame_times if now - t < 2] + [now]

    def _run(self):
        while self.running:
            try:
                self._run_toupcam()
                if self.reopen.is_set():
                    continue
            except Exception as e:
                self.error = f"AmScope camera: {e}"
            if not self.running:
                return
            try:
                self._run_loopback()
            except Exception as e:
                self.error += f" | {LOOPBACK_DEVICE}: {e}"
            self.source = "none"
            time.sleep(3)  # retry, e.g. after the camera is plugged in or freed

    def _run_toupcam(self):
        import toupcam
        cams = toupcam.Toupcam.EnumV2()
        if not cams:
            raise RuntimeError("not found")
        cam = toupcam.Toupcam.Open(cams[0].id)
        if cam is None:
            raise RuntimeError("could not open (busy?)")
        self.reopen.clear()
        self.brightness_changed.clear()
        mode = MODES[self.mode]
        self.cam = cam
        try:
            cam.put_eSize(mode["resolution"])
            cam.put_Speed(cams[0].model.maxspeed)
            # Allow the full gain range, but keep exposures short enough for a smooth stream.
            tmin, tmax, _ = cam.get_ExpTimeRange()
            gmin, gmax, _ = cam.get_ExpoAGainRange()
            cam.put_AutoExpoRange(max(tmin, min(tmax, mode["max_ms"] * 1000)), tmin, gmax, gmin)
            if BINNING > 1:
                cam.put_Option(toupcam.TOUPCAM_OPTION_BINNING, BINNING)
            self._apply_brightness(cam)
            cam.put_Option(toupcam.TOUPCAM_OPTION_BYTEORDER, 0)  # RGB
            cam.put_AutoExpoEnable(True)
            w, h = cam.get_FinalSize()
            stride = toupcam.TDIBWIDTHBYTES(w * 24)
            buf = bytes(stride * h)  # the SDK writes into this (same as amscope_loopback.py)

            ready, still_ready, wb_changed, failed, wake = (threading.Event() for _ in range(5))

            def on_event(evt, ctx):
                if evt == toupcam.TOUPCAM_EVENT_IMAGE:
                    ready.set()
                elif evt == toupcam.TOUPCAM_EVENT_STILLIMAGE:
                    still_ready.set()
                elif evt == toupcam.TOUPCAM_EVENT_TEMPTINT:
                    wb_changed.set()
                elif evt in (toupcam.TOUPCAM_EVENT_ERROR, toupcam.TOUPCAM_EVENT_DISCONNECTED):
                    failed.set()
                else:
                    return
                wake.set()

            try:
                saved = json.loads(WB_FILE.read_text())
                cam.put_TempTint(int(saved["temp"]), int(saved["tint"]))
            except (OSError, ValueError, KeyError):
                pass  # nothing saved yet: camera default
            cam.StartPullModeWithCallback(on_event, None)
            self.source = f"AmScope {cams[0].displayname} {w}x{h}"
            self.error = ""
            save_wb_until = 0
            last_frame = time.monotonic()
            while self.running and not self.reopen.is_set():
                if self.brightness_changed.is_set():
                    self.brightness_changed.clear()
                    self._apply_brightness(cam)
                if wake.wait(0.5):
                    wake.clear()
                    if failed.is_set():
                        raise RuntimeError("camera error or unplugged")
                    if still_ready.is_set():
                        still_ready.clear()
                        self._pull_still(cam)
                    if ready.is_set():
                        ready.clear()
                        cam.PullImageV2(buf, 24, None)
                        img = np.frombuffer(buf, np.uint8).reshape(h, stride)[:, :w * 3].reshape(h, w, 3)
                        self._publish(img.copy())
                        last_frame = time.monotonic()
                elif time.monotonic() - last_frame > 10:
                    raise RuntimeError("no frames for 10 s")
                req = self.still_request
                if req is not None and not req["sent"]:
                    req["sent"] = True
                    try:
                        cam.Snap(SNAPSHOT_RESOLUTION)
                    except Exception as e:
                        req["error"] = f"camera refused the snapshot: {e}"
                        req["done"].set()
                if self.awb_request.is_set():
                    self.awb_request.clear()
                    cam.AwbOnce()
                    save_wb_until = time.monotonic() + 5
                if self.wb_reset.is_set():
                    self.wb_reset.clear()
                    save_wb_until = 0
                    cam.put_TempTint(toupcam.TOUPCAM_TEMP_DEF, toupcam.TOUPCAM_TINT_DEF)
                    WB_FILE.unlink(missing_ok=True)
                manual, self.wb_manual = self.wb_manual, None
                if manual is not None:
                    save_wb_until = 0
                    cam.put_TempTint(*manual)
                    WB_FILE.write_text(json.dumps({"temp": manual[0], "tint": manual[1]}))
                if wb_changed.is_set():
                    wb_changed.clear()
                    if time.monotonic() < save_wb_until:  # result of a button press: remember it
                        temp, tint = cam.get_TempTint()
                        WB_FILE.write_text(json.dumps({"temp": temp, "tint": tint}))
        finally:
            self.cam = None
            cam.Close()

    def _pull_still(self, cam):
        import toupcam
        w, h = cam.get_StillResolution(SNAPSHOT_RESOLUTION)
        stride = toupcam.TDIBWIDTHBYTES(w * 24)
        sbuf = bytes(stride * h)
        cam.PullStillImageV2(sbuf, 24, None)
        req = self.still_request
        if req is not None:
            req["img"] = np.frombuffer(sbuf, np.uint8).reshape(h, stride)[:, :w * 3].reshape(h, w, 3).copy()
            req["done"].set()

    def _run_loopback(self):
        cap = cv2.VideoCapture(LOOPBACK_DEVICE, cv2.CAP_V4L2)
        if not cap.isOpened():
            raise RuntimeError("could not open")
        try:
            self.source = f"{LOOPBACK_DEVICE} (amscope_loopback.py has the camera)"
            fails = 0
            while self.running and fails < 50:
                ok, bgr = cap.read()
                if not ok:
                    fails += 1
                    time.sleep(0.1)
                    continue
                fails = 0
                self._publish(cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB))
        finally:
            cap.release()

    def latest(self):
        with self.lock:
            return self.seq, self.jpeg

    def next_frame(self, after, timeout=5):
        """Wait for a picture newer than sequence number `after`; returns (seq, rgb)."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            with self.lock:
                if self.seq > after and self.rgb is not None:
                    return self.seq, self.rgb
            time.sleep(0.01)
        raise RuntimeError("no picture from the camera")

    def hold_exposure(self, hold):
        """Freeze auto exposure (so brightness/gain stay the same while autofocus compares pictures)."""
        cam = self.cam
        if cam is not None:
            try:
                cam.put_AutoExpoEnable(not hold)
            except Exception:
                pass

    def white_balance(self):
        if self.cam is None:
            raise RuntimeError("white balance needs the camera opened directly, not via " + LOOPBACK_DEVICE)
        self.awb_request.set()

    def set_white_balance(self, temp, tint):
        """Colors by hand. Higher temp = warmer (more yellow/red) picture."""
        if self.cam is None:
            raise RuntimeError("needs the camera opened directly, not via " + LOOPBACK_DEVICE)
        self.wb_manual = (max(2000, min(15000, temp)), max(200, min(2500, tint)))  # the camera's limits

    def reset_white_balance(self):
        if self.cam is None:
            raise RuntimeError("needs the camera opened directly, not via " + LOOPBACK_DEVICE)
        self.wb_reset.set()

    def snapshot(self):
        """Save a photo: full sensor resolution from the camera, or the live frame via the loopback."""
        if self.cam is not None:
            req = {"done": threading.Event(), "sent": False, "img": None, "error": None}
            with self.lock:
                if self.still_request is not None:
                    raise RuntimeError("a snapshot is already being taken")
                self.still_request = req
            try:
                if not req["done"].wait(15):
                    raise RuntimeError("the camera did not deliver the photo")
            finally:
                with self.lock:
                    self.still_request = None
            if req["error"]:
                raise RuntimeError(req["error"])
            rgb = req["img"]
        else:
            with self.lock:
                rgb = self.rgb
        if rgb is None:
            raise RuntimeError("no image yet")
        SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
        path = SNAPSHOT_DIR / time.strftime("micro_%Y%m%d_%H%M%S.png")
        cv2.imwrite(str(path), cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR))
        return path, (rgb.shape[1], rgb.shape[0])

    def info(self):
        d = {"source": self.source, "error": self.error, "mode": self.mode, "brightness": self.brightness}
        rgb = self.rgb
        if rgb is not None:
            d["sharpness"] = round(sharpness(rgb), 1)
        times = self.frame_times
        if len(times) > 1 and time.monotonic() - times[-1] < 2:
            d["fps"] = round((len(times) - 1) / (times[-1] - times[0]), 1)
        cam = self.cam
        if cam is not None:
            try:
                d["exposure_ms"] = round(cam.get_ExpoTime() / 1000)
                d["gain"] = round(cam.get_ExpoAGain() / 100, 1)
                d["temp"], d["tint"] = cam.get_TempTint()
            except Exception:
                pass
        return d


# ---------------------------------------------------------------- stage (Arduino)
class Stage:
    def __init__(self, port=None):
        self.want_port = port
        self.ser = None
        self.port = None
        self.write_lock = threading.Lock()
        self.pos = {"X": 0, "Y": 0, "Z": 0}
        self.moving = {"X": False, "Y": False, "Z": False}
        self.enabled = False
        self.vref_mv = None
        self.speeds = dict(DEFAULT_SPEED)
        self.last_error = ""
        self.running = True

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()

    @property
    def connected(self):
        return self.ser is not None

    def _candidates(self):
        if self.want_port:
            return [self.want_port]
        return sorted(glob.glob("/dev/ttyUSB*")) + sorted(glob.glob("/dev/ttyACM*"))

    def _run(self):
        while self.running:
            for port in self._candidates():
                try:
                    self._session(port)
                except (serial.SerialException, OSError) as e:
                    self.last_error = f"{port}: {e}"
                finally:
                    self.ser = None
                    self.port = None
            time.sleep(2)

    def _session(self, port):
        ser = serial.Serial(port, BAUD, timeout=0.1)
        try:
            # Opening the port resets the Nano; wait for its greeting.
            deadline = time.monotonic() + 4
            buf = b""
            while b"READY stage_controller" not in buf:
                if time.monotonic() > deadline:
                    self.last_error = f"{port}: no reply - is stage_controller.ino uploaded?"
                    return
                buf += ser.read(64)
            self.ser, self.port = ser, port
            self.last_error = ""
            self.speeds = dict(DEFAULT_SPEED)
            for axis, speed in DEFAULT_SPEED.items():
                self.send(f"F {axis} {speed}")
            next_poll = 0
            pending = b""
            while self.running:
                if time.monotonic() >= next_poll:
                    self.send("?")
                    next_poll = time.monotonic() + 0.2
                pending += ser.read(256)
                while b"\n" in pending:
                    raw, pending = pending.split(b"\n", 1)
                    self._handle_line(raw.decode(errors="replace").strip())
        finally:
            ser.close()

    def _handle_line(self, line):
        if line.startswith("POS "):
            # POS x y z MOV abc EN e VREF mv   (VREF only from stage_controller 2+)
            p = line.split()
            try:
                for i, axis in enumerate("XYZ"):
                    self.pos[axis] = int(p[1 + i]) * (-1 if INVERT[axis] else 1)
                    self.moving[axis] = p[5][i] == "1"
                self.enabled = p[7] == "1"
                if len(p) > 9 and p[8] == "VREF":
                    self.vref_mv = int(p[9])
            except (IndexError, ValueError):
                pass
        elif line.startswith("err"):
            self.last_error = line

    def send(self, cmd):
        ser = self.ser
        if ser is None:
            raise RuntimeError("Arduino not connected")
        with self.write_lock:
            ser.write((cmd + "\n").encode())

    def _sign(self, axis, n):
        return -n if INVERT[axis] else n

    def move(self, axis, steps):
        self.send(f"{axis} {self._sign(axis, int(steps))}")

    def jog(self, axis, direction):
        self.send(f"J {axis} {self._sign(axis, int(direction))}")

    def stop(self):
        self.send("S")

    def enable(self, on):
        self.send(f"E {1 if on else 0}")

    def zero(self):
        self.send("H")

    def speed(self, axis, steps_per_s):
        self.send(f"F {axis} {int(steps_per_s)}")
        self.speeds[axis] = int(steps_per_s)

    def info(self):
        return {"connected": self.connected, "port": self.port, "pos": self.pos,
                "moving": self.moving, "enabled": self.enabled, "vref_mv": self.vref_mv, "error": self.last_error}


# ---------------------------------------------------------------- autofocus
class Cancelled(Exception):
    pass


class Autofocus:
    """Moves focus (Z) through a range, scores each picture's sharpness and stops at the best.

    A coarse pass of AF_POINTS pictures over +/-range, then finer passes around the best one
    until the steps are at most AF_FINE_STEP apart, then a parabola through the top three for in-between accuracy.
    """

    def __init__(self, stage, camera):
        self.stage, self.camera = stage, camera
        self.cancel_event = threading.Event()
        self.running = False
        self.state = ""

    def start(self, size):
        if self.running:
            raise RuntimeError("autofocus is already running")
        if size not in AF_RANGES:
            raise RuntimeError("unknown search range")
        if not self.stage.connected:
            raise RuntimeError("Arduino not connected")
        if not self.stage.enabled:
            raise RuntimeError("motors are off")
        if self.camera.rgb is None:
            raise RuntimeError("no camera picture")
        self.cancel_event.clear()
        self.running = True
        self.state = "starting"
        threading.Thread(target=self._run, args=(AF_RANGES[size],), daemon=True).start()

    def cancel(self):
        if self.running:
            self.cancel_event.set()

    def _check(self):
        if self.cancel_event.is_set():
            raise Cancelled
        if not self.stage.connected:
            raise RuntimeError("Arduino disconnected")

    def _goto(self, z):
        self._check()
        delta = z - self.stage.pos["Z"]
        if delta:
            self.stage.move("Z", delta)
        end = time.monotonic() + abs(delta) / max(self.stage.speeds["Z"], 1) * 2 + 3
        while not (self.stage.pos["Z"] == z and not self.stage.moving["Z"]):
            self._check()
            if time.monotonic() > end:
                raise RuntimeError("focus motor did not get there (stalled or disconnected?)")
            time.sleep(0.02)

    def _measure(self):
        # Skip two pictures: they may have been exposed while the motor was still moving/shaking.
        seq, _ = self.camera.next_frame(self.camera.seq)
        seq, _ = self.camera.next_frame(seq)
        total = 0.0
        for _ in range(2):
            self._check()
            seq, rgb = self.camera.next_frame(seq)
            total += sharpness(rgb)
        return total / 2

    def _scan(self, center, half, label):
        step = max(AF_MIN_STEP, round(2 * half / (AF_POINTS - 1)))
        zs = [center + (i - AF_POINTS // 2) * step for i in range(AF_POINTS)]
        self._goto(zs[0] - AF_BACKLASH)
        scores = []
        for i, z in enumerate(zs):
            self.state = f"{label} {i + 1}/{len(zs)}"
            self._goto(z)
            scores.append(self._measure())
        return zs, scores, step

    def _run_search(self, half):
        start = self.stage.pos["Z"]
        zs, scores, step = self._scan(start, half, "coarse")
        if max(scores) < min(scores) * 1.05:
            self._goto(start - AF_BACKLASH)
            self._goto(start)
            return "no clear focus found in that range (plain or empty view?) - back at start"
        i = scores.index(max(scores))
        edge = i in (0, len(zs) - 1)
        fine = 0
        while True:  # each pass searches around the best so far with 4x smaller steps
            fine += 1
            zs, scores, fstep = self._scan(zs[i], step, f"fine pass {fine}," if step > 4 * AF_FINE_STEP else "fine")
            i = scores.index(max(scores))
            if fstep <= AF_FINE_STEP:
                break
            step = fstep
        best = zs[i]
        if 0 < i < len(zs) - 1:  # parabola through the peak and its neighbours
            a, b, c = scores[i - 1], scores[i], scores[i + 1]
            denom = a - 2 * b + c
            if denom < 0:
                best = round(best + 0.5 * (a - c) / denom * fstep)
        self.state = "moving to best"
        self._goto(best - AF_BACKLASH)
        self._goto(best)
        msg = f"done: moved {best - start:+d} steps"
        if edge:
            msg += " - sharpest was at the edge of the range, focus may be further; try again or a larger range"
        return msg

    def _run(self, half):
        self.camera.hold_exposure(True)
        try:
            self.state = self._run_search(half)
        except Cancelled:
            self.state = "cancelled"
            try:
                self.stage.stop()
            except RuntimeError:
                pass
        except Exception as e:
            self.state = f"failed: {e}"
            try:
                self.stage.stop()
            except RuntimeError:
                pass
        finally:
            self.camera.hold_exposure(False)
            self.running = False

    def info(self):
        return {"running": self.running, "state": self.state}


# ---------------------------------------------------------------- web app
camera = Camera()
stage = Stage()
autofocus = Autofocus(stage, camera)


@asynccontextmanager
async def lifespan(app):
    camera.start()
    stage.start()
    yield
    try:
        stage.stop()
    except Exception:
        pass
    camera.running = stage.running = False


app = FastAPI(lifespan=lifespan)


class AxisValue(BaseModel):
    axis: str
    value: int


class OnOff(BaseModel):
    on: bool


def check_axis(axis):
    axis = axis.upper()
    if axis not in "XYZ" or len(axis) != 1:
        raise HTTPException(400, "axis must be X, Y or Z")
    return axis


def run(fn, *args):
    try:
        return fn(*args)
    except RuntimeError as e:
        raise HTTPException(503, str(e))


@app.get("/", response_class=HTMLResponse)
def index():
    return (Path(__file__).parent / "index.html").read_text()


@app.get("/stream")
async def stream():
    async def frames():
        last = -1
        while True:
            seq, jpg = camera.latest()
            if jpg is not None and seq != last:
                last = seq
                yield (b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                       + str(len(jpg)).encode() + b"\r\n\r\n" + jpg + b"\r\n")
            await asyncio.sleep(0.03)
    return StreamingResponse(frames(), media_type="multipart/x-mixed-replace; boundary=frame")


def light_jpeg(rgb):
    h, w = rgb.shape[:2]
    if w > LIGHT_WIDTH:
        rgb = cv2.resize(rgb, (LIGHT_WIDTH, round(h * LIGHT_WIDTH / w)), interpolation=cv2.INTER_AREA)
    return cv2.imencode(".jpg", cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR), [cv2.IMWRITE_JPEG_QUALITY, LIGHT_QUALITY])[1].tobytes()


@app.get("/frame.jpg")
async def frame(after: int = -1):
    """One small picture that isn't number `after`. The page asks for the next one only when it has
    this one, so a slow connection gets fewer pictures instead of old ones."""
    end = time.monotonic() + 3
    while time.monotonic() < end:
        with camera.lock:
            seq, rgb = camera.seq, camera.rgb
        if rgb is not None and seq != after:
            jpg = await asyncio.to_thread(light_jpeg, rgb)
            return Response(jpg, media_type="image/jpeg", headers={"X-Seq": str(seq), "Cache-Control": "no-store"})
        await asyncio.sleep(0.01)
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


@app.get("/api/status")
def status():
    return {"stage": stage.info(), "camera": camera.info(), "autofocus": autofocus.info()}


@app.post("/api/move")
def move(req: AxisValue):
    autofocus.cancel()
    run(stage.move, check_axis(req.axis), req.value)
    return {"ok": True}


@app.post("/api/jog")
def jog(req: AxisValue):
    autofocus.cancel()
    run(stage.jog, check_axis(req.axis), max(-1, min(1, req.value)))
    return {"ok": True}


@app.post("/api/speed")
def speed(req: AxisValue):
    run(stage.speed, check_axis(req.axis), max(10, min(5000, req.value)))
    return {"ok": True}


@app.post("/api/stop")
def stop():
    autofocus.cancel()
    run(stage.stop)
    return {"ok": True}


@app.post("/api/enable")
def enable(req: OnOff):
    autofocus.cancel()
    run(stage.enable, req.on)
    return {"ok": True}


@app.post("/api/zero")
def zero():
    autofocus.cancel()
    run(stage.zero)
    return {"ok": True}


class Choice(BaseModel):
    value: str


@app.post("/api/autofocus")
def start_autofocus(req: Choice):
    run(autofocus.start, req.value)
    return {"ok": True}


@app.post("/api/autofocus_cancel")
def cancel_autofocus():
    autofocus.cancel()
    return {"ok": True}


@app.post("/api/camera_mode")
def camera_mode(req: Choice):
    if autofocus.running:
        raise HTTPException(503, "wait until autofocus is done")
    run(camera.set_mode, req.value)
    return {"ok": True}


class Number(BaseModel):
    value: int


@app.post("/api/brightness")
def brightness(req: Number):
    run(camera.set_brightness, req.value)
    return {"ok": True}


@app.post("/api/awb")
def awb():
    run(camera.white_balance)
    return {"ok": True}


class TempTint(BaseModel):
    temp: int
    tint: int


@app.post("/api/colors")
def colors(req: TempTint):
    run(camera.set_white_balance, req.temp, req.tint)
    return {"ok": True}


@app.post("/api/awb_reset")
def awb_reset():
    run(camera.reset_white_balance)
    return {"ok": True}


@app.post("/api/snapshot")
def snapshot():
    path, (w, h) = run(camera.snapshot)
    return {"path": str(path), "size": f"{w}x{h}"}


# ---------------------------------------------------------------- photo gallery
PHOTO_NAME = re.compile(r"[\w.-]+\.(png|jpe?g)", re.IGNORECASE)


def photo_path(name):
    """A photo in SNAPSHOT_DIR by file name only (no folders, so nothing else can be read)."""
    if not PHOTO_NAME.fullmatch(name):
        raise HTTPException(404)
    path = SNAPSHOT_DIR / name
    if not path.is_file():
        raise HTTPException(404)
    return path


@app.get("/api/snapshots")
def list_snapshots():
    if not SNAPSHOT_DIR.is_dir():
        return []
    files = [(f, f.stat()) for f in SNAPSHOT_DIR.iterdir() if f.is_file() and PHOTO_NAME.fullmatch(f.name)]
    files.sort(key=lambda fs: fs[1].st_mtime, reverse=True)
    return [{"name": f.name, "time": st.st_mtime, "bytes": st.st_size} for f, st in files]


@app.get("/snapshots/{name}")
def snapshot_file(name: str):
    return FileResponse(photo_path(name))


@app.get("/snapshots/thumb/{name}")
def snapshot_thumb(name: str):
    """Small JPEG preview, made once and kept in SNAPSHOT_DIR/.thumbs (full photos are ~20 MB)."""
    src = photo_path(name)
    thumb = SNAPSHOT_DIR / ".thumbs" / (name + ".jpg")
    if not thumb.exists() or thumb.stat().st_mtime < src.stat().st_mtime:
        img = cv2.imread(str(src), cv2.IMREAD_COLOR)
        if img is None:
            raise HTTPException(404)
        h, w = img.shape[:2]
        img = cv2.resize(img, (360, max(1, round(h * 360 / w))), interpolation=cv2.INTER_AREA)
        thumb.parent.mkdir(exist_ok=True)
        cv2.imwrite(str(thumb), img, [cv2.IMWRITE_JPEG_QUALITY, 85])
    return FileResponse(thumb)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="127.0.0.1", help="0.0.0.0 to allow other devices on the network")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--serial", help="Arduino port, e.g. /dev/ttyUSB0 (default: auto-detect)")
    args = ap.parse_args()
    stage.want_port = args.serial
    print(f"Open http://{'localhost' if args.host == '127.0.0.1' else args.host}:{args.port}")
    # The live stream never ends on its own, so do not wait long for open pages when quitting.
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning", timeout_graceful_shutdown=2)
