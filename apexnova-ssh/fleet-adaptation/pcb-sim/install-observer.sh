#!/usr/bin/env bash
set -euo pipefail

root=${DRONE_DEPLOY_ROOT:-/srv/apexnova/drone-sim}
source_dir=$root/pcb-sim
runs=$root/workspace/ardupilot-gazebo/pcb-sim/runs
units=${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user
test -d "$runs"
install -d "$units"
cat > "$units/apexnova-pcb-observer.service" <<EOF
[Unit]
Description=Read-only PCB simulation observer

[Service]
ExecStart=/usr/bin/python3 -u "$source_dir/observer.py" --data "$runs"
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
EOF
systemctl --user daemon-reload
systemctl --user enable apexnova-pcb-observer.service
systemctl --user restart apexnova-pcb-observer.service
systemctl --user is-active apexnova-pcb-observer.service
