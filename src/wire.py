"""Compatibility shim: the module moved to dftnet.protocol.wire.

Kept so that `import wire` keeps working for scripts and the test sandbox.
The alias is the same module object, so monkeypatching stays consistent.
"""

import sys

from dftnet.protocol import wire as _impl

sys.modules[__name__] = _impl
