"""The FastAPI application object and the request bodies.

Routes still live in src/master/main.py: they decorate this one object, so the
process has a single application (no second FastAPI() anywhere) and the models
can be imported by name.
"""

from fastapi import FastAPI
from pydantic import BaseModel

app = FastAPI()


class WorkerRegistration(BaseModel):
    """Body of /register-worker (all fields optional: old clients send fewer)."""

    name: str | None = None
    pubkey_hash: str | None = None
    public_key: str | None = None
    pq_public_key: str | None = None
    nonce: str | None = None
    signature: str | None = None
    # True: the payout address is rebuilt from public_key+pq_public_key (the
    # worker holds its keys). False: pool-style claim - public_key is the node
    # key that signed the nonce, the address is only checked for validity.
    payout_proven: bool = True
    # Software build of the worker (not consensus): shown in the panel card.
    protocol: str | None = None
    version: str | None = None


class TxSubmit(BaseModel):
    """Body of /tx/submit."""

    tx: dict


class Announce(BaseModel):
    """Body of /chain/announce: a peer reports its height."""

    height: int
    element: str | None = None


class ConfigUpdate(BaseModel):
    """Body of POST /admin/config."""

    key: str
    value: object


class PeerAdd(BaseModel):
    """Body of POST /admin/peers."""

    url: str


class PeerRekey(BaseModel):
    """Body of POST /admin/trust/rekey: forget the old pin, keep the new key."""

    url: str
    confirm: bool = False


class PasswordChange(BaseModel):
    """Body of POST /admin/passwd."""

    old: str
    new: str


class SecureClientKey(BaseModel):
    """Body of POST /admin/secure-clients: one X25519 public key (64 hex)."""

    key: str
