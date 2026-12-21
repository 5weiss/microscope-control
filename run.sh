#!/bin/sh
# Start the microscope app, then open http://localhost:8000
cd "$(dirname "$0")" && exec ./venv/bin/python app.py "$@"
