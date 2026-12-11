"""Compatibility import for pcb.flight."""
import importlib
import sys

sys.modules[__name__] = importlib.import_module('pcb.flight')
