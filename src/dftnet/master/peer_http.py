"""Peer HTTP: the small, policy-free part of talking to another master.

Only the block download lives here for now: a size cap is the whole point, and it
must be impossible to forget. The signed client (X25519) stays in the master,
because it comes from the wallet seed.
"""

import requests


def fetch_block(peer: str, seq: int, *, limit_bytes: int,
                timeout: float = 120) -> bytes | None:
    """Download a block with a hard size cap; None if it is missing or too big.

    allow_redirects=False and no admin path: a peer must not turn the master into
    an SSRF client for whatever service sits behind the address.
    """
    try:
        with requests.get(f"{peer}/chain/block/{seq}", timeout=timeout,
                          stream=True, allow_redirects=False) as r:
            if r.status_code != 200:
                return None
            declared = r.headers.get("Content-Length")
            if declared and declared.isdigit() and int(declared) > limit_bytes:
                return None
            chunks, total = [], 0
            for chunk in r.iter_content(1 << 20):
                total += len(chunk)
                if total > limit_bytes:
                    return None
                chunks.append(chunk)
            return b"".join(chunks)
    except requests.RequestException:
        return None
