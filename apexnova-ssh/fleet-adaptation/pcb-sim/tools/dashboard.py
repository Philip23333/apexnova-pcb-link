"""Local dashboard for PCB run history, protocol logs and numeric settings."""
import argparse
import base64
import json
import secrets
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .observer import STATIC
from .observer_data import REAL_PROFILES, handle
from .ssh_tunnel import TelemetryTunnel


ASSETS = Path(__file__).resolve().parent / 'observer'
REMOTE_SOURCE = Path(__file__).with_name('observer_data.py')
REMOTE_COMMAND = "python3 -c 'import base64,sys; exec(base64.b64decode(sys.stdin.buffer.readline()))'"
REMOTE_LIMIT = 4
CREATE_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
PHOTO_CACHE = 'private, max-age=3600'


def remote_source():
    model = REMOTE_SOURCE.parent.parent / 'pcb' / 'config_model.py'
    from pcb.config_model import defaults
    bundled = json.dumps(defaults(), ensure_ascii=False)
    model_source = model.read_text(encoding='utf-8-sig').replace(
        "DEFAULTS_FILE = files(__package__).joinpath('defaults.json')", "DEFAULTS_FILE = None")
    observer_source = REMOTE_SOURCE.read_text(encoding='utf-8-sig').replace(
        'from pcb.config_model import ', 'from config_model import ')
    bootstrap = ("import sys,types\n"
                 "model=types.ModuleType('config_model')\n"
                 "model.__file__='config_model.py'\n"
                 f"model._BUNDLED_DEFAULTS={bundled!r}\n"
                 "sys.modules['config_model']=model\n"
                 f"exec({model_source!r},model.__dict__)\n"
                 f"exec({observer_source!r},{{'__name__':'__main__'}})\n")
    return base64.b64encode(bootstrap.encode()) + b'\n'


class DataSource:
    def __init__(self, options):
        self.local = (options.data, options.config) if options.data else None
        self.profile_ids = {'local'} if self.local else set(REAL_PROFILES)
        self.ssh = ['ssh', '-F', str(options.ssh_config), '-T', '-o', 'BatchMode=yes',
                    '-o', 'StrictHostKeyChecking=yes',
                    '-o', 'ConnectTimeout=4', '-o', 'ServerAliveInterval=4',
                    '-o', 'ServerAliveCountMax=2', options.ssh]
        self.source = remote_source()
        self.slots = threading.BoundedSemaphore(REMOTE_LIMIT)
        self.tunnel = None
        if not self.local:
            tunnel_ssh = self.ssh[:-1]
            identity = getattr(options, 'tunnel_identity', None)
            if identity is not None:
                tunnel_ssh += ['-i', str(identity)]
            tunnel_ssh += self.ssh[-1:]
            self.tunnel = TelemetryTunnel(tunnel_ssh,
                lambda: self.remote_get('telemetry_connection', 'c12', {}), options.tunnel_port)
            self.tunnel.start()

    def close(self):
        if self.tunnel:
            self.tunnel.close()

    def get(self, action, profile=None, payload=None):
        payload = payload or {}
        if action != 'profiles' and profile not in self.profile_ids:
            raise LookupError('PCB 实例不存在')
        if self.local:
            return handle(action, profile, payload, self.local)
        if action == 'telemetry':
            return self.tunnel.snapshot()
        if action == 'flight-command':
            return self.tunnel.command(payload)
        return self.remote_get(action, profile, payload)

    def remote_get(self, action, profile, payload):
        request = json.dumps(dict(action=action, profile=profile, payload=payload)).encode()
        with self.slots:
            attempts = 2 if action in {'runs', 'run', 'photo', 'config', 'trace', 'service', 'status', 'telemetry'} else 1
            result = None
            for _ in range(attempts):
                try:
                    result = subprocess.run(self.ssh + [REMOTE_COMMAND], input=self.source + request, capture_output=True,
                                            timeout=90 if action == 'photo' else 12,
                                            creationflags=CREATE_NO_WINDOW)
                except subprocess.TimeoutExpired:
                    continue
                if result.returncode == 0:
                    break
            if result is None or result.returncode:
                raise ConnectionError('SSH 无法读取 PCB 服务，请检查板端连接')
        if result.stdout.startswith(b'JPG\n'):
            return result.stdout[4:]
        try:
            value = json.loads(result.stdout)
        except ValueError as error:
            raise ConnectionError('PCB 主机响应无效') from error
        if 'error' in value:
            error_type = {400: ValueError, 404: LookupError, 409: RuntimeError}.get(value['status'], ConnectionError)
            raise error_type(value['error'])
        return value['value']


def handler(source, port):
    allowed_hosts = {f'127.0.0.1:{port}', f'localhost:{port}'}
    csrf = secrets.token_urlsafe(32)
    assets = {**STATIC}
    assets.update({
        '/': ('dashboard.html', 'text/html; charset=utf-8'),
        '/dashboard.css': ('dashboard.css', 'text/css; charset=utf-8'),
        '/dashboard.js': ('dashboard.js', 'text/javascript; charset=utf-8'),
    })

    class DashboardHandler(BaseHTTPRequestHandler):
        def respond(self, status, value, media_type='application/json; charset=utf-8', cache='no-store'):
            body = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header('Content-Type', media_type)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', cache)
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Content-Security-Policy',
                             "default-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
            self.end_headers()
            self.wfile.write(body)

        def allowed_host(self):
            if self.headers.get('Host') in allowed_hosts:
                return True
            self.respond(403, {'error': '请从本机打开观测页'})
            return False

        def do_GET(self):
            if not self.allowed_host():
                return
            url = urlsplit(self.path)
            if url.path in assets:
                filename, media_type = assets[url.path]
                self.respond(200, (ASSETS / filename).read_bytes(), media_type)
                return
            query = {key: val[0] for key, val in parse_qs(url.query).items()}
            profile = query.get('profile')
            if url.path == '/api/dashboard':
                self.call('profiles', None, {}, transform=lambda profiles: dict(profiles=profiles, csrf=csrf))
                return
            action = url.path.removeprefix('/api/')
            if action not in {'runs', 'run', 'photo', 'config', 'trace', 'service', 'status', 'telemetry'}:
                self.respond(404, {'error': '接口不存在'})
                return
            if 'before' in query:
                try:
                    at, seq = query['before'].split(',', 1)
                    query['before'] = [at, int(seq)]
                except ValueError:
                    self.respond(400, {'error': '日志游标无效'})
                    return
            self.call(action, profile, query)

        def do_POST(self):
            if not self.allowed_host():
                return
            url = urlsplit(self.path)
            if url.path not in {'/api/config', '/api/flight-command'}:
                self.respond(404, {'error': '接口不存在'})
                return
            if (self.headers.get('Origin') != 'http://' + self.headers['Host']
                    or self.headers.get('X-PCB-Dashboard') != csrf):
                self.respond(403, {'error': '请在本机观测页提交操作'})
                return
            try:
                count = int(self.headers.get('Content-Length', '0'))
                if not 0 < count <= 16384:
                    raise ValueError('配置请求大小无效')
                data = json.loads(self.rfile.read(count))
                if url.path == '/api/flight-command':
                    from pcb.j14_commands import validate_request
                    validate_request(data)
                elif not isinstance(data, dict) or {'revision', 'changes'} != data.keys():
                    raise ValueError('配置提交格式无效')
            except (ValueError, TypeError) as error:
                self.respond(400, {'error': str(error)})
                return
            action = 'flight-command' if url.path == '/api/flight-command' else 'save'
            self.call(action, parse_qs(url.query).get('profile', [''])[0], data)

        def call(self, action, profile, payload, transform=lambda value: value):
            try:
                value = source.get(action, profile, payload)
                if isinstance(value, bytes):
                    self.respond(200, value, 'image/jpeg', PHOTO_CACHE)
                else:
                    self.respond(200, transform(value))
            except (FileNotFoundError, LookupError):
                self.respond(404, {'error': '记录或配置文件不存在'})
            except ValueError as error:
                self.respond(400, {'error': str(error)})
            except RuntimeError as error:
                self.respond(409, {'error': str(error)})
            except (ConnectionError, subprocess.TimeoutExpired) as error:
                self.respond(503, {'error': 'PCB 主机响应超时' if isinstance(error, subprocess.TimeoutExpired)
                                   else str(error)})
            except (OSError, KeyError, TypeError):
                self.respond(503, {'error': 'PCB 数据暂不可读取'})

        def log_request(self, code='-', size='-'):
            if str(code).startswith('5'):
                super().log_request(code, size)

    return DashboardHandler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=5196)
    parser.add_argument('--ssh', default='c12-board')
    parser.add_argument('--tunnel-port', type=int, default=19491)
    tunnel_identity = Path.home() / '.ssh' / 'c12' / 'id_ed25519_c12_tunnel'
    parser.add_argument('--tunnel-identity', type=Path,
                        default=tunnel_identity if tunnel_identity.is_file() else None)
    parser.add_argument('--ssh-config', type=Path,
                        default=Path.home() / '.ssh' / 'c12' / 'config')
    parser.add_argument('--data', type=Path, help='PCB runs directory for a locally installed service')
    parser.add_argument('--config', type=Path, help='Active PCB config file when using --data')
    options = parser.parse_args()
    if options.ssh.startswith('-'):
        parser.error('SSH 目标无效')
    if options.data and not options.data.is_dir():
        parser.error('PCB 运行记录目录不存在')
    if not 1 <= options.tunnel_port <= 65535:
        parser.error('隧道端口必须在 1 到 65535 之间')
    source = DataSource(options)
    try:
        with ThreadingHTTPServer(('127.0.0.1', options.port), handler(source, options.port)) as server:
            print(f'http://127.0.0.1:{options.port}/', flush=True)
            server.serve_forever()
    finally:
        source.close()


if __name__ == '__main__':
    main()

