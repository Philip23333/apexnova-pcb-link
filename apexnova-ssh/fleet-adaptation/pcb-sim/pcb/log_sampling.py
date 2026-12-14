"""Window aggregation for records explicitly marked as aggregatable."""


class WindowSampler:
    def __init__(self, window_ms, message_windows=None):
        self.width = window_ms
        self.message_windows = message_windows or {}
        self.windows = {}

    def collect(self, items, now, stopping, idle_width=None):
        ready = []
        for row, group in items:
            if group is None:
                ready.append(row)
                continue
            default = self.width if row.get('execution_id') else idle_width or self.width
            width = self.message_windows.get(str(row['data'].get('message_type')), default)
            tick = row['monotonic_time'] // width * width
            key = (row['source'], row['direction'], group, row.get('execution_id'), width, tick)
            count = self.windows[key][1] if key in self.windows else 0
            omitted = row['data'].get('raw_samples_omitted', 0)
            if key in self.windows:
                previous = self.windows[key][0]
                omitted += previous['data'].get('raw_samples_omitted', 0)
                if previous['monotonic_time'] > row['monotonic_time']:
                    row = previous
            if omitted:
                row['data'] = dict(row['data'], raw_samples_omitted=omitted)
            self.windows[key] = (row, count + 1)
        for key, (row, count) in tuple(self.windows.items()):
            start = key[-1]
            end = start + key[-2]
            if stopping or end <= now:
                row['data'] = dict(row['data'], window_start_ms=start, window_end_ms=end, count=count,
                                   aggregation_version=1, strategy='latest',
                                   raw_sample_count=int('raw_b64' in row))
                ready.append(row)
                del self.windows[key]
        return ready
