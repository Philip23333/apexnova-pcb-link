#!/usr/bin/env bash
set -euo pipefail
root=/srv/apexnova/drone-sim
name=apexnova-drone-gui
core=apexnova-drone-sim
image=apexnova/drone-sim:harmonic-8.15.0-20261102
action=${1:-status}
case "$action" in
 start)
  display=${DRONE_DISPLAY:-:1}
  source_auth=${DRONE_XAUTHORITY:-/run/user/1000/gdm/Xauthority}
  test -r "$source_auth"
  DISPLAY="$display" XAUTHORITY="$source_auth" xdpyinfo >/dev/null
  mkdir -p "$root/desktop/auth" "$root/desktop/cache" "$root/desktop/gz"
  chmod 700 "$root/desktop" "$root/desktop/auth"
  mkdir -p "$root/desktop/cache/fleet-view"
  if [ ! -r "$root/desktop/cache/fleet-view/NotoSansCJK-Regular.ttc" ]; then
   view_font=$(fc-match -f '%{file}' 'Noto Sans CJK SC')
   if [ -r "$view_font" ]; then cp "$view_font" "$root/desktop/cache/fleet-view/NotoSansCJK-Regular.ttc"; fi
  fi
  auth_tmp=$(mktemp "$root/desktop/auth/.Xauthority.XXXXXX")
  trap 'rm -f "$auth_tmp"' EXIT
  xauth -f "$source_auth" nlist "$display" | sed 's/^..../ffff/' | xauth -f "$auth_tmp" nmerge -
  test -s "$auth_tmp"
  chmod 600 "$auth_tmp"
  mv "$auth_tmp" "$root/desktop/auth/Xauthority"
  if [ "$(docker inspect --format '{{.State.Running}}' "$core")" != true ]; then docker start "$core" >/dev/null; fi
  if ! docker exec "$core" bash /home/sim/ardupilot-gazebo/scripts/sim.sh status | python3 -c 'import json,sys; s=json.load(sys.stdin); sys.exit(0 if all(s.get(n,{}).get("alive") for n in ("gazebo-server","sitl")) else 1)'; then
   bash "$root/deploy/drone.sh" start
  fi
  if docker container inspect "$name" >/dev/null 2>&1; then
   test "$(docker inspect --format '{{.Config.Image}}' "$name")" = "$image"
   test "$(docker inspect --format '{{index .Config.Labels "com.apexnova.drone.desktop"}}' "$name")" = 20261102
   test "$(docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$name" | sed -n 's/^DISPLAY=//p')" = "$display"
   docker start "$name" >/dev/null
  else
   docker run -d --name "$name" --restart=no --init --cpus=2 --memory=4g --memory-swap=4g --pids-limit=512 --shm-size=512m \
    --label com.apexnova.drone.desktop=20261102 --device=nvidia.com/gpu=all \
    --group-add "$(stat -c %g /dev/dri/renderD128)" --network="container:$core" \
    -e "DISPLAY=$display" -e XAUTHORITY=/opt/desktop-auth/Xauthority \
    --mount type=bind,src=/tmp/.X11-unix,dst=/tmp/.X11-unix,readonly \
    --mount "type=bind,src=$root/desktop/auth,dst=/opt/desktop-auth,readonly" \
    --mount "type=bind,src=$root/workspace/ardupilot-gazebo,dst=/home/sim/ardupilot-gazebo,readonly" \
    --mount "type=bind,src=$root/deploy,dst=/opt/server-deploy,readonly" \
    --mount "type=bind,src=$root/desktop/cache,dst=/home/sim/.cache" \
    --mount "type=bind,src=$root/desktop/gz,dst=/home/sim/.gz" \
    "$image" bash /opt/server-deploy/run-desktop-gui.sh
  fi
  python3 "$root/deploy/desktop-view.py" --display "$display" --xauthority "$source_auth"
  printf 'Gazebo configured observation layout enabled on server desktop %s.\n' "$display"
  ;;
 reload)
  test "$(docker inspect --format '{{index .Config.Labels "com.apexnova.drone.desktop"}}' "$name")" = 20261102
  docker restart --timeout 10 "$name" >/dev/null
  python3 "$root/deploy/desktop-view.py" --display "${DRONE_DISPLAY:-:1}" --xauthority "${DRONE_XAUTHORITY:-/run/user/1000/gdm/Xauthority}"
  ;;
 stop)
  if docker container inspect "$name" >/dev/null 2>&1; then
   test "$(docker inspect --format '{{index .Config.Labels "com.apexnova.drone.desktop"}}' "$name")" = 20261102
   docker stop --time 15 "$name"
  fi
  ;;
 status)
  docker ps -a --filter "name=^/${name}$" --format '{{.Names}} {{.Status}}'
  ;;
 logs) docker logs --tail 100 "$name" ;;
 *) printf 'Usage: bash %s/deploy/desktop.sh {start|reload|stop|status|logs}\n' "$root" >&2; exit 2 ;;
esac
