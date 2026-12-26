#!/usr/bin/env python3
"""Panel adapter for the local block explorer. Logic lives in dftnet.explorer."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dftnet.explorer import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
