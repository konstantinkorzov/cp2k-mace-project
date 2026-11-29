#!/usr/bin/env python3
"""
ASGI-middleware: принимает зашифрованные конверты и отвечает ими же.

Правило включения: запросы с `X-Secure: 1` расшифровываются всегда (любой
путь). Незашифрованные запросы к API воркера извне loopback отклоняются —
иначе шифрование было бы добровольным. Локальные клиенты (панель, кошелёк
на той же машине) работают как раньше: они не в сети.
"""

import asyncio
import json
import threading

import secure

# Потолок ответа приложения внутри конверта: блок до 32 МБ укладывается,
# «гигабайты от пира» — нет (аудит-11, F-05).
RESPONSE_MAX_BYTES = 48 * 1024 * 1024

# Пути, которые обязаны быть зашифрованы при обращении не с loopback.
#
# /submit-state здесь НЕТ намеренно: это многогигабайтный поток
# (-RESTART.wfn), конверт вокруг него невозможен без буферизации файла в
# памяти. Вместо шифрования маршрут закрыт одноразовым тикетом, который
# выдаёт /state-ticket — а он в списке, то есть тикет выдаётся ТОЛЬКО по
# зашифрованному запросу. Сам wfn не секретен: целостность проверяется
# state_sha256, а подделать содержимое бесполезно — мастер всё равно
# пересчитывает SCF от этой плотности.
# Бюджет байт конвертов на IP в минуту: конверты расшифровываются до
# маршрутизации, поэтому обычные лимиты обработчиков тут не работают.
CONVERT_BYTES_PER_MIN = 64 * 1024 * 1024
_CONVERT_BYTES: dict[str, tuple[float, float]] = {}
_CONVERT_LOCK = None  # ленивый threading.Lock: импорт модуля не тянет потоков


def _convert_bytes_ok(client: str, size: int) -> bool:
    """Токен-бакет по байтам конвертов для одного клиента."""
    import threading
    global _CONVERT_LOCK
    if _CONVERT_LOCK is None:
        _CONVERT_LOCK = threading.Lock()
    now = time.time()
    rate = CONVERT_BYTES_PER_MIN / 60.0
    with _CONVERT_LOCK:
        tokens, ts = _CONVERT_BYTES.get(str(client),
                                       (float(CONVERT_BYTES_PER_MIN), now))
        tokens = min(float(CONVERT_BYTES_PER_MIN), tokens + (now - ts) * rate)
        if tokens < max(1.0, float(size)):
            _CONVERT_BYTES[str(client)] = (tokens, now)
            return False
        _CONVERT_BYTES[str(client)] = (tokens - float(size), now)
        if len(_CONVERT_BYTES) > 4096:
            for k, (_t, when) in list(_CONVERT_BYTES.items()):
                if now - when > 300:
                    _CONVERT_BYTES.pop(k, None)
        return True


SECURE_REQUIRED_PREFIXES = (
    "/register-challenge", "/register-worker", "/get-task", "/heartbeat",
    "/submit-result", "/state-ticket", "/work/height",
)
# Маршруты, где вместо конверта работает одноразовый тикет (см. выше).
# Нужен, чтобы это решение было видно в одном месте, а не только в коде.
TICKET_AUTHORIZED_PATHS = ("/submit-state",)
LOOPBACK = {"127.0.0.1", "::1", "::ffff:127.0.0.1", "localhost"}


# Конверт — это JSON небольшого размера. /submit-result может нести
# устаревший base64-состояния, для него лимит выше.
CONVERT_MAX_BYTES = 8 * 1024 * 1024
# /submit-result теперь несёт только JSON и (для совместимости) небольшой
# base64-стейт: крупный wfn идёт потоком через /submit-state. 96 МБ конверта,
# буферизованного до аутентификации, — это memory-DoS (аудит-6, F3).
CONVERT_MAX_BYTES_BIG = 12 * 1024 * 1024


class SecureASGIMiddleware:
    def __init__(self, app, seed_provider, require: bool = True):
        self.app = app
        self.seed_provider = seed_provider      # () -> bytes (32)
        self.require = require
        self.guard = secure.ReplayGuard()
        self._lock = threading.Lock()
        self._priv = None
        self._own_pub = None

    # ---------------------------------------------------------------- keys
    def _keys(self):
        with self._lock:
            if self._priv is None:
                seed = self.seed_provider()
                self._priv, self._own_pub = secure.transport_keypair(seed)
            return self._priv, self._own_pub

    # ---------------------------------------------------------------- asgi
    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)

        headers = {k.decode("latin-1").lower(): v.decode("latin-1")
                   for k, v in scope.get("headers") or []}
        path = scope.get("path") or "/"
        client = (scope.get("client") or ("", 0))[0]
        encrypted = headers.get("x-secure") == "1"

        if not encrypted:
            if self.require and client not in LOOPBACK and \
                    any(path.startswith(p) for p in SECURE_REQUIRED_PREFIXES):
                return await _reply(send, 426,
                                    {"detail": "нужен зашифрованный запрос "
                                               "(X-Secure: 1); см. src/secure.py"})
            return await self.app(scope, receive, send)

        # ---- расшифровка запроса (с пределом до чтения всего тела)
        cap = (CONVERT_MAX_BYTES_BIG if path.rstrip("/").endswith("/submit-result")
               else CONVERT_MAX_BYTES)
        declared = headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > cap:
            return await _reply(send, 413, {"detail": "конверт слишком большой"})
        # Байты на IP считаем ДО расшифровки: иначе дешёвый флуд 8-МБ
        # конвертами жёг CPU на ChaCha/Poly1305 без всякого лимита.
        size = int(declared) if declared and declared.isdigit() else cap
        if not _convert_bytes_ok(client, size):
            return await _reply(send, 429,
                                {"detail": "слишком много байт конвертов в минуту"})
        try:
            body = await _read_body(receive, cap)
        except ValueError as e:
            # Превышение лимита — это 413, а не 500/обрыв соединения
            # (аудит-12, L-02).
            return await _reply(send, 413, {"detail": str(e)})
        try:
            env = json.loads(body.decode("utf-8"))
        except Exception:
            return await _reply(send, 400, {"detail": "битый конверт"})

        priv, own_pub = self._keys()
        try:
            from_hex, method, meta_path, query, plain = secure.open_request(
                priv, own_pub, env, path, self.guard)
        except ValueError as e:
            return await _reply(send, 413, {"detail": str(e)})
        except Exception as e:  # noqa: BLE001
            return await _reply(send, 403, {"detail": f"конверт: {e}"})
        if meta_path != path:
            return await _reply(send, 400, {"detail": "конверт: путь не совпадает"})

        # ---- подзапрос к настоящему приложению
        inner = dict(scope)
        inner["method"] = method.upper()
        inner["query_string"] = "&".join(
            f"{_q(k)}={_q(v)}" for k, v in query.items()).encode("ascii")
        inner["headers"] = [(k, v) for k, v in inner.get("headers") or []
                            if k.lower() not in (b"content-length",)]
        inner["headers"].append((b"content-length", str(len(plain)).encode()))

        sent = {"status": 500, "headers": [], "body": b""}

        async def inner_receive():
            if sent.get("fed"):
                return {"type": "http.disconnect"}
            sent["fed"] = True
            return {"type": "http.request", "body": plain, "more_body": False}

        async def inner_send(msg):
            if msg["type"] == "http.response.start":
                sent["status"] = msg["status"]
                sent["headers"] = msg.get("headers") or []
            elif msg["type"] == "http.response.body":
                chunk = msg.get("body", b"")
                # Ответ уходит в память целиком и шифруется: без потолка
                # пир мог вытянуть гигабайты в `sent["body"]` (аудит-11, F-05).
                if len(sent["body"]) + len(chunk) > RESPONSE_MAX_BYTES:
                    sent["too_big"] = True
                    sent["body"] = b""
                elif not sent.get("too_big"):
                    sent["body"] += chunk
                if not msg.get("more_body"):
                    sent["done"] = True

        await self.app(inner, inner_receive, inner_send)
        if sent.get("too_big"):
            sent["status"] = 413
            sent["body"] = json.dumps(
                {"detail": "ответ больше лимита конверта"}).encode("utf-8")

        # ---- шифрование ответа
        peer_pub = bytes.fromhex(from_hex)
        key = secure.derive_key(priv, peer_pub, peer_pub, own_pub)
        import base64
        payload = json.dumps({
            "status": sent["status"],
            "b": base64.b64encode(sent["body"]).decode("ascii"),
        }, ensure_ascii=False).encode("utf-8")
        sealed = secure.seal(key, payload, secure.aad_bytes(
            own_pub.hex(), from_hex, "RESP", path, int(env.get("ts") or 0)))
        out = {"v": secure.SECURE_VERSION, "from": own_pub.hex(),
               "ts": env.get("ts"), **sealed}
        await _reply(send, 200, out, content_type="application/json")


def _q(value: str) -> str:
    from urllib.parse import quote
    return quote(str(value), safe="")


async def _read_body(receive, max_bytes: int = 8 * 1024 * 1024,
                     timeout: float = 60.0) -> bytes:
    """Читает тело конверта с таймаутом на каждый чанк.

    Без таймаута медленный клиент держал соединение и задачу сервера
    бесконечно (slowloris); в main._body_guard таймаут был, здесь — нет
    (аудит-19, H-03).
    """
    body = b""
    while True:
        try:
            msg = await asyncio.wait_for(receive(), timeout=timeout)
        except asyncio.TimeoutError:
            raise ValueError("таймаут чтения тела")
        if msg["type"] != "http.request":
            break
        body += msg.get("body", b"")
        if len(body) > max_bytes:
            raise ValueError("тело больше лимита")
        if not msg.get("more_body"):
            break
    return body


async def _reply(send, status: int, obj, content_type: str = "application/json"):
    body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", content_type.encode()),
                            (b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})
