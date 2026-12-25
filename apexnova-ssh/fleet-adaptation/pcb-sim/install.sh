#!/usr/bin/env bash
set -euo pipefail
root=${DRONE_DEPLOY_ROOT:-/srv/apexnova/drone-sim}
container=apexnova-drone-sim
inside=/home/sim/ardupilot-gazebo
target=$root/workspace/ardupilot-gazebo/pcb-sim
legacy_args=""
if [[ -n "${PCB_SIM_DEVICE:-}" ]]; then
    [[ "$PCB_SIM_DEVICE" =~ ^SIM[0-9]+$ ]]
    legacy_args+=" --device $PCB_SIM_DEVICE"
fi
if [[ -n "${PCB_SIM_SITL_PORT:-}" ]]; then
    [[ "$PCB_SIM_SITL_PORT" =~ ^[0-9]+$ ]]
    legacy_args+=" --sitl-port $PCB_SIM_SITL_PORT"
fi
if [[ -n "${PCB_SIM_BIND:-}" ]]; then
    [[ "$PCB_SIM_BIND" =~ ^[A-Za-z0-9_.:-]+$ ]]
    legacy_args+=" --host $PCB_SIM_BIND"
fi
docker exec "$container" "$inside/venv/bin/python" -c 'import pymavlink'
docker exec "$container" /usr/bin/python3 -c 'from gz.transport13 import Node; from PIL import Image'
install -d -m 700 "$target"
if [[ ! -s "$target/token" ]]; then
    (umask 077; python3 -c 'import secrets; print(secrets.token_urlsafe(48))' > "$target/token")
fi
for package in pcb pcb_board tools; do
    install -d "$target/$package"
    install -m 644 "$root"/pcb-sim/"$package"/*.py "$target/$package"
done
install -d "$target/pcb/presets"
install -m 644 "$root"/pcb-sim/pcb/presets/*.json "$target/pcb/presets/"
install -m 644 "$root/pcb-sim/pcb_board/j14_messages.json" "$target/pcb_board/j14_messages.json"
profile=conf/task-scheduler.json
if [[ -f "$target/config.json" && ! -f "$target/$profile" ]]; then
    profile=config.json # Existing installations keep their explicit legacy profile until migrated.
else
    install -d "$target/conf"
    install -m 644 "$root/pcb-sim/conf/README.md" "$target/conf/README.md"
    install -d "$target/conf/examples/c12"
    install -m 644 "$root"/pcb-sim/conf/examples/c12/*.json "$target/conf/examples/c12/"
    for module in task-scheduler waypoint-execution scheduler-logging; do
        if [[ ! -e "$target/conf/$module.json" ]]; then
            install -m 644 "$root/pcb-sim/conf/$module.json" "$target/conf/$module.json"
        fi
    done
fi
install -m 644 "$root"/pcb-sim/*.py "$target"
install -d "$HOME/.config/systemd/user"
cat > "$HOME/.config/systemd/user/apexnova-pcb-sim.service" <<EOF
[Unit]
Description=PCB mission scheduler for ArduCopter SITL

[Service]
ExecStart=/usr/bin/docker exec -e GZ_PARTITION=stage-ardupilot-server-20261102 -e GZ_IP=127.0.0.1 $container $inside/venv/bin/python -u $inside/pcb-sim/server.py --config $inside/pcb-sim/$profile$legacy_args
Restart=always
RestartSec=3
ExecStop=/usr/bin/docker exec $container pkill -TERM -f ^$inside/venv/bin/python\\ -u\\ $inside/pcb-sim/server.py

[Install]
WantedBy=default.target
EOF
systemctl --user daemon-reload
systemctl --user enable apexnova-pcb-sim.service
systemctl --user restart apexnova-pcb-sim.service
systemctl --user is-active apexnova-pcb-sim.service
