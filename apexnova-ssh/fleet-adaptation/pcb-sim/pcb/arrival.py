"""Settings for the PCB simulation service."""
import json
from dataclasses import dataclass
from pathlib import Path

from .config_model import effective_config, validate_arrival, validate_number


DEFAULT_CONFIG = Path(__file__).resolve().parent.parent / 'config.json'


def load_config(path):
    config = json.loads(path.read_text(encoding='utf-8-sig'))
    if not isinstance(config, dict):
        raise ValueError('PCB 配置须为 JSON 对象')
    config = effective_config(config)
    max_waypoints = config['max_waypoints']
    validate_number('max_waypoints', max_waypoints, 1, 100, True, 100)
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
        validate_arrival(options)
        return cls(**{name: options[name] for name in cls.__dataclass_fields__})

    def stopped(self, position):
        return (position['horizontal_speed'] <= self.horizontal_speed_mps
                and abs(position['vertical_speed']) <= self.vertical_speed_mps)

    def within_inner(self, horizontal, vertical):
        return horizontal <= self.horizontal_tolerance_m and vertical <= self.height_tolerance_m

    def within_outer(self, horizontal, vertical):
        return horizontal <= self.fine_horizontal_tolerance_m and vertical <= self.fine_height_tolerance_m
