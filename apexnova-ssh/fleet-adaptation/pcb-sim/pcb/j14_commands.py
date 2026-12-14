"""Fixed NJ535S queries and confirmed, one-second motor tests."""
import math
import struct

QUERIES = {'read-version': (53006, 'VK_COMP_VERSION'),
           'read-home': (242, 'HOME_POSITION')}
COMMANDS = {'read-system-id', 'motor-test', *QUERIES}


def validate_request(request):
    if not isinstance(request, dict) or request.get('command') not in COMMANDS:
        raise ValueError('不支持的飞控指令')
    if request['command'] == 'motor-test':
        required = {'command', 'motor', 'confirmed'}
        if set(request) not in (required, required | {'motor_command'}) or request.get('confirmed') is not True:
            raise ValueError('电机自检需要弹窗确认')
        if type(request['motor']) is not int or not 1 <= request['motor'] <= 4:
            raise ValueError('电机编号必须为 1 到 4')
        motor_command = request.get('motor_command', 209)
        if type(motor_command) is not int or motor_command not in (209, 310):
            raise ValueError('电机自检指令必须为 209 或 310')
    elif set(request) != {'command'}:
        raise ValueError('查询指令参数无效')
    return request


def command_frame(request, sequence):
    from j14_telemetry_rx import mav_crc
    validate_request(request)
    if request['command'] == 'read-system-id':
        payload = struct.pack('<hBB', -1, 1, 1) + b'MAV_SYS_ID'
        message_id, extra = 20, 214
    else:
        if request['command'] == 'motor-test':
            command = request.get('motor_command', 209)
            if command == 209:
                # Percent throttle, zero output, one motor, one-second timeout.
                params = [request['motor'], 0, 0, 1, 1, 0, 0]
            else:
                # NJ535S vendor protocol defines NaN as idle, with a 0..3 s timeout.
                params = [math.nan, 1, 0, 0, request['motor'], 0, 0]
        else:
            message_id, _ = QUERIES[request['command']]
            params, command = [message_id, 1 if message_id == 53006 else 0, 0, 0, 0, 0, 0], 512
        payload = struct.pack('<7fHBBB', *params, command, 1, 1, 0)
        message_id, extra = 76, 152
    header = bytes((len(payload), 0, 0, sequence, 255, 190)) + message_id.to_bytes(3, 'little')
    return b'\xfd' + header + payload + struct.pack('<H', mav_crc(header + payload + bytes([extra])))


def matches_reply(record, request):
    if (record.get('sys'), record.get('comp')) != (1, 1):
        return False
    command = request['command']
    if command == 'read-system-id':
        return (record.get('msg') == 'PARAM_VALUE' and record.get('param_id') == 'MAV_SYS_ID'
                and record.get('param_type') == 1 and record.get('value') in range(1, 256))
    if record.get('msg') == 'COMMAND_ACK':
        expected = request.get('motor_command', 209) if command == 'motor-test' else 512
        addressed = record.get('target_system', 0) in (0, 255) and record.get('target_component', 0) in (0, 190)
        return (addressed and record.get('command') == expected
                and record.get('result') != 5
                and (command == 'motor-test' or record.get('result') != 0))
    if command in QUERIES:
        return (record.get('msg') == QUERIES[command][1]
                and (command != 'read-version' or record.get('comp_id') == 1))
    return False
