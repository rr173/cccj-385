#!/usr/bin/env python3
"""Convenience root entry point (same as server.py).

Run: python3 /workspace/app.py [--port 8000]
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from typeworkshop.server import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
