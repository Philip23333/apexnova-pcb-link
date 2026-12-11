"""J14 log frames using the checked-in common/VKFly message definitions."""
import json
import math
import struct
from pathlib import Path

from j14_telemetry_rx import mav_crc, records as legacy_records

MESSAGES = json.loads(Path(__file__).with_name('j14_messages.json').read_text())
TYPES = {'uint8_t': 'B', 'int8_t': 'b', 'uint16_t': 'H', 'int16_t': 'h',
         'uint32_t': 'I', 'int32_t': 'i', 'uint64_t': 'Q', 'int64_t': 'q',
         'float': 'f', 'double': 'd', 'char': 'c', 'uint8_t_mavlink_version': 'B'}


def decoded(payload, definition):
    data = payload.ljust(definition['length'], b'\0')
    result = {}
    for field in definition['fields']:
        count = field['array'] or 1
        values = struct.unpack_from('<' + str(count) + TYPES[field['type']], data, field['offset'])
        if field['type'] == 'char':
            value = b''.join(values).split(b'\0', 1)[0].decode('ascii', errors='replace')
        else:
            values = [None if isinstance(value, float) and not math.isfinite(value) else value for value in values]
            value = values if field['array'] else values[0]
        result[field['name']] = value
    return result


def records(buffer, *, byte_starts=None, include_parameters=False, statistics=None):
    def take(size, kind=None, **details):
        raw = bytes(buffer[:size])
        tick = byte_starts[0] if byte_starts else None
        del buffer[:size]
        if byte_starts is not None:
            del byte_starts[:size]
        return dict(msg=kind, sys=raw[5] if len(raw) >= 10 else 0,
                    comp=raw[6] if len(raw) >= 10 else 0, raw_hex=raw.hex(),
                    rx_monotonic_ns=tick, **details)

    while buffer:
        position = buffer.find(b'\xfd')
        if position != 0:
            yield take(len(buffer) if position < 0 else position, 'DIAGNOSTIC',
                       reason='FRAMING_ERROR', check_status='INVALID')
            continue
        if len(buffer) < 10:
            return
        length, flags = buffer[1], buffer[2]
        message_id = int.from_bytes(buffer[7:10], 'little')
        if flags & ~1 or not buffer[5]:
            yield take(1, 'DIAGNOSTIC', message_id=message_id,
                       reason='FRAMING_ERROR', check_status='INVALID')
            continue
        end = 10 + length
        size = end + 2 + (13 if flags & 1 else 0)
        if len(buffer) < size:
            return
        definition = MESSAGES.get(str(message_id))
        extra = definition['crc_extra'] if definition else 39 if message_id == 53031 else None
        valid = extra is not None and mav_crc(buffer[1:end] + bytes([extra])) == int.from_bytes(buffer[end:end + 2], 'little')
        if extra is not None and not valid:
            if statistics is not None:
                statistics['crc_rejects'] += 1
            # Resynchronise at the next header while preserving the failed candidate as evidence.
            raw = bytes(buffer[:size]).hex()
            row = take(1, 'DIAGNOSTIC', message_id=message_id, reason='CRC_ERROR', check_status='INVALID')
            row['raw_hex'] = raw
            yield row
            continue
        if definition and length > definition['length']:
            yield take(size, 'DIAGNOSTIC', message_id=message_id, reason='LENGTH_ERROR', check_status='INVALID')
            continue
        raw = bytes(buffer[:size])
        legacy = next(legacy_records(bytearray(raw), include_parameters=include_parameters), {}) \
            if message_id in {0, 1, 22, 30, 33} else {}
        values = decoded(bytes(buffer[10:end]), definition) if definition else {}
        row = take(size, definition['name'] if definition else 'DIAGNOSTIC', message_id=message_id,
                   check_status='VALID' if valid else 'UNKNOWN', dialect='VKFly', **values)
        row.update(legacy)
        if not definition:
            row.update(reason='PENDING_DECODE', message_type='UNKNOWN_' + str(message_id))
        if flags & 1:
            row['signature_verified'] = False
        yield row
