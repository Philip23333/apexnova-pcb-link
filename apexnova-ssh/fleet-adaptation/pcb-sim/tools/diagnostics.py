"""SSH diagnostic access for maintenance scripts."""
import base64
import json
import subprocess
import threading
from pathlib import Path

from .observer_data import REAL_PROFILES, handle
from .ssh_tunnel import TelemetryTunnel


REMOTE_SOURCE = Path(__file__).with_name('observer_data.py')
REMOTE_COMMAND = "python3 -c 'import base64,sys; exec(base64.b64decode(sys.stdin.buffer.readline()))'"
REMOTE_LIMIT = 4
CREATE_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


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

