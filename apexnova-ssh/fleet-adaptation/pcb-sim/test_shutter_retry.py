"""Exercise the agent retry loop without a camera or the vendor driver."""
import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch


class ShutterRetryTest(IsolatedAsyncioTestCase):
    async def test_pre_write_recheck_limits(self):
        path = Path(__file__).parent / 'pcb_board/c12_board_agent.py'
        spec = importlib.util.spec_from_file_location('pcb_board.retry_agent', path)
        board = importlib.util.module_from_spec(spec)
        vendor = SimpleNamespace(agent=None, protocol=SimpleNamespace(ControlError=RuntimeError))
        with patch.dict(sys.modules, {'webcontrol': vendor, 'webcontrol.control': SimpleNamespace(HardwareDriver=object)}):
            spec.loader.exec_module(board)
        for options, count in [({}, 3), ({'max_retries': 0}, 0), ({'interval_s': .1, 'max_retries': 2}, 2),
                               ({'window_s': .1}, 0)]:
            driver = board.MissionDriver(dict(socket='unused', shutter_retry=options, capture_request_s=3))
            driver.pose_task = Mock()
            driver.active_pose = ('test', {})
            driver.check_shutter_pose = Mock(side_effect=board.PoseUnstable())
            driver.capture_once = AsyncMock()
            with self.subTest(options=options), patch.object(board.asyncio, 'sleep', new=AsyncMock()) as delay:
                with self.assertRaises(board.PoseUnstable):
                    await driver.capture('id')
                self.assertEqual(delay.await_count, count)
                if count:
                    delay.assert_awaited_with(options.get('interval_s', .55))
                driver.capture_once.assert_not_awaited()
