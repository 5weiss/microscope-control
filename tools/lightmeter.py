#!/usr/bin/env python3
"""
Live light meter for the microscope camera: prints how much light reaches the
sensor, using a fixed exposure so readings are comparable. Ctrl+C to quit.
Don't run this while amscope_loopback.py is running (only one can use the camera).
"""
import sys
import threading

from pathlib import Path
sys.path.insert(0, str(Path.home() / "pi"))  # toupcam.py + libtoupcam.so live in ~/pi
import toupcam

EXPO_US = 50000   # fixed 50 ms exposure
GAIN = 100        # 1x gain


def main():
    cams = toupcam.Toupcam.EnumV2()
    if not cams:
        sys.exit("No camera found.")
    cam = toupcam.Toupcam.Open(cams[0].id)
    cam.put_eSize(2)
    cam.put_Option(toupcam.TOUPCAM_OPTION_RAW, 1)  # raw sensor values, no processing
    w, h = cam.get_Size()
    buf = bytes(w * h)

    ready = threading.Event()
    try:
        cam.StartPullModeWithCallback(lambda evt, ctx: ready.set() if evt == toupcam.TOUPCAM_EVENT_IMAGE else None, None)
    except toupcam.HRESULTException:
        cam.Close()
        sys.exit("Camera is busy: close amscope_loopback.py / ToupLite first (Ctrl+C in its terminal).")
    cam.put_AutoExpoEnable(0)
    cam.put_ExpoTime(EXPO_US)
    cam.put_ExpoAGain(GAIN)
    print("Brightness 0-255 (about 2 = pitch dark, 255 = saturated)")
    try:
        while True:
            if not ready.wait(5):
                sys.exit("No frames for 5 s.")
            ready.clear()
            cam.PullImageV2(buf, 8, None)
            sample = buf[::13]
            mean = sum(sample) / len(sample)
            print(f"\r{mean:6.1f} |{'#' * int(mean / 255 * 50):<50}|", end="", flush=True)
    except KeyboardInterrupt:
        print()
    finally:
        cam.Close()


if __name__ == "__main__":
    main()
