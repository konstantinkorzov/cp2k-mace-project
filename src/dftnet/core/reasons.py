"""Stable integer reason codes shared by the master and the tests.

Human-facing messages are translated and may change; tests and callers must
rely on these codes, not on substrings of the text.

Codes are grouped: 1xxx - calculation acceptance, 2xxx - mempool/transactions,
3xxx - network/reorg, 4xxx - block/history and dft.json.

A problem produced by a pure rule (protocol/, chain/verify) is a `Problem`: it
IS a string (so `", ".join(problems)` and every existing caller keep working)
with an integer `.code` attached. New code reads `p.code` (or `codes_of`), the
old code keeps reading the text - that is what makes the migration incremental.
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
TX_VALUE_TYPE = 2011          # an amount that is not an integer
TX_VALUE_RANGE = 2012         # zero or negative amount
TX_VALUE_LIMIT = 2013         # above MAX_OUTPUT_VALUE
TX_POLICY = 2014              # policy schema
TX_FORKID = 2015              # another chain (the forkid of v18+)
TX_TXID = 2016                # txid does not match the body
TX_UNKNOWN_INPUT = 2017       # unknown or already spent output
TX_IMMATURE = 2018            # coinbase spent before maturity
TX_SUM = 2019                 # inputs < outputs
TX_SIGNATURE = 2020           # bad signature / signing key not in the policy
TX_KEY_MISMATCH = 2021        # a key that does not own the address
TX_NO_WITNESS = 2022          # an input without signatures
TX_SIGNATURE_COUNT = 2023     # m_of_n: too few valid signatures
TX_UNCONFIRMED = 2024         # input not confirmed enough for this spend
TX_TOO_MANY_INPUTS = 2025
TX_PQ_MISSING = 2026       # a required PQ key is absent (address / policy commit)
TX_PQ_KEY = 2027          # an entry answers no spent output (a foreign key lands here)
TX_PQ_SIGNATURE = 2028   # the ML-DSA signature does not verify

# Network / reorg
BRANCH_PRECHECK = 3001
BRANCH_TOO_LONG = 3002

# Block / history / dft.json
BLOCK_VERSION = 4001
BLOCK_HEADER_FIELDS = 4002
BLOCK_SEQ = 4003
BLOCK_SYSTEM = 4004
BLOCK_SCHEDULE = 4006         # n_atoms vs the schedule
BLOCK_COMPOSITION = 4007
BLOCK_CHEMISTRY = 4008
BLOCK_CHARGE = 4009
BLOCK_MULTIPLICITY = 4010
BLOCK_DIM = 4011
BLOCK_DIAMETER = 4012
BLOCK_TIME = 4013             # created_at
BLOCK_ID = 4014               # block_id vs the header content
BLOCK_TX_ROOT = 4015
BLOCK_COINBASE = 4016         # coinbase count, height, cap
BLOCK_DUP_TX = 4017
BLOCK_GEOMETRY = 4018
BLOCK_STATE = 4023            # state_sha256 / state_path / the blob itself
BLOCK_PROFILE = 4024          # cp2k_version / cp2k_build / cp2k_params
DFT_NUMBER = 4019             # a non-finite / non-numeric value
DFT_ENERGY = 4020             # E_hartree vs E_ev
DFT_SPECIES = 4021
DFT_BINDING = 4022            # E_binding vs E and E_iso
BLOCK_TX_COUNT = 4025         # transfers per block
BLOCK_CHECK = 4026            # a block that could not be checked at all
DFT_DIAMETER = 4027           # dft.json atom_diameter vs the header
BLOCK_UTXO_ROOT = 4028        # utxo_root vs the set after the block
BLOCK_CHECKPOINT = 4035       # block at a pinned checkpoint height differs

# v30.1 job template
TEMPLATE_SHAPE = 4029         # fields, size, dim, nonce, composition
TEMPLATE_HASH = 4030          # template_hash vs the body
TEMPLATE_BASE = 4031          # base_id is not a block id / not an ancestor
TEMPLATE_PAYOUT = 4032        # worker address is not payable
TEMPLATE_REWARD = 4033        # coinbase does not pay the template address 25M
TEMPLATE_DUPLICATE = 4034     # the structure is already known (novelty)


class Problem(str):
    """A message that also carries its stable code.

    It is a `str`, so every existing caller (`"; ".join(problems)`, substring
    checks in old tests, JSON) keeps working unchanged; new code reads `.code`.
    """

    code: int = OK

    def __new__(cls, text: str, code: int = OK):
        obj = super().__new__(cls, text)
        obj.code = int(code)
        return obj


def problem(code: int, text: str) -> str:
    """A coded problem for a `problems` list.

    Annotated as `str` on purpose: a `Problem` IS one, and `list[Problem]` is not
    `list[str]` for a type checker, so every existing `list[str]` signature would
    have to change. The code lives on the object at runtime (`getattr(p, "code")`,
    `has_code`), and a static reader sees a plain string.
    """
    return Problem(text, code)


def codes_of(problems) -> list[int]:
    """Codes of a problem list (plain strings count as OK)."""
    return [int(getattr(p, "code", OK)) for p in problems or []]


def has_code(problems, code: int) -> bool:
    """Is this code among the problems (tests and callers)?"""
    return int(code) in codes_of(problems)
