#!/usr/bin/env python3
"""Wallet CLI. The implementation lives in dftnet.wallet.core."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dftnet.wallet.core import main  # noqa: E402

if __name__ == "__main__":
    main()
