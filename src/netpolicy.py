#!/usr/bin/env python3
"""Политика сетевых адресов: какие URL узел готов опрашивать сам.

Нужна и мастеру (gossip пиров), и воркеру (переключение между мастерами):
адрес приходит от чужого узла, а запрос делает наш процесс.
"""

from urllib.parse import urlsplit

# Link-local и облачные метаданные: единственные адреса, которые нельзя
# опрашивать никогда. Приватные диапазоны (10/8, 172.16/12, 192.168/16,
# localhost) РАЗРЕШЕНЫ осознанно: сеть по построению живёт в LAN и docker.
_BLOCKED_HOSTS = {"169.254.169.254", "metadata.google.internal"}
_BLOCKED_PREFIXES = ("169.254.",)
_ALLOWED_SCHEMES = ("http", "https")


def url_allowed(url: str) -> bool:
    """True, если адрес можно использовать для исходящих запросов узла."""
    if not isinstance(url, str) or not url.strip():
        return False
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return False
    if parts.scheme not in _ALLOWED_SCHEMES or not parts.hostname:
        return False
    if parts.username or parts.password:
        return False
    if port is not None and not (1 <= port <= 65535):
        return False
    host = parts.hostname.lower().rstrip(".")
    if host in _BLOCKED_HOSTS:
        return False
    if any(host.startswith(prefix) for prefix in _BLOCKED_PREFIXES):
        return False
    return True
