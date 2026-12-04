"""Shared simulation sensor and media-output configuration (no process side effects)."""


def integer(value, label, low, high):
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValueError(f'{label} must be an integer in {low}..{high}')
    return value


def normalize_camera(camera=None):
    """Expand legacy width/height/fps without changing its output dimensions."""
    if camera is None:
        camera = {}
    if not isinstance(camera, dict):
        raise ValueError('camera must be an object')
    groups = {'source', 'photo', 'recording', 'stream'}
    legacy = {'width', 'height', 'fps'}
    if set(camera) - groups - legacy or (groups.intersection(camera) and legacy.intersection(camera)):
        raise ValueError('camera requires source/photo/recording/stream or legacy width/height/fps')
    source = camera.get('source', camera if not groups.intersection(camera) else {})
    if not isinstance(source, dict) or set(source) - legacy:
        raise ValueError('camera.source requires width/height/fps')
    source = dict(width=source.get('width', 640), height=source.get('height', 480), fps=source.get('fps', 15))
    result = dict(source=source)
    defaults = dict(
        photo=dict(width=source['width'], height=source['height'], jpeg_quality=2),
        recording=dict(**source, crf=20),
        stream=dict(**source, bitrate_kbps=1200))
    for name, default in defaults.items():
        output = camera.get(name, {})
        if not isinstance(output, dict) or set(output) - set(default):
            raise ValueError(f'Invalid camera.{name} fields')
        result[name] = {**default, **output}
    for name, output in result.items():
        for key, low, high in [('width', 160, 1920), ('height', 120, 1080), ('fps', 1, 30)]:
            if key not in output:
                continue
            value = integer(output[key], f'camera.{name}.{key}', low, high)
            if key != 'fps' and value % 2:
                raise ValueError(f'camera.{name}.{key} must be even')
            if name != 'source' and value > source[key]:
                raise ValueError(f'camera.{name}.{key} must not exceed camera.source.{key}')
    integer(result['photo']['jpeg_quality'], 'camera.photo.jpeg_quality', 1, 31)
    integer(result['recording']['crf'], 'camera.recording.crf', 0, 51)
    integer(result['stream']['bitrate_kbps'], 'camera.stream.bitrate_kbps', 64, 20000)
    return result


def raw_input_args(source):
    return ['-f', 'rawvideo', '-pixel_format', 'rgb24',
            '-video_size', f'{source["width"]}x{source["height"]}',
            '-framerate', str(source['fps']), '-i', 'pipe:0']


def scale_filter(output):
    # Pad instead of cropping or stretching when output and sensor ratios differ.
    width, height = output['width'], output['height']
    return (f'scale={width}:{height}:force_original_aspect_ratio=decrease:force_divisible_by=2,'
            f'pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1')


def recording_args(camera):
    output = camera['recording']
    return ['-an', '-vf', f'fps={output["fps"]},' + scale_filter(output),
            '-c:v', 'libx264', '-preset', 'veryfast', '-crf', str(output['crf']),
            '-pix_fmt', 'yuv420p', '-g', str(output['fps'])]


def stream_args(camera):
    output = camera['stream']
    bitrate = output['bitrate_kbps']
    return ['-an', '-vf', f'fps={output["fps"]},' + scale_filter(output),
            '-c:v', 'libx264', '-preset', 'ultrafast', '-tune', 'zerolatency',
            '-pix_fmt', 'yuv420p', '-profile:v', 'baseline', '-b:v', f'{bitrate}k',
            '-maxrate', f'{bitrate * 5 // 4}k', '-bufsize', f'{bitrate * 5 // 4}k',
            '-g', str(output['fps']), '-keyint_min', str(output['fps']), '-sc_threshold', '0']
