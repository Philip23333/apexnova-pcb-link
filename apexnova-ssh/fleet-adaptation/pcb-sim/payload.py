"""Compatibility entry point for pcb.payload."""
import importlib
import sys

implementation = importlib.import_module('pcb.payload')
if __name__ == '__main__':
    implementation.main()
else:
    sys.modules[__name__] = implementation
