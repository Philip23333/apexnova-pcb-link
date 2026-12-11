"""Compatibility entry point for tools.observer."""
import importlib
import sys

implementation = importlib.import_module('tools.observer')
if __name__ == '__main__':
    implementation.main()
else:
    sys.modules[__name__] = implementation
