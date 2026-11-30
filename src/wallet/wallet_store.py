"""Compatibility shim: the module moved to dftnet.wallet.store."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dftnet.wallet import store as _impl  # noqa: E402

sys.modules[__name__] = _impl
