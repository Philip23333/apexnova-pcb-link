"""Verify telemetry uses the persistent forward and reconnects after SSH exits."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from tools.diagnostics import DataSource
from tools.ssh_tunnel import TelemetryTunnel


class TelemetryTunnelTest(TestCase):
    def test_snapshot_keeps_authentication_and_transport_timing(self):
        received = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                received.append((self.path, self.headers.get('Authorization')))
                body = json.dumps(dict(state='connected', connected=True, messages={})).encode()
                self.send_response(200)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
            worker = threading.Thread(target=server.serve_forever)
            worker.start()
            try:
                tunnel = TelemetryTunnel([], Mock(), server.server_port)
                tunnel.connection = dict(token='test-token', flight_mode='simulation')
                tunnel.ready.set()
                result = tunnel.snapshot()
            finally:
                server.shutdown()
                worker.join(2)
        self.assertEqual(received, [('/telemetry', 'Bearer test-token')])
        self.assertEqual(result['task_flight_mode'], 'simulation')
        self.assertGreaterEqual(result['observer_transport_s'], 0)

    def test_unready_tunnel_does_not_return_an_old_snapshot(self):
        tunnel = TelemetryTunnel([], Mock(), 19491)
        with self.assertRaisesRegex(ConnectionError, '正在连接'):
            tunnel.snapshot()

    def test_dashboard_telemetry_bypasses_per_request_ssh(self):
        options = SimpleNamespace(data=None, ssh_config='test-config', ssh='c12-board', tunnel_port=19491)
        with patch('tools.diagnostics.TelemetryTunnel') as factory:
            source = DataSource(options)
            with patch.object(source, 'remote_get') as remote:
                result = source.get('telemetry', 'c12')
                self.assertIs(result, factory.return_value.snapshot.return_value)
                remote.assert_not_called()
            source.close()
        factory.return_value.start.assert_called_once()
        factory.return_value.close.assert_called_once()

    def test_supervisor_reconnects_and_uses_loopback_forward(self):
        first = Mock()
        first.poll.side_effect = [None, 1, 1]
        second = Mock()
        second.poll.return_value = None
        connection = dict(port=9491, token='test-token', flight_mode='simulation')
        load = Mock(return_value=connection)
        tunnel = TelemetryTunnel(['ssh', '-F', 'test-config', 'c12-board'], load, 19491)
        reconnected = threading.Event()

        def launch(*args, **kwargs):
            if load.call_count == 1:
                return first
            reconnected.set()
            return second

        with patch('tools.ssh_tunnel.subprocess.Popen', side_effect=launch) as spawn, \
                patch.object(tunnel, 'read_snapshot'):
            tunnel.worker.start()
            try:
                self.assertTrue(reconnected.wait(5))
                self.assertTrue(tunnel.ready.wait(2))
                self.assertEqual(load.call_count, 2)
                self.assertIn('127.0.0.1:19491:127.0.0.1:9491', spawn.call_args.args[0])
                self.assertIn('ExitOnForwardFailure=yes', spawn.call_args.args[0])
            finally:
                tunnel.close()
        self.assertFalse(tunnel.worker.is_alive())
        first.wait.assert_called()
        second.terminate.assert_called_once()
