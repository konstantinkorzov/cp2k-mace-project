"""Public API of the chain layer (what the master, worker and wallet use).

This module is the single import surface for the chain: `import dftnet.chain`
gives the same names the old top-level module did, and
`python3 -m dftnet.chain <element_dir>` verifies a chain. Modules underneath
stay independent; the star imports keep the surface stable while internals move.
"""

# Modules that callers reach as attributes (chain.consensus, chain.crypto, ...).
from ..protocol import consensus, crypto, wire  # noqa: F401
from . import index  # noqa: F401
from . import utxo_trie  # noqa: F401

from .paths import *          # noqa: F401,F403
from .blobs import *          # noqa: F401,F403
from .store import *          # noqa: F401,F403
from .schedule import *       # noqa: F401,F403
from .files_views import *    # noqa: F401,F403
from .identity import *       # noqa: F401,F403
from .txbuild import *        # noqa: F401,F403
from .queries import *        # noqa: F401,F403
from .utxo_commit import *    # noqa: F401,F403
from .verify import *         # noqa: F401,F403
from .checkpoints import *    # noqa: F401,F403
from .blocks import *         # noqa: F401,F403

# Names that the star imports do not carry: consensus constants this module
# used to re-export, pure rules that only the protocol layer defines, and two
# private helpers the tests call directly.
from ..core.money import DEFAULT_FEE  # noqa: F401
from ..protocol.consensus import (  # noqa: F401
    BLOCK_VERSION, COINBASE_MATURITY, COINBASE_VALUE, DEFAULT_CONFIRMATIONS,
    MAX_OUTPUTS_PER_TX, MAX_TXS_PER_BLOCK, REWARD_VALUE, coinbase_split,
    subsidy_for,
)
from ..protocol.tx import htlc_hash, is_address, tx_fee  # noqa: F401
from .verify import _check_txs, _dft_problems  # noqa: F401

# Full parity with the old top-level facade: names that callers reached as
# chain.<name> even though they live in the protocol or in a private helper.
from ..protocol.block import (  # noqa: F401
    CHEMISTRY_KEYS, HEADER_FIELDS, MAX_NONCE, REQUIRED_CP2K_PARAMS,
    SYSTEM_RE, TX_ALLOWED_KEYS, TX_INPUT_KEYS, TX_OUTPUT_KEYS, TX_WITNESS_KEYS,
    _CHEM_STR_RE, _build_text_ok, _is_number,
    chemistry_problems, tx_shape_problems, tx_wire_size,
)
from ..protocol.tx import (  # noqa: F401
    ADDRESS_RE, HTLC_DOMAIN, KEY_RE, _policy_or_legacy, _policy_uses_hashlock,
    _witness_entries, policy_label, policy_problems, tx_fee_safe,
)
from ..protocol.hashing import (  # noqa: F401
    EMPTY_MERKLE_ROOT, EMPTY_UTXO_ROOT, geometry_seed, merkle_root,
)
from .verify import (  # noqa: F401
    _VERIFIED_SCHEMA, _chain_digest, _utxo_apply, _verify_block, _write_marker,
)
from .store import (  # noqa: F401
    _BLOCK_ID_CACHE, _block_id_of_file, _member_limit, _read_member, _zip_guard,
)
from .txbuild import _witness_for  # noqa: F401
from .identity import _CHAIN_IDS, _CHAIN_NAMES  # noqa: F401
from .files_views import _input_key  # noqa: F401
