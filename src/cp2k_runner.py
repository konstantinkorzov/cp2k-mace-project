"""Compatibility shim: the module moved to dftnet.worker.cp2k."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dftnet.worker import cp2k as _impl  # noqa: E402

sys.modules[__name__] = _impl
