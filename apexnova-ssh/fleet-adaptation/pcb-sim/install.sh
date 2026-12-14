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
install -m 644 "$root/pcb-sim/pcb/defaults.json" "$root/pcb-sim/pcb/logging.json" "$target/pcb/"
install -m 644 "$root/pcb-sim/pcb_board/j14_messages.json" "$target/pcb_board/j14_messages.json"
install -d "$target/tools/observer"
install -m 644 "$root"/pcb-sim/tools/observer/* "$target/tools/observer"
if [[ ! -e "$target/config.json" ]]; then
    install -m 644 "$root/pcb-sim/config.json" "$target/config.json"
fi
if [[ ! -e "$target/logging.json" ]]; then
    install -m 644 "$root/pcb-sim/logging.json" "$target/logging.json"
fi
install -m 644 "$root"/pcb-sim/*.py "$target"
install -d "$HOME/.config/systemd/user"
cat > "$HOME/.config/systemd/user/apexnova-pcb-sim.service" <<EOF
[Unit]
Description=PCB mission scheduler for ArduCopter SITL

[Service]
ExecStart=/usr/bin/docker exec -e GZ_PARTITION=stage-ardupilot-server-20261102 -e GZ_IP=127.0.0.1 $container $inside/venv/bin/python -u $inside/pcb-sim/server.py --config $inside/pcb-sim/config.json$legacy_args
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
