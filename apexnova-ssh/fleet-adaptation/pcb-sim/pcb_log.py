"""Compatibility import for pcb.pcb_log."""
import importlib
import sys

sys.modules[__name__] = importlib.import_module('pcb.pcb_log')
