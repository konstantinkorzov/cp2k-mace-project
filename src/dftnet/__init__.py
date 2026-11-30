"""dftnet - a zero-trust network of verifiable DFT calculations.

The package is layered strictly one way:

    core <- protocol <- storage/transport <- master/worker/wallet <- entrypoints

`core` defines contracts (money, reason codes, ports, config); `protocol`
contains pure functions (wire canon, consensus rules, crypto, tx/block
geometry). Nothing here performs I/O.
"""

__version__ = "0.1.0"
