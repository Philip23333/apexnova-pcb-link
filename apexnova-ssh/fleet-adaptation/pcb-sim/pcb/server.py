"""Authenticated task channel and durable run journal for one PCB."""
import argparse
import hmac
import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .arrival import DEFAULT_CONFIG
from .c12 import C12Camera, device_target
from .configuration import load_service
from .config_model import split_profile
from .dashboard_config import DashboardConfig, decode, load_modules
from .mission import Mission, MissionDeps, RunContext, validate
from .camera_port import ConfiguredCameraFactory
from .pcb_log import PcbLog
from .j14 import J14Telemetry
from . import motor_photo_test, recording, media_storage


MAX_REQUEST_BYTES = 128 * 1024
MIN_TOKEN_BYTES = 32
RUN_PATH = re.compile(r'/runs/([a-f0-9-]{36})(?:/photos/([a-f0-9-]{36}))?')
TERMINAL = {'SUCCEEDED', 'FAILED'}
MEDIA_ISSUES = {'MISSED', 'MEDIA_FAILED', 'CAMERA_FAILED', 'GIMBAL_FAILED', 'RECORDING_GAP'}


class Registry:
    def __init__(self, settings, create_mission, cameras, preflight, journal=None, telemetry=None):
        self.settings = settings
        profile = getattr(settings, 'media_storage', None)
        self.media_storage = media_storage.MediaStorage(profile, settings.data.parent) if profile else None
        if self.media_storage and isinstance(cameras, ConfiguredCameraFactory):
            cameras.write_guard = self.media_storage.check_write
        self.vehicle, self.root = settings.vehicle, settings.data
        self.max_waypoints = settings.max_waypoints
        self.arrival = settings.arrival
        self.create_mission, self.cameras = create_mission, cameras
        self.preflight = preflight
        self.journal = journal
        self.telemetry = telemetry
        root = self.root
        self.lock = threading.RLock()
        self.runs = {}
        self.notify = None
        self.active = None
        self.stop_requests = set()
        self.ground_evidence = None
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
            threading.Thread(target=self.recover, args=(interrupted,), daemon=True).start()

    def flight_status(self):
        with self.lock:
            inhibited = False
            if self.active or not self.telemetry or self.settings.flight['mode'] != 'real':
                self.ground_evidence = None
                return inhibited, False
            from .vkfly_state import VKFlyState
            state = VKFlyState(self.telemetry, self.settings.flight['timing'])
            if not state.ground_locked():
                self.ground_evidence = None
                return inhibited, False
            now = time.monotonic()
            stamp = min(state.heartbeat()['rx_monotonic_ns'],
                        state.message('GLOBAL_POSITION_INT', self.settings.flight['timing']['position_max_age_s'])['rx_monotonic_ns'])
            first, previous = self.ground_evidence or (stamp, stamp)
            if stamp < previous or stamp - previous > 4e9:
                first = stamp
            self.ground_evidence = (first, stamp)
            stable = (stamp - first >= self.settings.flight['ack_recovery']['ground_confirm_s'] * 1e9
                      and 0 <= now - stamp / 1e9 <= 2)
            return inhibited, stable

    def stop(self, run_id):
        with self.lock:
            run = self.runs.get(run_id)
            if run is None:
                raise ValueError('运行不存在')
            if run['status'] not in TERMINAL and self.active == run_id:
                self.stop_requests.add(run_id)
            return run

    def flight_command(self, request):
        with self.lock:
            if self.active:
                raise Conflict('PCB 任务执行期间无法下发观测页指令')
            if self.telemetry is None:
                raise Unavailable('J14 飞控通道未启用')
            if self.journal:
                self.journal.record('j14', 'DASHBOARD_COMMAND', 'LOCAL', request)
            result = self.telemetry.command(request)
            if self.journal:
                self.journal.record('j14', 'DASHBOARD_COMMAND_RESULT', 'LOCAL', result)
            return result

    def recover(self, interrupted):
        try:
            for run_id in interrupted:
                run = self.runs[run_id]
                recorded = {photo['capture_id'] for photo in run['photos']}
                for pending in tuple(run['events']):
                    if pending['type'] != 'MEDIA_PENDING' or pending['capture_id'] in recorded:
                        continue
                    photo = {key: value for key, value in pending.items() if key not in {'type', 'id', 'at'}}
                    try:
                        self.event(run_id, 'PHOTO', **self.cameras.recover(media_storage.directory(self, 'photo', run_id), photo))
                    except (OSError, RuntimeError) as error:
                        self.event(run_id, 'MEDIA_FAILED', **photo, reason=str(error) or type(error).__name__)
                if run.get('pack', {}).get('payload', {}).get('record'):
                    known = {item['capture_id'] for item in run.get('videos', [])}
                    try:
                        for segment in recording.segments(media_storage.directory(self, 'video', run_id), run_id):
                            if segment['capture_id'] not in known:
                                self.event(run_id, 'VIDEO', **segment)
                    except (OSError, ValueError):
                        pass
                    self.event(run_id, 'RECORDING_GAP', reason='PCB 进程在任务期间重启')
                self.event(run_id, 'FAILED', reason='PCB 进程在任务期间重启', flight_result='UNKNOWN')
        finally:
            with self.lock:
                self.active = None

    @staticmethod
    def snapshot(run):
        if run['status'] in TERMINAL:
            return run
        return {key: value for key, value in run.items() if key != 'media_issues'}

    def event(self, run_id, kind, **details):
        with self.lock:
            run = self.runs[run_id]
            deferred = kind in MEDIA_ISSUES
            events = run.setdefault('media_issues', []) if deferred else run['events']
            related = details.pop('related_records', None)
            events.append(dict(id=len(events) + 1, type=kind, at=datetime.now(timezone.utc).isoformat(), **details))
            if kind in ('ACCEPTED', 'TAKEOFF', 'REPOSITION', 'ARRIVED', 'FINISHING', *TERMINAL):
                run['status'] = kind
            if kind == 'FAILED':
                for field in ('stop_confirmed', 'flight_finished'):
                    if field in details:
                        run[field] = details[field]
            if kind == 'PHOTO':
                run['photos'].append(events[-1])
            if kind == 'VIDEO':
                run.setdefault('videos', []).append(events[-1])
            temporary = self.root / run_id / 'run.tmp'
            temporary.write_text(json.dumps(run, ensure_ascii=False), encoding='utf-8')
            temporary.replace(temporary.with_suffix('.json'))
            if self.notify and not deferred:
                self.notify(run_id, events[-1])
            if self.journal and not deferred:
                self.journal.record('mission', kind, 'LOCAL', details, execution_id=run_id,
                                    action_id=details.get('action_id', details.get('capture_id')),
                                    event_id=events[-1]['id'], related_records=related)

    def start(self, pack):
        run_id = pack['run_id']
        with self.lock:
            if existing := self.runs.get(run_id):
                if existing['pack'] != pack:
                    raise Conflict('运行 ID 已用于其他任务包')
                return existing
            if self.active:
                raise Conflict('该设备正在执行 PCB 任务')
            if pack.get('kind') == motor_photo_test.KIND:
                if self.journal is None or self.telemetry is None:
                    raise Unavailable('电机拍照测试要求日志与 J14 通道')
                singles, segments = motor_photo_test.preflight(pack, self.settings), {}
            else:
                singles, segments = validate(pack, self.vehicle['device_id'], self.max_waypoints)
                if self.settings.flight['mode'] == 'real' or pack['version'] == 2:
                    self.preflight(singles, segments, pack)
                else:
                    self.preflight(singles, segments)
            directory = self.root / run_id
            directory.mkdir()
            self.runs[run_id] = dict(pack=pack, status='QUEUED', events=[], photos=[])
            try:
                self.event(run_id, 'QUEUED')
            except OSError:
                self.runs.pop(run_id, None)
                (directory / 'run.tmp').unlink(missing_ok=True)
                directory.rmdir()
                raise
            self.ground_evidence = None
            self.active = run_id

            def execute():
                try:
                    if self.media_storage and pack.get('kind') != motor_photo_test.KIND:
                        for kind in ('photo', 'video'):
                            self.media_storage.directory(kind, run_id).mkdir(exist_ok=True)
                    context = RunContext(pack, directory,
                                         lambda kind, **details: self.event(run_id, kind, **details),
                                         singles, segments, lambda: run_id in self.stop_requests,
                                         media=self.media_storage if pack.get('kind') != motor_photo_test.KIND else None)
                    self.create_mission(context).execute()
                except OSError as error:
                    self.event(run_id, 'FAILED', reason=str(error))
                finally:
                    with self.lock:
                        self.active = None
                        self.stop_requests.discard(run_id)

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
            if self.path == '/telemetry':
                self.respond(200, registry.telemetry.snapshot() if registry.telemetry else
                             dict(enabled=False, connected=False, state='disabled', messages={}))
                return
            route = RUN_PATH.fullmatch(self.path)
            with registry.lock:
                run = registry.runs.get(route[1]) if route else None
                if not run:
                    self.respond(404, {'error': '运行不存在'})
                elif route[2] is None:
                    self.respond(200, registry.snapshot(run))
                elif any(p['capture_id'] == route[2] for p in run['photos']):
                    photo = media_storage.directory(registry, 'photo', route[1]) / (route[2] + '.jpg')
                    if not photo.is_file():
                        self.respond(404, {'error': '板端成片不存在'})
                        return
                    self.data(200, photo.read_bytes(), 'image/jpeg')
                else:
                    self.respond(404, {'error': '成片不存在'})

        def do_POST(self):
            if not self.authenticated():
                return
            if self.path not in {'/runs', '/flight-command'}:
                self.respond(404, {'error': '任务接口不存在'})
                return
            try:
                length = int(self.headers.get('Content-Length', 0))
                if not 0 < length <= MAX_REQUEST_BYTES:
                    raise ValueError('任务包大小无效')
                request_bytes = self.rfile.read(length)
                body = json.loads(request_bytes)
                if self.path == '/flight-command':
                    self.respond(200, registry.flight_command(body))
                    return
                if body['mission_pack'].get('kind') == motor_photo_test.KIND:
                    raise ValueError('电机拍照测试仅允许通过 Prime 提交')
                run = registry.start(body['mission_pack'])
                with registry.lock:
                    if registry.journal:
                        registry.journal.record('platform', 'MISSION_PACK_REQUEST', 'RX',
                                                {'http_status': 200}, raw=request_bytes,
                                                execution_id=run['pack']['run_id'])
                        response_bytes = json.dumps(registry.snapshot(run), ensure_ascii=False).encode()
                        registry.journal.record('platform', 'MISSION_PACK_RESPONSE', 'TX',
                                                {'http_status': 200, 'status': run['status']},
                                                raw=response_bytes, execution_id=run['pack']['run_id'])
                        self.data(200, response_bytes)
                    else:
                        self.respond(200, registry.snapshot(run))
            except Conflict as error:
                self.respond(409, {'error': str(error)})
            except Unavailable as error:
                self.respond(503, {'error': str(error)})
            except ConnectionError as error:
                self.respond(503, {'error': str(error)})
            except RuntimeError as error:
                self.respond(409, {'error': str(error)})
            except (KeyError, AttributeError, ValueError, TypeError) as error:
                self.respond(400, {'error': str(error)})

    return Handler


def build_registry(settings, journal=None):
    def preflight(singles, segments, pack=None):
        if pack and pack['payload'].get('record') and not recording.available(getattr(settings, 'recording', {})):
            raise Unavailable('PCB 录像需要配置本地 RTSP 视频源并安装 FFmpeg')
        if settings.flight['mode'] == 'real':
            from .vkfly_flight import check_pack
            if not settings.flight['j14']['enabled'] or not pack:
                raise Unavailable('真实飞行任务通道已锁定，缺少 J14 或任务包')
            check_pack(pack, segments, telemetry, settings.flight['timing'],
                       singles=singles, real_camera=settings.gimbal['mode'] == 'real')
        if settings.gimbal['mode'] == 'real':
            config = settings.gimbal['c12']
            for target in singles.values():
                device_target(target, config)
            for segment in segments.values():
                if 'pose' in segment:
                    device_target(segment['pose'], config)
            if pack and pack.get('version') == 2:
                for pitch in [pack['flight']['takeoff']['pitch_deg'],
                              *(point['departure_pitch_deg'] for point in pack['flight']['points'])]:
                    device_target(dict(body_yaw_deg=0, pitch_deg=pitch), config)
                return
            try:
                C12Camera.check(config)
            except (OSError, RuntimeError) as error:
                raise Unavailable(f'C12 板端未就绪：{error}') from error

    def open_flight(run_id=None, event=None):
        if settings.flight['mode'] == 'real':
            from .vkfly_flight import VKFlyFlight
            return VKFlyFlight(telemetry, settings.flight['timing'], settings.flight['ack_recovery'], event)
        if settings.flight['mode'] != 'simulation':
            raise Unavailable('真实飞行任务通道已锁定')
        from .flight import Flight
        args = (settings.sitl_port, settings.vehicle['sysid'], settings.flight['heartbeat_max_age_s'])
        return Flight(*args, journal=journal, run_id=run_id, options=settings.flight)

    cameras = ConfiguredCameraFactory(settings.gimbal)
    telemetry = J14Telemetry(settings.flight['j14'])

    def create_mission(context):
        real = settings.gimbal['mode'] == 'real'
        deps = MissionDeps(arrival=settings.arrival,
                           open_flight=lambda: open_flight(context.pack['run_id'], context.event),
                           cameras=cameras,
                           pose_wait_s=settings.gimbal['c12']['pose_wait_s'] if real else settings.gimbal['pose_wait_s'],
                           timings=settings.mission, recording=getattr(settings, 'recording', None))
        if context.pack.get('kind') == motor_photo_test.KIND:
            return motor_photo_test.MotorPhotoTest(context, deps, telemetry)
        return Mission(context, deps)

    return Registry(settings, create_mission, cameras, preflight, journal, telemetry)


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
    modules = None
    try:
        if split_profile(args.config.resolve()):
            modules = load_modules(args.config.resolve())
        settings = load_service(args, None if modules is None else decode(modules))
    except (OSError, KeyError, TypeError, ValueError) as error:
        parser.error(f'{args.config}: {error}')
    os.umask(0o077)
    token = settings.token_file.read_bytes().strip()
    if len(token) < MIN_TOKEN_BYTES:
        raise ValueError('任务通道令牌无效')
    config = settings.prime
    business = None
    if config is not None and config.get('business') is True:
        from .prime_business import PrimeBusiness
        business = PrimeBusiness(config, settings.flight['mode'], settings.logging,
                                 photo_chunk_kib=settings.photo_chunk_kib, retention=settings.photo_retention)
    bridge_path = settings.logging.pop('log_socket', '')
    journal = None
    if os.environ.get('PCB_LOG_DISABLED') != '1':
        journal = PcbLog(settings.vehicle['device_id'], settings.logging['spool'], settings.logging,
                         upload=business.upload if business else None)
    try:
        registry = build_registry(settings, journal)
        if registry.media_storage:
            threading.Thread(target=media_storage.maintain,
                             args=(registry, registry.vehicle['device_id']), daemon=True,
                             name='media-retention').start()
        if journal:
            journal.task_active = lambda: registry.active is not None
        if business:
            if modules is not None:
                registry.dashboard_config = DashboardConfig(args, registry, modules)
            business.start(registry)
            bridge_path = bridge_path or config.get('log_socket')
            if bridge_path:
                from .log_bridge import start_bridge
                start_bridge(bridge_path, business.device, business.upload,
                             read_timeout=settings.logging['bridge_read_timeout_s'])
        if config is not None:
            from .prime import start_telemetry
            from .dashboard_snapshot import DashboardSnapshot
            start_telemetry(config, registry.telemetry,
                            DashboardSnapshot(registry, business is not None))
        if journal and settings.flight['j14']['enabled']:
            from .j14_logging import observe_j14
            threading.Thread(target=observe_j14, args=(settings.flight['j14'], journal), daemon=True).start()
        if journal and (telemetry_port := settings.logging['sitl_telemetry_port']) is not None:
            from .flight import observe_sitl
            threading.Thread(target=observe_sitl, args=(telemetry_port, settings.vehicle['sysid'],
                             settings.flight['heartbeat_max_age_s'], journal, lambda: registry.active is None),
                             daemon=True).start()
        ThreadingHTTPServer((settings.host, settings.port), handler(registry, token)).serve_forever()
    finally:
        if journal:
            journal.close()


if __name__ == '__main__':
    main()
