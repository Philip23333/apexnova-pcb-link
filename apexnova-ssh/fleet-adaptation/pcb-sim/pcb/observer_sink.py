"""Independent rotating observer output for already sequenced log records."""
import json
from pathlib import Path


class ObserverSink:
    def __init__(self, directory, max_bytes):
        self.path = Path(directory) / 'observer.ndjson'
        self.max_bytes = max_bytes

    def write(self, rows):
        traces = [row for row in rows if row.get('execution_id') and row['source'] != 'mission']
        if not traces:
            return
        data = ''.join(json.dumps(row, ensure_ascii=False, allow_nan=False, separators=(',', ':')) + '\n'
                       for row in traces).encode()
        if self.path.exists() and self.path.stat().st_size + len(data) > self.max_bytes:
            self.path.replace(self.path.with_name('observer.previous.ndjson'))
        with self.path.open('ab') as output:
            output.write(data)
