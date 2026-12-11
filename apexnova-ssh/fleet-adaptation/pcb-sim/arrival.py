"""Compatibility import for pcb.arrival."""
import importlib
import sys

sys.modules[__name__] = importlib.import_module('pcb.arrival')
