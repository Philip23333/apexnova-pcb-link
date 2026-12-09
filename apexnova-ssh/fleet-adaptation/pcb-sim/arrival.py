"""Settings for the PCB simulation service."""
import json
import math
from dataclasses import dataclass
from pathlib import Path


DEFAULT_CONFIG = Path(__file__).with_name('config.json')


def load_config(path):
    config = json.loads(path.read_text(encoding='utf-8-sig'))
    if not isinstance(config, dict):
        raise ValueError('PCB 配置须为 JSON 对象')
    max_waypoints = config.get('max_waypoints')
    if type(max_waypoints) is not int or not 1 <= max_waypoints <= 100:
        raise ValueError('max_waypoints 须为 1 至 100 之间的整数')
    if 'arrival' not in config and path.resolve() != DEFAULT_CONFIG.resolve():
        config['arrival'] = json.loads(DEFAULT_CONFIG.read_text(encoding='utf-8-sig'))['arrival']
    return max_waypoints, ArrivalConfig.from_options(config.get('arrival'))


@dataclass(frozen=True)
class ArrivalConfig:
    horizontal_tolerance_m: float
    height_tolerance_m: float
    horizontal_speed_mps: float
    vertical_speed_mps: float
    stable_s: float
    fine_horizontal_tolerance_m: float
    fine_height_tolerance_m: float
    fine_speed_mps: float
    max_fine_adjustments: int
    max_attempts: int

    @classmethod
    def from_options(cls, options):
        if not isinstance(options, dict):
            raise ValueError('arrival 须为 JSON 对象')

        def decimal(name):
            value = options.get(name)
            if type(value) not in (int, float) or not 0 < value < math.inf:
                raise ValueError(f'arrival.{name} 须为有限正数')
            return value

        def count(name):
            value = options.get(name)
            if type(value) is not int or value < 1:
                raise ValueError(f'arrival.{name} 须为正整数')
            return value

        settings = cls(
            horizontal_tolerance_m=decimal('horizontal_tolerance_m'),
            height_tolerance_m=decimal('height_tolerance_m'),
            horizontal_speed_mps=decimal('horizontal_speed_mps'),
            vertical_speed_mps=decimal('vertical_speed_mps'),
            stable_s=decimal('stable_s'),
            fine_horizontal_tolerance_m=decimal('fine_horizontal_tolerance_m'),
            fine_height_tolerance_m=decimal('fine_height_tolerance_m'),
            fine_speed_mps=decimal('fine_speed_mps'),
            max_fine_adjustments=count('max_fine_adjustments'),
            max_attempts=count('max_attempts'),
        )
        if (settings.fine_horizontal_tolerance_m < settings.horizontal_tolerance_m
                or settings.fine_height_tolerance_m < settings.height_tolerance_m):
            raise ValueError('微调外圈的水平和高度容差须分别大于或等于内圈容差')
        return settings

    def stopped(self, position):
        return (position['horizontal_speed'] <= self.horizontal_speed_mps
                and abs(position['vertical_speed']) <= self.vertical_speed_mps)

    def within_inner(self, horizontal, vertical):
        return horizontal <= self.horizontal_tolerance_m and vertical <= self.height_tolerance_m

    def within_outer(self, horizontal, vertical):
        return horizontal <= self.fine_horizontal_tolerance_m and vertical <= self.fine_height_tolerance_m
