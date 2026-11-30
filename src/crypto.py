"""Compatibility shim: the module moved to dftnet.protocol.crypto."""

import sys

from dftnet.protocol import crypto as _impl

sys.modules[__name__] = _impl
