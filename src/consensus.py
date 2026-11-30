"""Compatibility shim: the module moved to dftnet.protocol.consensus."""

import sys

from dftnet.protocol import consensus as _impl

sys.modules[__name__] = _impl
