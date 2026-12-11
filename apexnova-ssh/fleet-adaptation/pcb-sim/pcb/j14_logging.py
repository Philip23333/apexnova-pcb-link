"""Archive the existing J14 service's passive per-frame subscription."""
import json
import logging
import socket
import time
from datetime import datetime, timezone

LOG = logging.getLogger(__name__)
EVENTS = {'COMMAND_ACK', 'COMMAND_LONG', 'COMMAND_INT', 'MISSION_ACK', 'MISSION_ITEM_REACHED',
          'PARAM_VALUE', 'STATUSTEXT'}


class J14Log:
    def __init__(self, journal, max_age):
        self.journal, self.max_age = journal, max_age
        self.heartbeat_at = None
        self.alive = None
        self.state = {}

    def link(self):
        alive = self.heartbeat_at is not None and time.monotonic() - self.heartbeat_at <= self.max_age
        if alive != self.alive:
            self.journal.record('j14', 'HEARTBEAT_RESTORED' if alive else 'HEARTBEAT_TIMEOUT',
                                'LOCAL', dict(available=alive))
            self.alive = alive

    def record(self, packet):
        raw = bytes.fromhex(packet.get('raw_hex', ''))
        name = packet['msg']
        data = {key: value for key, value in packet.items() if key != 'raw_hex'}
        data.update(message_type=packet.get('message_type', name),
                    system_id=packet.get('sys'), component_id=packet.get('comp'),
                    instance=packet.get('gps_id', packet.get('port')))
        received = packet.get('rx_monotonic_ns')
        now = time.monotonic()
        delay = max(0, now - received / 1e9) if isinstance(received, int) else 0
        timestamp = dict(monotonic_time=max(0, int((now - delay - self.journal.started) * 1000)),
                         utc_time=datetime.fromtimestamp(time.time() - delay, timezone.utc).isoformat(timespec='milliseconds'))
        if name == 'HEARTBEAT':
            self.heartbeat_at = now - delay
            self.link()
        state = None
        if name == 'HEARTBEAT':
            state = (packet.get('custom_mode'), packet.get('base_mode', 0) & 128)
        elif name in {'GPS_RAW_INT', 'GPS2_RAW', 'GPS_INPUT'}:
            state = packet.get('fix_type')
        elif name == 'MISSION_CURRENT':
            state = packet.get('seq')
        key = (name, data['system_id'], data['component_id'], data['instance'])
        if state is not None and self.state.get(key) != state:
            self.journal.record('j14', name + '_CHANGE', 'RX', dict(data, previous=self.state.get(key)),
                                raw=raw, timestamp=timestamp)
            self.state[key] = state
        if name in EVENTS:
            kind, group = name, None
        else:
            kind = 'DIAGNOSTIC' if name == 'DIAGNOSTIC' else 'TELEMETRY'
            group = (*key, data.get('message_id'), data.get('reason'))
        self.journal.record('j14', kind, 'RX', data, raw=raw, group=group, timestamp=timestamp)


def observe_j14(config, journal):
    reader = J14Log(journal, config['max_age_s'])
    while not journal.stopping:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as channel:
                channel.settimeout(.5)
                channel.connect(str(config['socket']))
                channel.sendall(b'watch')
                while not journal.stopping:
                    try:
                        data, _, flags, _ = channel.recvmsg(64 * 1024)
                    except socket.timeout:
                        reader.link()
                        continue
                    if not data or flags & socket.MSG_TRUNC:
                        raise OSError('J14 subscription closed or oversized')
                    reader.record(json.loads(data))
                    reader.link()
        except (OSError, ValueError, KeyError) as error:
            LOG.warning('J14 日志订阅等待重连：%s', error)
            reader.link()
            with journal.condition:
                journal.condition.wait_for(lambda: journal.stopping, timeout=1)
