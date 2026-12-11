"""Compatibility import for pcb.c12."""
import importlib
import sys

sys.modules[__name__] = importlib.import_module('pcb.c12')
