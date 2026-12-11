"""Read-only browser access to the PCB simulation journal over an SSH tunnel."""
import argparse
import json
import re
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit


RUN_ID = r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}'
RUN_PATH = re.compile(rf'/api/runs/({RUN_ID})(?:/photos/({RUN_ID}))?')
STATIC = {
    '/': ('index.html', 'text/html; charset=utf-8'),
    '/observer.css': ('observer.css', 'text/css; charset=utf-8'),
    '/observer.js': ('observer.js', 'text/javascript; charset=utf-8'),
}


def read_run(path):
    return json.loads(path.read_text(encoding='utf-8'))


def list_runs(root):
    runs = []
    for path in root.glob('*/run.json'):
        if not re.fullmatch(RUN_ID, path.parent.name):
            continue
        try:
            run = read_run(path)
        except FileNotFoundError:
            continue
        events, pack = run['events'], run['pack']
        runs.append({
            'id': path.parent.name,
            'device_id': pack['device_id'],
            'finish': pack['flight']['finish'],
            'status': run['status'],
            'started_at': events[0]['at'] if events else None,
        })
    return sorted(runs, key=lambda run: datetime.fromisoformat(run['started_at'])
                  if run['started_at'] else datetime.min.replace(tzinfo=timezone.utc),
                  reverse=True)


def handler(root):
    assets = Path(__file__).resolve().parent / 'observer'

    class ObserverHandler(BaseHTTPRequestHandler):
        def respond(self, status, data, media_type):
            self.send_response(status)
            self.send_header('Content-Type', media_type)
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Content-Security-Policy',
                             "default-src 'self'; base-uri 'none'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(data)

        def send_json(self, status, value):
            self.respond(status, json.dumps(value, ensure_ascii=False).encode(),
                         'application/json; charset=utf-8')

        def do_GET(self):
            if self.headers.get('Host') not in ('127.0.0.1:9492', 'localhost:9492'):
                self.send_json(403, {'error': '请通过本机 SSH 转发访问'})
                return
            path = urlsplit(self.path).path
            try:
                if path in STATIC:
                    filename, media_type = STATIC[path]
                    self.respond(200, (assets / filename).read_bytes(), media_type)
                    return
                if path == '/api/runs':
                    self.send_json(200, list_runs(root))
                    return
                if route := RUN_PATH.fullmatch(path):
                    directory = root / route[1]
                    run = read_run(directory / 'run.json')
                    if route[2] is None:
                        self.send_json(200, run)
                        return
                    if any(photo['capture_id'] == route[2] for photo in run['photos']):
                        self.respond(200, (directory / (route[2] + '.jpg')).read_bytes(), 'image/jpeg')
                        return
            except FileNotFoundError:
                pass
            self.send_json(404, {'error': '记录不存在'})

        def do_POST(self):
            self.send_json(405, {'error': '观测接口仅供读取'})

        def log_request(self, code='-', size='-'):
            if str(code).startswith('5'):
                super().log_request(code, size)

    return ObserverHandler


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--data', type=Path, required=True)
    args = parser.parse_args()
    if not args.data.is_dir():
        parser.error('PCB 运行记录目录不存在')
    ThreadingHTTPServer(('127.0.0.1', 9492), handler(args.data)).serve_forever()


if __name__ == '__main__':
    main()
