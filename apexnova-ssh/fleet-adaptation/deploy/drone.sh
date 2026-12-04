#!/usr/bin/env bash
set -euo pipefail
root=/srv/apexnova/drone-sim
action="${1:-status}"
case "$action" in
 start) exec python3 "$root/deploy/fleet.py" start ;;
 desktop) exec python3 "$root/deploy/fleet.py" start --desktop ;;
 apply|restart) exec python3 "$root/deploy/fleet.py" apply "${@:2}" ;;
 stop|status|validate) exec python3 "$root/deploy/fleet.py" "$action" ;;
 heartbeat) exec python3 "$root/deploy/fleet.py" status ;;
 logs) docker exec apexnova-drone-sim bash -lc 'cd "$(cat /home/sim/ardupilot-gazebo/run/latest.txt)"; tail -n 30 ./*.log' ;;
 *) printf 'Usage: %s {start|desktop|apply [--desktop]|stop|status|validate|logs}\n' "$0" >&2; exit 2 ;;
esac
