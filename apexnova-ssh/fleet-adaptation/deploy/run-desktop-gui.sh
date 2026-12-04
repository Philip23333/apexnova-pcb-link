#!/usr/bin/env bash
set -euo pipefail
source /opt/server-deploy/env.server.sh
export QT_QPA_PLATFORM=xcb
export QT_X11_NO_MITSHM=1
exec python3 /opt/server-deploy/fleet-gui.py
