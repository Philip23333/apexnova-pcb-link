"""Compatibility entry point for pcb_board.c12_board_agent."""
import importlib
import sys

implementation = importlib.import_module('pcb_board.c12_board_agent')
if __name__ == '__main__':
    implementation.main()
else:
    sys.modules[__name__] = implementation
