"""Supervise the dashboard's loopback-only SSH forward to the PCB API."""
import json
import logging
import socket
import subprocess
import threading
import time
import urllib.request
import urllib.error


LOG = logging.getLogger(__name__)
CREATE_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


class TelemetryTunnel:
    def __init__(self, ssh, load_connection, port):
        self.ssh = ssh
        self.load_connection = load_connection
        self.port = port
        self.stopping = threading.Event()
        self.ready = threading.Event()
        self.process = None
        self.connection = None
        self.http = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self.worker = threading.Thread(target=self.run, name='pcb-telemetry-tunnel', daemon=True)

    def start(self):
        with socket.socket() as probe:
            probe.bind(('127.0.0.1', self.port))
        self.worker.start()

    def stop_process(self):
        process, self.process = self.process, None
        if process is not None:
            process.stdin.close()
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

    def close(self):
        self.stopping.set()
        self.worker.join(timeout=30)

    def run(self):
        backoff = 1
        while not self.stopping.is_set():
            self.ready.clear()
            try:
                connection = self.load_connection()
                command = self.ssh[:-1] + [
                    '-o', 'ExitOnForwardFailure=yes', '-L',
                    f'127.0.0.1:{self.port}:127.0.0.1:{connection["port"]}', self.ssh[-1],
                    'cat >/dev/null']
                # Closing the parent's stdin pipe also ends SSH after an unexpected dashboard exit.
                self.process = subprocess.Popen(command, stdin=subprocess.PIPE,
                                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                                creationflags=CREATE_NO_WINDOW)
                deadline = time.monotonic() + 15
                while not self.stopping.wait(.2):
                    if self.process.poll() is not None:
                        raise ConnectionError('PCB SSH 隧道已断开')
                    try:
                        self.read_snapshot(connection)
                    except (OSError, ValueError) as error:
                        if time.monotonic() >= deadline:
                            raise ConnectionError(f'PCB SSH 隧道建立失败：{error}') from error
                        continue
                    self.connection = connection
                    self.ready.set()
                    backoff = 1
                    LOG.info('PCB 遥测隧道已连接，本机端口 %s', self.port)
                    break
                while not self.stopping.wait(.5):
                    if self.process.poll() is not None:
                        raise ConnectionError('PCB SSH 隧道已断开')
            except (OSError, ValueError, RuntimeError, LookupError) as error:
                LOG.warning('PCB 遥测隧道正在重连：%s', error)
            finally:
                self.ready.clear()
                self.stop_process()
            self.stopping.wait(backoff)
            backoff = min(backoff * 2, 30)

    def snapshot(self):
        if not self.ready.is_set():
            raise ConnectionError('PCB 遥测隧道正在连接')
        return self.read_snapshot(self.connection)

    def command(self, payload):
        if not self.ready.is_set():
            raise ConnectionError('PCB 遥测隧道正在连接')
        request = urllib.request.Request(f'http://127.0.0.1:{self.port}/flight-command',
            data=json.dumps(payload).encode(),
            headers={'Authorization': 'Bearer ' + self.connection['token'],
                     'Content-Type': 'application/json'})
        try:
            with self.http.open(request, timeout=7) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            with error:
                message = json.load(error).get('error', 'PCB 指令请求失败')
            if error.code == 400:
                raise ValueError(message) from error
            raise RuntimeError(message) from error
        except OSError as error:
            raise ConnectionError('PCB 指令连接中断，请核查回执后再操作') from error

    def read_snapshot(self, connection):
        request = urllib.request.Request(f'http://127.0.0.1:{self.port}/telemetry',
                                         headers={'Authorization': 'Bearer ' + connection['token']})
        started = time.monotonic()
        with self.http.open(request, timeout=5) as response:
            result = json.load(response)
        if not isinstance(result, dict) or 'state' not in result:
            raise ConnectionError('PCB 遥测响应无效')
        result['task_flight_mode'] = connection['flight_mode']
        result['observer_transport_s'] = round(time.monotonic() - started, 3)
        return result
