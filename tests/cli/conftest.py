"""pytest fixtures; the helpers live in clikit.py so test modules can import them by a unique name."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from clikit import cli  # noqa: E402

__all__ = ["cli"]
