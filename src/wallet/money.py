"""Compatibility shim: the module moved to dftnet.core.money."""

import sys

from dftnet.core import money as _impl

sys.modules[__name__] = _impl
