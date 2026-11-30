#!/usr/bin/env python3
"""Stub worker entry point. The implementation lives in dftnet.worker.stub."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dftnet.worker.stub import main  # noqa: E402

if __name__ == "__main__":
    main()
