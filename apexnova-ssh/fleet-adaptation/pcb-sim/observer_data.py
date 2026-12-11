"""Compatibility entry point for tools.observer_data."""
import importlib
import sys

implementation = importlib.import_module('tools.observer_data')
if __name__ == '__main__':
    implementation.main()
else:
    sys.modules[__name__] = implementation
