"""Compatibility shim: the module moved to dftnet.core.reasons."""

import sys

from dftnet.core import reasons as _impl

sys.modules[__name__] = _impl
