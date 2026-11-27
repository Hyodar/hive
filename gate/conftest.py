"""pytest fixtures; the helpers live in gatekit.py so test modules can import them by a unique name."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from gatekit import no_processes, gw  # noqa: E402,F401
