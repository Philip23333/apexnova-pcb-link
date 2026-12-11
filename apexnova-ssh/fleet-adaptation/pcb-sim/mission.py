"""Compatibility import for pcb.mission."""
import importlib
import sys

sys.modules[__name__] = importlib.import_module('pcb.mission')
