#!/bin/sh
# Compile stage_controller.ino and upload it to the Nano.
# Needs arduino-cli:  curl -fsSL https://raw.githubusercontent.com/arduino/arduino-cli/master/install.sh | BINDIR=~/.local/bin sh
set -e
PORT=${1:-/dev/ttyUSB0}
CLI=$(command -v arduino-cli || echo ~/.local/bin/arduino-cli)
SKETCH="$(dirname "$0")/stage_controller"
"$CLI" core list | grep -q '^arduino:avr' || { "$CLI" core update-index && "$CLI" core install arduino:avr; }
"$CLI" compile --fqbn arduino:avr:nano "$SKETCH"
# Clone Nanos (CH340 chip) usually have the old bootloader; try that first, then the new one.
"$CLI" upload -p "$PORT" --fqbn arduino:avr:nano:cpu=atmega328old "$SKETCH" \
  || "$CLI" upload -p "$PORT" --fqbn arduino:avr:nano "$SKETCH"
echo "Uploaded. Close the app first next time if the port is busy."
