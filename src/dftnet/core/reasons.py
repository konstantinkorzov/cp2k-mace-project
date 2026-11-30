"""Stable integer reason codes shared by the master and the tests.

Human-facing messages are translated and may change; tests and callers must
rely on these codes, not on substrings of the text.

Codes are grouped: 1xxx - calculation acceptance, 2xxx - mempool/transactions,
3xxx - network/reorg.
"""

OK = 0

# Acceptance (verify_state_payload / submit-result)
INVALID_PAYLOAD = 1001
N_ATOMS_OUT_OF_RANGE = 1002
STALE_TASK = 1003
GEOMETRY_MISMATCH = 1004
STATE_TOO_LARGE = 1005
STATE_SYNTAX = 1006
NAO_MISMATCH = 1007
NOT_CONVERGED = 1008
QUOTA = 1009
HEAD_MISMATCH = 1010

# Mempool / transactions
MEMPOOL_FULL = 2001
REPLACE_TOO_CHEAP = 2002
TX_SHAPE = 2003

# Network / reorg
BRANCH_PRECHECK = 3001
BRANCH_TOO_LONG = 3002
