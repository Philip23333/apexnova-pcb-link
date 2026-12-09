"""Authenticated task channel and durable run journal for one simulation aircraft."""
import argparse
import hmac
import json
import os
import re
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from arrival import DEFAULT_CONFIG, load_config
from mission import Mission, validate


RUN_PATH = re.compile(r'/runs/([a-f0-9-]{36})(?:/photos/([a-f0-9-]{36}))?')
TERMINAL = {'SUCCEEDED', 'FAILED'}


class Registry:
    def __init__(self, vehicle, port, root, max_waypoints, arrival):
        self.vehicle, self.port, self.root = vehicle, port, root
        self.max_waypoints = max_waypoints
        self.arrival = arrival
        self.lock = threading.RLock()
        self.runs = {}
        self.active = None
        root.mkdir(parents=True, exist_ok=True)
        for path in root.glob('*/run.json'):
            run = json.loads(path.read_text())
            run_id = run['pack']['run_id']
            self.runs[run_id] = run
            if run['status'] not in TERMINAL:
                self.event(run_id, 'FAILED', reason='PCB 进程在任务期间重启')

    def event(self, run_id, kind, **details):
        with self.lock:
            run = self.runs[run_id]
            events = run['events']
            events.append(dict(id=len(events) + 1, type=kind, at=datetime.now(timezone.utc).isoformat(), **details))
            if kind in ('ACCEPTED', 'TAKEOFF', 'REPOSITION', 'ARRIVED', 'FINISHING', *TERMINAL):
                run['status'] = kind
            if kind == 'PHOTO':
                run['photos'].append(events[-1])
            temporary = self.root / run_id / 'run.tmp'
            temporary.write_text(json.dumps(run, ensure_ascii=False), encoding='utf-8')
            temporary.replace(temporary.with_suffix('.json'))

    def start(self, pack):
        run_id = pack['run_id']
        with self.lock:
            if existing := self.runs.get(run_id):
                if existing['pack'] != pack:
                    raise Conflict('运行 ID 已用于其他任务包')
                return existing
            validate(pack, self.vehicle['device_id'], self.max_waypoints)
            if self.active:
                raise Conflict('该仿真机正在执行 PCB 任务')
            directory = self.root / run_id
            directory.mkdir()
            self.runs[run_id] = dict(pack=pack, status='QUEUED', events=[], photos=[])
            self.event(run_id, 'QUEUED')
            self.active = run_id

            def execute():
                try:
                    Mission(pack, self.vehicle, self.port, directory,
                            lambda kind, **details: self.event(run_id, kind, **details),
                            self.max_waypoints, self.arrival).execute()
                finally:
                    with self.lock:
                        self.active = None

            threading.Thread(target=execute, daemon=True).start()
            return self.runs[run_id]


class Conflict(Exception):
    pass


def handler(registry, token):
    class Handler(BaseHTTPRequestHandler):
        def data(self, status, data, media_type='application/json'):
            self.send_response(status)
            self.send_header('Content-Type', media_type)
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(data)

        def respond(self, status, value):
            self.data(status, json.dumps(value, ensure_ascii=False).encode())

        def authenticated(self):
            auth = self.headers.get('Authorization', '').encode()
            if hmac.compare_digest(auth, b'Bearer ' + token):
                return True
            self.respond(401, {'error': '认证失败'})
            return False

        def do_GET(self):
            if not self.authenticated():
                return
            if self.path == '/device':
                self.respond(200, {key: registry.vehicle[key] for key in ('device_id', 'home')})
                return
            route = RUN_PATH.fullmatch(self.path)
            with registry.lock:
                run = registry.runs.get(route[1]) if route else None
                if not run:
                    self.respond(404, {'error': '运行不存在'})
                elif route[2] is None:
                    self.respond(200, run)
                elif any(p['capture_id'] == route[2] for p in run['photos']):
                    photo = registry.root / route[1] / (route[2] + '.jpg')
                    self.data(200, photo.read_bytes(), 'image/jpeg')
                else:
                    self.respond(404, {'error': '成片不存在'})

        def do_POST(self):
            if not self.authenticated():
                return
            if self.path != '/runs':
                self.respond(404, {'error': '任务接口不存在'})
                return
            try:
                length = int(self.headers.get('Content-Length', 0))
                if not 0 < length <= 128 * 1024:
                    raise ValueError('任务包大小无效')
                body = json.loads(self.rfile.read(length))
                run = registry.start(body['mission_pack'])
                with registry.lock:
                    self.respond(200, run)
            except Conflict as error:
                self.respond(409, {'error': str(error)})
            except (KeyError, AttributeError, ValueError, TypeError) as error:
                self.respond(400, {'error': str(error)})

    return Handler


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--runtime', type=Path, required=True)
    parser.add_argument('--device', required=True)
    parser.add_argument('--sitl-port', type=int, required=True)
    parser.add_argument('--data', type=Path, required=True)
    parser.add_argument('--token-file', type=Path, required=True)
    parser.add_argument('--config', type=Path, default=DEFAULT_CONFIG)
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=9491)
    args = parser.parse_args()
    try:
        max_waypoints, arrival = load_config(args.config)
    except (OSError, KeyError, ValueError) as error:
        parser.error(f'{args.config}: {error}')
    os.umask(0o077)
    token = args.token_file.read_bytes().strip()
    if len(token) < 32:
        raise ValueError('任务通道令牌无效')
    vehicle = next(v for v in json.loads(args.runtime.read_text())['vehicles'] if v['device_id'] == args.device)
    if not args.device.startswith('SIM') or args.sitl_port == vehicle['sitl_port']:
        raise ValueError('任务通道仅允许接入独立的仿真端点')
    registry = Registry(vehicle, args.sitl_port, args.data, max_waypoints, arrival)
    ThreadingHTTPServer((args.host, args.port), handler(registry, token)).serve_forever()


if __name__ == '__main__':
    main()
