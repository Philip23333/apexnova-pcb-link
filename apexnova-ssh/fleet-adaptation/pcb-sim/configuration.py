"""Compatibility import for pcb.configuration."""
import importlib
import sys

sys.modules[__name__] = importlib.import_module('pcb.configuration')
