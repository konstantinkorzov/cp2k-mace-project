#!/usr/bin/env python3
"""
Строгая бинарная сериализация всего, что хэшируется (протокол v11).

Зачем: JSON лоялен к порядку ключей, пробелам, `-0.0`/`0.0`, `400`/`400.0` и
Unicode-нормализации, а `block_id`, `txid` и `dft_sha256` обязаны совпадать у
всех узлов и реализаций. Здесь — один канонический вид:

  0x00  null
  0x01  false
  0x02  true
  0x03  int    zigzag varint (LEB128), диапазон -2^63 .. 2^64-1
  0x04  float  int64 little-endian = усечение(x * 1e9), без округления
  0x05  str    varint(len) + UTF-8
  0x06  bytes  varint(len) + данные
  0x07  list   varint(count) + элементы
  0x08  map    varint(count) + (str-ключ, значение), ключи по возрастанию
               байтов UTF-8; дубликатов нет по построению
  0x09  NaN     канонический NaN (значение не несёт информации)
  0x0a  +Inf
  0x0b  -Inf

Правила:
  * NaN и ±Infinity кодируются отдельными тегами 0x09/0x0a/0x0b (а не
    отвергаются): иначе txid_of/dft_sha256 падали бы исключением на мусорном
    входе. Консенсус отвергает такие числа отдельно (dft_number_problems);
  * `-0.0` кодируется как 0 (int-единицы), поэтому знак нуля не влияет на хэш;
  * float переводится в нано-единицы по десятичной записи (Decimal(str(x))),
    а не умножением double: 0.1 * 1e9 во float даёт 100000000.00000001,
    и усечение иногда съедало бы единицу;
  * формат не зависит от версии Python и языка реализации.

Полное описание — docs/FORMAT.md.
"""

import math
import struct
from decimal import Decimal, InvalidOperation

# 1 единица = 1e-9 (нано). int64: энергия 1e3 эВ -> 1e12, запас огромный.
FLOAT_SCALE = 10 ** 9
INT_MIN = -(1 << 63)
# float пакуется структурой "<q" (signed int64), поэтому верхняя граница —
# именно int64, а не 2^64-1: иначе значение вроде 1e10 проходило проверку
# диапазона и падало в struct.error вместо WireError (аудит-19, L-01).
INT_MAX = (1 << 63) - 1


class WireError(ValueError):
    """Значение нельзя закодировать канонически."""


def _varint(n: int) -> bytes:
    if type(n) is not int or n < 0:
        raise WireError(f"varint: ожидалось целое >= 0, получено {n!r}")
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _zigzag(n: int) -> int:
    """Zigzag для целого любой длины.

    Диапазон НЕ ограничен int64: мусорные суммы (10^30) должны хэшироваться
    так же, как и легитимные, иначе txid_of падал бы исключением на входе и
    отвергать такую транзакцию пришлось бы исключением вместо вердикта.
    Консенсусный предел (MAX_OUTPUT_VALUE) проверяется отдельно.
    """
    if type(n) is not int:
        raise WireError(f"int: ожидалось целое, получено {n!r}")
    return (n << 1) if n >= 0 else ((-n << 1) - 1)


def float_units(x) -> int:
    """Фиксированная точка: усечение к нулю до 1e-9, без округления."""
    if type(x) is bool or not isinstance(x, (int, float)):
        raise WireError(f"float: ожидалось число, получено {x!r}")
    value = float(x)
    if not math.isfinite(value):
        raise WireError("float: нечисловое значение")   # кодируется отдельно
    try:
        units = int(Decimal(str(value)) * FLOAT_SCALE)
    except (InvalidOperation, ValueError, OverflowError):
        raise WireError(f"float: не приводится к 1e-9: {x!r}")
    if not INT_MIN <= units <= INT_MAX:
        raise WireError(f"float вне диапазона нано-единиц: {x!r}")
    return units


def encode(value) -> bytes:
    """Канонические байты значения. Обратная операция не нужна: читаем JSON."""
    out = bytearray()
    _encode(value, out)
    return bytes(out)


def _encode(value, out: bytearray) -> None:
    if value is None:
        out.append(0x00)
        return
    if value is True:
        out.append(0x02)
        return
    if value is False:
        out.append(0x01)
        return
    if isinstance(value, int) and not isinstance(value, bool):
        out.append(0x03)
        out += _varint(_zigzag(int(value)))
        return
    if isinstance(value, float):
        if math.isnan(value):
            out.append(0x09)
        elif value == float("inf"):
            out.append(0x0a)
        elif value == float("-inf"):
            out.append(0x0b)
        else:
            out.append(0x04)
            out += struct.pack("<q", float_units(value))
        return
    if isinstance(value, str):
        raw = value.encode("utf-8")
        out.append(0x05)
        out += _varint(len(raw))
        out += raw
        return
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        out.append(0x06)
        out += _varint(len(raw))
        out += raw
        return
    if hasattr(value, "item") and callable(getattr(value, "item", None)):
        # numpy-скаляр (np.int64, np.float64…): приводим к питоновскому типу.
        _encode(value.item(), out)
        return
    if isinstance(value, (list, tuple)):
        out.append(0x07)
        out += _varint(len(value))
        for item in value:
            _encode(item, out)
        return
    if isinstance(value, dict):
        items = []
        for key, item in value.items():
            if not isinstance(key, str):
                raise WireError(f"ключ map должен быть строкой: {key!r}")
            items.append((key.encode("utf-8"), item))
        items.sort(key=lambda pair: pair[0])
        out.append(0x08)
        out += _varint(len(items))
        for key_bytes, item in items:
            out.append(0x05)
            out += _varint(len(key_bytes))
            out += key_bytes
            _encode(item, out)
        return
    raise WireError(f"тип {type(value).__name__} не сериализуется")
