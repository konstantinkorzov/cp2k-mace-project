"""Pure block-header rules: schema, types, schedule, chemistry, profile.

`validate_header` answers a question about values only: it never reads files or
the network, so the master, a peer and the tests share the same verdict.
"""

import calendar
import json
import re
import time
from datetime import datetime

from ..core import reasons as rc
from . import consensus, crypto, wire  # noqa: F401 - re-exported by dftnet.chain
from . import pq as pq_sig
from .consensus import BLOCK_VERSION
from .hashing import ZERO_HASH, block_id_of
from .template import template_from_header, template_shape_problems
from .tx import KEY_RE, SHA_RE

STATE_PATH_RE = re.compile(r"^blobs/[0-9a-f]{64}\.wfn$")

HEADER_FIELDS = frozenset({
    "version", "seq", "system", "composition", "chemistry", "charge",
    "multiplicity", "n_atoms", "dim", "atom_diameter",
    "prev_id", "created_at", "state_sha256", "state_path", "cp2k_version",
    "cp2k_build", "cp2k_params", "tx_root", "utxo_root", "nonce",
    "dft_sha256", "geom_version", "block_id",
})

# v30.1: block 1 is the genesis with the plain v30 header; every computed
# block (seq >= 2) keeps that header and adds the template hash, its base block
# and the payout address. There is no other block form any more.
V301_HEADER_FIELDS = frozenset({"template_hash", "base", "worker_address"})
HEADER_FIELDS_V301 = HEADER_FIELDS | V301_HEADER_FIELDS

REQUIRED_CP2K_PARAMS = ("cutoff", "rel_cutoff", "eps_default", "eps_scf",
                        "max_scf", "min_cell_size", "cell_padding_frac",
                        "cell_max_factor", "box_padding", "dftd3",
                        "dftd3_type", "dftd3_reference", "dftd3_r_cutoff")

SYSTEM_RE = re.compile(r"^[A-Za-z][A-Za-z0-9._-]{0,63}$")

# Forkid: 32 bytes, lowercase hex. It is written into every transaction body
# (so into txid, and through it into the signature) and means "the block_id of
# block 1" (audit 6e0b05f, M-01). The system name stays in `system` as a human
# label; it is NOT the identity: two chains of Cu share it.
FORKID_RE = re.compile(r"^[0-9a-f]{64}$")
FORKID_BYTES = 32

SYMBOL_RE = re.compile(r"^[A-Z][a-z]?$")

MAX_NONCE = 2 ** 64 - 1

TX_ALLOWED_KEYS = frozenset({"version", "type", "inputs", "outputs", "txid",
                             "height", "forkid", "pq"})

TX_INPUT_KEYS = frozenset({"txid", "vout", "public_key", "signature",
                           "witness", "branch", "preimage", "coinbase"})

TX_WITNESS_KEYS = frozenset({"key", "signature"})

TX_OUTPUT_KEYS = frozenset({"value", "policy"})

_CHEM_STR_RE = re.compile(r"^[A-Za-z0-9_.+/-]{1,64}$")

CHEMISTRY_KEYS = frozenset({"basis", "potential", "valence"})


BLOCK_TIME_FMT = "%Y-%m-%dT%H:%M:%SZ"


def parse_block_time(value) -> int | None:
    """Block time as epoch seconds; None when it is not ISO 8601 UTC.

    The one parser for `created_at`: the header check and the schedule both use
    it, so "which strings are a valid block time" has a single answer.
    """
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.strptime(value, BLOCK_TIME_FMT)
    except (TypeError, ValueError):
        return None
    return int(calendar.timegm(stamp.timetuple()))


def format_block_time(sec: int) -> str:
    """Epoch seconds as the canonical block time string."""
    return time.strftime(BLOCK_TIME_FMT, time.gmtime(int(sec)))


def tx_shape_problems(tx) -> list[str]:
    """Transaction shape: known fields, and lists where lists are expected.

    `inputs`/`outputs` are typed BEFORE they are iterated: `{"inputs": 5}` used
    to raise `TypeError: 'int' object is not iterable`, and the route answered
    500 instead of "rejected" (audit 2026-12-03, A-02). A garbage submission
    must cost one comparison and a log line, nothing else.
    """
    if not isinstance(tx, dict):
        return [rc.problem(rc.TX_SHAPE, "tx is not an object")]
    if tx.get("type") not in ("transfer", "coinbase"):
        return [rc.problem(rc.TX_SHAPE,
                           f"unknown transaction type {tx.get('type')!r}")]
    problems = []
    for key in ("inputs", "outputs"):
        if not isinstance(tx.get(key), list):
            problems.append(rc.problem(rc.TX_SHAPE, f"{key} is not a list"))
    if problems:
        return problems
    # Strict type: Python's `8.0 == 8` (and `True == 1`) let a float version
    # through shape checks while Wire encodes int and float with different
    # tags, so the txid differs from the canonical one (audit 2026-12-29,
    # A-2).
    version = tx.get("version")
    if type(version) is not int or version != consensus.TX_VERSION:
        problems.append(rc.problem(
            rc.TX_SHAPE,
            f"version {version!r} != {consensus.TX_VERSION}"))
    if "pq" in tx and tx.get("type") == "coinbase":
        problems.append(rc.problem(
            rc.TX_SHAPE, "coinbase: a pq list is not allowed"))
    if "pq" in tx:
        problems.extend(pq_shape_problems(tx.get("pq")))
    allowed = TX_ALLOWED_KEYS if tx.get("type") == "coinbase" else \
        (TX_ALLOWED_KEYS - {"height"})
    extra = set(tx) - allowed
    if extra:
        problems.append(rc.problem(rc.TX_SHAPE,
                                   f"unknown transaction fields: {sorted(extra)}"))
    for i in tx.get("inputs") or []:
        if isinstance(i, dict):
            extra_i = set(i) - TX_INPUT_KEYS
            if extra_i:
                problems.append(rc.problem(
                    rc.TX_SHAPE, f"unknown input fields: {sorted(extra_i)}"))
            witness = i.get("witness")
            if witness is not None:
                if not isinstance(witness, list) or len(witness) > consensus.POLICY_MAX_KEYS:
                    problems.append(rc.problem(
                        rc.TX_SHAPE, "witness: a list of signatures is required"))
                else:
                    for w in witness:
                        if not isinstance(w, dict):
                            problems.append(rc.problem(
                                rc.TX_SHAPE, "witness: item is not an object"))
                            continue
                        extra_w = set(w) - TX_WITNESS_KEYS
                        if extra_w:
                            problems.append(rc.problem(
                                rc.TX_SHAPE,
                                f"unknown witness fields: {sorted(extra_w)}"))
            branch = i.get("branch")
            if branch is not None and type(branch) is not int:
                problems.append(rc.problem(
                    rc.TX_SHAPE, "branch is not an integer"))
            preimage = i.get("preimage")
            if preimage is not None and (
                    not isinstance(preimage, str)
                    or not KEY_RE.match(preimage.lower())):
                problems.append(rc.problem(
                    rc.TX_SHAPE, "preimage must be 32 bytes hex"))
        else:
            # A non-object item used to pass silently and then crashed
            # txid_of() with AttributeError on peer data (audit 2026-12-19,
            # A-3).
            problems.append(rc.problem(rc.TX_SHAPE, "input is not an object"))
    for o in tx.get("outputs") or []:
        if isinstance(o, dict):
            extra_o = set(o) - TX_OUTPUT_KEYS
            if extra_o:
                problems.append(rc.problem(
                    rc.TX_SHAPE, f"unknown output fields: {sorted(extra_o)}"))
        else:
            problems.append(rc.problem(rc.TX_SHAPE, "output is not an object"))
    forkid = tx.get("forkid")
    genesis_coinbase = tx.get("type") == "coinbase" and tx.get("height") == 1
    if genesis_coinbase:
        # The forkid is the block_id of block 1: the genesis coinbase cannot
        # carry it (the hash does not exist yet), and storing anything there
        # would change txid without binding it to a chain.
        if forkid is not None:
            problems.append(rc.problem(
                rc.TX_FORKID, "the genesis coinbase carries no forkid"))
    elif not isinstance(forkid, str) or not FORKID_RE.match(forkid):
        problems.append(rc.problem(
            rc.TX_FORKID,
            f"forkid {str(forkid)[:16]!r} is not 64 hex of a chain identity "
            f"(the block_id of block 1, not the element name)"))
    return problems


def tx_wire_size(tx: dict) -> int:
    """Size of the tx in the same serialization it gets in a block."""
    return len(json.dumps(tx, ensure_ascii=False, separators=(",", ":")))


def _is_number(value) -> bool:
    return (type(value) is int or type(value) is float) and \
           not (isinstance(value, float) and (value != value or value in (float("inf"), float("-inf"))))


def _build_text_ok(build) -> bool:
    """cp2k_build is a printable build fingerprint of reasonable length.

    A global whitelist of two digests used to live here, so a block with a
    "local" build (local CP2K, cluster image) failed even its own check: after
    a restart the chain was declared broken, and a master with an unknown digest
    did not start at all. A build is now a reproducibility LABEL, not a gate:
    verify_chain allows blocks of different builds in one chain, because the
    numbers are verified by recomputation. Whether a build may join the network
    is decided by the node
    (cp2k_runner.cp2k_build_allowed + CP2K_ALLOW_BUILD), not by reading a block.
    """
    if not isinstance(build, str) or len(build) > 200:
        return False
    if not build:
        # An empty string means "build not recorded" (old blocks, tests, utilities).
        # The master always writes at least "<version> (build not specified)".
        return True
    return all(32 <= ord(ch) < 127 for ch in build)


def chemistry_problems(chem, composition=None) -> list[str]:
    """Strict check of the chemistry field: {element: basis, potential, valence}.

    Chemistry is part of consensus (v9). Basis and pseudopotential used to come
    only from each machine element catalogue: two masters with different
    catalogues computed different chemistry under the same block_id.
    """
    problems: list[str] = []
    if not isinstance(chem, dict) or not chem:
        return [rc.problem(
            rc.BLOCK_CHEMISTRY,
            "chemistry is not a non-empty object "
            "{element: {basis, potential, valence}}")]
    if len(chem) > 20:
        problems.append(rc.problem(rc.BLOCK_CHEMISTRY,
                                   "chemistry: more than 20 elements"))
    if isinstance(composition, dict) and composition and set(chem) != set(composition):
        problems.append(rc.problem(
            rc.BLOCK_CHEMISTRY,
            f"chemistry describes {sorted(chem)}, while composition is "
            f"{sorted(composition)}"))
    for sym, rec in chem.items():
        if not isinstance(sym, str) or not SYMBOL_RE.match(sym):
            problems.append(rc.problem(
                rc.BLOCK_CHEMISTRY,
                f"chemistry: {sym!r} is not a chemical symbol"))
            continue
        if not isinstance(rec, dict):
            problems.append(rc.problem(rc.BLOCK_CHEMISTRY,
                                       f"chemistry.{sym} is not an object"))
            continue
        extra = sorted(set(rec) - CHEMISTRY_KEYS)
        miss = sorted(CHEMISTRY_KEYS - set(rec))
        if extra or miss:
            problems.append(rc.problem(
                rc.BLOCK_CHEMISTRY,
                f"chemistry.{sym}: missing {miss}, extra {extra}"))
            continue
        for key in ("basis", "potential"):
            if not isinstance(rec[key], str) or not _CHEM_STR_RE.match(rec[key]):
                problems.append(rc.problem(
                    rc.BLOCK_CHEMISTRY,
                    f"chemistry.{sym}.{key} {rec[key]!r} - "
                    f"invalid name (^[A-Za-z0-9_.+/-]{{1,64}}$)"))
        val = rec["valence"]
        if type(val) is not int or not 1 <= val <= 120:
            problems.append(rc.problem(
                rc.BLOCK_CHEMISTRY,
                f"chemistry.{sym}.valence {val!r} is not an integer 1..120"))
        elif isinstance(rec.get("potential"), str):
            m = re.search(r"-q(\d+)", rec["potential"])
            if m and int(m.group(1)) != val:
                problems.append(rc.problem(
                    rc.BLOCK_CHEMISTRY,
                    f"chemistry.{sym}: q{val} does not match "
                    f"potential {rec['potential']}"))
    return problems


def template_header_problems(header: dict,
                             allowed_bases: set[str] | None = None) -> list[str]:
    """The v30.1 header fields: template hash, base, payout address.

    The template is rebuilt from the header (`template_from_header`) and its
    hash recomputed, so an edited payout address, base or size no longer
    matches. `allowed_bases` is the set of block ids of the last
    TEMPLATE_WINDOW_BLOCKS blocks: a base outside it is not an ancestor of the
    block being checked (None means "the caller has no chain context").
    """
    problems: list[str] = []
    declared = header.get("template_hash")
    if not isinstance(declared, str) or not SHA_RE.match(declared):
        problems.append(rc.problem(rc.TEMPLATE_HASH,
                                   "template_hash is not 64 hex"))
    base = header.get("base")
    if not isinstance(base, str) or not SHA_RE.match(base) or base == ZERO_HASH:
        problems.append(rc.problem(rc.TEMPLATE_BASE, "base is not a block id"))
    elif allowed_bases is not None and base not in allowed_bases:
        problems.append(rc.problem(
            rc.TEMPLATE_BASE,
            f"base {base[:12]}... is not an ancestor within "
            f"{consensus.TEMPLATE_WINDOW_BLOCKS} blocks"))
    address = header.get("worker_address")
    if not isinstance(address, str) or not crypto.address_is_valid(address):
        problems.append(rc.problem(
            rc.TEMPLATE_PAYOUT,
            f"worker_address {address!r} is not a payable address"))
    if isinstance(declared, str) and SHA_RE.match(declared):
        try:
            problems.extend(template_shape_problems(template_from_header(header)))
        except Exception as e:  # noqa: BLE001 - a verdict, not a crash
            problems.append(rc.problem(
                rc.TEMPLATE_SHAPE,
                f"template cannot be rebuilt from the header: {e}"))
    return problems


def validate_header(header: dict, *, expected_seq: int | None = None,
                    expected_system: str | None = None,
                    prev_time: int | None = None,
                    time_window: list[int] | None = None,
                    now_sec: int | None = None,
                    allowed_bases: set[str] | None = None) -> list[str]:
    """Strict check of header.json v2. Returns a list of problems.

    Block 1 is the genesis (the plain v30 header); every block from 2 on is a
    v30.1 template block (v30 header + template_hash/base/worker_address), the
    only block form the protocol has. A partially filled template set is
    reported as missing fields.

    `time_window` switches on the block-time bounds: the previous block's time,
    the last (up to) 11 times and the local clock. None means "the caller has no
    chain context" (a values-only check).

    `allowed_bases` is the chain context: the block ids of the last
    TEMPLATE_WINDOW_BLOCKS blocks. None skips the "base is an ancestor" check
    (a values-only call); the header's template hash is still verified, because
    it needs no chain.
    """
    problems: list[str] = []
    if not isinstance(header, dict):
        return ["header is not an object"]

    template_mode = header.get("seq") != 1
    allowed_fields = HEADER_FIELDS_V301 if template_mode else HEADER_FIELDS
    keys = set(header)
    if keys != allowed_fields:
        missing = sorted(allowed_fields - keys)
        extra = sorted(keys - allowed_fields)
        problems.append(rc.problem(
            rc.BLOCK_HEADER_FIELDS,
            f"header field set violated: missing {missing}, extra {extra}"))

    if type(header.get("version")) is not int or header["version"] != BLOCK_VERSION:
        problems.append(rc.problem(
            rc.BLOCK_VERSION, f"version {header.get('version')!r} != {BLOCK_VERSION}"))

    seq = header.get("seq")
    if type(seq) is not int or seq < 1:
        problems.append(rc.problem(rc.BLOCK_SEQ,
                                   f"seq {seq!r} is not an integer >= 1"))
    elif expected_seq is not None and seq != expected_seq:
        problems.append(rc.problem(rc.BLOCK_SEQ,
                                   f"seq {seq} != expected {expected_seq}"))

    system = header.get("system")
    if not isinstance(system, str) or not SYSTEM_RE.match(system):
        problems.append(rc.problem(
            rc.BLOCK_SYSTEM,
            f"system {system!r} is not a slug ^[A-Za-z][A-Za-z0-9._-]{{0,63}}$"))
    elif expected_system is not None and system != expected_system:
        problems.append(rc.problem(rc.BLOCK_SYSTEM,
                                   f"block system {system} != {expected_system}"))

    n_atoms = header.get("n_atoms")
    if type(n_atoms) is not int or not 1 <= n_atoms <= consensus.MAX_N_ATOMS:
        problems.append(rc.problem(
            rc.BLOCK_SCHEDULE,
            f"n_atoms {n_atoms!r} is not an integer 1..{consensus.MAX_N_ATOMS}"))

    comp = header.get("composition")
    if not isinstance(comp, dict) or not comp:
        problems.append(rc.problem(rc.BLOCK_COMPOSITION,
                                   "composition is not a non-empty object"))
    elif len(comp) > 20:
        problems.append(rc.problem(rc.BLOCK_COMPOSITION,
                                   "composition: more than 20 elements"))
    else:
        total = 0
        for sym, cnt in comp.items():
            if not isinstance(sym, str) or not SYMBOL_RE.match(sym):
                problems.append(rc.problem(
                    rc.BLOCK_COMPOSITION,
                    f"composition: {sym!r} is not a chemical symbol"))
            if type(cnt) is not int or cnt < 1:
                problems.append(rc.problem(
                    rc.BLOCK_COMPOSITION,
                    f"composition: {sym} count is not an integer >= 1"))
            else:
                total += cnt
        if type(n_atoms) is int and total:
            # composition is the formula unit (Cu:1, Al2O3:5); n_atoms is a multiple of it
            if n_atoms % total:
                problems.append(rc.problem(
                    rc.BLOCK_SCHEDULE,
                    f"n_atoms {n_atoms} is not a multiple of the formula "
                    f"({total} atoms)"))

    # System chemistry is in the header (v9), hence in block_id: the same
    # element with another basis or potential is another chain, not "the same block".
    problems.extend(chemistry_problems(header.get("chemistry"), comp))

    # Charge is a chain property, multiplicity is a block property (it depends
    # on n): both are part of block_id, otherwise two nodes with different
    # settings would compute different systems as one "block" (audit 10, M1).
    charge = header.get("charge")
    if type(charge) is not int or not -20 <= charge <= 20:
        problems.append(rc.problem(rc.BLOCK_CHARGE,
                                   f"charge {charge!r} is not an integer -20..20"))
    mult = header.get("multiplicity")
    if type(mult) is not int or mult < 1:
        problems.append(rc.problem(rc.BLOCK_MULTIPLICITY,
                                   f"multiplicity {mult!r} is not an integer >= 1"))
    else:
        # The old bound 1..n+1 was wrong for open-shell atoms: Fe3 (high spin)
        # has 13. The physical maximum is the number of valence electrons + 1,
        # and the consensus rule (protocol/spin.py) fixes the exact value.
        chem = header.get("chemistry")
        total_e = None
        unit_valence = None
        formula = None
        if (isinstance(comp, dict) and comp
                and all(type(c) is int and c > 0 for c in comp.values())
                and isinstance(chem, dict) and chem
                and type(charge) is int and type(n_atoms) is int
                and 1 <= n_atoms <= consensus.MAX_N_ATOMS):
            try:
                formula = sum(int(c) for c in comp.values())
                if formula <= 0 or n_atoms % formula:
                    raise ValueError
                if not all(isinstance(chem.get(sym), dict)
                           and type(chem[sym].get("valence")) is int
                           for sym in comp):
                    raise TypeError("bad valence")
                unit_valence = sum(int(chem[sym]["valence"]) * int(cnt)
                                   for sym, cnt in comp.items())
                total_e = unit_valence * n_atoms // formula - charge
            except (KeyError, TypeError, ValueError, ZeroDivisionError,
                    OverflowError, AttributeError):
                total_e = None
        if total_e is not None and total_e >= 0:
            max_mult = total_e + 1
            if not 1 <= mult <= max_mult:
                problems.append(rc.problem(
                    rc.BLOCK_MULTIPLICITY,
                    f"multiplicity {mult} outside 1..{max_mult} "
                    f"for {total_e} valence electrons"))
            else:
                expected = consensus.multiplicity_for(
                    n_atoms, n_valence=unit_valence, formula_size=formula,
                    charge=charge, multiplicity=0, composition=comp,
                    chemistry=chem)
                if mult != expected:
                    problems.append(rc.problem(
                        rc.BLOCK_MULTIPLICITY,
                        f"multiplicity {mult} != consensus rule {expected} "
                        f"for {comp} charge {charge} n={n_atoms}"))
        elif type(n_atoms) is int and not 1 <= mult <= n_atoms + 1:
            problems.append(rc.problem(
                rc.BLOCK_MULTIPLICITY,
                f"multiplicity {mult} outside 1..{n_atoms + 1} for n={n_atoms}"))

    # The template (or, for the genesis, the system) fixes the dimension;
    # its hash binds it, there is no height schedule any more.
    dim = header.get("dim")
    if type(dim) is not int or dim not in (2, 3):
        problems.append(rc.problem(
            rc.BLOCK_DIM, f"dim {dim!r} is not 2 or 3"))
    # Diameter is a STRING with exactly DIAMETER_DECIMALS digits: "2.560". A JSON
    # number cannot keep a trailing zero, so 2.56 / 2.560 / 2 would give different
    # block_ids for the same block.
    diam = header.get("atom_diameter")
    if not isinstance(diam, str):
        problems.append(rc.problem(
            rc.BLOCK_DIAMETER,
            f"atom_diameter {diam!r} is not a string "
            f"(need \"2.560\": a JSON number keeps no trailing zero)"))
    elif not consensus.DIAMETER_RE.match(diam):
        problems.append(rc.problem(
            rc.BLOCK_DIAMETER,
            f"atom_diameter {diam!r} needs the canonical spelling "
            f"\"<integer>.{consensus.DIAMETER_DECIMALS} digits\", "
            f"for example \"2.560\" (extra digits are dropped on write)"))
    else:
        value = float(diam)
        if value < consensus.MIN_DIAMETER_ANG:
            problems.append(rc.problem(
                rc.BLOCK_DIAMETER,
                f"atom_diameter {diam} A is below the physical minimum "
                f"{consensus.MIN_DIAMETER_ANG} A"))

    prev = header.get("prev_id")
    if not isinstance(prev, str) or not SHA_RE.match(prev):
        problems.append(rc.problem(rc.BLOCK_ID, "prev_id is not 64 hex"))

    if template_mode:
        problems.extend(template_header_problems(header, allowed_bases))

    created_sec = parse_block_time(header.get("created_at"))
    if created_sec is None:
        problems.append(rc.problem(rc.BLOCK_TIME,
                                   "created_at is not ISO 8601 UTC"))
    elif time_window is not None:
        why = consensus.block_time_problem(created_sec, prev_sec=prev_time,
                                           window=time_window, now_sec=now_sec)
        if why:
            problems.append(rc.problem(rc.BLOCK_TIME, f"created_at: {why}"))

    sha = header.get("state_sha256")
    if not isinstance(sha, str) or not SHA_RE.match(sha):
        problems.append(rc.problem(rc.BLOCK_STATE,
                                   "state_sha256 is not 64 hex"))
    rel = header.get("state_path")
    if not isinstance(rel, str) or not STATE_PATH_RE.match(rel):
        problems.append(rc.problem(rc.BLOCK_STATE,
                                   "state_path is not blobs/<64hex>.wfn"))
    elif (isinstance(sha, str) and SHA_RE.match(sha)
          and rel != f"blobs/{sha}.wfn"):
        # The state path is not a free label: a block must reference the file
        # whose content hash is its own state_sha256. Checked here (not only in
        # state_problems) so structural sync and push (require_state=False)
        # cannot write a block that fails a deep verify_chain at restart
        # (audit 2026-12-18, B-2).
        problems.append(rc.problem(
            rc.BLOCK_STATE,
            f"state_path {rel!r} does not match state_sha256 "
            f"(blobs/{sha}.wfn required)"))

    version = header.get("cp2k_version")
    if not isinstance(version, str) or not version.strip():
        problems.append(rc.problem(rc.BLOCK_PROFILE,
                                   "cp2k_version is an empty string"))
    build = header.get("cp2k_build")
    # The build is checked at the CHAIN level (verify_chain: all blocks by one
    # build), not by a global list at read time: otherwise a block built by a
    # cluster image is unreadable even by the node that wrote it.
    if not _build_text_ok(build):
        problems.append(rc.problem(
            rc.BLOCK_PROFILE,
            f"cp2k_build {build!r} is not a build fingerprint "
            f"(a printable string up to 200 characters)"))
    params = header.get("cp2k_params")
    if not isinstance(params, dict) or not params:
        problems.append(rc.problem(rc.BLOCK_PROFILE,
                                   "cp2k_params is not a non-empty object"))
    else:
        bad = consensus.profile_valid(params)
        if bad:
            problems.append(rc.problem(
                rc.BLOCK_PROFILE,
                "cp2k_params is not a valid network profile: "
                + "; ".join(bad[:4])))

    tx_root = header.get("tx_root")
    if not isinstance(tx_root, str) or not SHA_RE.match(tx_root):
        problems.append(rc.problem(rc.BLOCK_TX_ROOT, "tx_root is not 64 hex"))

    utxo_root = header.get("utxo_root")
    if not isinstance(utxo_root, str) or not SHA_RE.match(utxo_root):
        problems.append(rc.problem(rc.BLOCK_UTXO_ROOT,
                                   "utxo_root is not 64 hex"))

    nonce = header.get("nonce")
    if type(nonce) is not int or not 0 <= nonce <= MAX_NONCE:
        problems.append(rc.problem(
            rc.BLOCK_HEADER_FIELDS,
            f"nonce {nonce!r} is not an integer 0..2^64-1"))

    dsha = header.get("dft_sha256")
    if not isinstance(dsha, str) or not SHA_RE.match(dsha):
        problems.append(rc.problem(
            rc.BLOCK_HEADER_FIELDS, "dft_sha256 is not 64 hex"))

    gv = header.get("geom_version")
    if type(gv) is not int:
        problems.append(rc.problem(
            rc.BLOCK_HEADER_FIELDS, "geom_version is not an integer"))
    else:
        # The generator is the only source of geometry: a block computed by another
        # generation of it cannot be reproduced (audit 10, L4). Template blocks
        # use a supported template generator (7 - scatter, 8 - compact);
        # the genesis header keeps the genesis value.
        if template_mode:
            if gv not in consensus.TEMPLATE_GEOMETRY_VERSIONS:
                problems.append(rc.problem(
                    rc.BLOCK_HEADER_FIELDS,
                    f"geom_version {gv} is not a template generator "
                    f"{list(consensus.TEMPLATE_GEOMETRY_VERSIONS)}"))
        elif gv != consensus.GEOM_VERSION:
            problems.append(rc.problem(
                rc.BLOCK_HEADER_FIELDS,
                f"geom_version {gv} != generator {consensus.GEOM_VERSION}"))



    bid = header.get("block_id")
    if not isinstance(bid, str) or not SHA_RE.match(bid):
        problems.append(rc.problem(rc.BLOCK_ID, "block_id is not 64 hex"))
    else:
        try:
            if block_id_of(header) != bid:
                problems.append(rc.problem(rc.BLOCK_ID,
                                           "block_id does not match the header content"))
        except Exception as e:  # noqa: BLE001
            problems.append(rc.problem(rc.BLOCK_ID,
                                       f"block_id cannot be computed: {e}"))

    return problems

# ---------------------------------------------------------------- PQ part
PQ_MAX_ENTRIES = 8          # distinct hybrid keys one transaction may spend


def pq_shape_problems(pq_part) -> list[str]:
    """The `pq` list: {key, signature} of ML-DSA-65, no duplicates."""
    if pq_part is None:
        return []
    if not isinstance(pq_part, list):
        return [rc.problem(rc.TX_SHAPE, "pq is not a list")]
    if len(pq_part) > PQ_MAX_ENTRIES:
        return [rc.problem(rc.TX_SHAPE,
                           f"pq: {len(pq_part)} entries > {PQ_MAX_ENTRIES}")]
    problems = []
    seen = set()
    for entry in pq_part:
        if not isinstance(entry, dict) or set(entry) != {"key", "signature"}:
            problems.append(rc.problem(
                rc.TX_SHAPE, "pq: an entry is {key, signature}"))
            continue
        try:
            key = bytes.fromhex(str(entry.get("key") or ""))
            sig = bytes.fromhex(str(entry.get("signature") or ""))
        except (TypeError, ValueError):
            problems.append(rc.problem(rc.TX_SHAPE, "pq: key/signature is not hex"))
            continue
        if len(key) != pq_sig.PUBLIC_BYTES:
            problems.append(rc.problem(
                rc.TX_SHAPE, f"pq: key must be {pq_sig.PUBLIC_BYTES} bytes"))
            continue
        if len(sig) != pq_sig.SIGNATURE_BYTES:
            problems.append(rc.problem(
                rc.TX_SHAPE, f"pq: signature must be "
                             f"{pq_sig.SIGNATURE_BYTES} bytes"))
            continue
        if key in seen:
            problems.append(rc.problem(rc.TX_SHAPE, "pq: the same key twice"))
        seen.add(key)
    return problems


def pq_needs(policy, inp: dict, ed_public: bytes | None) -> list[dict]:
    """PQ requirements of the SATISFIED path of one spent output.

    Two kinds:
      * {"kind": "address", "address": hybrid, "ed": ed_pub} - a p2pkh; the
        address commits to both keys, so the pair answers "which PQ key";
      * {"kind": "policy", "commit": 32 bytes} - an m-of-n policy with its own
        PQ key (`pq_sha256`): the key belongs to the policy, not to a participant.
    timelock/hashlock pass through the inner policy, `or` follows the branch.
    """
    if not isinstance(policy, dict):
        return []
    kind = policy.get("type")
    if kind == "p2pkh":
        if ed_public is None or len(ed_public) != 32:
            return []
        addr = policy.get("address")
        if not isinstance(addr, str) or crypto.address_pq_commitment(addr) is None:
            return []
        return [{"kind": "address", "address": addr, "ed": ed_public}]
    if kind == "m_of_n":
        commit = policy.get("pq_sha256")
        try:
            raw = bytes.fromhex(str(commit or ""))
        except (TypeError, ValueError):
            return []
        return ([{"kind": "policy", "commit": raw, "policy": policy}]
                if len(raw) == 32 else [])
    if kind in ("timelock", "hashlock"):
        return pq_needs(policy.get("inner") or {}, inp, ed_public)
    if kind == "or":
        branches = policy.get("branches") or []
        branch = inp.get("branch")
        if type(branch) is not int or not 0 <= branch < len(branches):
            return []
        return pq_needs(branches[branch], inp, ed_public)
    return []


def pq_key_for(tx: dict, need: dict) -> bytes | None:
    """The PQ public key that answers one requirement (None when absent)."""
    for entry in tx.get("pq") or []:
        try:
            key = bytes.fromhex(str((entry or {}).get("key") or ""))
        except (TypeError, ValueError):
            key = b""
        if len(key) != pq_sig.PUBLIC_BYTES:
            continue
        if need.get("kind") == "policy":
            if pq_sig.commitment(key) == need.get("commit"):
                return key
        elif crypto.address_v2_from_keys(need.get("ed") or b"", key) \
                == need.get("address"):
            return key
    return None


def pq_problems(tx: dict, needs, tid_hex: str) -> list[str]:
    """Both signatures of a hybrid spend: one ML-DSA signature per requirement.

    Every requirement of the satisfied path must be answered by an entry whose
    key matches it (the address pair, or the policy commitment) and whose
    ML-DSA signature covers the txid; an entry that answers nothing is rejected
    too (the list is not free space). A quantum attacker needs BOTH Ed25519 and
    ML-DSA, a classical one still needs Ed25519.
    """
    uniq, seen = [], set()
    for need in needs:
        tag = (need.get("kind"), need.get("address"), need.get("commit"),
               need.get("ed"))
        if tag in seen:
            continue
        seen.add(tag)
        uniq.append(need)
    needs = uniq
    entries = tx.get("pq") or []
    if not needs and not entries:
        return []
    msg = bytes.fromhex(tid_hex)
    problems = []
    used = set()
    for need in needs:
        key = pq_key_for(tx, need)
        if key is None:
            problems.append(rc.problem(
                rc.TX_PQ_MISSING,
                "pq: a hybrid output is spent without its ML-DSA key"))
            continue
        used.add(key)
        signature = None
        for entry in entries:
            try:
                candidate = bytes.fromhex(str((entry or {}).get("key") or ""))
            except (TypeError, ValueError):
                candidate = b""
            if candidate == key:
                try:
                    signature = bytes.fromhex(
                        str((entry or {}).get("signature") or ""))
                except (TypeError, ValueError):
                    signature = None
                break
        if signature is None or not pq_sig.verify(key, msg, signature):
            problems.append(rc.problem(
                rc.TX_PQ_SIGNATURE,
                "pq: the ML-DSA signature does not verify"))
    if len(used) < len([e for e in entries if isinstance(e, dict)]):
        problems.append(rc.problem(
            rc.TX_PQ_KEY, "pq: an entry answers no spent output"))
    return problems
