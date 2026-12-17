"""The v30.1 job template: a geometry spec with a bound payout.

A template is an unsigned offer, and anyone may issue one. It names the dataset
(composition), the sampling mode (`dim`), the size, the nonce, the chain block
the work is ordered against (`base_id`) and the payable address of the worker.

`template_hash` covers all of it; the geometry seed is derived from that hash.
Changing the payout address, the base or the size therefore changes the
structure, so a master cannot redirect a payment without invalidating the work,
and a worker cannot silently reuse the same geometry for another address.

The template is pure data: no chain access, no config, no CP2K here.
"""

import hashlib
import re
from typing import TypeGuard

from ..core import reasons as rc
from . import consensus, crypto, wire

# v30.2 fork: ONE template format. The CP2K profile is part of the template
# body and hash, and `geom_version` is always present (7, 8 or 9). The old v1/v2
# formats and old chains are not supported any more.
TEMPLATE_VERSION = 3
TEMPLATE_FIELDS = frozenset({
    "version", "system", "composition", "dim", "n_atoms", "nonce",
    "base_id", "worker_address", "geom_version", "cp2k_params",
    "template_hash",
})
TEMPLATE_HASH_DOMAIN = b"cp2k-template-v1\x00"
TEMPLATE_SEED_DOMAIN = b"cp2k-template-seed-v1\x00"

_SYSTEM_RE = re.compile(r"^[A-Za-z][A-Za-z0-9._-]{0,63}$")
_SYMBOL_RE = re.compile(r"^[A-Z][a-z]?$")
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_ZERO_HASH = "0" * 64
MAX_NONCE = (1 << 64) - 1


def template_body(template: dict) -> dict:
    """The hashed part: every field except `template_hash`."""
    return {k: v for k, v in (template or {}).items() if k != "template_hash"}


def template_hash_of(template: dict) -> str:
    """sha256("cp2k-template-v1\\0" + canonical wire of the body)."""
    body = template_body(template)
    return hashlib.sha256(TEMPLATE_HASH_DOMAIN + wire.encode(body)).hexdigest()


def make_template(*, system: str, composition: dict, dim: int, n_atoms: int,
                  nonce: int, base_id: str, worker_address: str,
                  geom_version: int | None = None,
                  profile: dict | None = None) -> dict:
    """Build a complete template (with its hash) from its fields.

    The template always carries the CP2K profile and `geom_version`; both are
    inside the template hash. Without an explicit `profile` the consensus
    default `CP2K_PROFILE` is used (the caller can pass any profile that
    `consensus.profile_valid` accepts).
    """
    gv = consensus.GEOM_VERSION_V301 if geom_version is None else int(geom_version)
    if gv not in consensus.TEMPLATE_GEOMETRY_VERSIONS:
        raise ValueError(f"unsupported template geometry version {gv}")
    body = {
        "version": TEMPLATE_VERSION,
        "system": str(system),
        "composition": {str(k): int(v) for k, v in (composition or {}).items()},
        "dim": int(dim),
        "n_atoms": int(n_atoms),
        "nonce": int(nonce),
        "base_id": str(base_id),
        "worker_address": str(worker_address),
        "geom_version": int(gv),
        "cp2k_params": dict(profile if profile is not None
                            else consensus.CP2K_PROFILE),
    }
    body["template_hash"] = template_hash_of(body)
    return body


def template_geometry_version(template: dict) -> int:
    """Generator version of a template (7, 8 or 9); 0 for a malformed one."""
    if not isinstance(template, dict):
        return 0
    gv = template.get("geom_version")
    return int(gv) if type(gv) is int else 0


def template_profile(template: dict) -> dict:
    """The CP2K profile a template carries ({} for a malformed one)."""
    if isinstance(template, dict) and isinstance(template.get("cp2k_params"), dict):
        return dict(template["cp2k_params"])
    return {}


def template_seed_from_hash(template_hash: str) -> int:
    """The generator seed of a template hash.

    A block stores only the hash (every other template field is a header
    field), so this is the entry point of the generator on a chain.
    """
    digest = hashlib.sha256(TEMPLATE_SEED_DOMAIN
                            + bytes.fromhex(str(template_hash))).digest()
    return int.from_bytes(digest, "big")


def template_seed(template: dict) -> int:
    """The generator seed: a hash of the template hash, never of the head.

    The seed is a big integer, the same shape `geometry_seed` produces, so the
    cluster generator takes it without special cases.
    """
    template_hash = str(template.get("template_hash") or template_hash_of(template))
    return template_seed_from_hash(template_hash)


def header_is_v301(header: dict) -> bool:
    """Does this header carry a job template (a v30.1 block)?

    The template hash is the marker: it is in the field set, in `block_id` and
    in the geometry seed. A v30 block has no template and is checked by its
    old (prev_id, nonce) rules, so both forms share one validator.
    """
    return isinstance(header, dict) and "template_hash" in header


def template_from_header(header: dict) -> dict:
    """The template a v30.1 header commits to.

    A block stores the hash and the three fields the v30 header lacks (`base`,
    `worker_address`; `nonce` is its own). Everything else is a header field,
    so the template is rebuilt here and `template_hash_of` binds it: no extra
    zip member, no dependency on the moving head.
    """
    declared = header.get("template_hash")
    gv = header.get("geom_version")
    profile = header.get("cp2k_params")
    return {
        "version": TEMPLATE_VERSION,
        "system": header.get("system"),
        "composition": header.get("composition"),
        "dim": header.get("dim"),
        "n_atoms": header.get("n_atoms"),
        "nonce": header.get("nonce"),
        "base_id": header.get("base"),
        "worker_address": header.get("worker_address"),
        "geom_version": int(gv) if type(gv) is int else gv,
        "cp2k_params": dict(profile) if isinstance(profile, dict) else profile,
        "template_hash": declared,
    }


def _is_int(value) -> TypeGuard[int]:
    return type(value) is int


def _composition_problems(composition, n_atoms: int) -> list:
    """Shape of the formula and its relation to n_atoms."""
    if not isinstance(composition, dict) or not composition:
        return [rc.problem(rc.TEMPLATE_SHAPE,
                           "template: composition is not a non-empty object")]
    problems: list = []
    total = 0
    for symbol, count in composition.items():
        if not isinstance(symbol, str) or not _SYMBOL_RE.match(symbol):
            problems.append(rc.problem(
                rc.TEMPLATE_SHAPE, f"template: bad element {symbol!r}"))
            continue
        if not _is_int(count) or count < 1:
            problems.append(rc.problem(
                rc.TEMPLATE_SHAPE,
                f"template: composition[{symbol}] is not a positive integer"))
            continue
        total += int(count)
    if total < 1:
        return problems or [rc.problem(rc.TEMPLATE_SHAPE,
                                       "template: empty composition")]
    if n_atoms % total:
        problems.append(rc.problem(
            rc.TEMPLATE_SHAPE,
            f"template: n_atoms {n_atoms} is not a multiple of the formula "
            f"size {total}"))
    return problems


def template_shape_problems(template: dict) -> list:
    """Schema and hash of one template; [] when it may be used."""
    if not isinstance(template, dict):
        return [rc.problem(rc.TEMPLATE_SHAPE, "template: not an object")]
    problems: list = []
    keys = set(template)
    if keys != TEMPLATE_FIELDS:
        missing = sorted(TEMPLATE_FIELDS - keys)
        extra = sorted(keys - TEMPLATE_FIELDS)
        problems.append(rc.problem(
            rc.TEMPLATE_SHAPE,
            f"template field set violated: missing {missing}, extra {extra}"))
        return problems
    version = template.get("version")
    if version != TEMPLATE_VERSION:
        problems.append(rc.problem(
            rc.TEMPLATE_SHAPE,
            f"template version {version!r} is not {TEMPLATE_VERSION}"))
    else:
        gv = template.get("geom_version")
        if type(gv) is not int or gv not in consensus.TEMPLATE_GEOMETRY_VERSIONS:
            problems.append(rc.problem(
                rc.TEMPLATE_SHAPE,
                f"template geom_version {gv!r} is not one of "
                f"{consensus.TEMPLATE_GEOMETRY_VERSIONS}"))
        for why in consensus.profile_valid(template.get("cp2k_params")):
            problems.append(rc.problem(
                rc.TEMPLATE_SHAPE, f"template cp2k_params: {why}"))
    system = template.get("system")
    if not isinstance(system, str) or not _SYSTEM_RE.match(system):
        problems.append(rc.problem(
            rc.TEMPLATE_SHAPE, f"template: system {system!r} is not a slug"))
    n_atoms = template.get("n_atoms")
    if not _is_int(n_atoms):
        problems.append(rc.problem(
            rc.N_ATOMS_OUT_OF_RANGE,
            f"template: n_atoms {n_atoms!r} is outside 2..{consensus.V17_MAX_ATOMS}"))
    elif not 2 <= n_atoms <= consensus.V17_MAX_ATOMS:
        problems.append(rc.problem(
            rc.N_ATOMS_OUT_OF_RANGE,
            f"template: n_atoms {n_atoms!r} is outside 2..{consensus.V17_MAX_ATOMS}"))
    else:
        problems.extend(_composition_problems(template.get("composition"), n_atoms))
    dim = template.get("dim")
    if not _is_int(dim) or dim not in (2, 3):
        problems.append(rc.problem(
            rc.TEMPLATE_SHAPE, f"template: dim {dim!r} is not 2 or 3"))
    nonce = template.get("nonce")
    if not _is_int(nonce):
        problems.append(rc.problem(
            rc.TEMPLATE_SHAPE,
            f"template: nonce {nonce!r} is outside 0..2^64-1"))
    elif not 0 <= nonce <= MAX_NONCE:
        problems.append(rc.problem(
            rc.TEMPLATE_SHAPE,
            f"template: nonce {nonce!r} is outside 0..2^64-1"))
    base_id = template.get("base_id")
    if not isinstance(base_id, str) or not _SHA_RE.match(base_id) \
            or base_id == _ZERO_HASH:
        problems.append(rc.problem(
            rc.TEMPLATE_BASE,
            f"template: base_id {base_id!r} is not a block id"))
    address = template.get("worker_address")
    if not isinstance(address, str) or not crypto.address_is_valid(address):
        problems.append(rc.problem(
            rc.TEMPLATE_PAYOUT,
            f"template: worker_address {address!r} is not a payable address"))
    declared = template.get("template_hash")
    if not isinstance(declared, str) or not _SHA_RE.match(declared):
        problems.append(rc.problem(
            rc.TEMPLATE_HASH,
            f"template: template_hash {declared!r} is not 64 hex"))
    else:
        actual = template_hash_of(template)
        if declared != actual:
            problems.append(rc.problem(
                rc.TEMPLATE_HASH,
                f"template: template_hash {declared[:12]}... != {actual[:12]}..."))
    return problems
