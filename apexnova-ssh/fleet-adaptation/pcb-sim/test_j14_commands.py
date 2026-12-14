"""Exercise command restrictions, actual packets and the HTTP command route."""
import json
import math
import struct
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from pcb.j14 import J14Telemetry
from pcb.j14_commands import command_frame, matches_reply, validate_request
from pcb.server import Registry, handler
from tools.dashboard import handler as dashboard_handler


class CommandPolicyTest(TestCase):
    def test_rejects_unconfirmed_motor_invalid_channels_and_arbitrary_commands(self):
        for request in ({'command': 'arm'}, {'command': 'motor-test', 'motor': 1},
                        {'command': 'motor-test', 'motor': True, 'confirmed': True},
                        {'command': 'motor-test', 'motor': 0, 'confirmed': True},
                        {'command': 'motor-test', 'motor': 5, 'confirmed': True},
                        {'command': 'motor-test', 'motor': 17, 'confirmed': True},
                        {'command': 'motor-test', 'motor': 1, 'confirmed': True, 'throttle': 1},
                        {'command': 'motor-test', 'motor': 1, 'confirmed': True, 'motor_command': 400},
                        {'command': 'motor-test', 'motor': 1, 'confirmed': True, 'motor_command': 209.0},
                        {'command': 'read-version', 'param1': 400}):
            with self.subTest(request=request), self.assertRaises(ValueError):
                validate_request(request)

    def test_motor_test_defaults_to_209_one_second_target_one_one(self):
        crc = Mock(return_value=1234)
        with patch.dict('sys.modules', {'j14_telemetry_rx': SimpleNamespace(mav_crc=crc)}):
            frame = command_frame({'command': 'motor-test', 'motor': 4, 'confirmed': True}, 99)
        params = struct.unpack('<7fHBBB', frame[10:-2])
        self.assertEqual(params, (4, 0, 0, 1, 1, 0, 0, 209, 1, 1, 0))
        self.assertEqual(frame[1:10], bytes((33, 0, 0, 99, 255, 190, 76, 0, 0)))
        crc.assert_called_once_with(frame[1:-2] + bytes((152,)))

    def test_selected_motor_command_uses_its_own_parameters_and_ack(self):
        for command, other_command in ((209, 310), (310, 209)):
            request = {'command': 'motor-test', 'motor': 4, 'confirmed': True, 'motor_command': command}
            with self.subTest(command=command):
                validate_request(request)
                with patch.dict('sys.modules', {'j14_telemetry_rx': SimpleNamespace(mav_crc=lambda _: 0)}):
                    params = struct.unpack('<7fHBBB', command_frame(request, 99)[10:-2])
                if command == 209:
                    self.assertEqual(params[:7], (4, 0, 0, 1, 1, 0, 0))
                else:
                    self.assertTrue(math.isnan(params[0]))
                    self.assertEqual(params[1:7], (1, 0, 0, 4, 0, 0))
                self.assertEqual(params[7:], (command, 1, 1, 0))
                reply = dict(sys=1, comp=1, msg='COMMAND_ACK', command=command, result=3)
                self.assertTrue(matches_reply(reply, request))
                self.assertFalse(matches_reply(dict(reply, command=other_command), request))

    def test_reply_must_match_command_source_target_and_component(self):
        request = {'command': 'motor-test', 'motor': 1, 'confirmed': True}
        reply = dict(sys=1, comp=1, msg='COMMAND_ACK', command=209, result=0,
                     target_system=255, target_component=190)
        self.assertTrue(matches_reply(reply, request))
        for change in ({'command': 400}, {'sys': 2}, {'target_system': 252}, {'result': 5}):
            self.assertFalse(matches_reply(dict(reply, **change), request))
        version = dict(sys=1, comp=1, msg='VK_COMP_VERSION', comp_id=2)
        self.assertFalse(matches_reply(version, {'command': 'read-version'}))
        self.assertTrue(matches_reply(dict(version, comp_id=1), {'command': 'read-version'}))

    def test_armed_or_stale_state_never_contacts_command_socket(self):
        telemetry = J14Telemetry({'enabled': True})
        for snapshot in ({'connected': False}, {'connected': True, 'values': {'armed': True}},
                         {'connected': True, 'values': {'armed': None}}):
            with patch.object(telemetry, 'snapshot', return_value=snapshot), \
                    patch('pcb.j14.socket.socket') as channel, self.assertRaises(RuntimeError):
                telemetry.command({'command': 'motor-test', 'motor': 1, 'confirmed': True})
            channel.assert_not_called()

    def test_active_task_rejects_command(self):
        registry = SimpleNamespace(lock=threading.RLock(), active='active-run', telemetry=Mock())
        from pcb.server import Conflict
        with self.assertRaises(Conflict):
            Registry.flight_command(registry, {'command': 'read-version'})
        registry.telemetry.command.assert_not_called()


class CommandHttpTest(TestCase):
    def serve(self, factory):
        server = ThreadingHTTPServer(('127.0.0.1', 0), factory)
        worker = threading.Thread(target=server.serve_forever)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(worker.join, 2)
        self.addCleanup(server.shutdown)
        return server

    def test_authenticated_board_route_preserves_result(self):
        registry = Mock()
        registry.flight_command.return_value = {'ok': True, 'result': 0}
        server = self.serve(handler(registry, b'x' * 32))
        request = urllib.request.Request(f'http://127.0.0.1:{server.server_port}/flight-command',
            data=b'{"command":"read-version"}', headers={'Authorization': 'Bearer ' + 'x' * 32})
        with urllib.request.urlopen(request) as response:
            self.assertEqual(json.load(response), {'ok': True, 'result': 0})
        registry.flight_command.assert_called_once_with({'command': 'read-version'})

    def test_dashboard_requires_origin_token_and_confirmation_before_dispatch(self):
        source = Mock()
        source.get.return_value = []
        server = self.serve(dashboard_handler(source, 5196))
        base = f'http://127.0.0.1:{server.server_port}'
        with urllib.request.urlopen(urllib.request.Request(base + '/api/dashboard',
                headers={'Host': '127.0.0.1:5196'})) as response:
            csrf = json.load(response)['csrf']
        source.get.reset_mock()
        body = {'command': 'motor-test', 'motor': 1, 'confirmed': True}
        headers = {'Host': '127.0.0.1:5196', 'Origin': 'http://127.0.0.1:5196',
                   'X-PCB-Dashboard': csrf}
        for payload, extra, code in ((body, {'Origin': 'http://other.test'}, 403),
                                     (body, {'X-PCB-Dashboard': 'wrong'}, 403),
                                     ({'command': 'motor-test', 'motor': 1}, {}, 400),
                                     ({'command': 'motor-test', 'motor': 5, 'confirmed': True}, {}, 400)):
            request = urllib.request.Request(base + '/api/flight-command?profile=c12',
                data=json.dumps(payload).encode(), headers=dict(headers, **extra))
            with self.assertRaises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(request)
            self.assertEqual(error.exception.code, code)
            error.exception.close()
        source.get.assert_not_called()
        source.get.return_value = {'ok': True}
        request = urllib.request.Request(base + '/api/flight-command?profile=c12',
            data=json.dumps(body).encode(), headers=headers)
        with urllib.request.urlopen(request) as response:
            self.assertTrue(json.load(response)['ok'])
        source.get.assert_called_once_with('flight-command', 'c12', body)
