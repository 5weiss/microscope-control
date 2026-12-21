# Microscope control

An AmScope ME520 microscope with an MU900 camera, connected to a Raspberry Pi 5.
An Arduino Nano drives three stepper motors: two pan the stage, one turns the focus.
A web app on the Pi shows the live picture next to the controls, with autofocus,
snapshots, picture settings and a photo gallery.

## Files

- `app.py`: the web app (FastAPI). Talks to the camera through the ToupTek SDK and to the Nano over USB serial.
- `index.html`: the page the app serves.
- `stage_controller/stage_controller.ino`: Nano firmware for the three motors.
- `WIRING.md`: how to wire the Nano, the A4988 drivers and the motors.
- `run.sh`: starts the app.
- `upload.sh`: compiles the firmware and uploads it to the Nano with arduino-cli.
- `tools/amscope_loopback.py`: streams the camera into a v4l2loopback device (`/dev/video10`) so other programs see it as a webcam. The app falls back to this device if it can't open the camera directly.
- `tools/lightmeter.py`: prints how much light reaches the sensor at a fixed exposure, for checking the light path.

## Running it

```sh
./run.sh                    # then open http://localhost:8000
./run.sh --host 0.0.0.0     # reachable from other devices on the network
```

`run.sh` uses the Python environment in `venv/` (not in the repo). The app expects
`toupcam.py` and `libtoupcam.so` from the ToupTek SDK in `~/pi`, and saves snapshots
to `~/Pictures/microscope`.

The scripts in `tools/` also load the SDK from `~/pi`, and `~/pi` has links to them, so
`~/pi/amscope_loopback.py` and `~/pi/lightmeter.py` still work.

## Still to do

- Set the motor current.
- Decide whether to use TT motors for panning.
- Find out why no light reached the camera on December 16.
