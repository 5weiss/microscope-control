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

## Running it

```sh
./run.sh                    # then open http://localhost:8000
./run.sh --host 0.0.0.0     # reachable from other devices on the network
```

`run.sh` uses the Python environment in `venv/` (not in the repo). The app expects
`toupcam.py` and `libtoupcam.so` from the ToupTek SDK in `~/pi`, and saves snapshots
to `~/Pictures/microscope`.

## Still to do

- Set the motor current.
- Decide whether to use TT motors for panning.
- Find out why no light reached the camera on December 16.
