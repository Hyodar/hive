"""pytest fixtures; the helpers live in gatekit.py so test modules can import them by a unique name."""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(HERE)), "gate"))
sys.path.insert(0, HERE)

from gatekit import gw, no_processes  # noqa: E402

__all__ = ["gw", "no_processes"]


def pytest_configure(config):
    config.addinivalue_line("markers", "local_gh: runs the installed gh's local --help output, never a request")
    config.addinivalue_line("markers", "local_tools: runs git and ssh-keygen on local temporary files")
