"""Authenticated task channel and durable run journal for one PCB."""
import argparse
import hmac
import json
import os
import re
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from arrival import DEFAULT_CONFIG
from c12 import C12Camera, device_target
from configuration import load_service
from mission import CameraLink, Mission, validate
from pcb_log import PcbLog


RUN_PATH = re.compile(r'/runs/([a-f0-9-]{36})(?:/photos/([a-f0-9-]{36}))?')
TERMINAL = {'SUCCEEDED', 'FAILED'}


class Registry:
    def __init__(self, settings, open_flight, open_camera, preflight, journal=None):
        self.vehicle, self.root = settings.vehicle, settings.data
        self.max_waypoints = settings.max_waypoints
        self.arrival = settings.arrival
        self.open_flight, self.open_camera = open_flight, open_camera
        self.preflight = preflight
        self.journal = journal
        self.real_gimbal = settings.gimbal['mode'] == 'real'
        self.pose_wait_s = settings.gimbal['c12']['pose_wait_s'] if self.real_gimbal else 8
        self.capture_wait_s = settings.gimbal['c12']['capture_wait_s'] if self.real_gimbal else 3
        root = self.root
        self.lock = threading.RLock()
        self.runs = {}
        self.active = None
        root.mkdir(parents=True, exist_ok=True)
        interrupted = []
        for path in root.glob('*/run.json'):
            run = json.loads(path.read_text(encoding='utf-8'))
            run_id = run['pack']['run_id']
            self.runs[run_id] = run
            if run['status'] not in TERMINAL:
                interrupted.append(run_id)
        if interrupted:
            self.active = interrupted[0]
            threading.Thread(target=self.recover, args=(interrupted, settings.gimbal), daemon=True).start()

    def recover(self, interrupted, gimbal):
        try:
            for run_id in interrupted:
                run = self.runs[run_id]
                recorded = {photo['capture_id'] for photo in run['photos']}
                for pending in tuple(run['events']):
                    if pending['type'] != 'MEDIA_PENDING' or pending['capture_id'] in recorded:
                        continue
                    photo = {key: value for key, value in pending.items() if key not in {'type', 'id', 'at'}}
                    try:
                        if gimbal['mode'] != 'real':
                            raise RuntimeError('当前服务配置没有 C12 原图通道')
                        self.event(run_id, 'PHOTO', **C12Camera.fetch_photo(gimbal['c12'], self.root / run_id, photo))
                    except (OSError, RuntimeError) as error:
                        self.event(run_id, 'MEDIA_FAILED', **photo, reason=str(error) or type(error).__name__)
                self.event(run_id, 'FAILED', reason='PCB 进程在任务期间重启', flight_result='UNKNOWN')
        finally:
            with self.lock:
                self.active = None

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
            if self.journal:
                self.journal.record('mission', kind, 'LOCAL', details, execution_id=run_id,
                                    action_id=details.get('action_id', details.get('capture_id')),
                                    event_id=events[-1]['id'])

    def start(self, pack):
        run_id = pack['run_id']
        with self.lock:
            if existing := self.runs.get(run_id):
                if existing['pack'] != pack:
                    raise Conflict('运行 ID 已用于其他任务包')
                return existing
            singles, segments = validate(pack, self.vehicle['device_id'], self.max_waypoints)
            if self.active:
                raise Conflict('该设备正在执行 PCB 任务')
            self.preflight(singles, segments)
            directory = self.root / run_id
            directory.mkdir()
            self.runs[run_id] = dict(pack=pack, status='QUEUED', events=[], photos=[])
            self.event(run_id, 'QUEUED')
            self.active = run_id

            def execute():
                try:
                    Mission(pack, directory, lambda kind, **details: self.event(run_id, kind, **details),
                            singles, segments, self.arrival, lambda: self.open_flight(run_id), self.open_camera,
                            self.pose_wait_s, self.capture_wait_s, self.real_gimbal).execute()
                finally:
                    with self.lock:
                        self.active = None

            threading.Thread(target=execute, daemon=True).start()
            return self.runs[run_id]


class Conflict(Exception):
    pass


class Unavailable(Exception):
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
            except Unavailable as error:
                self.respond(503, {'error': str(error)})
            except (KeyError, AttributeError, ValueError, TypeError) as error:
                self.respond(400, {'error': str(error)})

    return Handler


def build_registry(settings, journal=None):
    def preflight(singles, segments):
        if settings.flight['mode'] == 'real':
            raise Unavailable('真实飞行任务通道已锁定')
        if settings.gimbal['mode'] == 'real':
            config = settings.gimbal['c12']
            for target in singles.values():
                device_target(target, config)
            for segment in segments.values():
                if 'pose' in segment:
                    device_target(segment['pose'], config)
            try:
                C12Camera.check(config)
            except (OSError, RuntimeError) as error:
                raise Unavailable(f'C12 板端未就绪：{error}') from error

    def open_flight(run_id=None):
        if settings.flight['mode'] != 'simulation':
            raise Unavailable('真实飞行任务通道已锁定')
        from flight import Flight
        args = (settings.sitl_port, settings.vehicle['sysid'], settings.flight['heartbeat_max_age_s'])
        return Flight(*args, journal=journal, run_id=run_id) if journal else Flight(*args)

    def open_camera(directory, event):
        if settings.gimbal['mode'] == 'real':
            return C12Camera(settings.gimbal['c12'], directory, event)
        return CameraLink(settings.gimbal, directory)

    return Registry(settings, open_flight, open_camera, preflight, journal)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--runtime', type=Path)
    parser.add_argument('--device')
    parser.add_argument('--sitl-port', type=int)
    parser.add_argument('--data', type=Path)
    parser.add_argument('--token-file', type=Path)
    parser.add_argument('--config', type=Path, default=DEFAULT_CONFIG)
    parser.add_argument('--host')
    parser.add_argument('--port', type=int)
    args = parser.parse_args()
    try:
        settings = load_service(args)
    except (OSError, KeyError, TypeError, ValueError) as error:
        parser.error(f'{args.config}: {error}')
    os.umask(0o077)
    token = settings.token_file.read_bytes().strip()
    if len(token) < 32:
        raise ValueError('任务通道令牌无效')
    journal = PcbLog(settings.vehicle['device_id'], settings.logging['spool'], settings.logging)
    try:
        registry = build_registry(settings, journal)
        if (telemetry_port := settings.logging['sitl_telemetry_port']) is not None:
            from flight import observe_sitl
            threading.Thread(target=observe_sitl, args=(telemetry_port, settings.vehicle['sysid'],
                             settings.flight['heartbeat_max_age_s'], journal, lambda: registry.active is None),
                             daemon=True).start()
        ThreadingHTTPServer((settings.host, settings.port), handler(registry, token)).serve_forever()
    finally:
        journal.close()


if __name__ == '__main__':
    main()
