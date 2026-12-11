"""C12 wire format with optional negotiation and unversioned compatibility.

An acquired connection owns motion until disconnect. read_photo uses an
independent connection without acquiring the slot. Its JSON response is
followed immediately by exactly size_bytes bytes without a delimiter.
"""
import json

REQUEST_LINE_BYTES = 8192
RESPONSE_LINE_BYTES = 64 * 1024
PHOTO_BLOCK_BYTES = 64 * 1024
PROTOCOL_VERSION = 1
OPERATIONS = frozenset(('negotiate', 'check', 'acquire', 'pose', 'capture', 'result', 'read_photo'))


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False).encode() + b'\n'


def decode_request(line):
    if len(line) > REQUEST_LINE_BYTES + 1 or not line.endswith(b'\n'):
        raise ValueError('C12 请求行无效或过长')
    request = json.loads(line)
    if not isinstance(request, dict) or request.get('op') not in OPERATIONS:
        raise ValueError('未知 C12 操作')
    if 'version' in request and (type(request['version']) is not int
                                  or request['version'] != PROTOCOL_VERSION):
        raise ValueError('不支持的 C12 协议版本')
    return request


def negotiate(stream):
    """Probe once on a fresh connection. Legacy errors carry no control action."""
    stream.write(encode(dict(op='negotiate', versions=[PROTOCOL_VERSION])))
    stream.flush()
    try:
        result = read_response(stream)
    except RuntimeError as error:
        if str(error) in ('请先获取 C12 动作槽', '未知 C12 操作'):
            return None
        raise
    if (not isinstance(result, dict) or type(result.get('version')) is not int
            or result != {'version': PROTOCOL_VERSION}):
        raise RuntimeError('不支持的 C12 协议版本')
    return PROTOCOL_VERSION


def read_response(stream):
    line = stream.readline(RESPONSE_LINE_BYTES + 1)
    if not line.endswith(b'\n') or len(line) > RESPONSE_LINE_BYTES:
        raise RuntimeError('C12 板端代理响应无效或断开')
    response = json.loads(line)
    if not isinstance(response, dict):
        raise RuntimeError('C12 板端代理响应无效')
    if 'error' in response:
        raise RuntimeError(response['error'])
    return response['result']
