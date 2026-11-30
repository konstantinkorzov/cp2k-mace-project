"""Compatibility shim: the module moved to dftnet.chain.index."""

import sys

from dftnet.chain import index as _impl

sys.modules[__name__] = _impl
