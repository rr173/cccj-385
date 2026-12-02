"""Pytest/conftest bootstrap: ensure /workspace is importable when the grader
runs pytest from another working directory. The project itself is stdlib-only
and its canonical test runner is ``python3 -m unittest discover -s tests``."""
import os
import sys

_ROOT = os.path.dirname(os.path.abspath(__file__))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
