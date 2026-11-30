"""Compatibility shim: the module moved to dftnet.protocol.geometry.

Kept so that `import structure_generator` (master, worker, tests) keeps working.
"""

import sys

from dftnet.protocol import geometry as _impl

sys.modules[__name__] = _impl
