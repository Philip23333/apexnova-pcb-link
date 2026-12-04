#!/usr/bin/env bash
# Install only the simulation media agent. Does not restart flight, relay, camera viewer or backend services.
set -euo pipefail
sim_root=${DRONE_DEPLOY_ROOT:-/srv/apexnova/drone-sim}
test -f "$sim_root/platform-camera/device-media.py"
test -f "$sim_root/platform-camera/camera_config.py"
test -f "$sim_root/platform-camera/gimbal-control.py"
test -f "$sim_root/workspace/ardupilot-gazebo/config/fleet/runtime.json"
command -v ffmpeg >/dev/null
command -v ffprobe >/dev/null
python3 - "$sim_root" <<'PY'
import json, os, secrets, subprocess, sys
from pathlib import Path
root = Path(sys.argv[1])
runtime = json.loads((root/'workspace/ardupilot-gazebo/config/fleet/runtime.json').read_text())
for vehicle in runtime['vehicles']:
    script = f"import json,urllib.request; print(json.load(urllib.request.urlopen('http://127.0.0.1:{vehicle['ui_port']}/api/state',timeout=5))['state']['payload']['armed'])"
    armed = subprocess.check_output(['docker','exec','apexnova-drone-sim','python3','-c',script],text=True).strip()
    if armed != 'False':
        raise SystemExit('Wait for all simulation aircraft to land and disarm before installation')
token = root/'platform-camera/device-media.token'
if not token.exists():
    token.write_text(secrets.token_urlsafe(48))
os.chmod(token, 0o600)
config = dict(record_dir=str(root/'media/device'), token_file=str(token), camera=runtime['camera'], vehicles=runtime['vehicles'])
path = root/'platform-camera/device-media-config.json'
path.write_text(json.dumps(config, indent=2))
os.chmod(path, 0o600)
unit = Path.home()/'.config/systemd/user/apexnova-drone-device-media.service'
unit.parent.mkdir(parents=True, exist_ok=True)
unit.write_text(f'''[Unit]
Description=Gazebo device-local recording and photo capture
After=default.target
[Service]
Type=simple
ExecStart=/usr/bin/python3 -u {root}/platform-camera/device-media.py --config {path}
Restart=on-failure
RestartSec=3
TimeoutStopSec=45
UMask=0077
[Install]
WantedBy=default.target
''')
PY
cp "$sim_root/platform-camera/gimbal-control.py" "$sim_root/workspace/ardupilot-gazebo/config/platform-camera/gimbal-control.py"
systemctl --user daemon-reload
systemctl --user enable apexnova-drone-device-media.service
systemctl --user restart apexnova-drone-device-media.service
systemctl --user is-active apexnova-drone-device-media.service
