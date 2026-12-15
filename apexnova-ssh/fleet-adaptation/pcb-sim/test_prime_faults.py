from pcb.prime import telemetry_frames
from unittest import TestCase


class PrimeFaultsTest(TestCase):
    def test_status(self):
        data = dict(check_status='VALID', errors_count1=0, errors_count2=0, errors_count3=0, errors_count4=0)
        entry = dict(age_s=.123, fresh=True, data=data)
        snapshot = dict(connected=True, messages={'SYS_STATUS': entry})
        health, _ = telemetry_frames(snapshot)
        self.assertEqual(health['freshness']['SYS_STATUS'], dict(age_ms=123, fresh=True))
        self.assertEqual(health['faults']['errors_count3'], 0)
        data['errors_count1'] = 8
        self.assertEqual(telemetry_frames(snapshot)[0]['faults']['errors_count1'], 8)
        for case in (dict(entry, age_s=3.1), dict(entry, fresh=False), {},
                     dict(entry, data=dict(data, errors_count3=None)),
                     dict(entry, data=dict(data, check_status='INVALID'))):
            snapshot['messages']['SYS_STATUS'] = case
            self.assertNotIn('errors_count1', telemetry_frames(snapshot)[0]['faults'])
