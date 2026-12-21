#!/usr/bin/env python3
"""
Stream an AmScope / ToupTek camera into a v4l2loopback device so other
programs see it as a normal webcam (/dev/videoN).

Needs, in ~/pi:
  - toupcam.py       (from the ToupTek SDK's python folder)
  - libtoupcam.so    (from the SDK's linux/arm64 folder)
And: ffmpeg installed, v4l2loopback loaded (see DEVICE below).

If the ToupTek SDK finds no camera, try AmScope's own SDK instead:
replace "toupcam" with "amcam" and "Toupcam" with "Amcam" throughout.
"""
import subprocess
import sys
import threading
import time

from pathlib import Path
sys.path.insert(0, str(Path.home() / "pi"))  # toupcam.py + libtoupcam.so live in ~/pi
import toupcam

DEVICE = "/dev/video10"   # must match video_nr= used when loading v4l2loopback
RES_INDEX = None          # None = camera default; set to an index printed below for a smaller size
BINNING = 1               # add up NxN pixels for ~N*N times the brightness (from full res); 1 = off
FPS = 15                  # rate frames are sent to DEVICE, even if the camera is slower
AWB_DELAY = 3             # seconds after the first frame to run auto white balance (lets exposure settle)


def main():
    cams = toupcam.Toupcam.EnumV2()
    if not cams:
        sys.exit("No camera found. Check the udev rule, replug the camera, or try the AmScope SDK.")
    info = cams[0]
    print("Using:", info.displayname)

    cam = toupcam.Toupcam.Open(info.id)
    if cam is None:
        sys.exit("Could not open camera (permissions? try the udev rule or run with sudo once to test).")

    # List available resolutions
    for i in range(info.model.preview):
        r = info.model.res[i]
        print(f"  resolution {i}: {r.width}x{r.height}")
    if RES_INDEX is not None:
        cam.put_eSize(RES_INDEX)
    elif BINNING > 1:
        cam.put_eSize(0)
    if BINNING > 1:
        cam.put_Option(toupcam.TOUPCAM_OPTION_BINNING, BINNING)
        # Auto exposure meters the image before binning, so aim it lower to match
        cam.put_AutoExpoTarget(max(toupcam.TOUPCAM_AETARGET_MIN, toupcam.TOUPCAM_AETARGET_DEF // BINNING ** 2))

    cam.put_Option(toupcam.TOUPCAM_OPTION_BYTEORDER, 0)  # 0 = RGB order
    cam.put_AutoExpoEnable(True)

    w, h = cam.get_FinalSize()  # size after binning
    stride = toupcam.TDIBWIDTHBYTES(w * 24)  # rows are padded to 4-byte boundaries
    row = w * 3
    buf = bytes(stride * h)
    print(f"Streaming {w}x{h} to {DEVICE}")

    ff = subprocess.Popen(
        ["ffmpeg", "-loglevel", "error",
         "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{w}x{h}", "-framerate", str(FPS), "-i", "-",
         "-f", "v4l2", "-pix_fmt", "yuyv422", DEVICE],
        stdin=subprocess.PIPE,
    )

    ready = threading.Event()
    failed = threading.Event()

    def on_event(evt, ctx):
        if evt == toupcam.TOUPCAM_EVENT_IMAGE:
            ready.set()
        elif evt in (toupcam.TOUPCAM_EVENT_ERROR, toupcam.TOUPCAM_EVENT_DISCONNECTED):
            failed.set()
            ready.set()

    cam.StartPullModeWithCallback(on_event, None)

    # White balance runs once automatically, then again whenever Enter is pressed.
    # It balances on whatever is in view, so it works best on a plain bright area.
    rebalance = threading.Event()

    def read_keys():
        for _ in sys.stdin:
            rebalance.set()

    threading.Thread(target=read_keys, daemon=True).start()
    print("Press Enter to redo white balance (point at a plain bright area first).")
    awb_at = None

    # Viewers like VLC show green when the feed stalls, and with long exposures the
    # camera can be slower than 1 fps. So send FPS frames/s to the loopback no matter
    # what, repeating the latest camera frame. Mid-gray until the first one arrives.
    frame = bytes([128]) * (row * h)
    last_new = last_status = time.monotonic()
    try:
        while True:
            if ready.wait(1 / FPS):
                ready.clear()
                if failed.is_set():
                    sys.exit("Camera error or disconnect.")
                cam.PullImageV2(buf, 24, None)
                if stride == row:
                    frame = bytes(buf)
                else:
                    mv = memoryview(buf)
                    frame = b"".join(mv[i * stride:i * stride + row] for i in range(h))
                last_new = time.monotonic()
                if awb_at is None:
                    awb_at = last_new + AWB_DELAY
            elif time.monotonic() - last_new > 10:
                sys.exit("No frames from the camera for 10 s, giving up.")
            ff.stdin.write(frame)

            if rebalance.is_set() or (awb_at is not None and time.monotonic() >= awb_at):
                rebalance.clear()
                awb_at = float("inf")
                cam.AwbOnce()
                print("White balance adjusting...", flush=True)

            if time.monotonic() - last_status > 2:
                last_status = time.monotonic()
                sample = frame[::997]
                r, g, b = (sum(frame[c::3 * 997]) / len(frame[c::3 * 997]) for c in range(3))
                temp, tint = cam.get_TempTint()
                print(f"brightness {sum(sample) / len(sample):5.1f}/255  "
                      f"exposure {cam.get_ExpoTime() / 1000:.0f} ms  gain {cam.get_ExpoAGain() / 100:.1f}x  "
                      f"RGB {r:.0f}/{g:.0f}/{b:.0f}  temp {temp} tint {tint}", flush=True)
    except (KeyboardInterrupt, BrokenPipeError):
        pass
    finally:
        cam.Close()
        try:
            ff.stdin.close()
        except Exception:
            pass
        ff.wait()


if __name__ == "__main__":
    main()
