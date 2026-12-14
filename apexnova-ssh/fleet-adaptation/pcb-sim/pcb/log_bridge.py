"""Local log-only socket for a second producer sharing the scheduler's Prime session."""
import json
import logging
import socket
import threading
from pathlib import Path

from .config_model import LOG_DEFAULTS

LOG = logging.getLogger(__name__)


def exchange(path, batches, *, timeout=LOG_DEFAULTS['bridge_ack_timeout_s']):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(timeout)
        client.connect(str(path))
        client.sendall(json.dumps(batches, ensure_ascii=False, separators=(',', ':')).encode() + b'\n')
        with client.makefile('rb') as stream:
            receipts = json.loads(stream.readline(65536))
        if not isinstance(receipts, list):
            raise ConnectionError('Missing PCB log receipts')
        return receipts


def start_bridge(path, device, upload, *, read_timeout=LOG_DEFAULTS['bridge_read_timeout_s']):
    path = Path(path)
    if path.is_socket():
        path.unlink()
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    path.chmod(0o600)
    server.listen(1)

    def serve():
        with server:
            while True:
                try:
                    connection, _ = server.accept()
                except OSError:
                    return
                with connection:
                    try:
                        connection.settimeout(read_timeout)
                        with connection.makefile('rb') as stream:
                            group = json.loads(stream.readline(1024 * 1024))
                        if not isinstance(group, list) or not 1 <= len(group) <= 32:
                            raise ValueError('Invalid log group')
                        if any(not isinstance(b, dict) or b.get('device_id') != device for b in group):
                            raise ValueError('Log device mismatch')
                        receipts = upload(group)
                        connection.sendall(json.dumps(receipts).encode() + b'\n')
                    except (OSError, RuntimeError, ValueError) as error:
                        LOG.warning('Local log upload deferred: %s', error)

    threading.Thread(target=serve, name='pcb-log-bridge', daemon=True).start()
    return server
