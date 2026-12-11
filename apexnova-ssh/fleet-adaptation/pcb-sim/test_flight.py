"""Verify configured MAVLink source identities at the ACK receive boundary."""
import importlib
import sys
import json
from types import ModuleType
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from pcb.config_model import defaults
from pcb.pcb_log import PcbLog


class ConfiguredFlightIdentityTest(TestCase):
    def test_raw_telemetry_is_windowed_and_actions_reference_original_sample(self):
        package = ModuleType('pymavlink')
        package.mavutil = Mock()
        package.mavutil.mavlink.__name__ = 'test_dialect'
        with patch.dict(sys.modules, {'pymavlink': package}):
            module = importlib.import_module('pcb.flight')
        module.mavutil.mavlink.__name__ = 'test_dialect'
        with TemporaryDirectory() as directory:
            config = dict(defaults()['logging'], window_ms=10000)
            journal = PcbLog('SIM1', directory, config, sinks=[])
            log = module.MavlinkLog(1, journal, 'run')
            def receive(name, value, instance=None):
                message = Mock(gps_id=instance)
                message.get_srcSystem.return_value = message.get_srcComponent.return_value = 1
                message.get_type.return_value = name
                message.get_msgId.return_value = 232
                message.to_dict.return_value = {'value': value}
                message.get_msgbuf.return_value = bytes([value])
                log.record(message, 'RX')
            receive('ATTITUDE', 1)
            first = log.evidence(('ATTITUDE',), 'action1')
            second = log.evidence(('ATTITUDE',), 'action2')
            journal.record('mission', 'ACTION', 'LOCAL', {}, related_records=first, action_id='action1')
            journal.record('mission', 'ACTION', 'LOCAL', {}, related_records=second, action_id='action2')
            receive('ATTITUDE', 2)
            for instance in range(3):
                receive('GPS_INPUT', instance + 3, instance)
                receive('GPS_INPUT', instance + 6, instance)
            receive('COMMAND_ACK', 9)
            receive('COMMAND_ACK', 10)
            receive('BAD_DATA', 11)
            receive('BAD_DATA', 12)
            journal.close()
            records = [row for path in Path(directory).glob('*.json') for row in json.loads(path.read_bytes())['records']]
            attitude = next(row for row in records if row['kind'] == 'TELEMETRY' and row['data']['message_type'] == 'ATTITUDE')
            self.assertEqual((attitude['data']['count'], attitude['data']['value'], attitude['raw_b64']), (2, 2, 'Ag=='))
            gps = [row for row in records if row['data'].get('message_type') == 'GPS_INPUT']
            self.assertEqual(sorted((row['data']['instance'], row['data']['count']) for row in gps), [(0, 2), (1, 2), (2, 2)])
            self.assertEqual(len([row for row in records if row['kind'] == 'COMMAND_ACK']), 2)
            self.assertEqual(next(row for row in records if row['kind'] == 'DIAGNOSTIC')['data']['count'], 2)
            evidence = [row for row in records if row['kind'] == 'ACTION_EVIDENCE']
            self.assertEqual(len(evidence), 1)
            self.assertEqual(evidence[0]['raw_b64'], 'AQ==')
            actions = [row for row in records if row['kind'] == 'ACTION']
            self.assertTrue(all(row['related_records'][0]['seq'] == evidence[0]['seq'] for row in actions))

    def test_ack_filter_uses_configured_source_and_preserves_broadcast(self):
        package = ModuleType('pymavlink')
        package.mavutil = Mock()
        with patch.dict(sys.modules, {'pymavlink': package}):
            module = importlib.import_module('pcb.flight')
        flight = module.Flight.__new__(module.Flight)
        flight.timing = defaults()['flight']['timing']
        flight.source_system, flight.source_component = 42, 43
        flight.system, flight.log, flight.heartbeat_at = 1, None, float('inf')
        flight.samples, flight.acks = {}, {}
        flight.link = Mock()
        messages = []
        for command, system, component in ((1, 42, 43), (2, 0, 0), (3, 252, 191),
                                            (4, 42, 191), (5, 252, 43)):
            message = Mock(command=command, result=0, target_system=system, target_component=component)
            message.get_srcSystem.return_value = 1
            message.get_srcComponent.return_value = 1
            message.get_type.return_value = 'COMMAND_ACK'
            messages.append(message)
        flight.link.recv_match.side_effect = [*messages, None]
        flight.poll()
        self.assertEqual(flight.acks, {1: 0, 2: 0})
