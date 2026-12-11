"""Compatibility entry point for pcb.server."""
import importlib
import sys

implementation = importlib.import_module('pcb.server')
if __name__ == '__main__':
    implementation.main()
else:
    sys.modules[__name__] = implementation
