"""Compatibility entry point for tools.dashboard."""
import importlib
import sys

implementation = importlib.import_module('tools.dashboard')
if __name__ == '__main__':
    implementation.main()
else:
    sys.modules[__name__] = implementation
