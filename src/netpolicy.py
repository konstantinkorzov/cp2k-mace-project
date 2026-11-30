"""Compatibility shim: the module moved to dftnet.core.netpolicy."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from dftnet.core import netpolicy as _impl  # noqa: E402

sys.modules[__name__] = _impl
