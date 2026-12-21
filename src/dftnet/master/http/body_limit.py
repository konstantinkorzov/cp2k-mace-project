"""Bounded request-body reading shared by the guards and streaming routes.

A route must never buffer an attacker-controlled body and check the size only
afterwards. `read_body_limited` rejects a declared oversized body immediately
and otherwise stops reading at the first chunk that would cross the limit.
"""

import asyncio
import time

TEMPLATE_BODY_MAX_BYTES = 4 * 1024 * 1024
TEMPLATE_STATUS_BODY_MAX_BYTES = 64 * 1024   # /template-status: 3 short fields


class BodyTooLarge(ValueError):
    """The request body exceeds the route limit."""


class BodyTimeout(ValueError):
    """The client did not finish the body before the deadline."""


async def read_body_limited(request, limit: int, timeout: float = 60.0) -> bytes:
    """Read `request` body up to `limit` bytes, with a per-body deadline.

    Supports a Starlette/FastAPI request (streamed body), a request whose body
    was already cached by the guard (`_body`), and a test double that only
    implements `body()`.
    """
    limit = max(0, int(limit))
    headers = getattr(request, "headers", None) or {}
    try:
        declared = headers.get("content-length")
    except Exception:  # noqa: BLE001 - a strange test double
        declared = None
    if isinstance(declared, str) and declared.isdigit() \
            and int(declared) > limit:
        raise BodyTooLarge(f"content-length {declared} > {limit}")
    cached = getattr(request, "_body", None)
    if isinstance(cached, (bytes, bytearray)):
        if len(cached) > limit:
            raise BodyTooLarge(f"body {len(cached)} > {limit}")
        return bytes(cached)
    stream = getattr(request, "stream", None)
    if stream is None:
        raw = await request.body()
        if len(raw) > limit:
            raise BodyTooLarge(f"body {len(raw)} > {limit}")
        return bytes(raw)
    body = bytearray()
    deadline = time.monotonic() + max(0.1, float(timeout))
    agen = stream()
    while True:
        try:
            chunk = await asyncio.wait_for(
                agen.__anext__(),
                timeout=max(0.1, deadline - time.monotonic()))
        except StopAsyncIteration:
            break
        except asyncio.TimeoutError as exc:
            raise BodyTimeout("body read timeout") from exc
        if len(body) + len(chunk) > limit:
            raise BodyTooLarge(f"body exceeds {limit} bytes")
        body.extend(chunk)
    return bytes(body)
