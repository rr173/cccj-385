#!/usr/bin/env python3
"""Root launcher for the 书院数字工房 HTTP service.

Usage:  python3 /workspace/server.py [--host 0.0.0.0] [--port 8000] [--db PATH]
Environment: PORT, TYPEWORKSHOP_PORT, TYPEWORKSHOP_HOST, TYPEWORKSHOP_DB.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from typeworkshop.server import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
