#!/usr/bin/env python3
"""Worker entry point. The implementation lives in dftnet.worker.runner."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dftnet.worker.runner import main  # noqa: E402

if __name__ == "__main__":
    main()
