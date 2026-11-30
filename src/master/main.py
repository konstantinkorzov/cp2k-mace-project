#!/usr/bin/env python3
"""
Главный модуль (Master/Server). Управляет очередью, регистрирует воркеры,
раздает задачи и отслеживает статус их выполнения.

Архитектура нулевого доверия (протокол v11):
  * геометрию строит МАСТЕР из seed(prev_id, nonce) и отдаёт воркеру готовые
    координаты и виды атомов — воркер структуру не выбирает (аудит-5: это
    записано и в шапке, а то она описывала старую модель v1);
  * воркер считает выданную структуру в CP2K до сходимости и заливает файл
    состояния (-RESTART.wfn) потоком на /submit-state по одноразовому тикету;
  * мастер НЕ доверяет числам воркера: сам пишет вход CP2K (свой профиль,
    базис, псевдопотенциал, ячейка, геометрия), стартует от присланной
    плотности и берёт E/силы/gap/mag только из своего прогона;
  * сертификат — SCF сходится за RESTART_VERIFY_SCF (3) шагов от присланного
    состояния; иначе состояние не стационарно и результат отклоняется;
  * приёмка строгая: конечные числа (NaN/Inf — отказ), силы поэлементно,
    диаметр и состав — свойства цепочки, coinbase привязан к высоте блока;
  * в файлы (XYZ + frames/*) пишутся ТОЛЬКО результаты, прошедшие проверку;
    отклонённая задача возвращается в очередь.

Цепочка и деньги — src/chain.py + src/chain_index.py (SQLite-индекс блоков и
UTXO), консенсус — src/consensus.py, транспорт — src/secure*.py.
"""
TOL_ENERGY_EV = 0.02       # только для печати телеметрии E_воркера - E_мастера

import os
import sys
import json
import math
import contextlib
import time
import base64
import signal
import secrets
import subprocess
import re
import shutil
import glob
import hashlib
import hmac
import tempfile
import argparse
import asyncio
import threading
import traceback
import numpy as np

from fastapi import FastAPI, HTTPException

try:                      # оффлайн-тесты подменяют fastapi заглушкой
    from fastapi import Request
except Exception:         # noqa: BLE001
    class Request:        # noqa: D101
        pass
import uvicorn
from pydantic import BaseModel

import warnings

# e3nn 0.4.x при импорте читает свой constants.pt через torch.load(weights_only=False),
# а torch>=2.4 ругается на это FutureWarning. Файл лежит внутри самого пакета e3nn
# (не пользовательский ввод), поэтому шум гасим точечно, не трогая другие warnings.
warnings.filterwarnings(
    "ignore",
    message=r".*torch\.load.*weights_only=False.*",
    category=FutureWarning,
    module=r"e3nn\..*",
)

# MACE/ASE/BFGS живут в отдельном каталоге mace_pipeline/ — мастер их не импортирует.

# generate_structures больше не используется: структуры генерирует воркер
# (см. src/worker/worker.py + src/structure_generator.py)
# Раскладка: файл лежит в src/<роль>/, общие модули (chain, consensus,
# cp2k_runner, crypto…) — в корне src. Точка входа добавляет корень src и
# соседние пакеты, чтобы bare-импорты работали и при запуске файла напрямую,
# и при импорте из другого пакета.
_SRC_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (_SRC_DIR, os.path.join(_SRC_DIR, "master"),
           os.path.join(_SRC_DIR, "worker"), os.path.join(_SRC_DIR, "wallet")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import cp2k_runner
import consensus

try:                     # шифрование транспорта требует cryptography
    import secure
except Exception as _e:  # noqa: BLE001
    secure = None
    print(f"[Master] ! шифрование транспорта недоступно: {_e}")
import crypto
import chain as chain_mod
import wallet_store
import structure_generator
import archive_maker

import requests

from config_loader import Config


# ---------- КОНСТАНТЫ ----------
TASK_TIMEOUT = 3600        # резервный предел удержания задачи, секунды

# Живость воркера. Воркер шлёт heartbeat раз в 30 с (src/worker/worker.py), в том числе
# пока считает CP2K. Если признаков жизни нет дольше WORKER_LEASE_SEC, его
# задача возвращается в очередь сразу — ждать task_timeout_sec (часы/сутки) не надо.
WORKER_LEASE_SEC = 180
# Через сколько забываем мёртвого воркера целиком (освобождает worker_id и pubkey)
WORKER_FORGET_SEC = 1800

# --- удостоверение воркера ---
# worker_id — публичный номер: он есть в /queue-status и в блоках, поэтому
# как пропуск он не годится. Право говорить за воркера даёт только session,
# который мастер выдаёт при регистрации с подписью nonce (/register-challenge).
WORKER_SESSION_MAX = 4        # сколько живых сессий держим (мастеров у воркера несколько)

# --- предохранители регистрации ---
MAX_REGISTERED_WORKERS = 200  # потолок памяти мастера
REG_LIMIT_PER_IP = 60         # challenge+register с одного IP в минуту (~30 регистраций)
REG_WINDOW_SEC = 60.0

# --- ready-приёмка (результат принесён мастеру, который задание не выдавал) ---
# Каждая приёмка — прогон CP2K за счёт мастера, поэтому квота на воркера и
# запрет повторной проверки той же пары (prev_id, nonce).
# Квота ready-приёмок. Пер-воркерной мало: worker_id бесплатен (регистрация
# по своему ключу), поэтому 200 воркеров × 12 давали ~2400 полных прогонов
# CP2K в час за счёт мастера. Глобальный бюджет — это и есть цена узла.
READY_QUOTA_PER_HOUR = 12          # на одного воркера (ready-путь)
READY_QUOTA_TOTAL_PER_HOUR = 60    # на узел целиком (все воркеры, все IP)
READY_QUOTA_PER_IP_PER_HOUR = 24   # на один адрес (окно /24 считается как есть)
# Обычный путь приёмки: каждый результат — прогон CP2K (n=2: ~75 с, ~6.5 ГБ).
VERIFY_QUOTA_PER_HOUR = 40         # на воркера (общий бюджет узла — READY_QUOTA_TOTAL)
# --- Sybil-бюджет (аудит-20, M-01) ---
# Регистрация бесплатна, поэтому «квота на воркера» без истории ключа — не
# квота: 60 ключей с трёх IP выжигали часовой бюджет узла (24 слота с одного
# IP = 40 % узла). Ключ без истории получает маленькое окно и маленький общий
# пул — остальное остаётся ключам с историей. История — принятая работа
# (workers_history.json, +1 за каждый записанный в цепочку блок).
NEW_KEY_READY_PER_HOUR = 2         # новому ключу: ready-путь (чужие кадры)
NEW_KEY_VERIFY_PER_HOUR = 2        # новому ключу: свои задания
NEW_KEY_TOTAL_PER_HOUR = 15        # все новые ключи вместе (~25 % бюджета узла)
NEW_KEY_IP_PER_HOUR = 4            # новым ключам с одного IP
WORKER_HISTORY_MIN = 1             # принятых работ до полной квоты
# Сколько проверок CP2K идёт одновременно. На узле с 2-4 ГБ RAM и одном
# бесплатном ключе десять одновременных проверок — это OOM, а не только CPU
# (аудит-6, F2). Настраивается через MASTER_VERIFY_CONCURRENCY.
VERIFY_MAX_CONCURRENT = max(1, int(os.environ.get("MASTER_VERIFY_CONCURRENCY") or 1))
_VERIFY_SLOTS = threading.BoundedSemaphore(VERIFY_MAX_CONCURRENT)


class _VerifyBusy(RuntimeError):
    """Все слоты проверки заняты — результат не принимаем прямо сейчас."""


@contextlib.contextmanager
def _verify_slot():
    """Занять слот проверки; если все заняты — сразу _VerifyBusy (без ожидания)."""
    if not _VERIFY_SLOTS.acquire(blocking=False):
        raise _VerifyBusy(f"мастер занят проверкой (одновременно не больше "
                          f"{VERIFY_MAX_CONCURRENT})")
    try:
        yield
    finally:
        _VERIFY_SLOTS.release()


JSON_BODY_MAX_BYTES = 8 * 1024 * 1024   # обычные JSON-запросы (конфиг, tx)


def _task_timeout() -> int:
    """Жёсткий предел удержания задачи: config.json → task_timeout_sec.

    Это резервный предохранитель на случай, если сам мастер не заметил пропажу
    воркера (например, завис поток watchdog). Обычный путь — WORKER_LEASE_SEC:
    задача возвращается через 3 минуты молчания воркера.
    """
    try:
        return int(CONFIG.get("task_timeout_sec") or TASK_TIMEOUT)
    except Exception:  # noqa: BLE001
        return TASK_TIMEOUT
MAX_TASK_ATTEMPTS = 5      # сколько раз задача возвращается в очередь (ошибка/провал проверки)
# Мягкие отказы воркера — сбой МАШИНЫ, а не геометрии: OOM/SIGKILL, нет CP2K,
# упал процесс, слишком маленький таймаут. Бюджет попыток они не жгут (иначе
# один слабый воркер бракует корректную задачу для всей сети), но потолок
# обязателен: без него сломанный воркер держал бы задачу в очереди вечно,
# объявляя любой отказ «system» (аудит-18, A18-H1).
MAX_SOFT_ATTEMPTS = 20
# Какие reason_kind освобождают задачу от штрафа. Всё остальное (в том числе
# незнакомый тег) считается провалом: воркер не должен влиять на метрику.
SOFT_REASON_KINDS = ("system",)

# Допуски дешёвых проверок геометрии.
# atom_diameter — параметр ГЕНЕРАЦИИ (как координаты) и в приёмку не входит:
# иначе мастера с разными диаметрами принимали бы разные структуры — это форк.
# Консенсусный минимум — физический: ближе 0.5 Å атомы не бывают ни в одной
# реальной системе (короче всего H–H ≈ 0.74 Å). Константа — в consensus.py.
MIN_ATOM_DISTANCE_ANG = consensus.MIN_ATOM_DISTANCE_ANG
MIN_DIST_TOLERANCE = 0.9   # только для проверки шаблона при старте (генерация)

# Поиск общего предка при форке: сколько блоков/байт/секунд мастер готов на
# это потратить. Значения — политика узла, не консенсус (пиру они не видны).
# Реорг: ветка скачивается в память целиком, поэтому длина и объём ограничены
# отдельно от глубины поиска предка (аудит-10, H3).
# Дедлайн реорга: BUSY держится, пока идёт сеть + до 64 пересчётов. Без
# потолка пир выключал приём работы на часы (аудит-19, M-07).
REORG_DEADLINE_SEC = int(os.environ.get("MASTER_REORG_DEADLINE_SEC") or 900)
REORG_MAX_BLOCKS = 64
REORG_MAX_BYTES = 256 * 1024 * 1024
FORK_SEARCH_MAX_DEPTH = 64
FORK_SEARCH_MAX_BYTES = 64 * 1024 * 1024
FORK_SEARCH_MAX_SEC = 120.0

# Потолок размера задачи для приёмки: n_atoms приходит из запроса, поэтому
# всё, что больше, отбивается ДО аллокаций numpy и запуска CP2K. Живёт в
# consensus.py вместе с потолком расписания — иначе расписание выдавало бы
# задачи, которые мастер тут же отказывается принимать.
MAX_TASK_ATOMS = consensus.MAX_TASK_ATOMS



# ---------- Пути ----------
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
# Файл может лежать в src/master/ (обычный запуск) или плоско в песочнице
# тестов — тогда src-каталог совпадает с его каталогом.
_SRC_DIR = (SCRIPT_DIR if os.path.basename(SCRIPT_DIR) not in
            ("master", "worker", "wallet") else os.path.dirname(SCRIPT_DIR))
PROJECT_ROOT = os.path.dirname(_SRC_DIR)     # корень репозитория
CONFIG_PATH = os.path.join(_SRC_DIR, "config.json")
RESULTS_ROOT = os.path.join(PROJECT_ROOT, "results")

LOG_FILE = os.path.join(RESULTS_ROOT, "main.log")
PID_FILE = os.path.join(RESULTS_ROOT, "main.pid")
STATUS_FILE = os.path.join(RESULTS_ROOT, "main.status.json")
ARCHIVE_FILE = os.path.join(RESULTS_ROOT, "artifacts.zip")

HARTREE_TO_EV = 27.211386
HARTREE_BOHR_TO_EV_ANG = 51.422067


# ---------- Tee-логгер ----------
class Tee:
    def __init__(self, path: str, stream):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.file = open(path, "w", encoding="utf-8", buffering=1)
        self.stream = stream

    def write(self, data):
        self.stream.write(data)
        self.file.write(data)
        self.file.flush()

    def flush(self):
        self.stream.flush()
        self.file.flush()

    def isatty(self):
        return getattr(self.stream, "isatty", lambda: False)()


_original_stdout = sys.stdout
_original_stderr = sys.stderr


def install_tee_logger():
    os.makedirs(RESULTS_ROOT, exist_ok=True)
    sys.stdout = Tee(LOG_FILE, _original_stdout)
    sys.stderr = Tee(LOG_FILE, _original_stderr)


def restore_std_logger():
    sys.stdout = _original_stdout
    sys.stderr = _original_stderr


# ---------- Статус процесса ----------
_START_TS = time.time()


def write_status(state: str, exit_code=None, extra=None):
    data = {
        "state": state,
        "pid": os.getpid(),
        "started_at": _START_TS,
        "updated_at": time.time(),
        "exit_code": exit_code,
    }
    if extra:
        data.update(extra)
    try:
        with open(STATUS_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[status] не удалось записать {STATUS_FILE}: {e}")


def write_pid():
    try:
        with open(PID_FILE, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
    except Exception as e:
        print(f"[pid] не удалось записать {PID_FILE}: {e}")


def remove_pid():
    try:
        if os.path.exists(PID_FILE):
            os.remove(PID_FILE)
    except Exception:
        pass


# ---------- Обработка сигналов ----------
class _Terminated(Exception):
    pass


def _sig_handler(signum, frame):
    raise _Terminated(f"Получен сигнал {signum}")


def install_signal_handlers():
    signal.signal(signal.SIGTERM, _sig_handler)
    signal.signal(signal.SIGINT, _sig_handler)


# ---------- Загрузка конфига ----------
def _require(cfg, keys):
    missing = [k for k in keys if k not in cfg or cfg[k] is None]
    if missing:
        raise KeyError(f"В config.json отсутствуют обязательные параметры: {missing}")


def load_config(path: str, results_root: str | None = None) -> Config:
    global RESULTS_ROOT
    if results_root:
        RESULTS_ROOT = os.path.abspath(results_root)
    cfg = Config.load(path)

    # Генерацию делает воркер; мастер передаёт только диаметр атома (он же
    # определяет min/max расстояние в _check_geometry — параметр консенсуса,
    # поэтому живёт в system, а не в общих настройках).
    cfg["cell_size"] = float(cp2k_runner.CP2K_PARAMS["min_cell_size"])

    cfg.setdefault("hartree_to_ev", HARTREE_TO_EV)
    cfg.setdefault("hartree_bohr_to_ev_ang", HARTREE_BOHR_TO_EV_ANG)
    cfg.setdefault("cp2k_cmd", "cp2k")
    cfg.setdefault("verbose_cp2k", True)
    # Приёмка всегда одна: по -RESTART.wfn. Число шагов SCF на приёмку, требование
    # подтверждения чтения restart — константы в cp2k_runner.py (RESTART_VERIFY_SCF).
    cfg.setdefault("restart_max_mb", 50)                  # лимит размера принятого wfn

    # Мастеру обязательно нужно описание системы
    _require(cfg, ["system"])

    system = cfg.get("system") or {}
    # 3 знака, усечение — см. consensus.DIAMETER_DECIMALS. Значение сразу
    # канонично: оно уходит и в генератор, и в заголовок, и в config воркера.
    try:
        cfg["atom_diameter"] = consensus.canonical_diameter(
            system.get("atom_diameter") or cfg.get("atom_diameter") or 2.0)
    except (ValueError, ArithmeticError) as e:
        raise SystemExit(f"system.atom_diameter: {e}")
    name = str(system.get("name") or cfg.get("element") or "Cu")
    if not chain_mod.SYSTEM_RE.match(name):
        raise SystemExit(
            f"system.name {name!r} — слаг: латиница, цифры, . _ - (например cu3, al2o3). "
            "Формула задаётся в system.composition, а не в имени")
    comp = system.get("composition") or cfg.get("composition") or {}
    comp = {str(k): int(v) for k, v in comp.items()}
    if not comp:
        if not chain_mod.SYMBOL_RE.match(name):
            raise SystemExit(
                f"system.composition не задан, а имя {name!r} не химический символ — "
                "задайте состав, например {'Al': 2, 'O': 3}")
        comp = {name: 1}
    cfg["element"] = name                 # slug системы: каталог results/<slug> и header
    cfg["composition"] = comp
    cfg["formula_size"] = sum(comp.values())
    # Профиль химии системы: {элемент: базис, потенциал, валентность}. Уходит
    # в заголовок блока (протокол v9) и в block_id — два узла с разными
    # справочниками больше не могут посчитать разную химию под одним block_id.
    try:
        cfg["chemistry"] = cp2k_runner.chemistry_for(comp)
    except (KeyError, ValueError) as e:
        raise SystemExit(f"химия системы {comp}: {e}")
    cfg.setdefault("charge", 0)
    cfg.setdefault("multiplicity", 0)
    cfg["potential"] = (cp2k_runner.get_potential(next(iter(comp)))
                        if len(comp) == 1 else
                        ", ".join(f"{sym}:{cp2k_runner.get_potential(sym)}" for sym in comp))
    cfg["n_valence"] = sum(
        cp2k_runner.valence_electrons(cp2k_runner.get_potential(sym)) * cnt
        for sym, cnt in comp.items())

    element_dir = os.path.join(RESULTS_ROOT, cfg["element"])
    cfg["output_dir"] = element_dir
    cfg["output_xyz"] = os.path.join(element_dir, f"{cfg['element']}_generated_structures.xyz")
    cfg["output_all_xyz_name"] = f"{cfg['element']}_all_data.xyz"
    cfg["frames_dir"] = os.path.join(element_dir, "frames")
    cfg["wallet_store_db"] = os.path.join(RESULTS_ROOT, "keys.db")
    cfg.setdefault("peers", [])
    if not isinstance(cfg["peers"], list):
        cfg["peers"] = [str(cfg["peers"])]
    # Пиры, добавленные через CLI, живут в своём results-каталоге
    cfg["peers_file"] = os.path.join(RESULTS_ROOT, "peers.json")
    if os.path.exists(cfg["peers_file"]):
        try:
            with open(cfg["peers_file"], "r", encoding="utf-8") as f:
                extra = json.load(f)
            if isinstance(extra, list):
                cfg["peers"] = list(cfg["peers"]) + [p for p in extra if p not in cfg["peers"]]
        except Exception as e:  # noqa: BLE001
            print(f"[Master] ⚠ не прочитан {cfg['peers_file']}: {e}")
    cfg.setdefault("coinbase_confirmations", chain_mod.DEFAULT_CONFIRMATIONS)
    cfg["failed_ids_file"] = os.path.join(element_dir, f"{cfg['element']}_failed_ids.txt")
    cfg["verified_ids_file"] = os.path.join(
        element_dir, f"{cfg['element']}_verified_ids.txt"
    )
    cfg["isolated_atom_energy_file"] = os.path.join(
        element_dir, f"{cfg['element']}_isolated_atom_energy.txt"
    )
    # На каждый элемент — свой кэш E_iso (для соединений вроде Al2O3)
    cfg["isolated_atom_energy_files"] = {
        sym: os.path.join(element_dir, f"{sym}_isolated_atom_energy.txt")
        for sym in comp
    }
    cfg["lattice_str"] = (
        f"{cfg['cell_size']} 0.0 0.0 0.0 "
        f"{cfg['cell_size']} 0.0 0.0 0.0 "
        f"{cfg['cell_size']}"
    )

    cfg["results_root"] = RESULTS_ROOT
    cfg["log_file"] = os.path.join(RESULTS_ROOT, "main.log")
    cfg["pid_file"] = os.path.join(RESULTS_ROOT, "main.pid")
    cfg["status_file"] = os.path.join(RESULTS_ROOT, "main.status.json")
    cfg["archive_file"] = os.path.join(RESULTS_ROOT, "artifacts.zip")

    return cfg


CONFIG = load_config(CONFIG_PATH)


def _chemistry_brief(chem: dict) -> str:
    return ", ".join(f"{sym}: {rec.get('basis')}/{rec.get('potential')}"
                     for sym, rec in sorted((chem or {}).items()))


def _check_chain_charge() -> None:
    """Заряд — вход расчёта: сменить его посреди цепочки нельзя."""
    local = int(CONFIG.get("charge") or 0)
    pinned = chain_mod.chain_header(CONFIG["output_dir"]).get("charge")
    if pinned is None:
        print(f"[Master] Заряд системы: {local}")
        return
    if int(pinned) != local:
        print(f"[Master] ✗ заряд цепочки {pinned} != конфигурации {local}:")
        print("[Master]   заряд входит в block_id и меняет электроны системы.")
        sys.exit(3)
    print(f"[Master] Заряд совпадает с цепочкой: {local}")


def _check_chain_chemistry() -> None:
    """Химия — свойство цепочки: сменили базис/потенциал — это другая цепочка.

    Иначе мастер дописывал бы блоки с другим базисом в цепочку, посчитанную
    другим, и пиры (да и он сам через verify_chain) такой блок отвергали.
    """
    local = CONFIG.get("chemistry") or {}
    pinned = chain_mod.chain_chemistry(CONFIG["output_dir"])
    if pinned is None:
        print(f"[Master] Химия: {_chemistry_brief(local)}")
        return
    if pinned != local:
        print("[Master] ✗ справочник элементов не совпадает с цепочкой:")
        for sym in sorted(set(pinned) | set(local)):
            if pinned.get(sym) != local.get(sym):
                print(f"  - {sym}: в цепочке {pinned.get(sym)}, "
                      f"у узла {local.get(sym)}")
        print("[Master]   Базис/потенциал входят в block_id: это другая цепочка.")
        print("[Master]   Верните справочник или ведите цепочку под другим system.name.")
        sys.exit(3)
    print(f"[Master] Химия совпадает с цепочкой: {_chemistry_brief(local)}")


def _dry_run_cp2k_input() -> None:
    """Пробный .inp текущей системы без запуска CP2K + сверка с данными образа."""
    problems = cp2k_runner.check_data_files(CONFIG.get("chemistry") or {})
    if problems:
        print("[Master] ✗ справочник элементов расходится с данными CP2K:")
        for p in problems:
            print(f"  - {p}")
        sys.exit(2)
    path = os.path.join(CONFIG["output_dir"], "dry_run",
                        f"{CONFIG['element']}_formula.inp")
    try:
        cp2k_runner.dry_run_input(CONFIG, CONFIG["composition"], path)
    except Exception as e:  # noqa: BLE001
        print(f"[Master] ✗ пробный .inp не собрался: {e}")
        sys.exit(2)
    print(f"[Master] Пробный вход CP2K собран без запуска: {path}")


def _check_cp2k_build() -> None:
    """Сборка CP2K: метка воспроизводимости, а не условие участия.

    Раньше узел с «своей» сборкой (локальный CP2K, кластерный образ) либо не
    стартовал, либо не мог читать собственные блоки. Теперь сборка входит в
    block_id (по ней блок воспроизводим побайтово), но цепочку не пинит:
    чужой блок проверяется собственным прогоном от его .wfn, и решают числа
    в допусках. Функция только сообщает, чем посчитана цепочка.
    """
    build = CONFIG["cp2k_build"]
    pinned = chain_mod.chain_build(CONFIG["output_dir"])
    # Сборка — метка воспроизводимости, а не допуск: cp2k_build входит в
    # block_id, но блок проверяется пересчётом от его .wfn, поэтому цепочку
    # можно продолжать другой сборкой — числа всё равно сверяются. Здесь
    # только говорим, чем посчитана цепочка.
    if pinned:
        if pinned != build:
            print(f"[Master] ⚠ цепочка {CONFIG['element']} начата сборкой:")
            print(f"          {pinned}")
            print(f"          этот узел считает сборкой {build!r}")
            print("[Master]   Сборка в block_id — для побайтовой воспроизводимости;")
            print("[Master]   блоки проверяются пересчётом, расхождение в допусках")
            print("[Master]   (E 0.02 эВ) — норма. Свой CP2K не требуется.")
        else:
            print(f"[Master] CP2K build совпадает с цепочкой: {pinned}")
        return
    if cp2k_runner.cp2k_build_allowed(build):
        print(f"[Master] CP2K build: {build}")
        return
    if not cp2k_runner.cp2k_build_identified(build):
        print("[Master] ⚠ CP2K_BUILD не задан (старый образ или запуск мимо "
              "образа): в блоке будет «build не указан»")
        return
    print(f"[Master] ⚠ CP2K build {build} не в списке сетевых сборок.")
    print("[Master]   Считать это не мешает: сборка пишется в block_id для")
    print("          воспроизводимости, а блоки проверяются пересчётом.")
    print("          Внести сборку в список сети можно так: CP2K_ALLOW_BUILD=<digest>")
    for allowed in cp2k_runner.CP2K_BUILD_EXPECTED:
        print(f"  • {allowed}")



# ---------- CLI / Порт ----------
def get_args():
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--port", type=int, default=None,
                        help="порт FastAPI-сервера (иначе port из config.json или 8000)")
    parser.add_argument("--password", type=str, default=None,
                        help="пароль кошелька мастера (иначе MASTER_PASSWORD или запрос)")
    parser.add_argument("--wallet", type=str, default=None,
                        help="имя кошелька мастера (иначе MASTER_WALLET); кошельки "
                             "создаются явно: wallet.py create --name NAME")
    parser.add_argument("--peer", action="append", default=None,
                        help="URL другого мастера для синхронизации (можно несколько)")
    parser.add_argument("--results-dir", default=None,
                        help="каталог результатов (для второго мастера на той же машине)")
    args, _ = parser.parse_known_args()
    return args


def _master_password() -> str | None:
    """Пароль мастера: --password → MASTER_PASSWORD → интерактивный запрос."""
    if getattr(_master_password, "override", None):
        return _master_password.override
    if os.environ.get("MASTER_PASSWORD"):
        return os.environ["MASTER_PASSWORD"]
    try:
        if sys.stdin.isatty():
            import getpass
            return getpass.getpass("Пароль мастера: ")
    except Exception:  # noqa: BLE001
        pass
    return None


# ---------- Очередь заданий: мастер раздаёт только число атомов ----------
# ---------- Расписание размеров по высоте цепочки ----------
# =====================================================================
# РАСПИСАНИЕ РАЗМЕРОВ — в consensus.py (один источник правды с chain.py)
# =====================================================================
# Эти числа определяют, какой размер кластера считается на каждой высоте
# цепочки. Если у двух мастеров они разные — цепочки разойдутся, поэтому
# меняются только вместе с версией протокола. Пиры проверяют то же самое
# при приёме блока (chain.validate_header), а не только мастер.
ATOM_SCHEDULE = consensus.ATOM_SCHEDULE

# Размерности чередуются: объёмная (3) и плоская (2) структуры через одну.
DIM_CYCLE = consensus.DIM_CYCLE

# Тег запуска мастера. Без него после перезапуска снова выдавался n2_t00000,
# и в цепочке могли оказаться два блока с ОДИНАКОВЫМ struct_id (структуры
# при этом разные — воркер генерирует их сам, — но идентификатор задания
# должен быть уникален, иначе датасет и логи нельзя однозначно разобрать).
_RUN_TAG = f"{int(time.time()):x}{os.urandom(2).hex()}"

# Сколько заданий добавлять, когда очередь опустела (этап ещё не закрыт).
# Небольшой избыток нужен, чтобы воркеры не простаивали на пересборке; держать
# в памяти весь этап (тысячи заданий) смысла нет — при смене этапа они снимаются.
TASK_REFILL_MIN = 8


def _task_seed(task_index: int) -> int:
    """Опорное число генератора структуры: время запуска + номер задания.

    Не константа: структуры одного размера не должны повторяться между
    запусками мастера. Значение уходит воркеру в задании и пишется в блок,
    поэтому кадр воспроизводим: тот же seed даёт ту же геометрию.
    """
    return int((time.time_ns() ^ (task_index * 0x9E3779B1)) % (2 ** 31))


def schedule_enabled(cfg=None) -> bool:
    """Расписание — единственный режим, поэтому всегда True (оставлено для совместимости)."""
    return True


def stage_for_height(height: int, cfg) -> dict:
    """
    Этап = размер кластера. Расчёт — в consensus.stage_for_height, чтобы
    мастер и проверка блока считали по одной и той же функции.

    Высота height — сколько блоков уже принято; этап s покрывает
    [C(s-1), C(s)), где C — сумма blocks по предыдущим этапам.
    """
    return consensus.stage_for_height(height, int(cfg.get("formula_size") or 1))


GEOMETRY_RETRIES = 5          # сколько разных seed-ов перебрать при неудаче генерации
GEOMETRY_SHIFT = 7919         # сдвиг seed при повторной выдаче того же задания
GEOMETRY_MATCH_TOL = 1e-6     # Å: допуск сравнения присланной и выданной геометрии


def _issue_geometry(task: dict) -> dict:
    """Геометрия задания, привязанная к голове цепочки (протокол v2).

    seed = H(prev_id ‖ nonce). Значит, любая правка предыдущего блока меняет
    геометрию этого и требует нового DFT. Переписать K блоков = K работ.
    """
    n_atoms = int(task["n_atoms"])
    dim = int(task["dim"])
    element_dir = CONFIG["output_dir"]
    prev_id = chain_mod.previous_hash(element_dir, chain_mod.next_seq(element_dir))

    last_error = None
    nonce = 0
    fixed_nonce = task.get("nonce")
    for _ in range(GEOMETRY_RETRIES):
        nonce = int(fixed_nonce) if fixed_nonce is not None else secrets.randbits(64)
        seed = chain_mod.geometry_seed(prev_id, nonce)
        try:
            coords = structure_generator.generate_for_seed(seed, n_atoms, dim, CONFIG)
            species = structure_generator.assign_species(n_atoms, CONFIG, seed=seed)
            return {
                "coords": np.asarray(coords, dtype=float).tolist(),
                "species": [str(x) for x in species],
                "seed": seed,
                "nonce": nonce,
                "prev_id": prev_id,
            }
        except Exception as e:  # noqa: BLE001
            last_error = e

    raise RuntimeError(f"не удалось построить геометрию n={n_atoms}, dim={dim}: {last_error}")


def schedule_tasks_for_stage(stage: dict, cfg, start_index: int = 0,
                             count: int | None = None) -> list[dict]:
    """Задания этапа. Размерность чередуется: 3D, 2D, 3D, 2D…"""
    n_atoms = int(stage["n_atoms"])
    count = int(count or stage["blocks"])
    return [{
        "struct_id": f"n{n_atoms}_t{start_index + i:05d}_{_RUN_TAG}",
        "task_index": start_index + i,
        "n_atoms": n_atoms,
        "dim": int(DIM_CYCLE[(start_index + i) % len(DIM_CYCLE)]),
        # seed генерации: по нему мастер строит геометрию задания
        "seed": _task_seed(start_index + i),
        "attempts": 0,
    } for i in range(count)]


def _sync_stage(reason: str = ""):
    """Пересобирает очередь, когда высота перешла на новый этап (размер)."""
    if not schedule_enabled(CONFIG):
        return
    global pending_tasks
    height = chain_mod.next_seq(CONFIG["output_dir"]) - 1
    stage = stage_for_height(height, CONFIG)
    if CONFIG.get("_stage") == stage["stage"]:
        CONFIG["_stage_info"] = stage
        return
    CONFIG["_stage"] = stage["stage"]
    CONFIG["_stage_info"] = stage
    with task_queue_lock:
        CONFIG["_task_counter"] = 0
        pending_tasks = schedule_tasks_for_stage(stage, CONFIG)
        CONFIG["_task_counter"] = stage["blocks"]
    suffix = f" ({reason})" if reason else ""
    print(f"[Master] 🧬 этап {stage['stage']}{suffix}: кластер n={stage['n_atoms']}, "
          f"блоков на этап {stage['blocks']}; старые размеры больше не принимаются")


def task_cfg_payload(cfg) -> dict:
    """Часть конфига, которая передаётся воркеру вместе с заданием."""
    return {
        "element": cfg["element"],
        "potential": cfg["potential"],
        # Команда запуска, таймауты и каталоги НЕ передаются: воркер берёт
        # свои (src/worker/worker.py::_local_cfg). Иначе мастер мог бы заставить
        # воркер выполнить произвольную команду и писать в чужой каталог.
        "verbose_cp2k": cfg["verbose_cp2k"],
        "hartree_to_ev": cfg["hartree_to_ev"],
        "hartree_bohr_to_ev_ang": cfg["hartree_bohr_to_ev_ang"],
        # единственный параметр генерации: диаметр атома (min/max_dist — константы
        # structure_generator: min_dist = diameter, max_dist = 2*diameter)
        "atom_diameter": cfg["atom_diameter"],
        # состав системы: воркер раскладывает формулу по атомам сам
        "composition": cfg.get("composition") or {},
        "formula_size": cfg.get("formula_size") or 1,
        "charge": cfg.get("charge") or 0,
        "multiplicity": cfg.get("multiplicity") or 0,
        # энергия изолированного атома считается ТОЛЬКО мастером (при старте)
        # и передаётся воркеру для лога E_binding/atom
        "e_isolated_atom": cfg.get("e_isolated_atom"),
        # профиль сети: сетка, допуски, решатель, число рангов. Воркер обязан
        # считать ровно этими числами — иначе присланное состояние не
        # воспроизведётся у мастера (и блок не пройдёт проверку у пиров).
        **consensus.CP2K_PROFILE,
    }


def _load_id_set(path):
    ids = set()
    if path and os.path.exists(path):
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if line:
                    ids.add(line)
    return ids


# ---------- Вспомогательная функция для записи сбойных ID ----------
def _mark_as_failed(struct_id, filepath):
    parent_dir = os.path.dirname(filepath)
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)
    with open(filepath, "a", encoding="utf-8") as f:
        f.write(f"{struct_id}\n")


def _check_geometry(coords: np.ndarray, n_atoms: int, cfg) -> tuple[bool, str]:
    """Дешёвые проверки геометрии: размер, конечность, отсутствие слипшихся атомов."""
    if coords.ndim != 2 or coords.shape[1] != 3:
        return False, f"geometry shape {coords.shape}"
    if coords.shape[0] != n_atoms:
        return False, f"atom count {coords.shape[0]} != {n_atoms}"
    if not np.isfinite(coords).all():
        return False, "non-finite coordinates"
    if n_atoms >= 2:
        # Блочно: матрица N×N×3 для n=10⁴ — это гигабайты, а нам нужен только
        # минимум. Память O(block²), время то же O(N²).
        step = 512
        d_min = float("inf")
        for i0 in range(0, n_atoms, step):
            a = coords[i0:i0 + step]
            for j0 in range(i0, n_atoms, step):
                b = coords[j0:j0 + step]
                d = np.linalg.norm(a[:, None, :] - b[None, :, :], axis=-1)
                if i0 == j0:
                    np.fill_diagonal(d, np.inf)
                m = float(d.min()) if d.size else float("inf")
                if m < d_min:
                    d_min = m
        if d_min < MIN_ATOM_DISTANCE_ANG:
            return False, (f"atoms too close: d_min={d_min:.4f} < "
                           f"{MIN_ATOM_DISTANCE_ANG} Å")
    return True, ""


# =====================================================================
# ПРИЁМКА ПО ФАЙЛУ СОСТОЯНИЯ (-RESTART.wfn): мастер считает всё сам
# =====================================================================
_NAO_TOTAL: dict[tuple[str, int], int] = {}


def _decode_wfn_b64(payload: dict):
    """Раскодирует присланный файл состояния из payload (base64, старый путь).

    Ограничение INLINE_STATE_MAX_BYTES: крупный wfn обязан идти потоком через
    /submit-state, иначе одно тело в JSON занимает память мастера кратно
    размеру состояния (сама строка + декодированные байты).
    """
    raw = payload.get("wfn_b64")
    if not raw or not isinstance(raw, str):
        return None
    if len(raw) > (INLINE_STATE_MAX_BYTES * 4) // 3 + 1024:
        print(f"[Master] ! wfn_b64 {len(raw)} символов > лимита "
              f"{INLINE_STATE_MAX_BYTES} байт — нужен /submit-state")
        return None
    try:
        data = base64.b64decode(raw, validate=False)
    except Exception:
        return None
    if len(data) > INLINE_STATE_MAX_BYTES:
        print(f"[Master] ! wfn_b64 {len(data)} байт > лимита "
              f"{INLINE_STATE_MAX_BYTES} — нужен /submit-state")
        return None
    return data


def _incoming_dir() -> str:
    d = os.path.join(CONFIG["output_dir"], "incoming")
    os.makedirs(d, exist_ok=True)
    return d


def _incoming_state_path(sha) -> str | None:
    """Путь к состоянию, загруженному через POST /submit-state (по sha256)."""
    sha = str(sha or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", sha):
        return None
    path = os.path.join(_incoming_dir(), f"{sha}.wfn")
    return path if os.path.exists(path) else None


# Квоты на загрузку состояний: без них один воркер льёт гигабайты в минуты.
STATE_RATE_SEC = 10.0                    # не чаще одного состояния в 10 с


def _env_bytes(name: str, default: int) -> int:
    """Байты из env; мусор/ноль — значение по умолчанию.

    Нужно, чтобы оператор мог поднять пол квоты под свой диск, не правя код
    (аудит-20, H-02).
    """
    raw = os.environ.get(name)
    if raw is None:
        return int(default)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return int(default)
    return value if value > 0 else int(default)


# Полы квот на загрузку состояний. Сами лимиты считает _state_limits() от
# max_state_bytes(n): при n ≥ 724 фиксированные 2 ГиБ меньше ОДНОГО честного
# состояния, и воркер получал 413 на заведомо допустимом файле (аудит-20,
# H-02). Env MASTER_STATE_QUOTA_* / MASTER_INCOMING_MAX_BYTES задаёт пол.
STATE_QUOTA_BYTES_HOUR = _env_bytes("MASTER_STATE_QUOTA_BYTES_HOUR", 2 * 1024 ** 3)
# Ключ регистрации бесплатен, поэтому квота «на воркера» — не квота: нужен
# бюджет на IP и на узел, иначе 200 воркеров с одной машины льют диск
# (аудит-8, M3).
STATE_QUOTA_PER_IP_HOUR = _env_bytes("MASTER_STATE_QUOTA_PER_IP_HOUR", 4 * 1024 ** 3)
STATE_QUOTA_TOTAL_HOUR = _env_bytes("MASTER_STATE_QUOTA_TOTAL_HOUR", 16 * 1024 ** 3)
INCOMING_MAX_BYTES = _env_bytes("MASTER_INCOMING_MAX_BYTES", 4 * 1024 ** 3)
# Свежие загрузки не вытесняем: между /submit-state и /submit-result проходит
# до нескольких минут, и удалённый файл ломает честную приёмку.
INCOMING_MIN_AGE_SEC = 1800


def _state_limits(n_atoms: int | None = None) -> tuple[int, int, int, int]:
    """Квоты /submit-state: (воркер, IP, узел, incoming) на час.

    Бюджет выводится из состояния максимального размера, а не берётся
    константой: max_state_bytes(n) растёт как n², и при n ≥ 724 фиксированные
    2 ГиБ меньше ОДНОГО честного файла — загрузка отбивалась 413 раньше, чем
    мастер видел содержимое, а узел не мог принять валидный блок (аудит-20,
    H-02). Константы остаются полом для малых систем; env
    MASTER_STATE_QUOTA_* / MASTER_INCOMING_MAX_BYTES поднимает этот пол.

    n_atoms=None — без поправки на размер (старое поведение: очистка
    каталога, ручные/админские вызовы, тесты).
    """
    if n_atoms is None or int(n_atoms) <= 0:
        return (STATE_QUOTA_BYTES_HOUR, STATE_QUOTA_PER_IP_HOUR,
                STATE_QUOTA_TOTAL_HOUR, INCOMING_MAX_BYTES)
    one = consensus.max_state_bytes(int(n_atoms))
    return (max(STATE_QUOTA_BYTES_HOUR, 2 * one),    # сдача + один повтор
            max(STATE_QUOTA_PER_IP_HOUR, 4 * one),   # два воркера с одного IP
            max(STATE_QUOTA_TOTAL_HOUR, 8 * one),    # несколько сдач в час
            max(INCOMING_MAX_BYTES, 3 * one))        # свежие + приёмка


_STATE_HITS: dict[str, list[tuple[float, int]]] = {}
_STATE_HITS_IP: dict[str, list[tuple[float, int]]] = {}
_STATE_HITS_ALL: list[tuple[float, int]] = []
_STATE_LOCK = threading.Lock()
_STATE_WINDOW_SEC = 3600


def _state_quota_left(worker_id: str, ip: str | None = None,
                      n_atoms: int | None = None) -> int:
    """Сколько байт ещё можно залить (минимум по трём окнам).

    n_atoms — размер текущей системы: лимиты окон считаются от
    max_state_bytes(n) (аудит-20, H-02).
    """
    quota_w, quota_ip, quota_all, _incoming = _state_limits(n_atoms)
    now = time.time()
    wid = str(worker_id)
    ip = str(ip or "")
    with _STATE_LOCK:
        hits = [(t, n) for t, n in _STATE_HITS.get(wid, [])
                if now - t < _STATE_WINDOW_SEC]
        ip_hits = [(t, n) for t, n in _STATE_HITS_IP.get(ip, [])
                   if now - t < _STATE_WINDOW_SEC] if ip else []
        all_hits = [(t, n) for t, n in _STATE_HITS_ALL
                    if now - t < _STATE_WINDOW_SEC]
        left_w = quota_w - sum(n for _t, n in hits)
        left_ip = (quota_ip - sum(n for _t, n in ip_hits)
                   if ip else left_w)
        left_all = quota_all - sum(n for _t, n in all_hits)
    return max(0, int(min(left_w, left_ip, left_all)))


def _state_quota_refund(worker_id: str, size: int, ip: str | None = None) -> None:
    """Вернуть неиспользованный резерв квоты (отрицательная запись в окне)."""
    size = int(size)
    if size <= 0:
        return
    now = time.time()
    wid = str(worker_id)
    ip = str(ip or "")
    with _STATE_LOCK:
        _STATE_HITS.setdefault(wid, []).append((now, -size))
        if ip:
            _STATE_HITS_IP.setdefault(ip, []).append((now, -size))
        _STATE_HITS_ALL.append((now, -size))


def _state_quota_ok(worker_id: str, size: int, ip: str | None = None,
                    dry_run: bool = False,
                    n_atoms: int | None = None) -> bool:
    """Три окна по часу: воркер, IP и узел целиком.

    dry_run — проверить бюджет, не списывая: одиночная загрузка проверяется
    и по Content-Length, и по факту; раньше она списывалась дважды и честный
    воркер упирался в 429 на половине бюджета (аудит-11, F-06).

    n_atoms — размер текущей системы: окна считаются от max_state_bytes(n),
    иначе состояние при n ≥ 724 не влезает в фиксированную квоту
    (аудит-20, H-02).
    """
    quota_w, quota_ip, quota_all, _incoming = _state_limits(n_atoms)
    now = time.time()
    size = int(size)
    wid = str(worker_id)
    ip = str(ip or "")
    with _STATE_LOCK:
        hits = [(t, n) for t, n in _STATE_HITS.get(wid, [])
                if now - t < _STATE_WINDOW_SEC]
        ip_hits = [(t, n) for t, n in _STATE_HITS_IP.get(ip, [])
                   if now - t < _STATE_WINDOW_SEC] if ip else []
        all_hits = [(t, n) for t, n in _STATE_HITS_ALL
                    if now - t < _STATE_WINDOW_SEC]
        over = (sum(n for _t, n in hits) + size > quota_w
                or (bool(ip) and sum(n for _t, n in ip_hits) + size
                    > quota_ip)
                or sum(n for _t, n in all_hits) + size > quota_all)
        if over:
            _STATE_HITS[wid] = hits
            if ip:
                _STATE_HITS_IP[ip] = ip_hits
            _STATE_HITS_ALL[:] = all_hits
            return False
        if dry_run:
            return True
        hits.append((now, size))
        all_hits.append((now, size))
        if ip:
            ip_hits.append((now, size))
        _STATE_HITS[wid] = hits
        if ip:
            _STATE_HITS_IP[ip] = ip_hits
        _STATE_HITS_ALL[:] = all_hits
        # Просроченные окна не копим (как у квот приёмок).
        for k, v in list(_STATE_HITS.items()):
            if not v:
                _STATE_HITS.pop(k, None)
        for k, v in list(_STATE_HITS_IP.items()):
            if not v:
                _STATE_HITS_IP.pop(k, None)
    return True


def _incoming_trim(max_bytes: int = INCOMING_MAX_BYTES,
                   min_age: float = INCOMING_MIN_AGE_SEC) -> int:
    """Удаляет СТАРЫЕ загрузки, пока каталог не влезет в лимит.

    Файлы моложе min_age не трогаем: между загрузкой состояния и
    submit-result проходит до нескольких минут, и вытеснение «свежего» файла
    ломает честную приёмку (аудит-8, M3).
    """
    d = _incoming_dir()
    now = time.time()
    files = []
    for name in os.listdir(d):
        p = os.path.join(d, name)
        try:
            mtime = os.path.getmtime(p)
            files.append((mtime, os.path.getsize(p), p))
        except OSError:
            pass
    total = sum(size for _m, size, _p in files)
    removed = 0
    for mtime, size, p in sorted(files):
        if total <= max_bytes:
            break
        if now - mtime < min_age:
            continue
        try:
            os.remove(p)
            total -= size
            removed += 1
        except OSError:
            pass
    if total > max_bytes:
        # Аварийный режим: свежие не трогаем до 2× лимита (защита честной
        # приёмки), но выше — диск важнее: вытесняем самые старые (аудит-10, M4).
        # Аварийный порог — вдвое выше лимита, но не ближе гигабайта к нему:
        # при тестовых/крошечных лимитах «вдвое» означало бы удалять свежее
        # почти сразу (аудит-10, M4; тест аудита-8 это проверяет).
        hard = max(2 * max_bytes, max_bytes + 1024 ** 3)
        if total > hard:
            for mtime, size, p in sorted(files):
                if total <= max_bytes:
                    break
                if not os.path.exists(p):
                    continue
                try:
                    os.remove(p)
                    total -= size
                    removed += 1
                except OSError:
                    pass
            print(f"[Master] ⚠ incoming: превышен аварийный предел "
                  f"{hard // (1024*1024)} МБ — вытеснены самые старые "
                  f"загрузки (свежие тоже)")
        if total > max_bytes:
            print(f"[Master] ⚠ incoming: {total // (1024*1024)} МБ > лимита "
                  f"{max_bytes // (1024*1024)} МБ, но все файлы свежие — "
                  f"не вытесняю")
    return removed


def _incoming_sweep(max_age_sec: int = 6 * 3600) -> int:
    """Чистит брошенные загрузки: иначе они копятся гигабайтами."""
    d = _incoming_dir()
    now = time.time()
    removed = 0
    for name in os.listdir(d):
        p = os.path.join(d, name)
        try:
            if now - os.path.getmtime(p) > max_age_sec:
                os.remove(p)
                removed += 1
        except OSError:
            pass
    return removed


def _geometry_key(coords, cfg) -> str:
    """Ключ геометрии для дедупликации/keep-best (координаты с точностью 1e-3 Å)."""
    payload = {
        "coords": [[round(float(x), 3) for x in atom] for atom in coords],
        "element": cfg["element"],
        "n_atoms": len(coords),
    }
    return hashlib.sha1(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()[:16]


def _rebuild_aggregate_xyz() -> int:
    """
    Пересобирает единый <element>_all_data.xyz из кадров frames/*.xyz
    (нужно, потому что лучший кадр для геометрии может быть ПЕРЕЗАПИСАН).
    """
    frames = CONFIG["frames_dir"]
    aggregate = os.path.join(CONFIG["output_dir"], CONFIG["output_all_xyz_name"])
    if not os.path.isdir(frames):
        return 0
    files = sorted(f for f in os.listdir(frames) if f.endswith(".xyz"))
    tmp = aggregate + ".tmp"
    with open(tmp, "w", encoding="utf-8") as out:
        for f in files:
            with open(os.path.join(frames, f), "r", encoding="utf-8") as src:
                out.write(src.read())
    os.replace(tmp, aggregate)
    return len(files)


def _effective_multiplicity(n_atoms: int, cfg) -> int:
    """Мультиплетность, которая реально ушла в CP2K.

    Если в конфиге 0 — CP2K берёт её по чётности числа электронов (1 или 2).
    В блок пишется фактическое значение, чтобы по датасету было видно, какое
    спиновое состояние посчитано: у одного и того же элемента оно зависит от n.
    """
    mult = int(cfg.get("multiplicity") or 0)
    if mult > 0:
        return mult
    unit = max(1, int(cfg.get("formula_size") or 1))
    electrons = (int(cfg.get("n_valence") or 0) * int(n_atoms) // unit
                 - int(cfg.get("charge") or 0))
    return 1 if electrons % 2 == 0 else 2


def _stale_reason(n_atoms: int) -> str | None:
    """В режиме расписания работа старого размера не принимается."""
    if not schedule_enabled(CONFIG):
        return None
    stage = stage_for_height(chain_mod.next_seq(CONFIG["output_dir"]) - 1, CONFIG)
    if int(n_atoms) != int(stage["n_atoms"]):
        return (f"этап {stage['stage']}: n={stage['n_atoms']} — работа для n={n_atoms} "
                f"больше не принимается")
    return None


def _same_geometry(coords: np.ndarray, species, issued: dict) -> tuple[bool, str]:
    """Сверка присланной геометрии с той, что выдал мастер (без CP2K).

    Воркер не должен двигать атомы: он получает готовые координаты и обязан
    вернуть их же. Допуск — только на округление JSON (~1e-6 Å).
    """
    ref = np.asarray(issued.get("coords") or issued.get("geometry") or [], dtype=np.float64)
    if ref.shape != coords.shape:
        return False, f"форма {coords.shape} != выданной {ref.shape}"
    if not np.allclose(coords, ref, atol=GEOMETRY_MATCH_TOL, rtol=0.0):
        shift = float(np.max(np.abs(coords - ref)))
        return False, f"атомы смещены на {shift:.3g} Å"
    want = issued.get("species")
    if want and species is not None:
        if [str(s) for s in species] != [str(s) for s in want]:
            return False, "другой сорт или порядок атомов"
    return True, ""


def verify_state_payload(cfg, task: dict, payload: dict,
                         issued: dict | None = None,
                         quota_kind: str | None = None) -> dict:
    """
    Приёмка по файлу состояния (архитектура A). Мастер НЕ верит числом воркера:

      1. геометрия — от воркера (это единственное, чем он управляет: число атомов,
         конечность, минимальная дистанция);
      2. синтаксис состояния: размер, структура Fortran-записей, nao/nspin/столбцы
         (формат зафиксирован зондом test/probe_wfn.py);
      3. один прогон CP2K ОТ этого состояния в задаче МАСТЕРА: элемент,
         псевдопотенциал, базис, ячейка, функционал и геометрия — из конфига мастера;
      4. сверка: restart прочитан (без предупреждений о несовместимости),
         nao файла == nao системы мастера, столбцы == nspin×n_occ,
         состояние доводится до SCF-сходимости за RESTART_VERIFY_SCF шагов;
      5. E, силы, gap, mag — из прогона мастера (числа воркера — только телеметрия).
    """
    t0 = time.perf_counter()
    struct_id = task.get("struct_id", "?")
    n_atoms = int(task["n_atoms"])

    def fail(reason, **extra):
        res = {"valid": False, "reason": reason, "elapsed": time.perf_counter() - t0}
        res.update(extra)
        print(f"  [Master] ✗ {struct_id}: {reason}")
        return res

    # Потолок и этап — до геометрии, numpy и CP2K: размер приходит из запроса.
    if not 1 <= n_atoms <= MAX_TASK_ATOMS:
        return fail(f"n_atoms {n_atoms} вне диапазона 1..{MAX_TASK_ATOMS}")
    stale = _stale_reason(n_atoms)
    if stale:
        return fail(stale)

    print(f"\n[Master] Приёмка состояния '{struct_id}' (n_atoms={n_atoms})...")

    if not payload.get("geometry"):
        return fail("нет геометрии в payload")
    coords = np.asarray(payload["geometry"], dtype=np.float64)
    ok, reason = _check_geometry(coords, n_atoms, cfg)
    if not ok:
        return fail(f"geometry rejected: {reason}")

    # 0. Мастер выдал геометрию сам (seed → координаты), значит воркер обязан
    #    посчитать ровно её. Сверка дешёвая и идёт до DFT. Готовый путь
    #    (результат принесён мастеру, который задание не выдавал) эталона не имеет.
    if issued:
        same, why = _same_geometry(coords, payload.get("species"), issued)
        if not same:
            return fail(f"геометрия не та, что выдана в задании: {why}")

    # Состав. При обычной выдаче эталон — species от мастера; в ready-пути
    # (результат принесён другому мастеру) проверяем только количество.
    issued_species = (issued or {}).get("species")
    species = payload.get("species")
    if issued_species:
        if species is not None and [str(s) for s in species] != [str(s) for s in issued_species]:
            return fail("состав/порядок атомов не совпадает с выданным заданием")
        cfg_species = [str(s) for s in issued_species]
    elif species:
        if not isinstance(species, list) or len(species) != n_atoms:
            return fail("species не соответствует числу атомов")
        mult = n_atoms // int(cfg.get("formula_size") or 1)
        expected = {sym: cnt * mult for sym, cnt in cfg["composition"].items()}
        got: dict[str, int] = {}
        for sym in species:
            got[str(sym)] = got.get(str(sym), 0) + 1
        if got != expected:
            return fail(f"состав {got} != ожидаемого {expected}")
        cfg_species = [str(s) for s in species]
    else:
        cfg_species = [cfg["element"]] * n_atoms
    run_cfg = dict(cfg)
    run_cfg["species"] = cfg_species

    max_bytes = consensus.max_state_bytes(n_atoms)
    workdir = tempfile.mkdtemp(prefix="wfn_recv_")
    try:
        raw = _decode_wfn_b64(payload)
        if raw is not None:
            if len(raw) > max_bytes:
                return fail(f"файл состояния {len(raw)} байт > лимита {max_bytes}")
            wfn_path = os.path.join(workdir, "submitted-RESTART.wfn")
            with open(wfn_path, "wb") as f:
                f.write(raw)
        else:
            # Основной путь: воркер залил состояние потоком в /submit-state,
            # в payload — только sha256. Ни base64, ни копии в памяти.
            wfn_path = _incoming_state_path(payload.get("state_sha256"))
            if not wfn_path:
                return fail("нет файла состояния (state_sha256 или wfn_b64)")
            size = os.path.getsize(wfn_path)
            if size > max_bytes:
                return fail(f"файл состояния {size} байт > лимита {max_bytes}")

        # Обязательство на ИМЕННО проверяемое состояние: блок обязан
        # записать этот файл, а не то, что лежит в payload (аудит-12, H-01).
        checked_sha256 = chain_mod.sha256_file(wfn_path)

        head = cp2k_runner.parse_wfn_header(wfn_path)
        if not head["ok"]:
            return fail(f"синтаксис состояния: {head['reason']}")

        # Обученное ожидание nao системы — ловит другой элемент/размер до запуска CP2K
        expected_nao = _NAO_TOTAL.get((cfg["element"], n_atoms))
        if expected_nao and head["nao"] != expected_nao:
            return fail(f"nao={head['nao']} не соответствует {cfg['element']}×{n_atoms}"
                        f" (ожидалось {expected_nao})")

        # Квота приёмки списывается ЗДЕСЬ — после всех дешёвых проверок и
        # перед прогоном CP2K. Раньше она сгорала на мусорной геометрии:
        # 60 бесплатных отказов с трёх IP выжигали общий бюджет узла, и
        # честные сдачи час получали «квота исчерпана» (аудит-13, H-1).
        if quota_kind:
            w_id = str(payload.get("worker_id") or "")
            if not _verify_quota_ok(w_id, quota_kind):
                return fail(_ready_quota_reason(), quota=True)

        res = cp2k_runner.verify_state_from_wfn(
            coords, wfn_path, run_cfg,
            project=f"verify_{struct_id}",
        )
        if not res.get("ok"):
            return fail(res.get("reason", "состояние не принято"),
                        state={"submitted": head, "sysinfo": res.get("sysinfo"),
                               "scf": res.get("scf"), "restart": res.get("restart")})

        info = res.get("sysinfo") or {}
        nspin = info.get("nspin") or 2
        if info.get("nao") and head["nao"] != info["nao"]:
            return fail(f"nao файла ({head['nao']}) != nao системы мастера ({info['nao']})")
        n_occ = info.get("n_occ")
        if n_occ and head["columns"] not in (n_occ, n_occ * nspin):
            return fail(f"столбцов {head['columns']}, ожидалось {n_occ} или {n_occ * nspin}")

        canon = res.get("canonical") or {}
        if canon.get("ok") and canon.get("size") and canon["size"] != head["size"]:
            print(f"  [Master] ! размер канонического wfn мастера ({canon['size']}) "
                  f"!= присланного ({head['size']})")

        if n_atoms:
            _NAO_TOTAL[(cfg["element"], n_atoms)] = head["nao"]

        first = res.get("first_step") or {}
        e_claim = payload.get("energy_ev")
        if e_claim is not None:
            try:
                d = abs(float(e_claim) - float(res["energy_ev"]))
                print(f"  [Master] телеметрия: E_воркера - E_мастера = {d:.6f} eV")
                if d > TOL_ENERGY_EV:
                    print(f"  [Master] ! воркер заявил другую энергию, но данные берём от мастера")
            except (TypeError, ValueError):
                pass

        print(f"  [Master] 1. состояние прочитано: nao={head['nao']}, столбцов={head['columns']}, "
              f"размер={head['size']}")
        print(f"  [Master] 2. SCF сошёлся за {res['scf'].get('steps')} шагов "
              f"(лимит {cp2k_runner.RESTART_VERIFY_SCF}), градиент первой строки={first.get('grad')}")
        print(f"  [Master] 3. E = {res['energy_ev']:.6f} eV (посчитал мастер), n_elec={info.get('nelec')}")
        e_iso = CONFIG.get("e_isolated_atom")
        e_bind = ((e_iso * n_atoms - float(res["energy_ev"])) / n_atoms
                  if e_iso is not None else None)
        gap = res.get("gap")
        mag = res.get("mag")
        gap_s = f"{gap:.4f}" if gap is not None else "н/д"
        mag_s = f"{mag:.4f}" if mag is not None else "н/д"
        bind_s = f"{e_bind:.6f}" if e_bind is not None else "н/д"
        print(f"  [Master] 4. gap = {gap_s} eV | MagMom = {mag_s} μB | "
              f"E_binding/atom = {bind_s} eV")
        print(f"  [Master] Вердикт: ✅ PASS")

        return {
            "valid": True,
            "reason": "",
            "elapsed": time.perf_counter() - t0,
            # true — геометрия сверена с выданной мастером;
            # geometry_policy: seed (выдал мастер) | worker (ready-путь)
            "geometry_verified": bool(issued),
            "geometry_policy": ("worker" if not issued else "seed"),
            "energy_ev": float(res["energy_ev"]),
            "energy_hartree": float(res.get("energy_hartree", float("nan"))),
            "forces_ev_ang": res.get("forces_ev_ang"),
            "gap": gap,
            "mag": mag,
            "props": res.get("props") or {},
            "e_isolated_atom": e_iso,
            "e_binding_per_atom": e_bind,
            "state": {
                "submitted": head,
                "sysinfo": info,
                "scf": res.get("scf"),
                "props": res.get("props") or {},
                "restart": {"mentioned": (res.get("restart") or {}).get("mentioned"),
                            "read_ok": (res.get("restart") or {}).get("read_ok"),
                            "fallback": (res.get("restart") or {}).get("fallback"),
                            "configured": (res.get("restart") or {}).get("configured"),
                            "warnings": (res.get("restart") or {}).get("warnings", [])},
                "first_step": first,
                "canonical": {k: v for k, v in (res.get("canonical") or {}).items()
                              if k in ("ok", "size", "nao", "columns", "nspin")},
            },
            "s_master": None,
            "deep_checked": True,
            # sha файла, от которого считались E/силы: запись блока берёт
            # только его (аудит-12, H-01).
            "state_sha256": checked_sha256,
        }
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


QUARANTINE_TTL_DAYS = 7


def _quarantine_sweep() -> int:
    """Удаляет quarantine/<дата>/ старше QUARANTINE_TTL_DAYS суток.

    Кривые блоки нужны только для разбора «что пошло не так»; вечно держать
    их на диске незачем (аудит-8, L2).
    """
    root = os.path.join(CONFIG.get("output_dir") or "", "quarantine")
    if not root or not os.path.isdir(root):
        return 0
    cutoff = time.time() - QUARANTINE_TTL_DAYS * 86400
    removed = 0
    for name in os.listdir(root):
        path = os.path.join(root, name)
        try:
            if os.path.isdir(path) and os.path.getmtime(path) < cutoff:
                shutil.rmtree(path, ignore_errors=True)
                removed += 1
        except OSError:
            pass
    return removed


def _mark_completed(sid: str) -> None:
    """Дедуп принятых задач; старые вытесняем, чтобы set не рос без предела."""
    completed_tasks.add(sid)
    if len(completed_tasks) > 20_000:
        completed_tasks.pop()


def _mempool_commit(txs: list[dict]) -> None:
    """Убирает из мемпула транзакции, попавшие в ЗАПИСАННЫЙ блок."""
    ids = [t.get("txid") for t in txs if isinstance(t, dict) and t.get("txid")]
    if not ids:
        return
    with MEMPOOL_LOCK:
        for tid in ids:
            _mempool_drop_locked(tid)
    _save_mempool()


def _drain_mempool(utxo: dict, height: int, confirmations: int):
    """
    Отбирает транзакции для блока: по убыванию комиссии (как в Bitcoin),
    не больше MAX_TXS_PER_BLOCK. Остальные остаются ждать следующего блока.
    Невалидные/конфликтующие (вход уже потрачен) удаляются.
    """
    included, drop = [], []
    fee_total = 0
    with MEMPOOL_LOCK:
        items = list(MEMPOOL.items())

    def fee_of(item):
        fee = chain_mod.tx_fee_safe(item[1], utxo)
        return -1 if fee is None else fee

    # Верхний предел — минимум из консенсусного и «сколько влезает в zip»
    # (header + dft + coinbase). Иначе собранный блок не читается своим же
    # guard'ом и узел встаёт (аудит-8, H1).
    block_tx_limit = min(chain_mod.MAX_TXS_PER_BLOCK,
                         chain_mod.MAX_BLOCK_ENTRIES - 3)
    used_bytes = 0
    for tid, tx in sorted(items, key=fee_of, reverse=True):
        if len(included) >= block_tx_limit:
            break                     # остаток ждёт следующего блока
        size = chain_mod.tx_wire_size(tx)
        if size > chain_mod.MAX_TX_BYTES:
            drop.append(tid)          # не влезет ни в один блок — мусор
            continue
        if used_bytes + size > BLOCK_BYTES_BUDGET:
            continue                  # в этот блок не влезает, ждёт следующего
        ok, _problems = chain_mod.validate_tx(
            tx, CONFIG["output_dir"], height, confirmations, utxo=utxo)
        if not ok:
            drop.append(tid)          # мусор: его и так нельзя включить
            continue
        # Вход, созданный в ЭТОМ же блоке, не включаем: цепочка «родитель →
        # ребёнок» внутри блока валит verify_chain (аудит-7, H1). Остаётся в
        # мемпуле до следующего блока.
        fresh = False
        for i in tx.get("inputs") or []:
            info = utxo.get((i["txid"], int(i["vout"])))
            if info is not None and int(info.get("height") or 0) >= height:
                fresh = True
                break
        if fresh:
            continue
        total_in = 0
        for i in tx["inputs"]:
            total_in += int(utxo.pop((i["txid"], int(i["vout"])))["value"])
        for vout, o in enumerate(tx["outputs"]):
            policy = o.get("policy") if isinstance(o, dict) else None
            utxo[(tid, vout)] = {
                "value": int(o["value"]),
                "address": chain_mod.primary_address(policy),
                "addresses": sorted(chain_mod.policy_addresses(policy)),
                "policy": policy if isinstance(policy, dict) else {},
                "height": height, "coinbase": False}
        used_bytes += size
        fee_total += total_in - sum(int(o["value"]) for o in tx["outputs"])
        # Включённые НЕ удаляем: блок может не собраться (нет wfn, провал
        # проверки, реорг), и тогда работа из мемпула просто исчезла бы.
        # Удаляет _mempool_commit() — только после успешной записи блока.
        included.append(tx)
    if drop:
        with MEMPOOL_LOCK:
            for tid in drop:
                _mempool_drop_locked(tid)
        _save_mempool()
    return included, int(fee_total)


def _write_chain_block(task_data: dict, payload: dict, verdict: dict,
                       info: dict | None = None, sync: dict | None = None) -> str | None:
    """
    Собирает блок под CHAIN_LOCK, но сеть — вне его.

    Догон пиров делается ДО блокировки (или принимается готовым `sync`),
    анонс и пересборка этапа — после. Иначе зависший пир с таймаутом 120 с
    держал бы task_queue_lock, и мастер переставал бы выдавать задачи.
    """
    cu = sync if sync is not None else _catch_up_quick()
    if not cu.get("ok", True):
        print("[Master] ✗ не удалось догнать самую длинную цепочку — свой блок не создаю")
        if info is not None:
            info["reason"] = "не удалось догнать цепочку"
        return None
    if cu.get("accepted"):
        print(f"[Master] догнал сеть: высота {cu.get('height')} "
              f"(принято {cu['accepted']} блоков)")

    with CHAIN_LOCK:
        path = _write_chain_block_inner(task_data, payload, verdict, info=info)
    if path:
        _after_block_write()
    return path


def _write_chain_block_inner(task_data: dict, payload: dict, verdict: dict,
                             info: dict | None = None) -> str | None:
    """
    Кладёт проверенный результат в блокчейн-блок: blob + подписанные UTXO-транзакции.

    info (необязательно) заполняется итогом: block — путь к блоку,
    reward_paid — ушла ли награда воркеру, reason — почему блока нет.
    """
    def _fail(reason: str) -> None:
        if info is not None:
            info["reason"] = reason

    # Источник состояния — ТОЛЬКО то, что проверил verify_state_payload.
    # Раньше base64 отсюда декодировался безусловно, без лимита: 8.5 МиБ
    # подменяли проверенный файл, блок публиковался с чужим sha, пиры его
    # отвергали, и мастер оставался в изолированной ветке (аудит-12, H-01).
    checked_sha = str((verdict or {}).get("state_sha256")
                      or payload.get("state_sha256") or "").lower()
    wfn_bytes = None
    wfn_path = None
    if re.fullmatch(r"[0-9a-f]{64}", checked_sha):
        wfn_path = _incoming_state_path(checked_sha)
    if wfn_path is None:
        wfn_bytes = _decode_wfn_b64(payload)      # тот же лимит, что в проверке
        if wfn_bytes is None:
            print("[Master] ! нет проверенного файла состояния — блок не создан")
            _fail("нет проверенного файла состояния")
            return None
        if checked_sha and sha256_bytes(wfn_bytes) != checked_sha:
            print("[Master] ! состояние в блоке не совпадает с проверенным")
            _fail("состояние блока не совпадает с проверенным")
            return None

    struct_id = task_data["struct_id"]
    n_atoms = int(task_data["n_atoms"])
    w_id = payload.get("worker_id")

    with tempfile.TemporaryDirectory(prefix="chain_block_") as td:
        if wfn_bytes is not None:
            wfn_path = os.path.join(td, f"{struct_id}.wfn")
            with open(wfn_path, "wb") as f:
                f.write(wfn_bytes)
        # store_blob сам сжимает (если есть выигрыш) и хэширует НЕсжатые байты
        state_sha, state_rel = chain_mod.store_blob(CONFIG["output_dir"], wfn_path)
    if checked_sha and state_sha != checked_sha:
        print(f"[Master] ✗ состояние блока {state_sha[:12]}… != проверенного "
              f"{checked_sha[:12]}… — блок не создан")
        _fail("состояние блока не совпадает с проверенным")
        return None

    wallet = CONFIG.get("wallet")
    if wallet is None:
        print("[Master] ! кошелёк мастера не разблокирован — блок не создан")
        _fail("кошелёк мастера не разблокирован")
        return None
    latest = wallet.latest_key()
    if latest is None:
        print("[Master] ! нет ключей мастера — блок не создан")
        _fail("у мастера нет ключей")
        return None
    # Догон сети и анонс — в обёртке _write_chain_block, вне блокировок.
    # Битый блок в цепочке = неверный UTXO-взгляд: свой блок соберётся, но
    # пиры его отвергнут (или он сам себя не пройдёт). Лучше не писать вовсе.
    broken = [p for p in chain_mod.BROKEN_BLOCKS
              if os.path.dirname(p) == chain_mod.blocks_dir(CONFIG["output_dir"])]
    if broken:
        print(f"[Master] ✗ есть нечитаемые блоки ({len(broken)}), блок не собираю: "
              f"{os.path.basename(broken[0])}; запустите verify_chain")
        _fail("в цепочке есть нечитаемый блок")
        return None

    seq = chain_mod.next_seq(CONFIG["output_dir"])
    # Диаметр — свойство цепочки (он в заголовке и задаёт геометрию):
    # сменили в конфиге на середине — блок не соберём, иначе пиры его
    # отвергнут по несогласованности датасета.
    pinned = chain_mod.chain_diameter(CONFIG["output_dir"])
    if pinned is not None and str(pinned) != consensus.canonical_diameter_text(
            CONFIG.get("atom_diameter") or 2.0):
        print(f"[Master] ✗ atom_diameter в конфиге "
              f"{CONFIG.get('atom_diameter')} != {pinned} (как в цепочке)")
        _fail(f"atom_diameter {CONFIG.get('atom_diameter')} != {pinned}")
        return None
    worker_address = (registered_workers.get(w_id) or {}).get("pubkey_hash")
    confirmations = int(CONFIG.get("coinbase_confirmations",
                                   chain_mod.DEFAULT_CONFIRMATIONS))

    # Награда воркеру — доля эмиссии ЭТОГО блока (второй выход coinbase), а не
    # перевод из монет мастера. При росте n субсидия растёт вместе с работой, а
    # баланс мастера — нет: платить ему было бы нечем, и ready-блок на 200
    # атомов никто не собрал бы. Теперь платит сеть, из новых монет.
    # Адрес обязан быть bech32 dft1… с контрольной суммой: иначе монеты
    # уходят в никуда (опечатку в 64-hex не поймать).
    if worker_address and not chain_mod.is_address(str(worker_address)):
        print(f"[Master] ! адрес воркера {worker_address!r} не похож на адрес — "
              "награда не выплачивается")
        worker_address = None

    # Ленивый вид: сборка блока не материализует UTXO всей цепочки.
    # Мемпул работает на СВОЁМ слое изменений — индекс он не трогает.
    utxo = chain_mod.utxo_view(CONFIG["output_dir"])
    mem_txs, mem_fee = _drain_mempool(
        utxo.child() if hasattr(utxo, "child") else utxo, seq, confirmations)

    subsidy = chain_mod.subsidy_for(n_atoms)      # 50 000 000 за блок
    _master_share, worker_share = chain_mod.coinbase_split(n_atoms)
    total = subsidy + mem_fee                     # комиссии мемпула — мастеру
    outputs = []
    if worker_address:
        outputs.append({"value": worker_share, "address": worker_address})
    outputs.append({"value": total - (worker_share if worker_address else 0),
                    "address": latest["address"]})
    coinbase = chain_mod.make_coinbase_outputs(
        seq, outputs, chain_mod.chain_name(CONFIG["output_dir"]))
    txs = [coinbase] + mem_txs

    dft = {
        "energy_ev": verdict.get("energy_ev"),
        "energy_hartree": verdict.get("energy_hartree"),
        "forces_ev_ang": verdict.get("forces_ev_ang"),
        "geometry": payload.get("geometry"),
        # виды атомов: для многокомпонентных систем без них блок не проверить
        "species": payload.get("species"),
        "homo_lumo_gap_ev": verdict.get("gap"),
        "magnetic_moment": verdict.get("mag"),
        "e_isolated_atom_ev": verdict.get("e_isolated_atom"),
        "e_binding_per_atom_ev": verdict.get("e_binding_per_atom"),
        # была ли геометрия сверена с выданной мастером (только шаблонный режим)
        "geometry_verified": bool(verdict.get("geometry_verified")),
        "geometry_policy": verdict.get("geometry_policy"),
        "geometry_seed": payload.get("seed"),
        # параметр генерации (не консенсус): нужен для воспроизведения выборки
        "atom_diameter": CONFIG.get("atom_diameter"),
        # фактическое электронное состояние: у одного элемента мультиплетность
        # зависит от n и геометрии, поэтому она обязана быть в датасете
        "charge": int(CONFIG.get("charge") or 0),
        "multiplicity": _effective_multiplicity(n_atoms, CONFIG),
        "scf": (verdict.get("state") or {}).get("scf"),
    }
    # Физические наблюдаемые (мастер посчитал в том же прогоне, что и E):
    # диполь, заряды/спины по атомам, разложение энергии, занятый спектр,
    # IP/EA по Купмансу, <S²>, max/RMS силы. Сотни байт на блок.
    props = verdict.get("props") or (verdict.get("state") or {}).get("props") or {}
    dft.update(props)
    dft["props_version"] = cp2k_runner.PROPS_VERSION

    utxo_before = utxo            # состояние ДО блока (вид не мутировался)
    path = chain_mod.write_block(
        CONFIG["output_dir"], CONFIG["element"], n_atoms, state_sha, state_rel, txs,
        cp2k_version=CONFIG.get("cp2k_version", "unknown"),
        cp2k_build=CONFIG.get("cp2k_build", ""),
        # В заголовок — ТОЛЬКО профиль (физика). mpi_ranks/omp_threads/
        # print_level — исполнение узла, в блок не попадают (протокол v8).
        cp2k_params=dict(consensus.CP2K_PROFILE),
        dft=dft,
        nonce=int(task_data.get("_nonce", 0)),
        dim=int(task_data.get("dim", 3)),
        atom_diameter=float(CONFIG.get("atom_diameter") or 2.0),
        composition=CONFIG.get("composition"),
        chemistry=CONFIG.get("chemistry"),
        charge=int(CONFIG.get("charge") or 0),
        multiplicity=_effective_multiplicity(n_atoms, CONFIG),
    )

    v = chain_mod.verify_block(CONFIG["output_dir"], path, expected_seq=seq,
                               utxo=utxo_before)
    if not v["ok"]:
        # Не оставляем .bad рядом с блоками (растёт вечно): уносим в
        # quarantine/<дата>/ для форензики, оттуда чистит _quarantine_sweep.
        try:
            qdir = os.path.join(CONFIG["output_dir"], "quarantine",
                                time.strftime("%Y%m%d", time.gmtime()))
            os.makedirs(qdir, exist_ok=True)
            os.replace(path, os.path.join(qdir, os.path.basename(path) + ".bad"))
        except OSError:
            pass
        print("[Master] ✗ собранный блок не прошёл проверку и не опубликован: "
              + "; ".join(v["problems"][:3]))
        _fail("блок не прошёл проверку: " + "; ".join(v["problems"][:2]))
        return None

    # Blob считается используемым только после успешной проверки и записи
    # блока: при отказе ниже (quarantine) он должен уйти в GC (аудит-16, L-03).
    _blob_mark_used(state_rel)
    print(f"[Master] ⛓ блок {os.path.basename(path)}: blob {state_sha[:12]}…, "
          f"эмиссия {total:d} (мастер "
          f"{total - (worker_share if worker_address else 0):d}"
          + (f", воркер {worker_share:d} → {str(worker_address)[:12]}…"
             if worker_address else "")
          + ")")
    if mem_txs:
        # Коммит мемпула — только здесь: блок уже проверен и лежит на диске.
        _mempool_commit(mem_txs)
        print(f"[Master] 📦 в блок включено транзакций из мемпула: {len(mem_txs)} "
              f"(комиссия {mem_fee:g})")
    if not worker_address:
        print("[Master] ⚠ адрес воркера неизвестен — вся эмиссия ушла мастеру")
    if info is not None:
        info["block"] = path
        info["seq"] = int(seq)
        info["reward_paid"] = bool(worker_address)
        info["emission"] = int(total)
        info["worker_share"] = int(worker_share) if worker_address else 0
        info["coinbase_txid"] = (chain_mod.txid_of(txs[0]) if txs else None)
    return path


def _export_frames_from_chain(seqs: list[int] | None = None) -> int:
    """Создаёт кадры MACE из dft.json блоков.

    Кадры писал только мастер, принявший работу: узел, догнавший сеть, и новая
    ветка после реорга оставались без датасета (аудит-17, M-4). Экспорт
    идемпотентен: существующий кадр не перезаписывается.
    """
    frames = CONFIG["frames_dir"]
    os.makedirs(frames, exist_ok=True)
    exported = 0
    wanted = {int(x) for x in seqs} if seqs is not None else None
    for b in chain_mod.list_blocks(CONFIG["output_dir"]):
        if wanted is not None and int(b["seq"]) not in wanted:
            continue
        try:
            header, dft, _txs, _names = chain_mod.read_block(b["path"])
        except Exception:  # noqa: BLE001
            continue
        geom = dft.get("geometry")
        energy = dft.get("energy_ev")
        if not isinstance(geom, list) or not geom or energy is None:
            continue
        try:
            coords = np.asarray(geom, dtype=np.float64)
            n_atoms = int(header.get("n_atoms") or len(coords))
            if coords.shape[0] != n_atoms:
                continue
            key = _geometry_key(coords, CONFIG)
        except Exception:  # noqa: BLE001
            continue
        meta_path = os.path.join(frames, f"{key}.json")
        if os.path.exists(meta_path):
            continue
        forces = dft.get("forces_ev_ang") or [[0.0] * 3] * n_atoms
        record = cp2k_runner.build_xyz_record(
            coords, float(energy), forces, n_atoms,
            int(header.get("dim") or 3), f"block_{b['seq']}", CONFIG,
            dft.get("homo_lumo_gap_ev"), dft.get("magnetic_moment"),
            e_binding_per_atom=dft.get("e_binding_per_atom_ev"),
            e_isolated_atom=dft.get("e_isolated_atom_ev"))
        tmp = os.path.join(frames, f"{key}.xyz.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(record)
        os.replace(tmp, os.path.join(frames, f"{key}.xyz"))
        meta = {
            "geometry_key": key,
            "struct_id": f"block_{b['seq']}",
            "n_atoms": n_atoms,
            "dim": int(header.get("dim") or 3),
            "element": CONFIG["element"],
            "potential": CONFIG.get("potential"),
            "geometry": coords.tolist(),
            "energy_ev": float(energy),
            "energy_hartree": dft.get("energy_hartree"),
            "homo_lumo_gap_ev": dft.get("homo_lumo_gap_ev"),
            "magnetic_moment": dft.get("magnetic_moment"),
            "charge": int(header.get("charge") or 0),
            "multiplicity": int(header.get("multiplicity") or 0),
            "source": "exported_from_block",
        }
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False)
        exported += 1
    if exported:
        _rebuild_aggregate_xyz()
        print(f"[Master] кадры MACE: добавлено из цепочки {exported}")
    return exported


def _persist_verified_state(task_data: dict, payload: dict, verdict: dict,
                            block_info: dict | None = None,
                            sync: dict | None = None) -> str:
    """
    Записывает кадр в набор для MACE: E/F/gap/mag — из прогона мастера.
    Дубликаты геометрии не плодятся: для одной геометрии хранится только
    кадр с наименьшей энергией (keep-best).

    :return: "accepted" | "kept_old"
    """
    struct_id = task_data["struct_id"]
    n_atoms = int(task_data["n_atoms"])
    dim = int(task_data["dim"])
    coords = np.asarray(payload["geometry"], dtype=np.float64)
    energy_ev = float(verdict["energy_ev"])
    forces = verdict.get("forces_ev_ang") or [[0.0, 0.0, 0.0]] * n_atoms
    gap = verdict.get("gap")
    mag = verdict.get("mag")
    e_iso = verdict.get("e_isolated_atom")
    e_bind = verdict.get("e_binding_per_atom")
    key = _geometry_key(coords, CONFIG)

    frames = CONFIG["frames_dir"]
    os.makedirs(frames, exist_ok=True)
    meta_path = os.path.join(frames, f"{key}.json")

    if os.path.exists(meta_path):
        try:
            with open(meta_path, "r", encoding="utf-8") as f:
                old = json.load(f)
            if old.get("energy_ev") is not None and energy_ev >= float(old["energy_ev"]) - 1e-6:
                print(f"[Master] = {struct_id}: геометрия {key} уже есть с E={old['energy_ev']:.6f} eV, "
                      f"новая не лучше — оставляем старый кадр")
                return "kept_old"
        except Exception:
            old = None

    # Блок — ДО кадра. Принятый кадр без блока — работа, за которую никто не
    # заплатил и которой нет в истории; при неудаче кадр не пишем вообще
    # (аудит-10, M2).
    _write_chain_block(task_data, payload, verdict, info=block_info, sync=sync)
    if block_info is not None and not block_info.get("block"):
        return "noblock"

    props = verdict.get("props") or {}
    extra_comment = ""
    for field, fmt in (("ip_koopmans_ev", "%.4f"),
                       ("ea_koopmans_ev", "%.4f"),
                       ("dipole_total_debye", "%.4f")):
        value = props.get(field)
        if value is not None:
            extra_comment += f"{field}={fmt % value} "

    record = cp2k_runner.build_xyz_record(
        coords, energy_ev, forces, n_atoms, dim, struct_id, CONFIG, gap, mag,
        e_binding_per_atom=e_bind, e_isolated_atom=e_iso,
        extra_comment=extra_comment,
    )
    tmp = os.path.join(frames, f"{key}.xyz.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(record)
    os.replace(tmp, os.path.join(frames, f"{key}.xyz"))

    state = verdict.get("state") or {}
    meta = {
        "geometry_key": key,
        "struct_id": struct_id,
        "n_atoms": n_atoms,
        "dim": dim,
        "element": CONFIG["element"],
        "potential": CONFIG["potential"],
        "cell_size": cp2k_runner.resolve_cell_size(coords, CONFIG),
        "geometry": coords.tolist(),
        "energy_ev": energy_ev,
        "energy_hartree": verdict.get("energy_hartree"),
        "homo_lumo_gap_ev": gap,
        "magnetic_moment": mag,
        "e_isolated_atom_ev": e_iso,
        "e_binding_per_atom_ev": e_bind,
        "charge": int(CONFIG.get("charge") or 0),
        "multiplicity": _effective_multiplicity(n_atoms, CONFIG),
        "physical": props,
        "checks": {
            "verified_by": "master_one_step_from_restart",
            "nao": (state.get("submitted") or {}).get("nao"),
            "nspin": (state.get("submitted") or {}).get("nspin"),
            "columns": (state.get("submitted") or {}).get("columns"),
            "sysinfo": state.get("sysinfo"),
            "scf": state.get("scf"),
            "restart_read_confirmed": (state.get("restart") or {}).get(
                "read_ok", (state.get("restart") or {}).get("mentioned")),
            "first_step_grad": (state.get("first_step") or {}).get("grad"),
            "restart_verify_scf_limit": cp2k_runner.RESTART_VERIFY_SCF,
            "energy_verified": True,
        },
        "provenance": {
            "worker_id": payload.get("worker_id"),
            "attempts": task_data.get("attempts", 0),
            "worker_elapsed_sec": payload.get("elapsed"),
            "worker_energy_claim_ev": payload.get("energy_ev"),
            "worker_wfn_size": payload.get("wfn_size"),
            # seed геометрии: тот же seed + та же версия генератора = тот же кадр
            "seed": payload.get("seed"),
            "atom_diameter": CONFIG.get("atom_diameter"),
            # true — присланная геометрия совпала с выданной (шаблонный режим)
            "geometry_verified": bool(verdict.get("geometry_verified")),
            "geometry_policy": verdict.get("geometry_policy"),
            "verified_at": time.time(),
        },
    }
    with open(meta_path, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)

    n_frames = _rebuild_aggregate_xyz()
    with open(CONFIG["verified_ids_file"], "a", encoding="utf-8") as f:
        f.write(f"{struct_id}\n")

    # Блок записан — это и есть история ключа: с этого момента он получает
    # полную квоту приёмок, а не Sybil-пул новых ключей (аудит-20, M-01).
    _note_worker_accepted(str(payload.get("worker_id") or ""))

    print(f"[Master] ✓ {struct_id}: кадр принят для MACE (E={energy_ev:.6f} eV, "
          f"кадров всего {n_frames})")
    return "accepted"


# =====================================================================
# СЕРВЕР ОЧЕРЕДИ С УЧЕТОМ НОМЕРОВ ВОРКЕРОВ
# =====================================================================
app = FastAPI()


# ---------- шифрованный транспорт мастер↔воркер/мастер ----------
def _transport_seed() -> bytes:
    """Ключ шифрования узла — из seed кошелька (X25519 выводится из него)."""
    wallet = CONFIG.get("wallet")
    if wallet is None:
        raise RuntimeError("кошелёк мастера не разблокирован: шифрование недоступно")
    latest = wallet.latest_key()
    if latest is None:
        raise RuntimeError("у мастера нет ключей")
    return wallet.private_seed(latest["address"])


# Транспорт считается подключённым, только если cryptography есть И
# middleware реально встал: иначе сеть работала бы открытым текстом, а
# предупреждение в лог никто не читает (аудит, H1).
_SECURE_TRANSPORT = False
try:                       # в оффлайн-тестах заглушка fastapi не умеет add_middleware
    from secure_http import SecureASGIMiddleware
    app.add_middleware(SecureASGIMiddleware, seed_provider=_transport_seed)
    _SECURE_TRANSPORT = secure is not None
    if not _SECURE_TRANSPORT:
        print("[Master] ! middleware транспорта установлен, но secure пуст "
              "(cryptography не импортируется)")
except Exception as _e:    # noqa: BLE001
    print(f"[Master] ! шифрованный транспорт не подключён: {_e}")

# На каком адресе слушает API мастера. 0.0.0.0 нужен, чтобы принимать воркеров
# с других машин (трафик при этом зашифрован). MASTER_BIND=127.0.0.1 —
# локальный режим, он же единственный допустимый без шифрования.
MASTER_BIND = (os.environ.get("MASTER_BIND") or "0.0.0.0").strip() or "0.0.0.0"


def _check_secure_transport() -> None:
    """Fail-closed: без шифрования слушаем только loopback.

    Иначе (аудит, H1) при отсутствии cryptography мастер молча работал
    открытым текстом, и сессии воркеров, админ-токен и содержимое заданий
    уезжали по LAN в открытом виде.
    """
    if _SECURE_TRANSPORT:
        return
    if MASTER_BIND not in _LOOPBACK_HOSTS:
        print(f"[Master] ✗ шифрование транспорта не подключено (нет cryptography "
              f"или middleware не встал), а мастер слушает {MASTER_BIND}.")
        print("[Master] ✗ отказ старта: сессии и админ-токен шли бы открытым "
              "текстом. Поставьте cryptography или запустите с "
              "MASTER_BIND=127.0.0.1 (только локальные воркеры).")
        raise SystemExit(2)
    print(f"[Master] ! шифрование транспорта недоступно: мастер слушает только "
          f"{MASTER_BIND}, воркеры по сети подключиться не смогут")


@app.get("/secure/hello")
def secure_hello(request: Request = None):
    """Публичный ключ узла + самоподпись: клиент запоминает его (TOFU).

    Эндпоинт публичный (ключ нужен до знакомства), но подпись — ~10 мс CPU:
    без лимита 100 rps занимают ядро (аудит-11, F-05).
    """
    if secure is None:
        raise HTTPException(status_code=503, detail="cryptography не установлена")
    if request is not None and not _ip_rate_ok(
            "hello", _client_ip(request), HELLO_PER_MIN):
        raise HTTPException(status_code=429,
                            detail=f"слишком много запросов: не больше "
                                   f"{HELLO_PER_MIN} в минуту с одного IP")
    try:
        return secure.hello_payload(_transport_seed())
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=str(e))


# одноразовые тикеты на загрузку состояния (чтобы не светить session в URL)
STATE_TICKET_TTL = 120
_STATE_TICKETS: dict[str, tuple[str, float]] = {}
_TICKET_LOCK = threading.Lock()


_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "::ffff:127.0.0.1", "localhost"}


def _is_loopback_client(request) -> bool:
    """Запрос пришёл с этой же машины? (за прокси/портом docker — нет).

    За reverse-proxy на той же машине все внешние клиенты выглядят как
    127.0.0.1. Прокси добавляет X-Forwarded-For/X-Real-IP/Forwarded —
    такой запрос считаем внешним (аудит-17, M-2).
    """
    client = getattr(request, "client", None)
    host = getattr(client, "host", None) or ""
    if str(host) not in _LOOPBACK_HOSTS:
        return False
    headers = getattr(request, "headers", None) or {}
    for name in ("x-forwarded-for", "x-real-ip", "forwarded"):
        try:
            if headers.get(name):
                return False
        except Exception:  # noqa: BLE001
            pass
    return True


def _issue_state_ticket(worker_id: str) -> str:
    ticket = secrets.token_hex(24)
    now = time.time()
    with _TICKET_LOCK:
        for t, (_w, ts) in list(_STATE_TICKETS.items()):
            if now - ts > STATE_TICKET_TTL:
                _STATE_TICKETS.pop(t, None)
        while len(_STATE_TICKETS) >= 10_000:
            _STATE_TICKETS.pop(next(iter(_STATE_TICKETS)))
        _STATE_TICKETS[ticket] = (str(worker_id), now)
    return ticket


def _consume_state_ticket(ticket: str) -> str | None:
    now = time.time()
    with _TICKET_LOCK:
        rec = _STATE_TICKETS.pop(str(ticket), None)
    if not rec:
        return None
    worker_id, ts = rec
    return worker_id if now - ts <= STATE_TICKET_TTL else None


@app.post("/state-ticket")
def state_ticket(worker_id: str, session: str | None = None,
                 struct_id: str | None = None):
    """Тикет на одну загрузку .wfn (сессия проверяется, дальше её не светим)."""
    _auth_worker(worker_id, session)
    # Тикет — бесплатный ресурс: без лимита словарь рос как TTL × частота
    # запросов (аудит-12, L-01).
    _rate_limit("ticket", str(worker_id), 6.0)
    return {"ticket": _issue_state_ticket(worker_id), "ttl": STATE_TICKET_TTL}


# ---------- настройки кластера (config.json -> "cluster") ----------
# Всё, что узел отдаёт сети: сколько воркеров помнить, сколько проверок CP2K
# пускать одновременно и сколько в час, сколько запросов в минуту с IP.
# Это ПОЛИТИКА узла, а не консенсус: на кластере значения поднимаются, на
# ноутбуке остаются по умолчанию. env важнее config.json (удобно для docker -e).
CLUSTER_LIMIT_DEFAULTS = {
    "max_registered_workers": 200,
    "reg_limit_per_ip": 60,
    "verify_max_concurrent": 0,       # 0 — авто по CPU/RAM
    "verify_quota_per_hour": 40,
    "ready_quota_per_hour": 12,
    "ready_quota_total_per_hour": 60,
    "ready_quota_per_ip_per_hour": 24,
    "new_key_ready_per_hour": NEW_KEY_READY_PER_HOUR,
    "new_key_verify_per_hour": NEW_KEY_VERIFY_PER_HOUR,
    "new_key_total_per_hour": NEW_KEY_TOTAL_PER_HOUR,
    "new_key_ip_per_hour": NEW_KEY_IP_PER_HOUR,
    "tx_submit_per_min": 60,
    "chain_read_per_min": 120,
    "peers_per_min": 30,
}
CLUSTER_ENV = {
    "max_registered_workers": "MASTER_MAX_WORKERS",
    "reg_limit_per_ip": "MASTER_REG_LIMIT_PER_IP",
    "verify_max_concurrent": "MASTER_VERIFY_CONCURRENCY",
    "verify_quota_per_hour": "MASTER_VERIFY_QUOTA_PER_HOUR",
    "ready_quota_per_hour": "MASTER_READY_QUOTA_PER_HOUR",
    "ready_quota_total_per_hour": "MASTER_READY_QUOTA_TOTAL_PER_HOUR",
    "ready_quota_per_ip_per_hour": "MASTER_READY_QUOTA_PER_IP",
    "new_key_ready_per_hour": "MASTER_NEW_KEY_READY_PER_HOUR",
    "new_key_verify_per_hour": "MASTER_NEW_KEY_VERIFY_PER_HOUR",
    "new_key_total_per_hour": "MASTER_NEW_KEY_TOTAL_PER_HOUR",
    "new_key_ip_per_hour": "MASTER_NEW_KEY_IP_PER_HOUR",
    "tx_submit_per_min": "MASTER_TX_PER_MIN",
    "chain_read_per_min": "MASTER_CHAIN_PER_MIN",
    "peers_per_min": "MASTER_PEERS_PER_MIN",
}
CLUSTER_EXECUTION_ENV = {
    "mpi_ranks": "MASTER_MPI_RANKS",
    "omp_threads": "MASTER_OMP_THREADS",
    "print_level": "MASTER_PRINT_LEVEL",
}


def _cluster_section(name: str) -> dict:
    raw = CONFIG.get("cluster")
    if not isinstance(raw, dict):
        return {}
    part = raw.get(name)
    return part if isinstance(part, dict) else {}


def _cluster_int(name: str) -> int:
    """Значение лимита: env -> config.json -> умолчание."""
    env = CLUSTER_ENV.get(name)
    if env:
        raw = os.environ.get(env)
        if raw not in (None, ""):
            try:
                return int(raw)
            except ValueError:
                print(f"[Master] ! {env}={raw!r} — не число, беру из config.json")
    value = _cluster_section("limits").get(name)
    try:
        return int(value) if value is not None else int(CLUSTER_LIMIT_DEFAULTS[name])
    except (TypeError, ValueError):
        return int(CLUSTER_LIMIT_DEFAULTS[name])


def _cgroup_memory_bytes() -> int | None:
    """Лимит памяти контейнера (cgroup v2, затем v1), если он задан.

    /proc/meminfo в контейнере показывает RAM ХОСТА, поэтому авто-конкурентность
    на узле с лимитом 4 ГБ запускала N прогонов по 6.5 ГБ и падала по OOM
    (аудит-19, L-07).
    """
    for path in ("/sys/fs/cgroup/memory.max",
                 "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = f.read().strip()
        except OSError:
            continue
        if raw in ("", "max"):
            continue
        try:
            value = int(raw)
        except ValueError:
            continue
        if 0 < value < (1 << 60):
            return value
    return None


def _auto_concurrency() -> int:
    """Сколько проверок CP2K запускать одновременно, если не задано.

    Одна проверка при n=2 занимает ~6.5 ГБ RSS и заметную часть ядер, поэтому
    «сколько влезет по памяти» — плохая эвристика: берём минимум из запаса по
    RAM (7 ГБ на прогон) и по CPU (8 ядер на прогон).
    """
    cores = os.cpu_count() or 1
    ram_gb = 0
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    ram_gb = int(line.split()[1]) // (1024 * 1024)
                    break
    except (OSError, ValueError):
        ram_gb = 0
    limit = _cgroup_memory_bytes()
    if limit:
        limit_gb = max(1, limit // (1024 ** 3))
        ram_gb = min(ram_gb, limit_gb) if ram_gb else limit_gb
    by_cpu = max(1, cores // 8)
    by_ram = max(1, ram_gb // 7) if ram_gb else by_cpu
    return max(1, min(by_cpu, by_ram))


def _apply_cluster_settings() -> dict:
    """Раскладывает config.json -> cluster по глобальным лимитам узла."""
    global MAX_REGISTERED_WORKERS, REG_LIMIT_PER_IP
    global VERIFY_QUOTA_PER_HOUR, READY_QUOTA_PER_HOUR
    global READY_QUOTA_TOTAL_PER_HOUR, READY_QUOTA_PER_IP_PER_HOUR
    global NEW_KEY_READY_PER_HOUR, NEW_KEY_VERIFY_PER_HOUR
    global NEW_KEY_TOTAL_PER_HOUR, NEW_KEY_IP_PER_HOUR
    global TX_SUBMIT_PER_MIN, CHAIN_READ_PER_MIN, PEERS_PER_MIN
    global VERIFY_MAX_CONCURRENT, _VERIFY_SLOTS

    MAX_REGISTERED_WORKERS = _cluster_int("max_registered_workers")
    REG_LIMIT_PER_IP = _cluster_int("reg_limit_per_ip")
    VERIFY_QUOTA_PER_HOUR = _cluster_int("verify_quota_per_hour")
    READY_QUOTA_PER_HOUR = _cluster_int("ready_quota_per_hour")
    READY_QUOTA_TOTAL_PER_HOUR = _cluster_int("ready_quota_total_per_hour")
    READY_QUOTA_PER_IP_PER_HOUR = _cluster_int("ready_quota_per_ip_per_hour")
    NEW_KEY_READY_PER_HOUR = _cluster_int("new_key_ready_per_hour")
    NEW_KEY_VERIFY_PER_HOUR = _cluster_int("new_key_verify_per_hour")
    NEW_KEY_TOTAL_PER_HOUR = _cluster_int("new_key_total_per_hour")
    NEW_KEY_IP_PER_HOUR = _cluster_int("new_key_ip_per_hour")
    TX_SUBMIT_PER_MIN = _cluster_int("tx_submit_per_min")
    CHAIN_READ_PER_MIN = _cluster_int("chain_read_per_min")
    PEERS_PER_MIN = _cluster_int("peers_per_min")

    conc = _cluster_int("verify_max_concurrent")
    auto = conc <= 0
    if auto:
        conc = _auto_concurrency()
    VERIFY_MAX_CONCURRENT = max(1, int(conc))
    _VERIFY_SLOTS = threading.BoundedSemaphore(VERIFY_MAX_CONCURRENT)

    # Исполнение мастера (его собственный прогон проверки): локально.
    exec_cfg = _cluster_section("execution")
    for key, env_name in CLUSTER_EXECUTION_ENV.items():
        raw = os.environ.get(env_name)
        value = raw if raw not in (None, "") else exec_cfg.get(key)
        if value is None:
            continue
        try:
            CONFIG[key] = (str(value) if key == "print_level" else int(value))
        except (TypeError, ValueError):
            print(f"[Master] ! cluster.execution.{key}={value!r} — пропускаю")

    return {"verify_max_concurrent": VERIFY_MAX_CONCURRENT, "auto": auto,
            "max_registered_workers": MAX_REGISTERED_WORKERS,
            "verify_quota_per_hour": VERIFY_QUOTA_PER_HOUR,
            "ready_quota_total_per_hour": READY_QUOTA_TOTAL_PER_HOUR,
            "new_key_total_per_hour": NEW_KEY_TOTAL_PER_HOUR}


# ---------- лимиты публичных маршрутов (по IP) ----------
# /tx/submit, /chain/block, /chain/blob, /peers — без аутентификации: любой
# хост в сети мог дёргать их скриптом, а каждый вызов стоил O(высоты) по
# диску (аудит 5, H3). Токен-бакет на IP: дешёво и не мешает честному пиру.
TX_SUBMIT_PER_MIN = 60
HELLO_PER_MIN = 120          # /secure/hello: подпись ~10 мс CPU
CHAIN_READ_PER_MIN = 120
PEERS_PER_MIN = 30

_IP_RATE_LOCK = threading.Lock()
_BODY_SLOTS = threading.BoundedSemaphore(8)
BODY_READ_TIMEOUT = 60.0     # медленный клиент не держит слот вечно
_BYTES_RATE: dict[tuple[str, str], tuple[float, float]] = {}
# Байтовый бюджет на IP: 120 запросов/мин × blob до 2.4 ГБ — амплификация
# трафика. Крупный файл разрешаем, только когда бакет пуст (аудит-14, L-01).
CHAIN_BYTES_PER_MIN = 4 * 1024 ** 3
_IP_RATE: dict[tuple[str, str], tuple[float, float]] = {}
IP_RATE_MAX_KEYS = 4096


def _client_ip(request) -> str:
    return str(getattr(getattr(request, "client", None), "host", "") or "?")


def _bytes_rate_ok(kind: str, ip: str, size: int,
                   per_min_bytes: int = CHAIN_BYTES_PER_MIN) -> bool:
    """Токен-бакет в байтах (для /chain/blob и /chain/block)."""
    size = int(size)
    if size <= 0 or per_min_bytes <= 0:
        return True
    now = time.time()
    with _IP_RATE_LOCK:
        used, ts = _BYTES_RATE.get((kind, ip), (0.0, now))
        used = max(0.0, used - (now - ts) * (per_min_bytes / 60.0))
        if used > 0 and used + size > per_min_bytes:
            _BYTES_RATE[(kind, ip)] = (used, now)
            return False
        _BYTES_RATE[(kind, ip)] = (used + size, now)
        return True


def _ip_rate_ok(kind: str, ip: str, per_min: int, burst: int | None = None,
                dry_run: bool = False) -> bool:
    """Токен-бакет (kind, ip). per_min <= 0 — лимит выключен.

    dry_run=True — только проверить, не списывая токен (middleware перед
    чтением тела; списание делает обработчик).
    """
    if int(per_min) <= 0:
        return True
    burst = int(burst or per_min)
    rate = float(per_min) / 60.0
    now = time.time()
    with _IP_RATE_LOCK:
        tokens, ts = _IP_RATE.get((kind, ip), (float(burst), now))
        tokens = min(float(burst), tokens + (now - ts) * rate)
        if tokens < 1.0:
            _IP_RATE[(kind, ip)] = (tokens, now)
            return False
        if dry_run:
            return True
        _IP_RATE[(kind, ip)] = (tokens - 1.0, now)
        if len(_IP_RATE) > IP_RATE_MAX_KEYS:
            # Сначала чистим старое; если всё свежее (флуд с новых адресов,
            # особенно IPv6) — вытесняем самые давние записи, чтобы словарь
            # не рос без потолка (аудит-6, F6).
            for k, (_t, when) in list(_IP_RATE.items()):
                if now - when > 600:
                    _IP_RATE.pop(k, None)
            while len(_IP_RATE) > IP_RATE_MAX_KEYS:
                _IP_RATE.pop(next(iter(_IP_RATE)), None)
        return True


def _reset_ip_rate() -> None:
    with _IP_RATE_LOCK:
        _IP_RATE.clear()


# Тело /submit-result: только JSON (state_sha256 + телеметрия) и, для совместимости,
# base64 небольшого wfn. Раньше лимит считался как base64 от всего бюджета
# состояния — до 91 МиБ, и это тело буферизовалось ДО аутентификации: любой хост
# с ключом мастера из /secure/hello мог прислать конверт и занять память
# (аудит-6, F3). Крупные состояния идут потоком через /submit-state.
INLINE_STATE_MAX_BYTES = 8 * 1024 * 1024                    # max wfn внутри JSON
SUBMIT_RESULT_MAX_BYTES = 12 * 1024 * 1024                  # base64 8 МиБ + запас


def _body_limit_bytes(path: str | None = None) -> int:
    tail = str(path or "").rstrip("/")
    if tail.endswith("/submit-result"):
        return SUBMIT_RESULT_MAX_BYTES
    if tail.endswith("/tx/submit"):
        return TX_SUBMIT_MAX_BYTES
    return JSON_BODY_MAX_BYTES


# Пути, где тело действительно разбирается: только для них включается
# буферизация с лимитом. Неизвестный путь (404) и GET тело не читают —
# раньше 8 МБ буферизовались ДО любой проверки, то есть память тратилась
# по запросу к произвольному URL (аудит 5, I4).
BODY_GUARD_PATHS = ("/register-worker", "/state-ticket", "/submit-result",
                    "/tx/submit", "/chain/announce", "/admin")


def _needs_body_guard(path: str) -> bool:
    p = str(path or "").rstrip("/") or "/"
    return any(p == x or p.startswith(x + "/") or p.startswith(x)
               for x in BODY_GUARD_PATHS)


@app.middleware("http")
async def _body_guard(request, call_next):
    # /submit-state принимает бинарный wfn потоком: буферизовать его в теле
    # запроса — ровно та ошибка, от которой мы уходим.
    try:
        path = request.url.path or ""
        if path.rstrip("/").endswith("/submit-state") or not _needs_body_guard(path):
            return await call_next(request)
    except Exception:  # noqa: BLE001
        pass
    if request.method in ("POST", "PUT", "PATCH"):
        # Лимит частоты — ДО чтения и разбора тела: иначе 8 МБ JSON
        # разбирались в память раньше, чем срабатывал bucket в обработчике
        # (аудит-11, F-03).
        tail = (request.url.path or "").rstrip("/")
        if tail.endswith("/submit-result"):
            # Тело до 12 МБ буферизуется ДО расшифровки и аутентификации:
            # ограничим частоту с IP и число одновременных тел (аудит-14, M-03).
            ip = _client_ip(request)
            # dry_run=False: токен списывается здесь (аудит-19, H-03). Тело
            # всё равно разбирается до аутентификации, поэтому цена запроса
            # должна учитываться до чтения, а не после.
            if not _ip_rate_ok("submit-body", ip, TX_SUBMIT_PER_MIN):
                from fastapi.responses import JSONResponse
                return JSONResponse({"detail": "слишком много результатов"},
                                    status_code=429)
            if not _BODY_SLOTS.acquire(blocking=False):
                from fastapi.responses import JSONResponse
                return JSONResponse({"detail": "слишком много тел в обработке"},
                                    status_code=503)
            try:
                body = bytearray()
                limit = _body_limit_bytes(request.url.path)
                agen = request.stream()
                deadline = time.monotonic() + BODY_READ_TIMEOUT
                while True:
                    try:
                        chunk = await asyncio.wait_for(
                            agen.__anext__(),
                            timeout=max(1.0, deadline - time.monotonic()))
                    except StopAsyncIteration:
                        break
                    except asyncio.TimeoutError:
                        return JSONResponse(
                            {"detail": "таймаут чтения тела"},
                            status_code=408)
                    body.extend(chunk)
                    if len(body) > limit:
                        return JSONResponse(
                            {"detail": "тело запроса больше лимита"},
                            status_code=413)
                request._body = bytes(body)
            finally:
                _BODY_SLOTS.release()
            return await call_next(request)
        if tail.endswith("/tx/submit"):
            ip = _client_ip(request)
            if not _ip_rate_ok("tx", ip, TX_SUBMIT_PER_MIN, dry_run=True):
                from fastapi.responses import JSONResponse
                return JSONResponse(
                    {"detail": f"слишком много транзакций: не больше "
                               f"{TX_SUBMIT_PER_MIN} в минуту с одного IP"},
                    status_code=429)
        limit = _body_limit_bytes(request.url.path)
        declared = request.headers.get("content-length")
        from fastapi.responses import JSONResponse
        if declared and declared.isdigit() and int(declared) > limit:
            return JSONResponse({"detail": f"тело запроса больше {limit} байт"},
                                status_code=413)
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > limit:
                return JSONResponse({"detail": f"тело запроса больше {limit} байт"},
                                    status_code=413)
        request._body = bytes(body)
    return await call_next(request)


@app.middleware("http")
async def _reg_guard(request, call_next):
    """
    Лимит регистраций по IP: регистрация даёт право на DFT-прогоны за счёт
    мастера, поэтому бесплатно набивать воркеров нельзя ни ключами, ни
    скриптом. Счётчик по IP (ключи бесплатны), окно — REG_WINDOW_SEC.
    """
    try:
        path = (request.url.path or "").rstrip("/") or "/"
        ip = request.client.host if getattr(request, "client", None) else "?"
    except Exception:  # noqa: BLE001
        return await call_next(request)
    if path in ("/register-worker", "/register-challenge") and not _reg_rate_ok(ip):
        from fastapi.responses import JSONResponse
        return JSONResponse(
            {"detail": f"слишком много регистраций с {ip}: не больше "
                       f"{REG_LIMIT_PER_IP} запросов в {int(REG_WINDOW_SEC)} с"},
            status_code=429)
    return await call_next(request)


def _admin_allowed(host: str, token: str | None = None) -> bool:
    """
    Админ-API: локально — всегда, снаружи — только по MASTER_ADMIN_TOKEN.

    Локальный доступ нужен панели и master-cli на той же машине. Удалённое
    управление (--url http://host:8000) требует токена: без него любой, кто
    видит порт мастера, менял бы config.json, паузу и пиров.
    """
    if (host or "") in ("127.0.0.1", "::1", "localhost"):
        return True
    if not ADMIN_TOKEN or not token:
        return False
    return hmac.compare_digest(str(token), ADMIN_TOKEN)


@app.middleware("http")
async def _admin_guard(request, call_next):
    if request.url.path.startswith("/admin"):
        host = (request.client.host if request.client else "") or ""
        if not _is_loopback_client(request):
            host = "external"       # за прокси loopback не считается локальным
        # Только заголовок: ?token= попадает в логи прокси, историю и Referer
        # (аудит-6, F9). master-cli уже шлёт X-Admin-Token.
        token = request.headers.get("x-admin-token")
        if not _admin_allowed(host, token):
            from fastapi.responses import JSONResponse
            return JSONResponse(
                {"detail": "admin API: нужен MASTER_ADMIN_TOKEN "
                           "(заголовок X-Admin-Token)"},
                status_code=401)
    return await call_next(request)

task_queue_lock = threading.RLock()   # RLock: блок пишется под этим же lock, а внутри зовётся _sync_stage()
# Отдельный lock на МУТАЦИИ ЦЕПОЧКИ: запись своего блока, приём блока пира,
# реорг. Порядок захвата — всегда task_queue_lock → CHAIN_LOCK; реорг держит
# только CHAIN_LOCK и очередь не берёт, поэтому цикла ожидания нет.
CHAIN_LOCK = threading.RLock()

# Догон сети — только вне блокировок. Не чаще раза в 5 с: серия сдач не должна
# каждый раз ходить по сети, а зависший пир — держать очередь мастера.
_CATCHUP_LOCK = threading.Lock()
_LAST_CATCHUP = 0.0
CATCHUP_MIN_INTERVAL = 5.0


def _catch_up_quick(force: bool = False) -> dict:
    global _LAST_CATCHUP
    now = time.time()
    with _CATCHUP_LOCK:
        if not force and now - _LAST_CATCHUP < CATCHUP_MIN_INTERVAL:
            return {"ok": True, "accepted": 0, "height": None, "debounced": True}
        _LAST_CATCHUP = now
    try:
        return catch_up_chain()
    except Exception as e:  # noqa: BLE001
        print(f"[Master] ! догон сети: {e}")
        return {"ok": False, "accepted": 0, "error": str(e)}


def _after_block_write() -> None:
    """Анонс и пересборка этапа — после снятия блокировок, в фоне."""
    def run():
        try:
            _sync_stage("свой блок")
        except Exception as e:  # noqa: BLE001
            print(f"[Master] ! этап после блока: {e}")
        try:
            seq = chain_mod.next_seq(CONFIG["output_dir"]) - 1
            _announce_to_peers(seq)
        except Exception as e:  # noqa: BLE001
            print(f"[Master] ! анонс блока: {e}")

    threading.Thread(target=run, daemon=True, name="post-block").start()
pending_tasks = []      # Список нерешенных структур
active_tasks = {}       # struct_id -> {"task": dict, "time_sent": float, "worker_id": str}
verifying_tasks = set() # struct_id, результаты которых проверяются прямо сейчас
completed_tasks = set() # Завершенные struct_id
failed_tasks = set()    # Окончательно забракованные struct_id

next_worker_id = 1
# worker_id -> {name, pubkey_hash, public_key, registered_at, last_seen}
registered_workers: dict[str, dict] = {}
# pubkey_hash -> worker_id (уникальность воркера по хэшу публичного ключа)
worker_by_pubkey: dict[str, str] = {}
# Пауза выдачи задач (управляется master-cli.py)
PAUSED = False
# Мастер занят сборкой/догоном цепочки: новые работы не принимаются
BUSY = threading.Event()

# Мемпул: txid -> транзакция, ожидающая включения в блок.
# Политика как в Bitcoin: ограниченный размер, вытеснение по комиссии,
# замена конфликта только более дорогой транзакцией.
MEMPOOL: dict[str, dict] = {}
MEMPOOL_LOCK = threading.Lock()
MEMPOOL_MAX_TX = 2_000
# Числовой лимит сам по себе не предел памяти: 2000 × 512 КБ ≈ 1 ГБ. Байтовый
# потолок ограничивает и RAM, и mempool.json (аудит-13, M-2).
MEMPOOL_MAX_BYTES = 32 * 1024 * 1024
MEMPOOL_SIZES: dict[str, int] = {}


def _mempool_bytes_locked() -> int:
    return sum(MEMPOOL_SIZES.values())


def _mempool_put_locked(tid: str, tx: dict) -> None:
    MEMPOOL[tid] = tx
    MEMPOOL_SIZES[tid] = chain_mod.tx_wire_size(tx)


def _mempool_drop_locked(tid: str) -> None:
    MEMPOOL.pop(tid, None)
    MEMPOOL_SIZES.pop(tid, None)
# Бюджет байт на транзакции одного блока: из лимита распакованного блока
# вычитаем header, dft.json и запас на coinbase. Без него 2000 tx по 46 КБ
# давали zip больше лимита, блок не читался собственным guard'ом, и узел
# переставал производить блоки (аудит-11, F-02).
BLOCK_BYTES_BUDGET = (chain_mod.MAX_BLOCK_UNPACKED - chain_mod.MAX_DFT_BYTES
                      - chain_mod.MAX_HEADER_BYTES - 1024 * 1024)
TX_SUBMIT_MAX_BYTES = 1 * 1024 * 1024    # валидная tx <= MAX_TX_BYTES (512 КБ)
# Blobs: используются блоками (GC их не трогает), мусор от непринятых блоков
# живёт минуту и удаляется фоновой чисткой. Без этого один пир выжигает диск
# (аудит-15, H-01).
BLOBS_MAX_BYTES = 64 * 1024 ** 3
BLOB_PENDING_SEC = 60
BLOB_ORPHAN_SEC = 1800
_BLOB_USED: set[str] = set()
_BLOB_PENDING: dict[str, float] = {}
_BLOB_LOCK = threading.Lock()


def _blob_mark_used(rel: str | None) -> None:
    if rel:
        with _BLOB_LOCK:
            _BLOB_USED.add(str(rel))
            _BLOB_PENDING.pop(str(rel), None)


def _blob_mark_unused(rel: str | None) -> None:
    if rel:
        with _BLOB_LOCK:
            _BLOB_USED.discard(str(rel))


def _blob_schedule_delete(rel: str | None) -> None:
    """Не удалять сразу: блок мог быть записан параллельным синком (M-04),
    поэтому даём BLOB_PENDING_SEC и проверяем _BLOB_USED в GC."""
    if rel:
        with _BLOB_LOCK:
            _BLOB_PENDING[str(rel)] = time.time()


def _blob_gc() -> int:
    d = chain_mod.blobs_dir(CONFIG["output_dir"])
    now = time.time()
    with _BLOB_LOCK:
        used = set(_BLOB_USED)
        pending = dict(_BLOB_PENDING)
    removed = 0
    total = 0
    try:
        names = os.listdir(d)
    except OSError:
        return 0
    for name in names:
        p = os.path.join(d, name)
        try:
            st = os.stat(p)
        except OSError:
            continue
        rel = f"blobs/{name}"
        total += st.st_size
        if rel in used:
            continue
        ts = pending.get(rel)
        if ts is not None:
            if now - ts < BLOB_PENDING_SEC:
                continue
        elif now - st.st_mtime < BLOB_ORPHAN_SEC:
            continue
        try:
            os.remove(p)
            removed += 1
            with _BLOB_LOCK:
                _BLOB_PENDING.pop(rel, None)
        except OSError:
            pass
    if total > BLOBS_MAX_BYTES:
        print(f"[Blobs] ⚠ {total // (1024**2)} МБ > {BLOBS_MAX_BYTES // (1024**2)} МБ "
              f"(используемые не удаляю)")
    if removed:
        print(f"[Blobs] gc: удалено неиспользуемых состояний: {removed}")
    return removed


def _blobs_size() -> int:
    d = chain_mod.blobs_dir(CONFIG["output_dir"])
    total = 0
    try:
        with os.scandir(d) as it:
            for e in it:
                try:
                    total += e.stat().st_size
                except OSError:
                    pass
    except OSError:
        return 0
    return total


def _blob_gc_loop(interval: float = 120.0) -> None:
    while True:
        time.sleep(interval)
        try:
            _blob_gc()
        except Exception as e:  # noqa: BLE001
            print(f"[Blobs] gc: {e}")
PEER_HEIGHTS_TIMEOUT = 2.0               # опрос высот пира: короткий и параллельный
MEMPOOL_SAVE_INTERVAL = 2.0      # дебаунс записи (раньше файл писался на каждый submit)
_MEMPOOL_DIRTY = False
_MEMPOOL_SAVED_AT = 0.0


def _mempool_path() -> str:
    return os.path.join(CONFIG["output_dir"], "mempool.json")


def _save_mempool(force: bool = False):
    """Персист мемпула с дебаунсом: O(n²) записи на флуд больше нет."""
    global _MEMPOOL_DIRTY, _MEMPOOL_SAVED_AT
    now = time.time()
    with MEMPOOL_LOCK:
        if not force and now - _MEMPOOL_SAVED_AT < MEMPOOL_SAVE_INTERVAL:
            _MEMPOOL_DIRTY = True
            return
        data = list(MEMPOOL.values())
        _MEMPOOL_DIRTY = False
        _MEMPOOL_SAVED_AT = now
    try:
        tmp = _mempool_path() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, _mempool_path())
    except Exception as e:  # noqa: BLE001
        print(f"[Master] ! не удалось сохранить мемпул: {e}")


def _mempool_flush_loop(interval: float = MEMPOOL_SAVE_INTERVAL):
    """Фоновая запись отложенных изменений мемпула."""
    while True:
        time.sleep(interval)
        if _MEMPOOL_DIRTY:
            _save_mempool(force=True)


def _tx_input_keys(tx: dict) -> set:
    return {(i.get("txid"), int(i.get("vout", -1)))
            for i in tx.get("inputs", []) if not i.get("coinbase")}


def _conflicting_txs(tx: dict) -> list[str]:
    """txid-ы мемпула, тратящие те же входы (взаимоисключающие)."""
    keys = _tx_input_keys(tx)
    if not keys:
        return []
    with MEMPOOL_LOCK:
        return [tid for tid, other in MEMPOOL.items()
                if other is not tx and (_tx_input_keys(other) & keys)]


def _drop_conflicts(tx: dict) -> list[str]:
    """Убирает конфликты без сравнения комиссий (загрузка/реорг)."""
    clash = _conflicting_txs(tx)
    if clash:
        with MEMPOOL_LOCK:
            for tid in clash:
                _mempool_drop_locked(tid)
    return clash


def _load_mempool():
    """Читает мемпул с диска; лишнее сверх лимита отсекается по комиссии."""
    path = _mempool_path()
    if not os.path.exists(path):
        return 0
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:  # noqa: BLE001
        print(f"[Master] ! мемпул не прочитан ({e}) — начинаю с пустого")
        return 0
    loaded = 0
    skipped = 0
    for tx in data if isinstance(data, list) else []:
        # Файл мог быть подменён/устареть: форма проверяется так же, как на
        # входе, иначе такая tx попадёт в блок-кандидат и навсегда его
        # заблокирует (аудит-13, L-2).
        if chain_mod.tx_shape_problems(tx) or chain_mod.invalid_outputs(tx):
            skipped += 1
            continue
        if chain_mod.tx_wire_size(tx) > chain_mod.MAX_TX_BYTES:
            skipped += 1
            continue
        tid = tx.get("txid") or chain_mod.txid_of(tx)
        tx["txid"] = tid
        _drop_conflicts(tx)
        with MEMPOOL_LOCK:
            _mempool_put_locked(tid, tx)
        loaded += 1

    if skipped:
        print(f"[Master] мемпул: пропущено {skipped} битых/чужих tx")

    if len(MEMPOOL) > MEMPOOL_MAX_TX or _mempool_bytes_locked() > MEMPOOL_MAX_BYTES:
        utxo = chain_mod.utxo_set(CONFIG["output_dir"])
        ranked = []
        with MEMPOOL_LOCK:
            items = list(MEMPOOL.items())
        for tid, tx in items:
            fee = chain_mod.tx_fee_safe(tx, utxo)
            ranked.append(((-1 if fee is None else fee), tid))
        ranked.sort()
        with MEMPOOL_LOCK:
            for _fee, tid in ranked:
                if (len(MEMPOOL) <= MEMPOOL_MAX_TX
                        and _mempool_bytes_locked() <= MEMPOOL_MAX_BYTES):
                    break
                _mempool_drop_locked(tid)
        print(f"[Master] мемпул усечён до {MEMPOOL_MAX_TX} tx / "
              f"{MEMPOOL_MAX_BYTES // (1024*1024)} МБ")

    if loaded:
        print(f"[Master] Мемпул восстановлен: {loaded} tx")
    return loaded


def _prune_mempool(reason: str = "") -> int:
    """
    Чистит мемпул после появления нового блока (своего или из сети):
    если вход уже потрачен (tx попала в блок) или конфликтует — убираем.
    """
    with MEMPOOL_LOCK:
        items = list(MEMPOOL.items())
    if not items:
        return 0

    utxo = chain_mod.utxo_set(CONFIG["output_dir"])
    height = chain_mod.next_seq(CONFIG["output_dir"])
    conf = int(CONFIG.get("coinbase_confirmations", chain_mod.DEFAULT_CONFIRMATIONS))
    drop = []
    for tid, tx in items:
        ok, _problems = chain_mod.validate_tx(
            tx, CONFIG["output_dir"], height, conf, utxo=utxo)
        if not ok:
            drop.append(tid)
    if not drop:
        return 0

    with MEMPOOL_LOCK:
        for tid in drop:
            _mempool_drop_locked(tid)
    _save_mempool()
    suffix = f" ({reason})" if reason else ""
    print(f"[Master] мемпул обновлён{suffix}: убрано {len(drop)} tx "
          f"(попали в блок или конфликтуют)")
    return len(drop)


@app.get("/queue-status")
def queue_status(request: Request = None):
    """Сводка очереди. `active_details` — только локально.

    Снаружи это адресная карта задач и воркеров: struct_id + возраст
    (аудит-12, I-01).
    """
    local = True if request is None else _is_loopback_client(request)
    with task_queue_lock:
        out = {
            "pending": len(pending_tasks),
            "active": len(active_tasks),
            "verifying": len(verifying_tasks),
            "completed": len(completed_tasks),
            "failed": len(failed_tasks),
            "paused": PAUSED,
            "stage": CONFIG.get("_stage_info"),
            "workers": sorted(registered_workers.keys()),
            # Задача возвращается в очередь, если воркер молчит дольше этого
            "worker_lease_sec": WORKER_LEASE_SEC,
        }
        if local:
            out["active_details"] = {
                sid: {
                    "worker_id": info["worker_id"],
                    "age_sec": round(time.time() - info["time_sent"], 1),
                    "worker_silent_sec": round(time.time() - _worker_last_seen(info), 1),
                    "attempts": info["task"].get("attempts", 0),
                }
                for sid, info in active_tasks.items()
            }
        return out


def _worker_last_seen(info: dict) -> float:
    """Когда воркер, держащий задачу, последний раз подавал признаки жизни."""
    rec = registered_workers.get(info["worker_id"]) or {}
    return max(float(rec.get("last_seen") or 0.0), float(info["time_sent"]))


def _requeue_worker_tasks(worker_id: str, reason: str) -> list[str]:
    """Снимает все задачи воркера и возвращает их в очередь (под task_queue_lock)."""
    moved = [sid for sid, info in active_tasks.items() if info["worker_id"] == worker_id]
    for sid in moved:
        info = active_tasks.pop(sid)
        print(f"[Master] ↺ {sid} снята с {worker_id}: {reason}")
        _requeue_or_fail(info["task"], reason)
    return moved


def _requeue_or_fail(task_data: dict, reason: str, *, requeue_always: bool = False,
                     count_attempt: bool = True):
    """
    Возвращает задание в очередь либо окончательно бракует его.
    Вызывать только под task_queue_lock.

    count_attempt=False — отказ пришёл не от геометрии, а от машины (OOM,
    SIGKILL, нет CP2K). Такие отказы идут в soft_failures с потолком
    MAX_SOFT_ATTEMPTS: бюджет задачи сжигают только настоящие провалы.
    """
    sid = task_data["struct_id"]

    if not count_attempt and not requeue_always:
        soft = int(task_data.get("soft_failures", 0)) + 1
        task_data["soft_failures"] = soft
        if soft < MAX_SOFT_ATTEMPTS:
            # Следующая выдача начнётся с ДРУГОЙ геометрии: nonce — часть seed.
            # Повторять расчёт, который уже не сошёлся, бессмысленно и дорого
            # (один прогон больших систем — до часа) — C18.
            task_data["nonce"] = secrets.randbits(64)
            pending_tasks.append(task_data)
            print(f"[Master] ↺ {sid} возвращена в очередь без штрафа "
                  f"(сбой машины {soft}/{MAX_SOFT_ATTEMPTS}): {reason}")
            return
        print(f"[Master] ! {sid}: мягких отказов {soft} — потолок, "
              f"считаю как обычную попытку: {reason}")

    task_data["attempts"] = int(task_data.get("attempts", 0)) + 1
    # Явная (а не случайная) смена геометрии на повторе: задача ссылается на
    # свой nonce, и никакая будущая правка выдачи не заставит сеть снова
    # считать ту же расходящуюся структуру.
    task_data["nonce"] = secrets.randbits(64)

    if not requeue_always and task_data["attempts"] >= MAX_TASK_ATTEMPTS:
        failed_tasks.add(sid)
        _mark_as_failed(sid, CONFIG["failed_ids_file"])
        print(f"[Master] ✗ {sid} отклонена окончательно после "
              f"{task_data['attempts']} попыток: {reason}")
        return

    pending_tasks.append(task_data)
    print(f"[Master] ↺ {sid} возвращена в очередь "
          f"(попытка {task_data['attempts']}/{MAX_TASK_ATTEMPTS}, "
          f"геометрия новая): {reason}")


class WorkerRegistration(BaseModel):
    name: str | None = None
    pubkey_hash: str | None = None
    public_key: str | None = None
    nonce: str | None = None
    signature: str | None = None


# ---------- сессия воркера: право говорить за worker_id ----------
_REG_IP_LOCK = threading.Lock()
_REG_IP_HITS: dict[str, list[float]] = {}
_REG_IP_MAX_KEYS = 4096


def _reset_reg_rate():
    """Сбросить счётчики регистраций по IP (тесты, диагностика)."""
    with _REG_IP_LOCK:
        _REG_IP_HITS.clear()


def _reg_rate_ok(ip: str) -> bool:
    """
    Скользящее окно: не больше REG_LIMIT_PER_IP запросов регистрации в минуту
    с одного IP. Считаем по IP, а не по ключу: ключи бесплатны, а IP — нет.
    """
    now = time.time()
    key = str(ip or "?")
    with _REG_IP_LOCK:
        if len(_REG_IP_HITS) > _REG_IP_MAX_KEYS:
            for k, v in list(_REG_IP_HITS.items()):
                if not v or now - v[-1] > REG_WINDOW_SEC:
                    _REG_IP_HITS.pop(k, None)
            while len(_REG_IP_HITS) > _REG_IP_MAX_KEYS:
                _REG_IP_HITS.pop(next(iter(_REG_IP_HITS)), None)
        hits = [t for t in _REG_IP_HITS.get(key, []) if now - t < REG_WINDOW_SEC]
        if len(hits) >= REG_LIMIT_PER_IP:
            _REG_IP_HITS[key] = hits
            return False
        hits.append(now)
        _REG_IP_HITS[key] = hits
    return True


def _session_add_locked(worker_id: str) -> str:
    """
    Новый session-токен воркера. В памяти держим только sha256: дамп памяти
    мастера не даёт играть за воркера. Старые сессии живут, пока их не
    вытеснят новые — воркер одновременно ходит к нескольким мастерам.
    """
    token = secrets.token_urlsafe(32)
    rec = registered_workers[worker_id]
    digest = hashlib.sha256(token.encode("ascii")).hexdigest()
    sessions = rec.setdefault("sessions", [])
    sessions.append(digest)
    del sessions[:-WORKER_SESSION_MAX]
    return token


def _auth_worker(worker_id: str, session: str | None) -> dict:
    """
    Проверяет право говорить за worker_id.

    worker_id публичен (/queue-status, блоки), поэтому без session задача не
    выдаётся и результат не принимается: иначе знающий номер брал бы задачи
    жертвы, держал их heartbeat'ом и останавливал очередь.
    """
    rec = registered_workers.get(worker_id)
    if not rec:
        raise HTTPException(status_code=400,
                            detail="Неизвестный воркер. Сначала пройдите регистрацию.")
    given = (session or "").strip()
    if not given:
        raise HTTPException(
            status_code=403,
            detail="нужен session: он выдаётся при регистрации с подписью "
                   "(GET /register-challenge → POST /register-worker)")
    digest = hashlib.sha256(given.encode("utf-8", "ignore")).hexdigest()
    if not any(hmac.compare_digest(digest, s) for s in rec.get("sessions") or []):
        # Перебирать 256-битный токен бессмысленно, поэтому троттлинг не нужен:
        # проверка — сравнение двух хэшей, а отказ должен быть понятным.
        raise HTTPException(status_code=403, detail="неверный session")
    rec["last_seen"] = time.time()
    return rec


def _drop_worker_locked(worker_id: str, reason: str) -> None:
    """Снимает воркера с учёта; его задачи возвращаются в очередь."""
    rec = registered_workers.pop(worker_id, None)
    if not rec:
        return
    pk = rec.get("pubkey_hash")
    if pk and worker_by_pubkey.get(pk) == worker_id:
        worker_by_pubkey.pop(pk, None)
    _requeue_worker_tasks(worker_id, f"воркер снят с учёта: {reason}")


def _evict_workers_locked(now: float) -> int:
    """
    Освобождает место под новых воркеров: сначала молчащие дольше
    WORKER_FORGET_SEC, затем самые старые бесключевые.
    """
    dropped = 0
    for wid, rec in list(registered_workers.items()):
        if len(registered_workers) < MAX_REGISTERED_WORKERS:
            break
        if now - float(rec.get("last_seen") or 0.0) > WORKER_FORGET_SEC:
            _drop_worker_locked(wid, "нет связи")
            dropped += 1
    if len(registered_workers) >= MAX_REGISTERED_WORKERS:
        for wid, rec in sorted(registered_workers.items(),
                               key=lambda kv: float(kv[1].get("registered_at") or 0.0)):
            if len(registered_workers) < MAX_REGISTERED_WORKERS:
                break
            if not rec.get("pubkey_hash"):
                _drop_worker_locked(wid, "нет ключа, мастер перегружен")
                dropped += 1
    if len(registered_workers) >= MAX_REGISTERED_WORKERS:
        # 200 подписанных, но простаивающих воркеров забивали таблицу навсегда
        # (heartbeat обновлял last_seen). Вытесняем самых давно не работавших
        # без активных задач — они перерегистрируются при следующем heartbeat
        # (аудит-12, M-01).
        busy = {info.get("worker_id") for info in active_tasks.values()}
        for wid, rec in sorted(registered_workers.items(),
                               key=lambda kv: float(kv[1].get("last_seen") or 0.0)):
            if len(registered_workers) < MAX_REGISTERED_WORKERS:
                break
            if wid in busy:
                continue
            _drop_worker_locked(wid, "простаивает, мастер перегружен")
            dropped += 1
    return dropped


def _register_worker(name: str | None, pubkey_hash: str | None,
                     public_key: str | None, verified: bool = False,
                     requeue: bool = True, ip: str | None = None) -> dict:
    """
    Регистрация воркера. Возвращает worker_id и session.

    verified=True — воркер подписал одноразовый nonce. HTTP-слой принимает
    только такие регистрации: без подписи worker_id выдавался бы бесплатно,
    а с ним — право на DFT-прогоны за счёт мастера.
    """
    global next_worker_id
    with task_queue_lock:
        now = time.time()
        if verified and pubkey_hash and pubkey_hash in worker_by_pubkey:
            worker_id = worker_by_pubkey[pubkey_hash]
            rec = registered_workers[worker_id]
            rec.update({"last_seen": now,
                        "name": name or rec.get("name"),
                        "public_key": public_key or rec.get("public_key")})
            if ip:
                rec["ip"] = str(ip)
            session = _session_add_locked(worker_id)
            print(f"[Master] Воркер {worker_id} переподключился (pubkey {pubkey_hash[:12]}…)")
            # Воркер перезапустился: задачу, которую он держал, он уже не посчитает
            moved = (_requeue_worker_tasks(worker_id, "воркер перезапустился")
                     if requeue else [])
            return {"status": "ok", "worker_id": worker_id, "known": True,
                    "requeued": moved, "session": session}

        if len(registered_workers) >= MAX_REGISTERED_WORKERS:
            _evict_workers_locked(now)
            if len(registered_workers) >= MAX_REGISTERED_WORKERS:
                print(f"[Master] ✗ отказ в регистрации: {len(registered_workers)} "
                      f"воркеров, лимит {MAX_REGISTERED_WORKERS}")
                raise HTTPException(
                    status_code=503,
                    detail="мастер перегружен воркерами: повторите позже")

        worker_id = f"worker_{next_worker_id}"
        next_worker_id += 1
        registered_workers[worker_id] = {
            "name": name,
            "pubkey_hash": pubkey_hash,
            "public_key": public_key,
            "registered_at": now,
            "last_seen": now,
            "sessions": [],
            # IP нужен квоте приёмок: пересоздание ключа (новый worker_id)
            # не должно обходить лимит с одной машины.
            "ip": str(ip or ""),
        }
        if verified and pubkey_hash:
            worker_by_pubkey[pubkey_hash] = worker_id
        session = _session_add_locked(worker_id)

        print(f"[Master] Зарегистрирован воркер {worker_id}"
              + (f" (name={name}, pubkey={pubkey_hash[:12]}…)" if pubkey_hash else " (без ключа)"))
        return {"status": "ok", "worker_id": worker_id, "known": False,
                "session": session}


@app.get("/register-challenge")
@app.post("/register-challenge")
def register_challenge():
    """Одноразовый nonce для регистрации.

    Два метода: незашифрованный клиент (loopback) спрашивает GET-ом, а
    зашифрованный шлёт конверт POST-ом — внутри конверта метод тоже POST, и
    раньше маршрут отвечал 405, то есть регистрация с шифрованием не
    проходила вообще.
    """
    return {"nonce": _issue_registration_nonce(), "ttl": REG_NONCE_TTL,
            "sign_prefix": REG_SIGN_PREFIX.decode("ascii")}


@app.post("/register-worker")
def register_worker(reg: WorkerRegistration, request: Request = None):
    """
    Регистрация только с доказательством ключа: nonce с /register-challenge,
    подписанный приватным ключом адреса pubkey_hash.

    Без подписи регистрация бесплатна: скрипт набивает тысячи воркеров
    (память мастера), занимает задачи и не считает их. Поэтому 403.
    """
    if not (reg.nonce and reg.signature and reg.public_key and reg.pubkey_hash):
        raise HTTPException(
            status_code=403,
            detail="регистрация требует подписи nonce: GET /register-challenge → "
                   "подписать «cp2k-mace-register:»+nonce → POST сюда")
    reason = _verify_registration(reg.nonce, reg.public_key,
                                  reg.pubkey_hash, reg.signature)
    if reason:
        raise HTTPException(status_code=403,
                            detail=f"регистрация не подтверждена: {reason}")
    return _register_worker(reg.name, reg.pubkey_hash, reg.public_key,
                            verified=True,
                            ip=_client_ip(request) if request is not None else None)


@app.get("/register-worker")
def register_worker_get():
    """Старый путь протокола v1 (worker_id без ключа) закрыт."""
    raise HTTPException(
        status_code=410,
        detail="GET /register-worker больше не выдаёт worker_id: используйте "
               "POST с подписью nonce (GET /register-challenge)")


def _expire_tasks(now: float | None = None) -> list[str]:
    """
    Возвращает в очередь задачи, за которые больше некому отвечать:

      * воркер молчит дольше WORKER_LEASE_SEC (нет heartbeat) — обычный путь;
        задача возвращается через ~3 минуты, а не через сутки;
      * задача висит дольше _task_timeout() — резервный предохранитель.

    Заодно забывает мёртвых воркеров, чтобы не копились worker_1…worker_N.
    """
    expired: list[str] = []
    now = now if now is not None else time.time()
    limit = _task_timeout()
    with task_queue_lock:
        for sid, info in list(active_tasks.items()):
            silent = now - _worker_last_seen(info)
            hard = now - info["time_sent"] > limit
            if not hard and silent <= WORKER_LEASE_SEC:
                continue
            active_tasks.pop(sid, None)
            reason = (f"таймаут {limit} с" if hard
                      else f"воркер {info['worker_id']} молчит {int(silent)} с")
            print(f"[Master Watchdog] Задача {sid} (воркер {info['worker_id']}): "
                  f"{reason} — возвращаю в очередь")
            _requeue_or_fail(info["task"], reason, requeue_always=hard)
            expired.append(sid)
    return expired


def _forget_dead_workers(now: float | None = None) -> list[str]:
    """Забывает воркеров, молчащих дольше WORKER_FORGET_SEC (список освобождается)."""
    now = now if now is not None else time.time()
    forgotten: list[str] = []
    with task_queue_lock:
        for wid, rec in list(registered_workers.items()):
            last_seen = float(rec.get("last_seen") or 0.0)
            if now - last_seen <= WORKER_FORGET_SEC:
                continue
            registered_workers.pop(wid, None)
            for pk, mapped in list(worker_by_pubkey.items()):
                if mapped == wid:
                    worker_by_pubkey.pop(pk, None)
            forgotten.append(wid)
            print(f"[Master] Воркер {wid} забыт: нет связи {int(now - last_seen)} с")
    return forgotten


def _watchdog_loop(interval: int = 30):
    """Фоновый watchdog: снимает задачи с пропавших воркеров каждые 30 с."""
    while True:
        time.sleep(interval)
        try:
            _expire_tasks()
            _forget_dead_workers()
        except Exception as e:  # noqa: BLE001
            print(f"[Master Watchdog] ошибка: {e}")


@app.get("/get-task")
def get_task(worker_id: str, session: str | None = None):
    global pending_tasks, active_tasks, PAUSED
    with task_queue_lock:
        # Знать worker_id недостаточно: номер публичен, сессия — нет
        _auth_worker(worker_id, session)

        if PAUSED:
            return {"status": "paused", "message": "Мастер на паузе: задачи не выдаются"}
        if BUSY.is_set():
            return {"status": "busy", "retry_after_sec": 5,
                    "message": "Мастер собирает цепочку — задачи не выдаются"}

        # Проверка зависших задач (Watchdog): пропавшие воркеры и жёсткий таймаут
        now = time.time()
        _expire_tasks(now)
        limit = _task_timeout()

        # Одна задача на воркера: пока не сдал/не истёк таймаут — новую не даём
        for sid, info in active_tasks.items():
            if info["worker_id"] == worker_id:
                age = round(time.time() - info["time_sent"], 1)
                return {
                    "status": "busy",
                    "struct_id": sid,
                    "age_sec": age,
                    "retry_after_sec": max(0, int(limit - age)),
                }

        if not pending_tasks and schedule_enabled(CONFIG):
            # Этап ещё не закончен (были отказы/таймауты) — добираем задания того же размера
            stage = stage_for_height(chain_mod.next_seq(CONFIG["output_dir"]) - 1, CONFIG)
            if stage["done"] < stage["blocks"]:
                start = int(CONFIG.get("_task_counter", 0))
                # Избыток задач — буфер против отвалов воркеров, но не весь этап:
                # на этапе n=55 это 3968 заданий, которые всё равно снимутся
                # при смене размера.
                buffer = max(TASK_REFILL_MIN, 2 * len(registered_workers))
                pending_tasks.extend(
                    schedule_tasks_for_stage(stage, CONFIG, start, count=buffer))
                CONFIG["_task_counter"] = start + buffer

        if not pending_tasks:
            return {"status": "empty", "message": "Нет доступных задач"}

        _rate_limit("task", worker_id)
        task = pending_tasks.pop(0)
        struct_id = task["struct_id"]

        # Геометрию делает МАСТЕР: воркеру уезжают готовые координаты и сорт
        # атомов. Так близость к шаблону/seed проверяема (см. verify_state_payload),
        # а не держится на доверии к воркеру.
        # Размерность блока задаёт высота (v6): 3D, 2D, 3D, 2D…
        # Раньше она зависела от локального счётчика заданий, и два мастера
        # выдавали разные dim на одной высоте — проверить это было нельзя.
        task["dim"] = consensus.dim_for_height(
            chain_mod.next_seq(CONFIG["output_dir"]) - 1,
            CONFIG.get("atom_diameter"),
            int(CONFIG.get("formula_size") or 1))
        try:
            issued = _issue_geometry(task)
        except Exception as e:  # noqa: BLE001
            pending_tasks.insert(0, task)
            print(f"[Master] ✗ не удалось построить геометрию для {struct_id}: {e}")
            raise HTTPException(status_code=503,
                                detail=f"геометрия задания не построена: {e}")

        task_payload = {
            "struct_id": struct_id,
            "n_atoms": task["n_atoms"],
            "dim": task["dim"],
            "attempts": task.get("attempts", 0),
            # seed, которым мастер построил геометрию (для воспроизводимости)
            "seed": issued["seed"],
            "nonce": issued["nonce"],
            "prev_id": issued["prev_id"],
            "geometry": issued["coords"],
            "species": issued["species"],
            "cfg": task_cfg_payload(CONFIG),
        }

        active_tasks[struct_id] = {
            "task": task,
            "time_sent": now,
            "worker_id": worker_id,
            # эталон для сверки: если вернут другое — это не наше задание
            "geometry": issued["coords"],
            "species": issued["species"],
            "seed": issued["seed"],
            "nonce": issued["nonce"],
            "prev_id": issued["prev_id"],
        }

        print(f"Воркер [{worker_id}] получил задание {struct_id}: "
              f"n={task['n_atoms']}, dim={task['dim']}, seed={issued['seed']}, "
              f"элемент {CONFIG['element']} ({CONFIG['potential']})"
              + f" | В очереди: {len(pending_tasks)} | У воркеров: {len(active_tasks)}")
        return {"status": "ok", "task": task_payload}

@app.get("/heartbeat")
def heartbeat(worker_id: str, session: str | None = None):
    """Признак жизни воркера (раз в 30 с, в том числе во время расчёта CP2K).

    Без heartbeat мастер считает воркера пропавшим через WORKER_LEASE_SEC и
    возвращает его задачу в очередь. Сессия обязательна: чужой heartbeat
    продлевал бы удержание чужой задачи.
    """
    with task_queue_lock:
        if worker_id not in registered_workers:
            return {"status": "unknown", "message": "воркер не зарегистрирован"}
        try:
            _auth_worker(worker_id, session)
        except HTTPException as e:  # noqa: PERF203
            return {"status": "unauthorized", "message": str(e.detail)}
        return {
            "status": "ok",
            "lease_sec": WORKER_LEASE_SEC,
            "active": [sid for sid, info in active_tasks.items()
                       if info["worker_id"] == worker_id],
        }


# Rate limit: одну задачу воркеру и один результат от воркера — не чаще
# раза в 5 секунд. Защищает от флуда без потери смысла (задача считается
# минутами, поэтому честный воркер этот лимит не замечает).
RATE_LIMIT_SEC = 5
_RATE_LOCK = threading.Lock()
_RATE: dict[tuple[str, str], float] = {}


def _rate_limit(kind: str, key: str, min_interval: float | None = None):
    min_interval = RATE_LIMIT_SEC if min_interval is None else float(min_interval)
    if min_interval <= 0:
        return
    now = time.time()
    with _RATE_LOCK:
        prev = _RATE.get((kind, key), 0.0)
        wait = min_interval - (now - prev)
        if wait > 0:
            raise HTTPException(
                status_code=429,
                detail=f"{kind}: не чаще раза в {min_interval:g} с",
                headers={"Retry-After": str(int(wait) + 1)})
        _RATE[(kind, key)] = now
        if len(_RATE) > 10_000:
            # Воркеры забываются, а (kind, key) остаются: чистим старое,
            # потом вытесняем самые давние (аудит-11, F-10).
            for k, when in list(_RATE.items()):
                if now - when > 600:
                    _RATE.pop(k, None)
            while len(_RATE) > 10_000:
                _RATE.pop(next(iter(_RATE)))


def reset_rate_limits():
    """Сбросить лимиты (тесты и ручная диагностика)."""
    with _RATE_LOCK:
        _RATE.clear()


STRUCT_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")

# ---------- proof-of-key при регистрации воркера ----------
# Без него чужой адрес можно «занять»: мастер вернёт тот же worker_id и снимет
# задачу жертвы (DoS), а также позволит валить её задачи. Nonce одноразовый.
REG_NONCE_TTL = 120
REG_NONCE_MAX = 5000
_REG_NONCES: dict[str, float] = {}
_REG_LOCK = threading.Lock()
REG_SIGN_PREFIX = b"cp2k-mace-register:"


def _issue_registration_nonce() -> str:
    nonce = os.urandom(32).hex()
    now = time.time()
    with _REG_LOCK:
        # Порядок вставки = порядок времени: сначала снимаем истёкшие, затем
        # вытесняем старейшие. Раньше при заполненном словаре новая запись
        # добавлялась всё равно — лимит не соблюдался, а обход был O(n) на
        # каждый вызов (аудит-10, M5).
        while _REG_NONCES:
            key = next(iter(_REG_NONCES))
            if now - _REG_NONCES[key] > REG_NONCE_TTL:
                del _REG_NONCES[key]
            else:
                break
        while len(_REG_NONCES) >= REG_NONCE_MAX:
            del _REG_NONCES[next(iter(_REG_NONCES))]
        _REG_NONCES[nonce] = now
    return nonce


def _verify_registration(nonce, public_key, pubkey_hash, signature) -> str | None:
    """None — доказано; иначе причина отказа."""
    if not nonce or not public_key or not signature:
        return "нет nonce/подписи"
    now = time.time()
    with _REG_LOCK:
        issued = _REG_NONCES.pop(str(nonce), None)   # одноразовый
    if issued is None:
        return "nonce неизвестен или уже использован"
    if now - issued > REG_NONCE_TTL:
        return "nonce истёк"
    try:
        pub = bytes.fromhex(public_key)
        sig = bytes.fromhex(signature)
        nonce_bytes = bytes.fromhex(str(nonce))
    except ValueError:
        return "ключ/подпись/nonce не hex"
    if len(pub) != 32 or len(sig) != 64 or len(nonce_bytes) != 32:
        return "неверная длина ключа/подписи/nonce"
    if crypto.address_from_public(pub) != str(pubkey_hash):
        return "ключ не соответствует адресу"
    if not crypto.verify(pub, REG_SIGN_PREFIX + nonce_bytes, sig):
        return "неверная подпись nonce"
    return None


# ---------- ready-приёмка: квота, дедуп, привязка к голове ----------
_READY_LOCK = threading.Lock()
_READY_HITS: dict[str, list[float]] = {}
_READY_HITS_IP: dict[str, list[float]] = {}
_READY_HITS_ALL: list[float] = []
# Попытки ключей без истории — отдельные окна (Sybil-бюджет, M-01).
_NEW_KEY_HITS_ALL: list[float] = []
_NEW_KEY_HITS_IP: dict[str, list[float]] = {}
_READY_SEEN: dict[str, float] = {}
_READY_SEEN_MAX = 20000
QUOTA_WINDOW_SEC = 3600
QUOTA_MAX_KEYS = 4096


def _reset_ready_quota():
    """Сбросить квоты и дедуп ready-приёмок (тесты, диагностика)."""
    with _READY_LOCK:
        _READY_HITS.clear()
        _READY_HITS_IP.clear()
        _READY_HITS_ALL[:] = []
        _NEW_KEY_HITS_ALL[:] = []
        _NEW_KEY_HITS_IP.clear()
        _READY_SEEN.clear()


def _quota_window(hits: list[float], now: float) -> list[float]:
    return [t for t in hits if now - t < QUOTA_WINDOW_SEC]


# Пересчёт блока пира — самая дорогая проверка узла: пир самоподписан (ключи
# бесплатны), ему достаточно анонсировать высоту+1 и отдать блок, который
# упадёт уже на пересчёте. Пока идёт пересчёт, BUSY не даёт воркерам ни брать
# задачи, ни сдавать результаты (аудит-19, F-02). Поэтому: бюджет на узел
# целиком (как READY_QUOTA_TOTAL_PER_HOUR) и свой потолок времени — проверка
# состояния это RESTART_VERIFY_SCF шагов OT, а не полный SCF.
# Бюджет пересчёта блока пира: на узел и отдельно на пир. Настраивается,
# потому что 10/час на узел — это и защита, и запрет на догон: новый мастер
# с такой квотой не войдёт в сеть (аудит-19, H-06).
PEER_VERIFY_PER_HOUR = int(os.environ.get("MASTER_PEER_VERIFY_PER_HOUR") or 60)
PEER_VERIFY_PER_PEER = int(os.environ.get("MASTER_PEER_VERIFY_PER_PEER") or 6)
PEER_VERIFY_TIMEOUT = 600          # сек на один пересчёт блока пира
_PEER_VERIFY_LOCK = threading.Lock()
_PEER_VERIFY_HITS: list[float] = []
_PEER_VERIFY_BY_PEER: dict[str, list[float]] = {}


def _peer_verify_budget_ok(peer: str = "") -> bool:
    """Есть ли ещё бюджет на пересчёт блока пира.

    Учитывается и общий бюджет узла, и бюджет конкретного пира: один пир не
    должен выжигать узел, а узел — отказывать всем из-за одного адреса.
    Попытка списывается при выдаче: стоимость платится даже если пересчёт не
    сойдётся, иначе отказ дешевле успеха и лимит обходится.
    """
    now = time.time()
    key = str(peer or "")
    with _PEER_VERIFY_LOCK:
        hits = [t for t in _PEER_VERIFY_HITS if now - t < 3600]
        per_peer = [t for t in _PEER_VERIFY_BY_PEER.get(key, []) if now - t < 3600]
        over_node = len(hits) >= PEER_VERIFY_PER_HOUR
        over_peer = bool(key) and len(per_peer) >= PEER_VERIFY_PER_PEER
        if over_node or over_peer:
            _PEER_VERIFY_HITS[:] = hits
            _PEER_VERIFY_BY_PEER[key] = per_peer
            return False
        hits.append(now)
        per_peer.append(now)
        _PEER_VERIFY_HITS[:] = hits
        _PEER_VERIFY_BY_PEER[key] = per_peer
        if len(_PEER_VERIFY_BY_PEER) > 1024:
            for k, v in list(_PEER_VERIFY_BY_PEER.items()):
                if not v or now - max(v) >= 3600:
                    _PEER_VERIFY_BY_PEER.pop(k, None)
        return True


def _reset_peer_verify_budget() -> None:
    """Сброс бюджета (тесты, диагностика)."""
    with _PEER_VERIFY_LOCK:
        _PEER_VERIFY_HITS.clear()
        _PEER_VERIFY_BY_PEER.clear()


# ---------- история ключей: Sybil-бюджет (аудит-20, M-01) ----------
# Принятая работа — единственная валюта, которой Sybil не запасается бесплатно.
# Файл узла: RESULTS_ROOT/workers_history.json, ключ — pubkey_hash (стабилен
# после рестарта и перерегистрации), иначе worker_id.
_WORKER_HISTORY_LOCK = threading.Lock()
_WORKER_HISTORY: dict[str, dict] = {}
_WORKER_HISTORY_STAMP: tuple = ()
_WORKER_HISTORY_MAX = 5000          # потолок памяти и файла


def _worker_history_path() -> str:
    return os.path.join(RESULTS_ROOT, "workers_history.json")


def _worker_history_key(worker_id: str) -> str:
    """Стабильный ключ истории: хэш публичного ключа, иначе worker_id."""
    rec = registered_workers.get(str(worker_id)) or {}
    return str(rec.get("pubkey_hash") or worker_id or "")


def _history_stamp() -> tuple:
    path = _worker_history_path()
    try:
        st = os.stat(path)
        return (path, st.st_mtime_ns, st.st_size)
    except OSError:
        return (path, None, None)


def _load_worker_history() -> dict[str, dict]:
    """История работ с кэшем по (путь, mtime, размер). Вызывать под локом."""
    global _WORKER_HISTORY, _WORKER_HISTORY_STAMP
    stamp = _history_stamp()
    if stamp == _WORKER_HISTORY_STAMP:
        return _WORKER_HISTORY
    data: dict[str, dict] = {}
    if stamp[1] is not None:
        try:
            with open(stamp[0], "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                for k, v in raw.items():
                    if isinstance(v, dict) and type(v.get("accepted")) is int:
                        data[str(k)] = {"accepted": int(v["accepted"]),
                                        "last": v.get("last")}
        except Exception:  # noqa: BLE001
            data = {}
    _WORKER_HISTORY = data
    _WORKER_HISTORY_STAMP = stamp
    return data


def _save_worker_history(data: dict[str, dict]) -> None:
    """Атомарная запись; ошибка диска не должна ломать приёмку."""
    path = _worker_history_path()
    tmp = path + ".tmp"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, sort_keys=True)
        os.replace(tmp, path)
    except OSError as e:
        print(f"[Master] ! история воркеров не сохраняется: {e}")
        return
    global _WORKER_HISTORY_STAMP
    _WORKER_HISTORY_STAMP = _history_stamp()


def _worker_has_history(worker_id: str) -> bool:
    key = _worker_history_key(worker_id)
    if not key:
        return False
    with _WORKER_HISTORY_LOCK:
        rec = _load_worker_history().get(key) or {}
    return int(rec.get("accepted") or 0) >= WORKER_HISTORY_MIN


def _note_worker_accepted(worker_id: str) -> None:
    """+1 принятая работа: ключ переходит на полную квоту."""
    key = _worker_history_key(worker_id)
    if not key:
        return
    with _WORKER_HISTORY_LOCK:
        data = _load_worker_history()
        rec = dict(data.get(key) or {"accepted": 0, "last": None})
        rec["accepted"] = int(rec.get("accepted") or 0) + 1
        rec["last"] = time.time()
        data[key] = rec
        if len(data) > _WORKER_HISTORY_MAX:
            for k, _v in sorted(data.items(),
                               key=lambda kv: kv[1].get("last") or 0)[
                    :len(data) - _WORKER_HISTORY_MAX]:
                if k != key:
                    data.pop(k, None)
        _save_worker_history(data)


def _verify_quota_ok(worker_id: str, kind: str = "normal") -> bool:
    """Квота приёмок: воркер (по типу пути), IP и узел целиком.

    Каждая приёмка — прогон CP2K, поэтому бюджет узла и IP общий для обоих
    путей (ready и обычного): иначе обычный путь обходил бы любые лимиты.
    Пер-воркерное окно своё: ready (чужие кадры) и normal (свои задания)
    имеют разную цену для мастера.

    Ключ без истории (ни одного принятого блока) получает маленькое окно и
    маленький общий пул — Sybil-бюджет (аудит-20, M-01). Остаток часового
    бюджета зарезервирован за ключами с историей: сколько бы бесплатных
    ключей ни наплодили, выжечь можно не больше NEW_KEY_*.
    """
    trusted = _worker_has_history(worker_id)
    per_hour = READY_QUOTA_PER_HOUR if kind == "ready" else VERIFY_QUOTA_PER_HOUR
    if not trusted:
        per_hour = min(per_hour, NEW_KEY_READY_PER_HOUR if kind == "ready"
                       else NEW_KEY_VERIFY_PER_HOUR)
    key = f"{kind}:{worker_id}"
    now = time.time()
    wid = str(worker_id)
    ip = str((registered_workers.get(wid) or {}).get("ip") or "")
    with _READY_LOCK:
        hits = _quota_window(_READY_HITS.get(key, []), now)
        total = _quota_window(_READY_HITS_ALL, now)
        ip_hits = _quota_window(_READY_HITS_IP.get(ip, []), now) if ip else []
        new_total = _quota_window(_NEW_KEY_HITS_ALL, now)
        new_ip = _quota_window(_NEW_KEY_HITS_IP.get(ip, []), now) if ip else []
        over = (len(hits) >= per_hour
                or len(total) >= READY_QUOTA_TOTAL_PER_HOUR
                or (bool(ip) and len(ip_hits) >= READY_QUOTA_PER_IP_PER_HOUR))
        if not trusted:
            over = over or (len(new_total) >= NEW_KEY_TOTAL_PER_HOUR
                            or (bool(ip) and len(new_ip) >= NEW_KEY_IP_PER_HOUR))
        if over:
            # чистим окна, но НЕ записываем попытку
            _remember_quota(key, hits, ip, ip_hits, total, new_total, new_ip)
            return False
        hits.append(now)
        total.append(now)
        if ip:
            ip_hits.append(now)
        if not trusted:
            new_total.append(now)
            if ip:
                new_ip.append(now)
        _remember_quota(key, hits, ip, ip_hits, total, new_total, new_ip)
    return True


def _remember_quota(key: str, hits: list[float], ip: str,
                    ip_hits: list[float], total: list[float],
                    new_total: list[float] | None = None,
                    new_ip: list[float] | None = None) -> None:
    """Сохраняет окна квот, не давая словарям расти по числу воркеров/IP.

    Раньше запись создавалась на каждого воркера навсегда (аудит-7, L4):
    пустые окна теперь удаляются, а при переполнении вытесняются давние.
    """
    if hits:
        _READY_HITS[key] = hits
    else:
        _READY_HITS.pop(key, None)
    _READY_HITS_ALL[:] = total
    if ip:
        if ip_hits:
            _READY_HITS_IP[ip] = ip_hits
        else:
            _READY_HITS_IP.pop(ip, None)
    if new_total is not None:
        _NEW_KEY_HITS_ALL[:] = new_total
    if ip and new_ip is not None:
        if new_ip:
            _NEW_KEY_HITS_IP[ip] = new_ip
        else:
            _NEW_KEY_HITS_IP.pop(ip, None)
    # Просроченные окна убираем всегда: словарь не должен хранить запись на
    # каждого воркера/IP вечно (аудит-7, L4). Стоимость — обход нескольких
    # сотен ключей на одну приёмку (а приёмка стоит прогона CP2K).
    now = time.time()
    for k, v in list(_READY_HITS.items()):
        if not v or now - max(v) >= QUOTA_WINDOW_SEC:
            _READY_HITS.pop(k, None)
    for k, v in list(_READY_HITS_IP.items()):
        if not v or now - max(v) >= QUOTA_WINDOW_SEC:
            _READY_HITS_IP.pop(k, None)
    for k, v in list(_NEW_KEY_HITS_IP.items()):
        if not v or now - max(v) >= QUOTA_WINDOW_SEC:
            _NEW_KEY_HITS_IP.pop(k, None)


def _ready_quota_ok(worker_id: str) -> bool:
    """Совместимость: ready-путь."""
    return _verify_quota_ok(worker_id, "ready")


def _ready_quota_reason() -> str:
    return (f"квота приёмок исчерпана: {VERIFY_QUOTA_PER_HOUR}/час на воркера "
            f"(свои задания), {READY_QUOTA_PER_HOUR}/час (чужие кадры), "
            f"{READY_QUOTA_TOTAL_PER_HOUR}/час на узел, "
            f"{READY_QUOTA_PER_IP_PER_HOUR}/час на IP; новым ключам — "
            f"до {NEW_KEY_READY_PER_HOUR}/час и {NEW_KEY_TOTAL_PER_HOUR}/час на узел")


def _ready_key(prev_id: str, nonce: int) -> str:
    return f"{prev_id}:{int(nonce)}"


def _ready_key_from(payload: dict) -> tuple[str | None, str | None]:
    """Ключ (prev_id, nonce) из ready-результата БЕЗ генерации геометрии.

    Дедуп обязан стоять до _issue_geometry: иначе три одинаковых запроса
    дают три полных генерации (n=250 — 8 с, n=2000 — до минуты) с бесплатного
    ключа (аудит-19, H-05).
    """
    prev_id = str(payload.get("prev_id") or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", prev_id):
        return None, "нет prev_id (64 hex) в ready-результате"
    try:
        nonce = int(payload.get("nonce"))
    except (TypeError, ValueError):
        return None, "нет nonce в ready-результате"
    if not 0 <= nonce < (1 << 64):
        return None, "nonce вне диапазона uint64"
    return _ready_key(prev_id, nonce), None


def _ready_seen(key: str) -> bool:
    now = time.time()
    with _READY_LOCK:
        if len(_READY_SEEN) > _READY_SEEN_MAX:
            for k, t in list(_READY_SEEN.items()):
                if now - t > 7200:
                    _READY_SEEN.pop(k, None)
        return key in _READY_SEEN


def _ready_mark(key: str) -> None:
    with _READY_LOCK:
        _READY_SEEN[key] = time.time()


# Отклонённые кадры помним отдельно: дедуп «уже принято» не должен врать, а
# повторная присылка того же (prev_id, nonce) не должна заново генерировать
# геометрию (n=250 — 8 с, n=2000 — до минуты с бесплатного ключа; аудит-19,
# H-05). Кэш ограничен и чистится по возрасту, как _READY_SEEN.
_READY_REJECTED: dict[str, tuple[float, str]] = {}
_READY_REJECTED_MAX = 2000


def _ready_rejection(key: str) -> str | None:
    now = time.time()
    with _READY_LOCK:
        if len(_READY_REJECTED) > _READY_REJECTED_MAX:
            for k, (ts, _why) in list(_READY_REJECTED.items()):
                if now - ts > 7200:
                    _READY_REJECTED.pop(k, None)
        item = _READY_REJECTED.get(key)
        return item[1] if item else None


def _ready_reject(key: str, reason: str) -> None:
    with _READY_LOCK:
        _READY_REJECTED[key] = (time.time(), str(reason)[:300])


def _ready_unmark(key: str) -> None:
    """Неудачная приёмка не должна выглядеть принятой при повторе."""
    with _READY_LOCK:
        _READY_SEEN.pop(key, None)


def _ready_binding(payload: dict, sid: str):
    """
    Привязка ready-результата к голове цепочки.

    Работа в этой сети — пара (prev_id, nonce): она однозначно задаёт
    геометрию через seed(prev_id, nonce). Поэтому готовый кадр проверяем
    теми же правилами, что и свой блок: prev_id == голова мастера,
    n_atoms по расписанию, geometry == Generate(seed(prev_id, nonce)).

    Возвращает (issued, task_data, причина). issued — эталон для
    verify_state_payload: дальше проверка идёт тем же кодом, что у обычного пути.
    """
    prev_id = str(payload.get("prev_id") or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", prev_id):
        return None, None, "нет prev_id (64 hex) в ready-результате"
    try:
        nonce = int(payload.get("nonce"))
    except (TypeError, ValueError):
        return None, None, "нет nonce в ready-результате"
    if not 0 <= nonce < (1 << 64):
        return None, None, "nonce вне диапазона uint64"
    try:
        n_atoms = int(payload.get("n_atoms") or 0)
    except (TypeError, ValueError):
        return None, None, "n_atoms не число"
    if not 1 <= n_atoms <= MAX_TASK_ATOMS:
        return None, None, f"n_atoms {n_atoms} вне диапазона 1..{MAX_TASK_ATOMS}"
    # Размерность — из высоты (консенсус v6), а не из тела запроса: воркер
    # присылает геометрию, а какую именно ждёт сеть, решает высота.
    dim = consensus.dim_for_height(
        chain_mod.next_seq(CONFIG["output_dir"]) - 1,
        CONFIG.get("atom_diameter"),
        int(CONFIG.get("formula_size") or 1))
    geometry = payload.get("geometry")
    if not geometry:
        return None, None, "в ready-результате нет geometry"
    if len(geometry) != n_atoms:
        return None, None, "geometry не соответствует n_atoms"
    stale = _stale_reason(n_atoms)
    if stale:
        return None, None, stale

    tip = chain_mod.previous_hash(CONFIG["output_dir"],
                                  chain_mod.next_seq(CONFIG["output_dir"]))
    if prev_id != tip:
        return None, None, ("prev_id не совпадает с головой мастера: работа для "
                            "старой головы — ищите мастера с этой головой")

    try:
        issued = _issue_geometry({"n_atoms": n_atoms, "dim": dim, "nonce": nonce})
    except Exception as e:  # noqa: BLE001
        return None, None, f"геометрия для (prev_id, nonce) не строится: {e}"

    try:
        coords = np.asarray(geometry, dtype=np.float64)
    except (TypeError, ValueError):
        return None, None, "geometry не приводится к числам"
    same, why = _same_geometry(coords, payload.get("species"), issued)
    if not same:
        return None, None, f"готовый кадр не из seed(prev_id, nonce): {why}"

    task_data = {"struct_id": sid, "task_index": -1, "n_atoms": n_atoms,
                 "dim": dim, "attempts": 0, "_nonce": nonce}
    return issued, task_data, None


@app.post("/submit-state")
async def submit_state(request: Request, worker_id: str | None = None,
                       session: str | None = None, struct_id: str = "",
                       ticket: str | None = None):
    """
    Приём файла состояния потоком (application/octet-stream).

    Раньше wfn ехал в base64 внутри JSON: состояние на 0.6 ГБ превращалось в
    0.8 ГБ текста, который целиком разбирался в память и воркером, и мастером.
    Здесь тело пишется на диск кусками, хэшируется на лету и ограничено
    бюджетом состояния для текущего размера кластера.

    Ответ: {"status": "ok", "sha256": ..., "size": ...}. Дальше воркер шлёт
    state_sha256 в /submit-result.
    """
    # Основной путь: одноразовый тикет, выданный по зашифрованному каналу
    # (POST /state-ticket проверяет session и выдаёт тикет на 120 с).
    # Тикет одноразовый и уже доказывает право говорить за worker_id,
    # поэтому session здесь не требуется — воркер его и не шлёт.
    if ticket:
        resolved = _consume_state_ticket(ticket)
        if not resolved:
            raise HTTPException(status_code=403, detail="тикет неверен или истёк")
        worker_id = resolved
        rec = registered_workers.get(worker_id)
        if not rec:
            raise HTTPException(status_code=400, detail="неизвестный воркер")
        rec["last_seen"] = time.time()
    else:
        # Без тикета — только с этой машины (панель, старый клиент). Иначе
        # перехваченная по LAN сессия давала бы загрузку состояния.
        if not _is_loopback_client(request):
            raise HTTPException(
                status_code=403,
                detail="загрузка состояния без тикета разрешена только с loopback; "
                       "воркер должен брать тикет в POST /state-ticket")
        _auth_worker(worker_id, session)
    if not isinstance(struct_id, str) or not STRUCT_ID_RE.match(struct_id):
        raise HTTPException(status_code=400, detail="недопустимый struct_id")

    _rate_limit("state", str(worker_id), STATE_RATE_SEC)
    # n — ТА ЖЕ функция, что выдаёт задание: при составной системе
    # (formula_size = 5 у Al2O3) consensus без formula_size даёт n в 5 раз
    # меньше, и лимит загрузки (~n²) — в 25 раз меньше нужного (аудит-19, F-03).
    n = int(stage_for_height(
        chain_mod.next_seq(CONFIG["output_dir"]) - 1, CONFIG)["n_atoms"])
    client_ip = _client_ip(request)
    # Остаток квоты ограничивает поток ДО записи: иначе chunked-загрузка без
    # Content-Length писала на диск до 15 ГиБ и отказывала уже после
    # (аудит-15, M-02). Окна квот считаются от размера состояния текущей
    # системы, а не от фиксированных 2 ГиБ (аудит-20, H-02).
    base_limits = _state_limits(n)
    left = _state_quota_left(str(worker_id), client_ip, n_atoms=n)
    if left <= 0:
        raise HTTPException(status_code=429,
                            detail="квота загрузок состояния исчерпана")
    limit = min(consensus.max_state_bytes(n), left)
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise HTTPException(status_code=413,
                            detail=f"файл состояния больше {limit} байт "
                                   f"(лимит состояния или остаток квоты, n={n})")
    # Резервируем максимум под локом: иначе N параллельных chunked-загрузок
    # получают один и тот же остаток и вместе пишут N × лимит (аудит-16, L-02).
    if not _state_quota_ok(str(worker_id), limit, ip=client_ip, n_atoms=n):
        raise HTTPException(status_code=429,
                            detail="квота загрузок состояния исчерпана")
    reserved = limit

    tmp = os.path.join(_incoming_dir(), f"{os.urandom(8).hex()}.part")
    h = hashlib.sha256()
    total = 0
    try:
        with open(tmp, "wb") as f:
            async for chunk in request.stream():
                total += len(chunk)
                if total > limit:
                    raise HTTPException(
                        status_code=413,
                        detail=f"файл состояния больше {limit} байт (n={n})")
                h.update(chunk)
                f.write(chunk)
        if total == 0:
            raise HTTPException(status_code=400, detail="пустое тело")
        sha = h.hexdigest()
        os.replace(tmp, os.path.join(_incoming_dir(), f"{sha}.wfn"))
    except HTTPException:
        _state_quota_refund(str(worker_id), reserved, client_ip)
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    except Exception as e:  # noqa: BLE001
        _state_quota_refund(str(worker_id), reserved, client_ip)
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise HTTPException(status_code=500, detail=str(e))

    _incoming_sweep()
    # Списано ровно total: возвращаем неиспользованный резерв.
    if int(total) < reserved:
        _state_quota_refund(str(worker_id), reserved - int(total), client_ip)
    removed = _incoming_trim(max_bytes=base_limits[3])
    if removed:
        print(f"[Master] incoming: удалено {removed} старых загрузок (лимит каталога)")
    print(f"[Master] ⇪ состояние от {worker_id}: {struct_id}, {total} байт, "
          f"sha {sha[:12]}…")
    return {"status": "ok", "sha256": sha, "size": total}


class TaskResult(BaseModel):
    worker_id: str
    session: str | None = None   # выдаётся при регистрации с подписью ключа
    struct_id: str
    success: bool
    data: dict = None
    ready: bool = False     # результат готов, задача выдана другим мастером
    # Воркер — клиент без порта: вместе со сдачей он отдаёт известных ему
    # живых мастеров, чтобы сеть узнавала о них без отдельного gossip.
    masters: list[str] | None = None


@app.post("/submit-result")
def submit_result(result: TaskResult):
    """
    Мастер не доверяет результату: снимает задачу с учёта, затем верифицирует
    payload и только после этого пишет файлы.

    Если мастер занят сборкой цепочки — работа НЕ ставится в очередь и НЕ
    принимается: воркер получает busy и уносит результат другому мастеру.

    ready=True — воркер уже посчитал работу по заданию другого мастера и
    принёс готовый результат сюда (после /work/height).
    """
    sid = result.struct_id
    w_id = result.worker_id
    if not isinstance(sid, str) or not STRUCT_ID_RE.match(sid):
        return {"status": "rejected", "reason": "недопустимый struct_id"}
    _auth_worker(w_id, result.session)
    _rate_limit("submit", str(w_id))
    _absorb_worker_masters(result.masters, str(w_id))

    # ---------- готовый результат от воркера (задание было у другого мастера) ----------
    if result.ready:
        if w_id not in registered_workers:
            raise HTTPException(status_code=400,
                                detail="неизвестный воркер — сначала /register-worker")
        if BUSY.is_set():
            return {"status": "busy", "reason": "master is syncing"}

        payload = dict(result.data or {})
        # worker_id — только из проверенной сессии: иначе тело запроса
        # переназначает награду и атрибуцию кадра на другого воркера.
        payload["worker_id"] = str(w_id)
        if sid in completed_tasks:
            return {"status": "accepted", "kept": "already", "energy_ev": None}

        # Кадр обязан быть работой для ГОЛОВЫ этого мастера: пара (prev_id, nonce)
        # задаёт геометрию, и без этой привязки ready — любой кадр за счёт мастера,
        # который ещё и нельзя положить в блок.
        # Дедуп и квота — ДО генерации геометрии (аудит-19, H-05).
        key, key_why = _ready_key_from(payload)
        if key_why:
            return {"status": "rejected", "reason": key_why}
        if _ready_seen(key):
            return {"status": "accepted", "kept": "already", "energy_ev": None}
        prev_reason = _ready_rejection(key)
        if prev_reason:
            return {"status": "rejected", "reason": prev_reason}
        _ready_mark(key)   # дедуп (prev_id, nonce), не квота
        if not _verify_quota_ok(str(w_id), "ready"):
            _ready_unmark(key)
            return {"status": "rejected", "reason": _ready_quota_reason(),
                    "reason_kind": "quota"}

        issued, task_data, why = _ready_binding(payload, sid)
        if why:
            _ready_unmark(key)
            print(f"[Master] ✗ ready-результат {sid} от {w_id}: {why}")
            return {"status": "rejected", "reason": why}

        payload["seed"] = issued["seed"]
        payload.setdefault("species", issued["species"])
        block_info: dict = {}
        verifying_tasks.add(sid)
        try:
            try:
                with _verify_slot():
                    # Квота уже списана выше — до генерации геометрии.
                    verdict = verify_state_payload(CONFIG, task_data, payload,
                                                   issued=issued,
                                                   quota_kind=None)
            except _VerifyBusy as busy:
                verifying_tasks.discard(sid)
                _ready_unmark(key)     # попытка не состоялась — квоту не жжём
                return {"status": "busy", "reason": str(busy)}
            verifying_tasks.discard(sid)
            if not verdict["valid"]:
                # Отказ доказан проверкой — повторять его нечего: запоминаем
                # причину, чтобы повтор не запускал CP2K и генерацию заново.
                _ready_reject(key, verdict["reason"])
                _ready_unmark(key)
                print(f"[Master] ✗ ready-результат {sid} от {w_id} отклонён: "
                      f"{verdict['reason']}")
                return {"status": "rejected", "reason": verdict["reason"]}

            # Блок пишем под тем же lock, что и обычный путь: голова не должна
            # уйти, пока шла проверка (прогон CP2K — минуты), и два потока не
            # должны собрать два блока на одной высоте.
            cu = _catch_up_quick()          # сеть — до блокировки
            with task_queue_lock:
                tip = chain_mod.previous_hash(CONFIG["output_dir"],
                                              chain_mod.next_seq(CONFIG["output_dir"]))
                if tip != issued["prev_id"]:
                    _ready_unmark(key)
                    print(f"[Master] ✗ ready-результат {sid}: голова ушла, "
                          f"блок не собран")
                    return {"status": "stale",
                            "reason": "голова мастера изменилась во время проверки"}
                kept = _persist_verified_state(task_data, payload, verdict,
                                               block_info=block_info, sync=cu)
                has_block = bool(block_info.get("block"))
                if has_block:
                    active_tasks.pop(sid, None)
                    _mark_completed(sid)

            if not has_block:
                # Блока нет — кадр не записан, задачу не помечаем принятой:
                # воркер получит noblock и отнесёт работу другому мастеру
                # (аудит-10, M2).
                _ready_unmark(key)
                print(f"[Master] ✗ ready-результат {sid}: блок не собран — noblock")
                return {"status": "noblock", "kept": kept,
                        "reason": block_info.get("reason") or "блок не собран"}

            print(f"[Master] ✓ ready-результат {sid} от {w_id} принят ({kept}), "
                  f"блок {block_info.get('block')}")
            resp = {"status": "accepted", "kept": kept,
                    "energy_ev": verdict.get("energy_ev"),
                    "scf": (verdict.get("state") or {}).get("scf"),
                    "block": (os.path.basename(block_info["block"])
                              if block_info.get("block") else None),
                    "height": block_info.get("seq"),
                    "coinbase_txid": block_info.get("coinbase_txid"),
                    "reward_paid": bool(block_info.get("reward_paid")),
                    "worker_share": block_info.get("worker_share")}
            if not resp["block"]:
                resp["reason"] = block_info.get("reason") or "блок не собран"
            return resp
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            verifying_tasks.discard(sid)
            if not block_info.get("block"):
                _ready_unmark(key)     # блока нет — пусть воркер повторит
            return {"status": "error", "reason": str(e)}

    # ---------- обычный путь: задача выдана этим мастером ----------
    with task_queue_lock:
        if sid not in active_tasks:
            print(f"[Master] Получен результат для неизвестной или просроченной задачи {sid} от воркера {w_id}")
            return {"status": "not_found"}
        info = active_tasks[sid]
        task_data = info["task"]

        # Мастер занят сборкой цепочки: работу не принимаем, но задачу НЕ снимаем —
        # она останется за воркером и вернётся в очередь по таймауту _task_timeout().
        if BUSY.is_set():
            print(f"[Master] занят синхронизацией: {sid} остаётся за воркером {w_id}, "
                  f"ответ busy; вернётся по таймауту {_task_timeout()} с")
            return {"status": "busy", "reason": "master is syncing"}

        active_tasks.pop(sid)
        verifying_tasks.add(sid)
        if info["worker_id"] != w_id:
            # Задачу выдавали другому воркеру — результат не принимаем
            verifying_tasks.discard(sid)
            _requeue_or_fail(task_data, f"результат от чужого воркера {w_id}")
            print(f"[Master] ✗ {w_id} прислал результат задачи {sid}, "
                  f"выданной воркеру {info['worker_id']} — отклонено")
            return {"status": "rejected", "reason": "worker mismatch"}

    try:
        # --- Голова цепочки изменилась: результат всё равно не примут ---
        # Проверка дешёвая и делается ДО прогона CP2K.
        if info.get("prev_id"):
            tip = chain_mod.previous_hash(CONFIG["output_dir"],
                                          chain_mod.next_seq(CONFIG["output_dir"]))
            if info["prev_id"] != tip:
                with task_queue_lock:
                    verifying_tasks.discard(sid)
                    _requeue_or_fail(task_data, "голова цепочки изменилась")
                return {"status": "rejected", "reason": "stale head"}

        # --- Неуспех расчёта: возвращаем задачу в очередь (или бракуем) ---
        # Воркер сообщает причину (reason_kind). «system» — сбой машины
        # (OOM/SIGKILL, нет CP2K, таймаут): задача не виновата, бюджет попыток
        # не жжётся. Иначе один слабый воркер бракует работу для всей сети.
        if not result.success:
            data = result.data or {}
            reason = (data.get("message") or data.get("error_reason")
                      or "воркер сообщил об ошибке расчета")
            if not isinstance(reason, str):
                reason = "воркер сообщил об ошибке расчета"
            reason = reason[:300]
            kind = data.get("reason_kind")
            kind = (kind if isinstance(kind, str) and kind in SOFT_REASON_KINDS
                    else "task")
            with task_queue_lock:
                verifying_tasks.discard(sid)
                _requeue_or_fail(task_data, f"worker failure ({kind}): {reason}",
                                 count_attempt=kind not in SOFT_REASON_KINDS)
            return {"status": "rejected", "reason": reason, "reason_kind": kind}

        # --- Приёмка: только по файлу состояния (-RESTART.wfn) ---
        payload = dict(result.data or {})
        # См. above: тело запроса не может сменить автора работы.
        payload["worker_id"] = str(w_id)

        # Эталон — та геометрия, которую мастер выдал (info), а не присланная.
        # Сверка дешёвая; только после неё запускаются последние шаги DFT.
        task_data["_nonce"] = info.get("nonce", 0)
        try:
            with _verify_slot():
                verdict = verify_state_payload(CONFIG, task_data, payload,
                                               issued=info,
                                               quota_kind="normal")
        except _VerifyBusy as busy:
            with task_queue_lock:
                verifying_tasks.discard(sid)
                _requeue_or_fail(task_data, "мастер занят проверкой")
            return {"status": "busy", "reason": str(busy)}
        persist = _persist_verified_state

        # Сеть — до блокировки: зависший пир не должен держать очередь.
        cu = _catch_up_quick()

        with task_queue_lock:
            verifying_tasks.discard(sid)
            if verdict["valid"]:
                # Голова могла измениться, пока шла проверка (минуты-часы):
                # блок на старом prev_id уже не собрать — возвращаем задачу.
                tip = chain_mod.previous_hash(CONFIG["output_dir"],
                                              chain_mod.next_seq(CONFIG["output_dir"]))
                if info.get("prev_id") and info["prev_id"] != tip:
                    _requeue_or_fail(task_data, "голова изменилась во время проверки")
                    return {"status": "rejected", "reason": "stale head"}
                block_info: dict = {}
                kept = persist(task_data, payload, verdict,
                               block_info=block_info, sync=cu)
                if not block_info.get("block"):
                    # Кадр в датасете есть, но блока нет — награда не выплачена.
                    # Не выдаём это за «принято»: воркер должен увидеть, что
                    # работа не зачтена (аудит-6, F7).
                    completed_tasks.discard(sid)
                    _requeue_or_fail(task_data,
                                     f"блок не собран: {block_info.get('reason')}")
                    return {"status": "noblock", "kept": kept,
                            "reason": block_info.get("reason") or "блок не собран"}
                _mark_completed(sid)
                print(f"[Master] ✓ Воркер [{w_id}] сдал результат {sid}: проверка пройдена "
                      f"({kept})")
                return {
                    "status": "accepted",
                    "kept": kept,
                    "energy_ev": verdict.get("energy_ev"),
                    "scf": (verdict.get("state") or {}).get("scf"),
                    "block": (os.path.basename(block_info["block"])
                              if block_info.get("block") else None),
                    "height": block_info.get("seq"),
                    "coinbase_txid": block_info.get("coinbase_txid"),
                    "reward_paid": bool(block_info.get("reward_paid")),
                    "worker_share": block_info.get("worker_share"),
                }

            # Проверка не пройдена — результат НЕ пишем
            print(f"[Master] ✗ Воркер [{w_id}] прислал результат для {sid}, не прошедший проверку. "
                  f"В файлы НЕ записано.")
            _requeue_or_fail(task_data, verdict["reason"])
            return {"status": "rejected", "reason": verdict["reason"]}

    except Exception as e:
        traceback.print_exc()
        with task_queue_lock:
            verifying_tasks.discard(sid)
            _requeue_or_fail(task_data, f"master verification error: {e}")
        return {"status": "error", "reason": str(e)}


# =====================================================================
# СЕТЬ МАСТЕРОВ: синхронизация цепочки
# =====================================================================
PEER_TIMEOUT = 10
PEER_TOL_ENERGY_EV = 0.02
MAX_PEERS = 64                 # сколько адресов мастер готов держать в списке пиров
MAX_GOSSIP_ADD = 8             # сколько новых принимаем за один цикл gossip
# Кандидатов тоже ограничиваем: иначе пир отдаёт 1000 URL, и на каждый идёт
# исходящий HTTP-проверка (blind SSRF + минуты занятости) — аудит-12, M-03.
MAX_GOSSIP_CANDIDATES = 8
PEER_GOSSIP_INTERVAL = 120     # как часто обмениваться адресами с пирами
# Живость пиров: пинг раз в минуту, живой — если отвечал последние 3 минуты.
# Мёртвые уходят вниз списка, вверх — те, кто отвечал недавно.
PEER_PING_INTERVAL = int(os.environ.get("MASTER_PEER_PING_INTERVAL") or 60)
PEER_ALIVE_SEC = int(os.environ.get("MASTER_PEER_ALIVE_SEC") or 180)
PEER_DEAD_AFTER = int(os.environ.get("MASTER_PEER_DEAD_AFTER") or 3)
PEER_MIN_ALIVE = int(os.environ.get("MASTER_PEER_MIN_ALIVE") or 3)
# Сколько адресов мастеров принимаем из сдачи воркера и как часто (потолок
# нужен: иначе сдача результата превращается в канал SSRF-проб).
WORKER_GOSSIP_MAX = 8
WORKER_GOSSIP_PER_HOUR = 60
# Наблюдаемые в dft.json должны воспроизводиться пиром: пересчёт идёт от ТОЙ ЖЕ
# плотности тем же CP2K, поэтому допуски на порядок жёстче, чем для энергии.
PEER_TOL_GAP_EV = 0.01
PEER_TOL_MAG_UB = 0.05
PEER_TOL_DIPOLE_DEBYE = 0.01
# Силы попадают в датасет MACE прямо из dft.json блока, поэтому их тоже
# сверяем: пересчёт от того же wfn даёт силы с точностью ~1e-4 эВ/Å,
# допуск 0.02 ловит подкраску и терпит разницу машин.
PEER_TOL_FORCE_EV_ANG = 0.02
# Допуски на наблюдаемые, которые мастер умеет пересчитывать в том же прогоне.
# Раньше сверялись только E/силы/gap/маг/диполь, а остальное (ip/ea, заряды,
# разложение энергии, max_force) писалось в историю без проверки — аудит-14, H-03.
PEER_TOL_PROP = {
    "homo_lumo_gap_ev": (PEER_TOL_GAP_EV, "эВ"),
    "magnetic_moment": (PEER_TOL_MAG_UB, "μB"),
    "ip_koopmans_ev": (PEER_TOL_GAP_EV, "эВ"),
    "ea_koopmans_ev": (PEER_TOL_GAP_EV, "эВ"),
    "homo_ev": (PEER_TOL_GAP_EV, "эВ"),
    "lumo_ev": (PEER_TOL_GAP_EV, "эВ"),
    "s2": (PEER_TOL_MAG_UB, "S²"),
    "max_force_ev_ang": (PEER_TOL_FORCE_EV_ANG, "эВ/Å"),
    "rms_force_ev_ang": (PEER_TOL_FORCE_EV_ANG, "эВ/Å"),
    "dipole_total_debye": (PEER_TOL_DIPOLE_DEBYE, "Д"),
    "dipole_debye": (PEER_TOL_DIPOLE_DEBYE, "Д"),
    "mulliken_total_charge": (0.05, "e"),
    "mulliken_total_spin": (0.05, "μB"),
    "charges_mulliken": (0.05, "e"),
    "spins_mulliken": (0.05, "μB"),
    "energy_components_hartree": (0.001, "Ha"),
    "energy_components_residual_hartree": (0.001, "Ha"),
}


def _compare_numbers(claimed, mine, tol):
    """Рекурсивное сравнение чисел/списков/словарей с допуском."""
    if isinstance(claimed, bool) or isinstance(mine, bool):
        return False, "bool вместо числа"
    if isinstance(claimed, (int, float)) and isinstance(mine, (int, float)):
        if not (math.isfinite(float(claimed)) and math.isfinite(float(mine))):
            return False, "не конечное число"
        return abs(float(claimed) - float(mine)) <= tol, f"{claimed} vs {mine}"
    if isinstance(claimed, list) and isinstance(mine, list):
        if len(claimed) != len(mine):
            return False, f"длины {len(claimed)} != {len(mine)}"
        for i, (a, b) in enumerate(zip(claimed, mine)):
            ok, why = _compare_numbers(a, b, tol)
            if not ok:
                return False, f"[{i}]: {why}"
        return True, ""
    if isinstance(claimed, dict) and isinstance(mine, dict):
        if set(claimed) != set(mine):
            return False, f"ключи {sorted(set(claimed) ^ set(mine))}"
        for key in claimed:
            ok, why = _compare_numbers(claimed[key], mine[key], tol)
            if not ok:
                return False, f"{key}: {why}"
        return True, ""
    return False, f"тип {type(claimed).__name__} != {type(mine).__name__}"
MAX_CATCHUP_ROUNDS = 10
BAD_PEER_COOLDOWN = 300
_BAD_PEERS: dict[str, float] = {}


def _local_head() -> tuple[int, str]:
    blocks = chain_mod.list_blocks(CONFIG["output_dir"])
    if not blocks:
        return 0, chain_mod.ZERO_HASH
    return blocks[-1]["seq"], blocks[-1]["block_id"]


def _normalize_peer(url: str) -> str:
    return str(url).strip().rstrip("/")


# ---------- обращения к пирам: тот же шифрованный транспорт, что у воркеров ----------
_PEER_CLIENT = None
_PEER_CLIENT_LOCK = threading.Lock()


def _peer_client():
    """Клиент к пирам (X25519 из seed кошелька мастера). None — нет кошелька."""
    global _PEER_CLIENT
    with _PEER_CLIENT_LOCK:
        if _PEER_CLIENT is None:
            try:
                from secure_client import SecureClient
                wallet = CONFIG.get("wallet")
                latest = wallet.latest_key() if wallet is not None else None
                if latest is None:
                    return None
                trust = os.path.join(RESULTS_ROOT, "master_trust.json")
                _PEER_CLIENT = SecureClient(
                    wallet.private_seed(latest["address"]), trust)
            except Exception as e:  # noqa: BLE001
                print(f"[Master] ! шифрованный клиент пиров недоступен: {e}")
                return None
        return _PEER_CLIENT


def _peer_url_ok(url: str) -> bool:
    """Пир не ходит в админ-API.

    Сравниваем ДЕКОДИРОВАННЫЕ сегменты: `/%61dmin/peers`, `//admin/peers`,
    `/./admin/peers` обходили сырое сравнение (аудит-16, L-01).
    """
    from urllib.parse import unquote, urlsplit
    raw = urlsplit(str(url)).path or "/"
    segments = [s for s in unquote(raw).split("/") if s and s != "."]
    return not (segments and segments[0].lower() == "admin")


def _peer_get(url: str, params=None, timeout: float = PEER_TIMEOUT):
    if not _peer_url_ok(url):
        raise ValueError("админ-путь запрещён для пира")
    client = _peer_client()
    if client is None:
        return requests.get(url, params=params, timeout=timeout)
    return client.get(url, params=params, timeout=timeout)


def _peer_post(url: str, json_body=None, timeout: float = PEER_TIMEOUT):
    if not _peer_url_ok(url):
        raise ValueError("админ-путь запрещён для пира")
    client = _peer_client()
    if client is None:
        return requests.post(url, json=json_body, timeout=timeout)
    return client.post(url, json=json_body, timeout=timeout)


def _collect_peers(args) -> list[str]:
    import netpolicy

    raw = list(CONFIG.get("peers") or [])
    raw += list(getattr(args, "peer", None) or [])
    raw += [p.strip() for p in os.environ.get("MASTER_PEERS", "").split(",") if p.strip()]

    port = getattr(args, "port", 8000)
    self_urls = {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}
    out = []
    for p in raw:
        p = _normalize_peer(p)
        if not p or p in out or p in self_urls:
            continue
        # netpolicy и к конфигурируемым пирам: иначе подменённый peers.json
        # направлял узел на метаданные/служебные адреса (аудит-19, L-05).
        if not netpolicy.url_allowed(p):
            print(f"[Master] ! пир {p} запрещён netpolicy — пропускаю")
            continue
        out.append(p)
    return out


def _fetch_blob(peer: str, sha: str, n_atoms: int | None = None) -> str | None:
    """
    Скачивает файл состояния ПОТОКОМ в blobs/<sha>.wfn и возвращает путь.

    Раньше blob собирался в память целиком (`b"".join(chunks)`): на кластере
    из 500 атомов это 0.6 ГБ на каждый приём блока. Теперь — .part и
    переименование, как у блока. Лимит — от размера кластера, а не константа.

    sha обязан быть 64 hex: из него строится имя файла, иначе "../../x"
    писал бы вне каталога элемента.
    """
    import re as _re
    if not _re.fullmatch(r"[0-9a-f]{64}", str(sha or "")):
        return None
    limit = consensus.max_state_bytes(n_atoms or 2)
    # Жёсткая квота каталога: BLOBS_MAX_BYTES раньше только логировался
    # (аудит-16, L-04). При исчерпании честный блок будет отвергнут — но
    # диск не выжигается; GC освобождает непривязанные.
    if _blobs_size() >= BLOBS_MAX_BYTES:
        print(f"[Blobs] бюджет {BLOBS_MAX_BYTES // (1024**2)} МБ исчерпан — "
              f"blob не качаю")
        return None
    dst = os.path.join(chain_mod.blobs_dir(CONFIG["output_dir"]), f"{sha}.wfn")
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    part = dst + ".part"
    try:
        # allow_redirects=False: иначе пир уводит узел на любой внутренний
        # адрес (метаданные облака, /admin), ответ ложится в blobs/ и
        # отдаётся наружу через /chain/blob (аудит-19, H-01).
        with requests.get(f"{peer}/chain/blob/{sha}", timeout=120, stream=True,
                          allow_redirects=False) as r:
            if r.status_code != 200:
                return None
            declared = r.headers.get("Content-Length")
            if declared and declared.isdigit() and int(declared) > limit:
                return None
            total = 0
            digest = hashlib.sha256()
            with open(part, "wb") as f:
                for chunk in r.iter_content(1 << 20):
                    total += len(chunk)
                    if total > limit:
                        raise ValueError("blob больше лимита")
                    digest.update(chunk)
                    f.write(chunk)
        # Публикуем ТОЛЬКО после сверки содержимого: до этого файла нет под
        # именем, которое раздаёт /chain/blob.
        if digest.hexdigest() != sha:
            raise ValueError("sha256 скачанного состояния не совпал")
        os.replace(part, dst)
        return dst
    except Exception:  # noqa: BLE001
        try:
            if os.path.exists(part):
                os.remove(part)
        except OSError:
            pass
        return None


BLOCK_MAX_MB = 64          # легитимный блок — десятки КБ; больше — мусор


def _fetch_block(peer: str, seq: int) -> bytes | None:
    """Скачивает блок с ограничением размера (как _fetch_blob для wfn)."""
    limit = BLOCK_MAX_MB * 1024 * 1024
    try:
        with requests.get(f"{peer}/chain/block/{seq}", timeout=120,
                          stream=True, allow_redirects=False) as r:
            if r.status_code != 200:
                return None
            declared = r.headers.get("Content-Length")
            if declared and declared.isdigit() and int(declared) > limit:
                return None
            chunks, total = [], 0
            for chunk in r.iter_content(1 << 20):
                total += len(chunk)
                if total > limit:
                    return None
                chunks.append(chunk)
            return b"".join(chunks)
    except Exception:  # noqa: BLE001
        return None


def _expected_n_atoms(seq: int) -> int:
    """Размер кластера для высоты seq по расписанию (консенсус)."""
    return int(stage_for_height(max(0, int(seq) - 1), CONFIG)["n_atoms"])


def _accept_peer_block(peer: str, seq: int, head: str,
                       block_bytes: bytes) -> tuple[bool, list[str]]:
    """Проверяет чужой блок локально: структура/подписи, затем DFT-пересчёт.

    Blob пишется через .part и удаляется, если блок не принят: иначе пир
    забивает диск мусорными файлами состояния (до restart_max_mb каждый).
    """
    element_dir = CONFIG["output_dir"]
    blocks_dir = chain_mod.blocks_dir(element_dir)
    os.makedirs(blocks_dir, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="peer_block_", dir=element_dir) as td:
        path = os.path.join(td, f"peer_{seq}.zip")
        with open(path, "wb") as f:
            f.write(block_bytes)

        try:
            header, dft, _txs, _names = chain_mod.read_block(path)
        except Exception as e:  # noqa: BLE001
            return False, [f"блок не читается: {e}"]

        sha = header.get("state_sha256")
        if not sha or not re.fullmatch(r"[0-9a-f]{64}", str(sha)):
            return False, ["нет/некорректный state_sha256"]

        # Имя блока строим только из КОНСЕНСУСНОГО n_atoms для этой высоты:
        # чужой n_atoms давал второе имя с тем же seq и ломал цепочку.
        expected_n = _expected_n_atoms(seq)
        if int(header.get("n_atoms", -1)) != expected_n:
            return False, [f"n_atoms {header.get('n_atoms')} != {expected_n} "
                           f"(этап для высоты {seq})"]
        local_comp = CONFIG.get("composition") or {str(CONFIG.get("element")): 1}
        if header.get("composition") != local_comp:
            return False, [f"состав блока {header.get('composition')} != {local_comp}"]
        # Диаметр — свойство цепочки (src/chain.py::verify_chain). Раньше он
        # проверялся ТОЛЬКО там: пир присылал блок с другим диаметром (своя,
        # легальная по seed геометрия), блок принимался, а потом проверка
        # истории валила всю цепочку без возможности починить.
        # На пустой цепочке диаметр ещё не «пришпилен» первым блоком: сверяем
        # с конфигом мастера, иначе первый блок пира задаст диаметр, и свой
        # мастер потом откажется собирать блоки (аудит-6, F8).
        pinned_diameter = chain_mod.chain_diameter(element_dir)
        if pinned_diameter is None:
            pinned_diameter = consensus.canonical_diameter_text(
                CONFIG.get("atom_diameter") or 2.0)
        if header.get("atom_diameter") != pinned_diameter:
            return False, [f"atom_diameter {header.get('atom_diameter')} != "
                           f"{pinned_diameter} (как в цепочке/конфиге)"]
        # Химия — свойство цепочки (v9): блок с другим базисом/потенциалом
        # это другая цепочка. На пустой цепочке сверяем с конфигом узла.
        # charge — свойство цепочки, multiplicity — свойство блока (от n).
        pinned_charge = chain_mod.chain_header(element_dir).get("charge")
        local_charge = int(CONFIG.get("charge") or 0)
        if pinned_charge is None:
            pinned_charge = local_charge
        if int(header.get("charge", -999)) != int(pinned_charge):
            return False, [f"charge блока {header.get('charge')} != {pinned_charge} "
                           f"(цепочка/конфиг)"]
        want_mult = _effective_multiplicity(expected_n, CONFIG)
        if int(header.get("multiplicity", -1)) != want_mult:
            return False, [f"multiplicity {header.get('multiplicity')} != {want_mult} "
                           f"для n={expected_n} (вход расчёта, не настройка узла)"]
        pinned_chem = chain_mod.chain_chemistry(element_dir) or CONFIG.get("chemistry")
        if pinned_chem and header.get("chemistry") != pinned_chem:
            return False, ["химия блока (базис/потенциал/валентность) не "
                           "совпадает с цепочкой — это другая цепочка"]
        # Сборка — НЕ гейт: cp2k_build входит в block_id (побайтовая
        # воспроизводимость), но блок проверяется пересчётом от его .wfn.
        # Разные сборки в одной цепочке допустимы, если сходятся числа.
        block_build = header.get("cp2k_build")
        if block_build != CONFIG.get("cp2k_build"):
            print(f"[Master] блок {seq} посчитан сборкой {block_build!r}; "
                  f"проверяю своей {CONFIG.get('cp2k_build')!r}")

        # Нечисловые/не-конечные величины — до скачивания blob и до DFT:
        # abs(nan - x) > tol даёт False, то есть NaN «совпадал» с любым
        # пересчётом. Такое не считает ни один честный CP2K → карантин.
        bad_numbers = chain_mod.dft_number_problems(dft)
        if bad_numbers:
            _bad_peer(peer, bad_numbers[0])
            return False, bad_numbers[:3]
        if any(b["seq"] == seq for b in chain_mod.list_blocks(element_dir)):
            return False, [f"блок с seq {seq} уже есть"]

        blob_path = os.path.join(chain_mod.blobs_dir(element_dir), f"{sha}.wfn")
        created_blob = False
        accepted = False
        try:
            if not os.path.exists(blob_path):
                if _fetch_blob(peer, sha, expected_n) is None:
                    return False, [f"пир не отдал blob {sha[:12]}…"]
                created_blob = True

            v = chain_mod.verify_block(element_dir, path,
                                       expected_seq=seq, expected_prev=head,
                                       parsed=(header, dft, _txs, _names))
            if not v["ok"]:
                return False, v["problems"][:4]

            coords = dft.get("geometry")
            # Blob на диске может лежать gzip-ом (store_blob сжимает, если
            # экономит ≥5%). CP2K не умеет читать gzip: без распаковки он
            # получает мусор, SCF не сходится и ЛЮБОЙ блок пира отбраковывается —
            # сеть из двух мастеров не сходится вообще. materialize_blob
            # отдаёт путь к несжатому файлу (или тот же, если он не сжат).
            with tempfile.TemporaryDirectory(prefix="peer_wfn_") as wd:
                try:
                    raw_wfn = chain_mod.materialize_blob(
                        element_dir, header["state_path"],
                        os.path.join(wd, "state.wfn"),
                        max_bytes=consensus.max_state_bytes(expected_n))
                except chain_mod.BlobTooBig as e:
                    _bad_peer(peer, f"blob состояния: {e}")
                    return False, [f"blob состояния: {e}"]
                # Виды атомов — из блока (verify_block уже сверил их с
                # seed(prev_id, nonce)). Без этого CP2K получал
                # CONFIG["element"] — слаг системы вроде "al2o3" — как имя
                # элемента для ВСЕХ атомов, падал на многокомпонентных
                # системах, и сеть не могла синхронизировать такую цепочку,
                # а честный пир уходил в карантин (аудит-9, H2).
                run_cfg = dict(CONFIG)
                block_species = dft.get("species")
                if isinstance(block_species, list) and len(block_species) == expected_n:
                    run_cfg["species"] = [str(s) for s in block_species]
                try:
                    # Тот же слот, что у приёмки воркера: иначе два CP2K по
                    # 6.5 ГБ работали одновременно и валили узел по памяти
                    # (аудиты 10/19). Внутри слота — проверка бюджета: пир не
                    # должен занимать узел пересчётом без ограничения.
                    with _verify_slot():
                        if not _peer_verify_budget_ok(peer):
                            print(f"[Master] ! бюджет пересчёта блоков пира "
                                  f"исчерпан ({PEER_VERIFY_PER_HOUR}/час на "
                                  f"узел, {PEER_VERIFY_PER_PEER}/час на пир) — "
                                  f"блок {seq} у {peer} не проверяю")
                            return False, [
                                f"бюджет пересчёта блоков пира исчерпан "
                                f"({PEER_VERIFY_PER_HOUR}/час на узел, "
                                f"{PEER_VERIFY_PER_PEER}/час на пир)"]
                        res = cp2k_runner.verify_state_from_wfn(
                            coords, raw_wfn, run_cfg, project=f"peer_{seq}",
                            timeout=min(
                                int(run_cfg.get("cp2k_timeout_sec")
                                    or cp2k_runner.CP2K_TIMEOUT),
                                PEER_VERIFY_TIMEOUT))
                except _VerifyBusy as busy:
                    return False, [f"занято: {busy}"]
            if not res.get("ok"):
                _bad_peer(peer, f"DFT-проверка: {res.get('reason')}")
                return False, [f"DFT-проверка: {res.get('reason')}"]

            e_block = dft.get("energy_ev")
            mine_e = res.get("energy_ev")
            if not (isinstance(e_block, (int, float)) and isinstance(mine_e, (int, float))):
                return False, ["энергия блока/пересчёта — не число"]
            e_block, mine_e = float(e_block), float(mine_e)
            if not (math.isfinite(e_block) and math.isfinite(mine_e)):
                return False, ["энергия блока/пересчёта — не конечное число"]
            tol_e = consensus.peer_tol_energy_ev(expected_n)
            if not (abs(mine_e - e_block) <= tol_e):
                _bad_peer(peer, f"энергия: блок {e_block:.4f} != "
                                f"пересчёт {res['energy_ev']:.4f}")
                return False, [f"энергия блока {e_block:.6f} != "
                               f"пересчёт {res['energy_ev']:.6f} eV"]

            # Наблюдаемые: блок обязан совпасть с пересчётом. Иначе блок
            # «подкрашен»: wfn настоящий, а числа в dft.json — нет.
            # ВСЕ наблюдаемые, которые мастер умеет пересчитать, обязаны
            # совпасть с пересчётом. Раньше сверялись только пять, и
            # подкраска ip/ea/зарядов/разложения энергии/энергии в Ha
            # проходила в историю (аудит-14, H-03).
            props = res.get("props") or {}
            mine_props = dict(props)
            mine_props.setdefault("homo_lumo_gap_ev", res.get("gap"))
            mine_props.setdefault("magnetic_moment", res.get("mag"))
            for key, (tol, unit) in PEER_TOL_PROP.items():
                claimed = dft.get(key)
                mine = mine_props.get(key)
                if claimed is None or mine is None:
                    continue  # старые блоки без этих полей — не повод отбраковывать
                ok_cmp, why = _compare_numbers(claimed, mine, tol)
                if not ok_cmp:
                    _bad_peer(peer, f"{key}: блок не совпал с пересчётом ({why})")
                    return False, [f"{key}: в блоке {claimed!r}, "
                                   f"пересчёт {mine!r} ({unit})"]

            # Энергия изолированного атома и энергия связи — производные,
            # но тоже наблюдаемые: подкраска E_binding портит датасет.
            e_iso_cfg = CONFIG.get("e_isolated_atom")
            claimed_iso = dft.get("e_isolated_atom_ev")
            if claimed_iso is not None and e_iso_cfg is not None:
                if abs(float(claimed_iso) - float(e_iso_cfg)) > PEER_TOL_ENERGY_EV:
                    _bad_peer(peer, "e_isolated_atom_ev не совпал")
                    return False, [f"e_isolated_atom_ev: в блоке {claimed_iso}, "
                                   f"у мастера {float(e_iso_cfg):.6f} эВ"]
                claimed_bind = dft.get("e_binding_per_atom_ev")
                if claimed_bind is not None:
                    mine_bind = (float(e_iso_cfg) * expected_n - mine_e) / expected_n
                    if abs(float(claimed_bind) - mine_bind) > PEER_TOL_ENERGY_EV:
                        _bad_peer(peer, "e_binding_per_atom_ev не совпал")
                        return False, [f"e_binding_per_atom_ev: в блоке "
                                       f"{claimed_bind}, пересчёт {mine_bind:.6f} эВ"]

            # Силы: датасет MACE строится из этого dft.json, поэтому подмена
            # сил при «честных» E/gap раньше проходила и портила обучение.
            claimed_f = dft.get("forces_ev_ang")
            mine_f = res.get("forces_ev_ang")
            if claimed_f is not None and mine_f:
                if not isinstance(claimed_f, list) or len(claimed_f) != len(mine_f):
                    _bad_peer(peer, "forces: число атомов не совпадает")
                    return False, ["forces: число атомов не совпадает"]
                worst, where = 0.0, 0
                for idx, (a, b) in enumerate(zip(claimed_f, mine_f)):
                    try:
                        delta = max(abs(float(x) - float(y))
                                    for x, y in zip(a, b))
                    except (TypeError, ValueError):
                        _bad_peer(peer, "forces: не числа")
                        return False, [f"forces: атом {idx} — не числа"]
                    if not math.isfinite(delta):
                        # NaN в силах раньше проходил: nan > tol — False
                        _bad_peer(peer, f"forces: атом {idx} — не конечное число")
                        return False, [f"forces: атом {idx} — не конечное число"]
                    if delta > worst:
                        worst, where = delta, idx
                if not (worst <= PEER_TOL_FORCE_EV_ANG):
                    _bad_peer(peer, f"forces: расхождение {worst:.4f} эВ/Å")
                    return False, [f"forces: расхождение до {worst:.4f} эВ/Å "
                                   f"(атом {where}, допуск {PEER_TOL_FORCE_EV_ANG})"]

            with CHAIN_LOCK:
                # Проверка и запись — атомарно: иначе блок, собранный
                # параллельно, получает тот же seq и перезаписывается.
                if any(b["seq"] == seq for b in chain_mod.list_blocks(element_dir)):
                    return False, [f"блок с seq {seq} уже есть"]
                dst = os.path.join(
                    blocks_dir, chain_mod.block_name(seq, CONFIG["element"], expected_n))
                shutil.move(path, dst)
                import chain_index
                chain_index.invalidate(element_dir)
            accepted = True
            _blob_mark_used(header.get("state_path"))
            try:
                _export_frames_from_chain([seq])
            except Exception as e:  # noqa: BLE001
                print(f"[Master] ! экспорт кадра блока {seq}: {e}")
            print(f"[Peer] ✓ блок {seq} от {peer}: DFT-пересчёт сошёлся "
                  f"(E={res['energy_ev']:.6f} eV), блок записан")
            return True, []
        finally:
            # Не удаляем сразу: блок мог быть записан параллельным синком
            # (аудит-12, M-04). Ставим на отложенное удаление: GC уберёт
            # через BLOB_PENDING_SEC, если на файл не ссылается блок
            # (аудит-15, H-01).
            if created_blob and not accepted:
                _blob_schedule_delete(header.get("state_path"))


def _find_fork_ancestor(peer: str, local_height: int) -> int | None:
    """
    Ищет высоту общего предка с пиром, спускаясь от local_height вниз.

    Поиск ОГРАНИЧЕН: глубина FORK_SEARCH_MAX_DEPTH блоков, суммарный объём
    скачанного и время. Без предела пир, который на каждой высоте отдаёт
    блок с чужим prev_id, заставлял мастера качать всю историю (десятки ГБ) и
    держал BUSY часами — то есть выключал узел из работы (аудит 5, H4).
    """
    mine = {b["seq"]: b["block_id"] for b in chain_mod.list_blocks(CONFIG["output_dir"])}
    stop = max(0, int(local_height) - int(FORK_SEARCH_MAX_DEPTH))
    fetched_bytes = 0
    started = time.time()
    for seq in range(local_height, stop, -1):
        if time.time() - started > FORK_SEARCH_MAX_SEC:
            print(f"[Fork] поиск предка с {peer} прерван по времени "
                  f"(>{FORK_SEARCH_MAX_SEC:.0f} с, высота {seq})")
            break
        data = _fetch_block(peer, seq)
        if data is None:
            continue
        fetched_bytes += len(data)
        if fetched_bytes > FORK_SEARCH_MAX_BYTES:
            print(f"[Fork] поиск предка с {peer} прерван по объёму "
                  f"({fetched_bytes} байт)")
            break
        try:
            header, _dft, _txs, _names = chain_mod.read_block_bytes(data)
        except Exception:  # noqa: BLE001
            continue
        if header.get("block_id") and header["block_id"] == mine.get(seq):
            return seq
    return None


def sha256_bytes(data: bytes) -> str:
    import hashlib
    return hashlib.sha256(data).hexdigest()


def _precheck_branch(peer: str, ancestor: int, branch: list) -> None:
    """Фаза 1 реорга: скачать blob'ы и проверить блоки ветки БЕЗ отката.

    Откат — дорогая и опасная операция (orphan/, перестройка индекса). Пир не
    должен заставлять её делать одним анонсом, чтобы потом «не отдать blob»
    (аудит-12, M-02).
    """
    element_dir = CONFIG["output_dir"]
    start = int(ancestor) + 1
    utxo = chain_mod.utxo_set(element_dir, before_seq=start)
    prev = chain_mod.previous_hash(element_dir, start)
    td = tempfile.mkdtemp(prefix="precheck_")
    fetched: list[str] = []
    try:
        for seq, data in branch:
            path = os.path.join(td, f"{seq}.zip")
            with open(path, "wb") as f:
                f.write(data)
            header, _dft, txs, _names = chain_mod.read_block_bytes(data)
            sha = str(header.get("state_sha256") or "")
            n_atoms = int(header.get("n_atoms") or 0)
            # n_atoms — из чужого заголовка: без гейта пир выбирает и лимит
            # скачивания, и O(n²) геометрию (аудит-16, H-01). Сверяем с
            # расписанием ДО blob и verify_block.
            expected_n = _expected_n_atoms(seq)
            if not 1 <= n_atoms <= consensus.MAX_N_ATOMS:
                raise RuntimeError(f"блок {seq}: n_atoms {n_atoms} вне "
                                   f"1..{consensus.MAX_N_ATOMS}")
            if n_atoms != expected_n:
                raise RuntimeError(f"блок {seq}: n_atoms {n_atoms} != расписания "
                                   f"{expected_n}")
            blob_abs = os.path.join(chain_mod.blobs_dir(element_dir), f"{sha}.wfn")
            if not os.path.exists(blob_abs):
                if _fetch_blob(peer, sha, n_atoms) is None:
                    raise RuntimeError(f"блок {seq}: пир не отдал blob {sha[:12]}…")
                fetched.append(f"blobs/{sha}.wfn")
            v = chain_mod.verify_block(element_dir, path, expected_seq=seq,
                                       expected_prev=prev, utxo=utxo,
                                       expected_n_atoms=expected_n)
            if not v["ok"]:
                raise RuntimeError(f"блок {seq}: {'; '.join(v['problems'][:2])}")
            # Выходы нужны следующему блоку ветки (UTXO строится по ходу).
            chain_mod._check_txs(txs, utxo, f"precheck {seq}", add_outputs=True,
                                 height=seq, n_atoms=n_atoms)
            prev = str(header.get("block_id") or prev)
    except Exception:
        # Ветка не прошла — скачанные состояния нам не нужны (аудит-15, H-01).
        for rel in fetched:
            _blob_mark_unused(rel)
            _blob_schedule_delete(rel)
        raise
    finally:
        shutil.rmtree(td, ignore_errors=True)


def reorg_from_peer(peer: str, ancestor: int, remote: int) -> dict:
    """
    Переключает локальную цепочку на ветку пира: откат до ancestor,
    возврат transfer-транзакций короткой ветки в мемпул, затем догон
    блоков ancestor+1..remote с DFT-проверкой. При ошибке — откат.
    """
    element_dir = CONFIG["output_dir"]
    print(f"[Reorg] ветка {peer} длиннее: общий предок {ancestor}, "
          f"догоняю до {remote}")

    # Пока переключаем ветку, новые работы не выдаются (BUSY) и свой блок не
    # пишется: CHAIN_LOCK сериализует реорг с записью блока в submit-result.
    # Ветку скачиваем ДО блокировки: сеть под CHAIN_LOCK замораживает и
    # запись своих блоков, и submit-result.
    span = int(remote) - int(ancestor)
    if span <= 0:
        return {"accepted": 0, "errors": ["ветка не длиннее локальной"]}
    if span > REORG_MAX_BLOCKS:
        _bad_peer(peer, f"ветка {span} блоков > {REORG_MAX_BLOCKS}")
        return {"accepted": 0,
                "errors": [f"ветка {span} блоков > {REORG_MAX_BLOCKS}"]}
    branch = []
    total_bytes = 0
    for seq in range(ancestor + 1, remote + 1):
        data = _fetch_block(peer, seq)
        if data is None:
            _bad_peer(peer, f"блок {seq} не скачан")
            return {"accepted": 0, "errors": [f"блок {seq} не скачан"]}
        total_bytes += len(data)
        if total_bytes > REORG_MAX_BYTES:
            _bad_peer(peer, "ветка больше бюджета реорга")
            return {"accepted": 0, "errors": ["ветка больше бюджета реорга"]}
        branch.append((seq, data))

    # Фаза 1: проверка ветки до отката. Не прошла — свою цепочку не трогаем.
    try:
        _precheck_branch(peer, ancestor, branch)
    except Exception as e:  # noqa: BLE001
        _bad_peer(peer, f"ветка не прошла предпроверку: {e}")
        print(f"[Reorg] ✗ {peer}: ветка не прошла предпроверку ({e}) — "
              f"своя цепочка не тронута")
        return {"accepted": 0, "errors": [f"ветка не прошла предпроверку: {e}"]}

    BUSY.set()
    try:
        with CHAIN_LOCK:
            return _reorg_locked(peer, ancestor, remote, element_dir, branch)
    finally:
        BUSY.clear()
        # Мемпул вернулся вместе с веткой — чистим уже включённые tx, даже
        # если реорг сорвался (иначе протухшие tx остаются висеть).
        try:
            _prune_mempool("reorg")
        except Exception as e:  # noqa: BLE001
            print(f"[Reorg] ! prune: {e}")
        # Этап мог смениться вместе с высотой; вызывать _sync_stage под
        # CHAIN_LOCK нельзя — он берёт task_queue_lock (обратный порядок).
        try:
            _sync_stage("reorg")
        except Exception as e:  # noqa: BLE001
            print(f"[Reorg] ! этап: {e}")


def _drop_orphan_frames(removed: list[dict]) -> int:
    """Удаляет кадры MACE отброшенной ветки.

    Иначе в датасете остаются геометрии, которых нет в цепочке, а keep-best
    может сохранить «лучший» осиротевший кадр (аудит-11, F-08).
    """
    frames = CONFIG["frames_dir"]
    ids: set[str] = set()
    dropped = 0
    for b in removed:
        try:
            _h, dft, _t, _n = chain_mod.read_block(b["orphan_path"])
            coords = np.asarray(dft.get("geometry") or [], dtype=np.float64)
            if coords.size == 0:
                continue
            key = _geometry_key(coords, CONFIG)
        except Exception:  # noqa: BLE001
            continue
        meta_path = os.path.join(frames, f"{key}.json")
        if os.path.exists(meta_path):
            try:
                with open(meta_path, "r", encoding="utf-8") as f:
                    sid = (json.load(f) or {}).get("struct_id")
                if sid:
                    ids.add(str(sid))
            except Exception:  # noqa: BLE001
                pass
            try:
                os.remove(meta_path)
            except OSError:
                pass
        xyz = os.path.join(frames, f"{key}.xyz")
        if os.path.exists(xyz):
            try:
                os.remove(xyz)
                dropped += 1
            except OSError:
                pass
    if ids:
        vfile = CONFIG["verified_ids_file"]
        try:
            with open(vfile, "r", encoding="utf-8") as f:
                lines = [ln for ln in f.read().splitlines() if ln not in ids]
            with open(vfile, "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + ("\n" if lines else ""))
        except OSError:
            pass
    if dropped:
        _rebuild_aggregate_xyz()
    return dropped


def _requeue_orphan_txs(txs: list[dict]) -> int:
    """Возвращает откатанные transfer-tx в мемпул — с теми же правилами, что
    /tx/submit: валидность по текущему UTXO, лимиты числа и байт.

    Раньше реорг клал их напрямую: 3 блока × 1000 tx давали 3000 tx при
    лимите 2000, и следующий _prune_mempool проверял 3000 подписей
    (аудит-19, M-01).
    """
    if not txs:
        return 0
    utxo = chain_mod.utxo_set(CONFIG["output_dir"])
    added, skipped, dropped = 0, 0, 0
    with MEMPOOL_LOCK:
        for tx in txs:
            tid = tx.get("txid") or chain_mod.txid_of(tx)
            tx["txid"] = tid
            if tid in MEMPOOL:
                continue
            if (len(MEMPOOL) >= MEMPOOL_MAX_TX
                    or _mempool_bytes_locked() >= MEMPOOL_MAX_BYTES):
                dropped += 1
                continue
            ok, _why = chain_mod.validate_tx(
                tx, CONFIG["output_dir"], utxo=dict(utxo))
            if not ok:
                # Вход уже потрачен новой веткой или tx больше не валидна —
                # такая транзакция не должна занимать мемпул.
                skipped += 1
                continue
            _mempool_put_locked(tid, tx)
            added += 1
    if added or skipped or dropped:
        print(f"[Reorg] мемпул: вернул {added}, отброшено невалидных {skipped}, "
              f"не влезло в лимит {dropped}")
    return added


def _reorg_locked(peer: str, ancestor: int, remote: int, element_dir: str,
                  branch: list | None = None) -> dict:
    removed, txs = chain_mod.truncate_chain(element_dir, ancestor)
    if removed:
        print(f"[Reorg] откатил {len(removed)} блок(ов) короткой ветки")
        for b in removed:
            try:
                h, _d, _t, _n = chain_mod.read_block(b["orphan_path"])
                _blob_mark_unused(h.get("state_path"))
            except Exception:  # noqa: BLE001
                pass
    if txs:
        _requeue_orphan_txs(txs)

    accepted = 0
    deadline = time.time() + REORG_DEADLINE_SEC
    try:
        for seq, data in (branch or []):
            if time.time() > deadline:
                raise RuntimeError(
                    f"дедлайн реорга {REORG_DEADLINE_SEC} с превышен")
            local, head = _local_head()
            if local >= seq:
                continue
            ok, why = _accept_peer_block(peer, seq, head, data)
            if not ok:
                raise RuntimeError(f"блок {seq}: {'; '.join(why)}")
            accepted += 1
        # Кадры отброшенной ветки — только после успешного переключения:
        # при откате блоки восстанавливаются из orphan, а кадры уже были бы
        # потеряны.
        dropped = _drop_orphan_frames(removed)
        if dropped:
            print(f"[Reorg] удалено кадров отброшенной ветки: {dropped}")
        print(f"[Reorg] ✓ переключился на ветку {peer} (высота {remote})")
        return {"accepted": accepted, "errors": []}
    except Exception as e:  # noqa: BLE001
        # Откат: удалить новые блоки и вернуть старые из orphan.
        # Blob'ы отброшенных блоков — снять с «используемых», иначе GC
        # их не тронет (аудит-17, M-3).
        for b in chain_mod.list_blocks(element_dir):
            if b["seq"] > ancestor:
                try:
                    h, _d, _t, _n = chain_mod.read_block(b["path"])
                    _blob_mark_unused(h.get("state_path"))
                except Exception:  # noqa: BLE001
                    pass
                try:
                    os.remove(b["path"])
                except OSError:
                    pass
        chain_mod.restore_blocks(removed)
        for b in removed:
            try:
                h, _d, _t, _n = chain_mod.read_block(b["path"])
                _blob_mark_used(h.get("state_path"))
            except Exception:  # noqa: BLE001
                pass
        print(f"[Reorg] ✗ ошибка ({e}); восстановил прежнюю ветку")
        return {"accepted": 0, "errors": [str(e)]}


def _bad_peer(peer: str, why: str) -> None:
    """Пир прислал блок, который не сошёлся с пересчётом — в карантин."""
    _BAD_PEERS[_normalize_peer(peer)] = time.time() + BAD_PEER_COOLDOWN
    print(f"[Peer] {peer}: {why} — карантин {BAD_PEER_COOLDOWN} с")


def _is_fork_conflict(text: str) -> bool:
    """Ошибка = расхождение ветвей (v5: prev_id; старые: prev_sha256)."""
    return "prev_id не совпадает" in text or "prev_sha256" in text


def sync_from_peer(peer: str) -> dict:
    peer = _normalize_peer(peer)
    try:
        r = _peer_get(f"{peer}/chain/height")
        r.raise_for_status()
        info = r.json()
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "accepted": 0, "errors": [f"{peer}: {e}"]}

    if info.get("element") != CONFIG["element"]:
        return {"ok": False, "accepted": 0,
                "errors": [f"{peer}: элемент {info.get('element')} != {CONFIG['element']}"]}

    remote = int(info.get("height", 0))
    accepted, errors = 0, []
    while True:
        local, head = _local_head()
        if local >= remote:
            break
        seq = local + 1
        data = _fetch_block(peer, seq)
        if data is None:
            errors.append(f"блок {seq}: не скачан (HTTP или размер)")
            break
        try:
            ok, why = _accept_peer_block(peer, seq, head, data)
        except Exception as e:  # noqa: BLE001
            # битый блок не должен ронять приём работы: исключение = вина пира
            errors.append(f"блок {seq}: {type(e).__name__}: {e}")
            _BAD_PEERS[peer] = time.time() + BAD_PEER_COOLDOWN
            break
        if not ok:
            text = "; ".join(why)
            if _is_fork_conflict(text) and remote > local:
                ancestor = _find_fork_ancestor(peer, local)
                if ancestor is not None:
                    print(f"[Fork] {peer} предлагает другую ветку, общий предок {ancestor}")
                    res = reorg_from_peer(peer, ancestor, remote)
                    accepted += res.get("accepted", 0)
                    errors.extend(res.get("errors", []))
                    break
                # Общего предка не нашли в пределах бюджета: это не «другая
                # ветка», а пир, который кормит несовместимыми блоками.
                _bad_peer(peer, "не нашёл общего предка за бюджет поиска")
                print(f"[Fork] {peer}: общего предка нет за "
                      f"{FORK_SEARCH_MAX_DEPTH} блоков — пир в карантине")
            errors.append(f"блок {seq}: {text}")
            break
        accepted += 1

    if accepted:
        _prune_mempool("блок из сети")
        _sync_stage("блок из сети")
    return {"ok": not errors, "accepted": accepted, "errors": errors}


def _peer_is_master(url: str) -> bool:
    """По адресу действительно наш мастер? (подписанный /secure/hello)

    Gossip-адрес приходит от чужого узла. Чтобы не превращать мастера в
    SSRF-клиент к произвольному внутреннему сервису, требуем самоподпись
    ключа узла: чужой сервис её не отдаст. Адрес — только http(s) и не
    link-local/метаданные (см. netpolicy).
    """
    if secure is None:
        return False                 # без транспорта проверить нельзя
    try:
        r = _peer_get(f"{url}/secure/hello", timeout=5)
        if r.status_code != 200:
            return False
        return secure.verify_hello(r.json() or {}) is None
    except Exception:  # noqa: BLE001
        return False


# Живость пиров: адрес -> {last_ok, fails}. В памяти: после рестарта
# живость неизвестна, и пинг-цикл наполняет её заново.
_PEER_STATE: dict[str, dict] = {}
_PEER_STATE_LOCK = threading.Lock()
_WORKER_GOSSIP_HITS: list[float] = []


def _peer_key(url: str) -> str:
    return _normalize_peer(str(url))


def _peer_mark_ok(url: str) -> None:
    key = _peer_key(url)
    with _PEER_STATE_LOCK:
        st = _PEER_STATE.setdefault(key, {"last_ok": 0.0, "fails": 0})
        st["last_ok"] = time.time()
        st["fails"] = 0


def _peer_mark_fail(url: str) -> None:
    key = _peer_key(url)
    with _PEER_STATE_LOCK:
        st = _PEER_STATE.setdefault(key, {"last_ok": 0.0, "fails": 0})
        st["fails"] = int(st.get("fails") or 0) + 1


def _peer_is_alive(url: str, now: float | None = None) -> bool:
    key = _peer_key(url)
    now = time.time() if now is None else now
    with _PEER_STATE_LOCK:
        st = _PEER_STATE.get(key) or {}
        last = float(st.get("last_ok") or 0.0)
        fails = int(st.get("fails") or 0)
    if fails >= PEER_DEAD_AFTER:
        return False
    return bool(last) and (now - last) <= PEER_ALIVE_SEC


def _alive_peers(now: float | None = None) -> list[str]:
    now = time.time() if now is None else now
    return [p for p in (CONFIG.get("peers") or []) if _peer_is_alive(p, now)]


def _order_peers() -> None:
    """Живые — наверх (свежие первыми), мёртвые — в конец; и в peers.json."""
    now = time.time()
    peers = list(CONFIG.get("peers") or [])
    if not peers:
        return

    def rank(url):
        key = _peer_key(url)
        with _PEER_STATE_LOCK:
            st = _PEER_STATE.get(key) or {}
            last = float(st.get("last_ok") or 0.0)
            fails = int(st.get("fails") or 0)
        alive = last and (now - last) <= PEER_ALIVE_SEC and fails < PEER_DEAD_AFTER
        return (0 if alive else 1, -last)

    ordered = sorted(peers, key=rank)
    if ordered != peers:
        CONFIG["peers"] = ordered
        try:
            _persist_peers(ordered)
        except Exception:  # noqa: BLE001
            pass


def _ping_peers() -> dict:
    """Параллельно пингует известных мастеров и переставляет список."""
    now = time.time()
    peers = [p for p in (CONFIG.get("peers") or [])
             if _BAD_PEERS.get(_normalize_peer(p), 0) <= now]
    if not peers:
        return {"alive": 0, "total": 0}

    def one(peer):
        try:
            r = _peer_get(f"{peer}/chain/height", timeout=5)
            if r.status_code == 200 and (r.json() or {}).get("element") == CONFIG["element"]:
                return peer, True
        except Exception:  # noqa: BLE001
            pass
        return peer, False

    from concurrent.futures import ThreadPoolExecutor
    ok = 0
    with ThreadPoolExecutor(max_workers=min(8, len(peers))) as ex:
        for peer, alive in ex.map(one, peers):
            if alive:
                _peer_mark_ok(peer)
                ok += 1
            else:
                _peer_mark_fail(peer)
    _order_peers()
    return {"alive": ok, "total": len(peers)}


def _peer_ping_loop(interval: int = PEER_PING_INTERVAL):
    while True:
        time.sleep(interval)
        try:
            res = _ping_peers()
            print(f"[Peer] пинг: живых {res['alive']}/{res['total']}",
                  flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"[Peer] пинг ошибка: {e}")


def _absorb_worker_masters(urls, worker_id: str) -> None:
    """Сдача воркера может принести адреса мастеров (воркер — только клиент).

    Не проверяем их здесь: запрос к чужому адресу — это SSRF-проба, и делать
    её на каждый /submit-result нельзя. Складываем в кандидаты, а gossip-цикл
    проверяет их подписанным /secure/hello не чаще, чем раз в цикл.
    """
    if not urls:
        return
    import netpolicy
    now = time.time()
    with _PEER_STATE_LOCK:
        _WORKER_GOSSIP_HITS[:] = [t for t in _WORKER_GOSSIP_HITS
                                  if now - t < 3600]
        if len(_WORKER_GOSSIP_HITS) >= WORKER_GOSSIP_PER_HOUR:
            return
    known = {_normalize_peer(p) for p in (CONFIG.get("peers") or [])}
    add = []
    for raw in list(urls)[:WORKER_GOSSIP_MAX]:
        url = _normalize_peer(str(raw))
        if not url or url in known or url in add:
            continue
        if not netpolicy.url_allowed(url):
            continue
        add.append(url)
    if not add:
        return
    _persist_candidates(add)
    with _PEER_STATE_LOCK:
        _WORKER_GOSSIP_HITS.extend([now] * len(add))
    print(f"[Peer] воркер {worker_id}: кандидаты в мастера {', '.join(add)}")


def _promote_candidates(limit: int = MAX_GOSSIP_CANDIDATES) -> list[str]:
    """Проверяет кандидатов (от воркеров/прошлого gossip) и добавляет живых."""
    import netpolicy
    path = _candidates_file()
    try:
        with open(path, "r", encoding="utf-8") as f:
            urls = [str(u) for u in (json.load(f) or [])]
    except (OSError, ValueError):
        return []
    known = {_normalize_peer(p) for p in (CONFIG.get("peers") or [])}
    added, remaining = [], []
    for url in urls:
        normalized = _normalize_peer(url)
        if not normalized or normalized in known:
            continue
        if len(added) >= limit or len(known) + len(added) >= MAX_PEERS:
            remaining.append(url)
            continue
        if not netpolicy.url_allowed(normalized):
            continue
        if _peer_is_master(normalized):
            added.append(normalized)
            known.add(normalized)
            _peer_mark_ok(normalized)
        # не подтвердился — забываем: если он жив, его снова пришлют
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(remaining, f, ensure_ascii=False)
    except OSError:
        pass
    return added


def _ask_get_masters(sources: list[str]) -> list[str]:
    """get_masters у мастеров; /peers — запасной путь для старых версий."""
    import netpolicy
    out: list[str] = []
    for peer in sources:
        urls = []
        try:
            r = _peer_get(f"{peer}/get_masters", timeout=5,
                          params={"element": CONFIG["element"],
                                  "limit": MAX_GOSSIP_ADD})
            body = (r.json() or {}) if r.status_code == 200 else {}
            if "masters" in body:
                urls = list(body.get("masters") or [])
            else:
                # старый мастер без get_masters — спрашиваем /peers
                r = _peer_get(f"{peer}/peers", timeout=5)
                urls = list((r.json() or {}).get("peers") or [])
        except Exception:  # noqa: BLE001
            continue
        for raw in urls[:MAX_PEERS * 2]:
            normalized = _normalize_peer(str(raw))
            if not normalized or normalized in out:
                continue
            if not netpolicy.url_allowed(normalized):
                continue
            out.append(normalized)
            if len(out) >= MAX_GOSSIP_CANDIDATES * 2:
                return out
    return out


def _candidates_file() -> str:
    return os.path.join(RESULTS_ROOT, "peers_candidates.json")


def _persist_candidates(urls: list[str]) -> None:
    """Кандидаты (адреса, не подтвердившиеся как мастера) — накопительно."""
    if not urls:
        return
    existing: list[str] = []
    try:
        with open(_candidates_file(), "r", encoding="utf-8") as f:
            existing = [str(u) for u in (json.load(f) or [])]
    except (OSError, ValueError):
        existing = []
    merged = sorted(set(existing) | set(urls))
    try:
        with open(_candidates_file(), "w", encoding="utf-8") as f:
            json.dump(merged, f, ensure_ascii=False, indent=2)
    except OSError as e:
        print(f"[Peer] ! не сохранил кандидатов: {e}")


def _gossip_peers() -> list[str]:
    """Обмен адресами: кандидаты + get_masters, если живых мало.

    Адрес приходит от чужого узла, поэтому две проверки: netpolicy и
    подписанный /secure/hello (это действительно наш мастер, а не
    произвольный внутренний сервис). Не подтвердившиеся — отбрасываются.
    """
    now = time.time()
    known = [p.rstrip("/") for p in (CONFIG.get("peers") or [])
             if _BAD_PEERS.get(_normalize_peer(p), 0) <= now]
    added = _promote_candidates()
    candidates: list[str] = []
    alive = [p for p in known if _peer_is_alive(p, now)]
    if len(alive) < PEER_MIN_ALIVE:
        # Мало живых — широковещательно просим список у тех, кто известен.
        sources = alive or known[:MAX_GOSSIP_CANDIDATES]
        for url in _ask_get_masters(sources):
            if len(added) >= MAX_GOSSIP_ADD or len(known) + len(added) >= MAX_PEERS:
                break
            if url in known or url in added or url in candidates:
                continue
            if _peer_is_master(url):
                added.append(url)
                _peer_mark_ok(url)
            elif len(candidates) < MAX_GOSSIP_CANDIDATES:
                # Не подтвердился подписью — в кандидаты, но не в активные:
                # он может быть мастером, который сейчас недоступен.
                candidates.append(url)
    if added:
        CONFIG["peers"] = list(CONFIG.get("peers") or []) + added
        _persist_peers(CONFIG["peers"])
        print(f"[Peer] узнал новые адреса мастеров: {', '.join(added)}",
              flush=True)
    if candidates:
        _persist_candidates(candidates)
    _order_peers()
    return added


def _gossip_loop(interval: int = PEER_GOSSIP_INTERVAL):
    """Фон: обмен адресами + догон сети, даже если анонс потерялся."""
    while True:
        time.sleep(interval)
        try:
            _gossip_peers()
            if CONFIG.get("peers"):
                _start_sync("gossip")
        except Exception as e:  # noqa: BLE001
            print(f"[Peer] gossip ошибка: {e}")


def sync_all_peers() -> list[dict]:
    """Синк со всеми пирами с negative-cache.

    Мёртвый адрес в peers.json раньше опрашивался каждый цикл: 9 таймаутов
    по 10 с и 9 строк лога — 17 МБ/сутки на пустом узле (аудит-14, M-01).
    """
    out = []
    now = time.time()
    for peer in list(CONFIG.get("peers") or []):
        if _BAD_PEERS.get(peer, 0) > now:
            continue
        res = sync_from_peer(peer)
        out.append({"peer": peer, **res})
        if res["accepted"]:
            print(f"[Peer] {peer}: принято блоков {res['accepted']}")
            continue
        # Неудача — в карантин, чтобы не долбить адрес каждый цикл и не
        # забивать лог.
        _bad_peer(peer, f"sync: {res.get('errors', ['нет блоков'])[0]}")
    return out


def _peer_heights() -> list[tuple[str, int]]:
    """Высоты здоровых пиров: параллельно и с коротким таймаутом.

    Последовательный опрос 60 пиров с таймаутом 10 с держал BUSY десять
    минут (аудит-11, F-04).
    """
    now = time.time()
    peers = [p for p in (CONFIG.get("peers") or [])
             if _BAD_PEERS.get(p, 0) <= now]
    if not peers:
        return []

    def one(peer):
        try:
            r = _peer_get(f"{peer}/chain/height", timeout=PEER_HEIGHTS_TIMEOUT)
            r.raise_for_status()
            info = r.json()
        except Exception:  # noqa: BLE001
            return None
        if info.get("element") != CONFIG["element"]:
            return None
        try:
            return peer, int(info.get("height", 0))
        except (TypeError, ValueError):
            return None

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=min(8, len(peers))) as ex:
        results = list(ex.map(one, peers))
    return [r for r in results if r is not None]


def catch_up_chain(max_rounds: int = MAX_CATCHUP_ROUNDS) -> dict:
    """
    Догоняет самую длинную цепочку у пиров и повторяет опрос, пока кто-то
    опережает. Пока идёт догон, мастер «занят» (BUSY): новые работы не
    принимаются, воркеры уносят результаты другим мастерам.
    """
    accepted = 0
    rounds = 0
    while rounds < max_rounds:
        # Опрос высот — ДО BUSY: недоступные пиры не должны останавливать
        # выдачу задач (аудит-11, F-04).
        local, _ = _local_head()
        heights = _peer_heights()
        if not heights:
            return {"ok": True, "height": local, "rounds": rounds,
                    "accepted": accepted}
        peer, remote = max(heights, key=lambda x: x[1])
        if remote <= local:
            return {"ok": True, "height": local, "rounds": rounds,
                    "accepted": accepted}

        print(f"[CatchUp] у {peer} высота {remote} > локальной {local} — догоняю")
        BUSY.set()
        try:
            res = sync_from_peer(peer)
        finally:
            BUSY.clear()
        rounds += 1
        accepted += res.get("accepted", 0)
        budget_hit = any("бюджет пересчёта" in str(e)
                         for e in (res.get("errors") or []))
        if budget_hit:
            # Это наш лимит, а не вина пира: в карантин не отправляем.
            print(f"[CatchUp] {peer}: бюджет пересчёта исчерпан — "
                  f"догон отложен, пир не в карантине")
            break
        if not res.get("ok") or res.get("accepted", 0) == 0:
            _BAD_PEERS[peer] = time.time() + BAD_PEER_COOLDOWN
            print(f"[CatchUp] {peer} не догнан ({res.get('errors')}), "
                  f"исключаю на {BAD_PEER_COOLDOWN} с")

    local, _ = _local_head()
    return {"ok": False, "height": local, "rounds": rounds,
            "accepted": accepted}


def _announce_to_peers(height: int):
    for peer in list(CONFIG.get("peers") or []):
        try:
            _peer_post(f"{_normalize_peer(peer)}/chain/announce",
                       json_body={"height": height, "element": CONFIG["element"]},
                       timeout=5)
        except Exception:  # noqa: BLE001
            pass


class TxSubmit(BaseModel):
    tx: dict


def _tx_shape_problem(tx: dict) -> str | None:
    """Дешёвая проверка ФОРМЫ транзакции до чтения цепочки.

    validate_tx() требует UTXO, а его построение — самая дорогая часть
    /tx/submit. Мусор (не тот тип, нет входов, сумма строкой) отбивается
    здесь, не доходя до диска.
    """
    if not isinstance(tx, dict):
        return "tx — не объект"
    # Только известные поля: «pad» на 8 МБ меняет txid и раздувает блок
    # (аудит-11, F-01).
    shape = chain_mod.tx_shape_problems(tx)
    if shape:
        return "; ".join(shape[:2])
    if tx.get("type") != "transfer":
        return "транзакция не transfer"
    inputs = tx.get("inputs")
    if not isinstance(inputs, list) or not inputs:
        return "нет входов"
    if len(inputs) > chain_mod.MAX_INPUTS_PER_TX:
        return f"входов больше разумного ({len(inputs)})"
    for i in inputs:
        if not isinstance(i, dict):
            return "вход — не объект"
        tid = i.get("txid")
        if not isinstance(tid, str) or not re.fullmatch(r"[0-9a-f]{64}", tid):
            return "txid входа — не 64 hex"
        if type(i.get("vout")) is not int or i["vout"] < 0:
            return "vout входа — не целое >= 0"
    # Тело tx уходит в мемпул и в блок как есть: произвольное поле-«padding»
    # до 8 МБ раздувало память и mempool.json (аудит-10, M3).
    try:
        size = len(json.dumps(tx, separators=(",", ":")))
    except (TypeError, ValueError):
        return "tx не сериализуется"
    if size > chain_mod.MAX_TX_BYTES:
        return f"tx больше {chain_mod.MAX_TX_BYTES} байт ({size})"
    outputs = tx.get("outputs")
    if not isinstance(outputs, list) or not outputs:
        return "нет выходов"
    if len(outputs) > chain_mod.MAX_OUTPUTS_PER_TX:
        return f"выходов больше разумного ({len(outputs)})"
    for o in outputs:
        if not isinstance(o, dict):
            return "выход — не объект"
        if type(o.get("value")) is not int:
            return "сумма выхода — не целое"
        policy_problems = chain_mod.policy_problems(o.get("policy"))
        if policy_problems:
            return policy_problems[0]
    return None


@app.post("/tx/submit")
def tx_submit(req: TxSubmit, request: Request = None):
    if request is not None and not _ip_rate_ok(
            "tx", _client_ip(request), TX_SUBMIT_PER_MIN):
        raise HTTPException(status_code=429,
                            detail=f"слишком много транзакций: не больше "
                                   f"{TX_SUBMIT_PER_MIN} в минуту с одного IP")
    if BUSY.is_set():
        return {"status": "busy", "reason": "master is syncing"}
    tx = dict(req.tx or {})
    shape = _tx_shape_problem(tx)
    if shape:
        return {"status": "rejected", "reason": shape}
    # Реплей уже известной tx не должен заново проверять 512 подписей
    # (аудит-17, M-1).
    known_tid = chain_mod.txid_of(tx)
    with MEMPOOL_LOCK:
        if known_tid in MEMPOOL and MEMPOOL[known_tid] == tx:
            return {"status": "accepted", "txid": known_tid}
    conf = int(CONFIG.get("coinbase_confirmations", chain_mod.DEFAULT_CONFIRMATIONS))
    # Вид, а не словарь: на /tx/submit нужны выходы только этой транзакции.
    utxo = chain_mod.utxo_view(CONFIG["output_dir"])
    ok, problems = chain_mod.validate_tx(tx, CONFIG["output_dir"],
                                         confirmations=conf, utxo=utxo)
    if not ok:
        return {"status": "rejected", "reason": "; ".join(problems[:5])}

    canonical = chain_mod.txid_of(tx)
    if tx.get("txid") and tx["txid"] != canonical:
        return {"status": "rejected", "reason": "txid не совпадает с телом"}
    tx["txid"] = canonical
    tid = canonical
    fee = chain_mod.tx_fee_safe(tx, utxo)
    fee = 0 if fee is None else fee
    keys = _tx_input_keys(tx)

    evicted = None
    with MEMPOOL_LOCK:
        # 1) Конфликт (тот же вход): заменить можно только более дорогой tx.
        clash = [t for t, other in MEMPOOL.items()
                 if other is not tx and (_tx_input_keys(other) & keys)]
        if clash:
            old_fee = 0
            for t in clash:
                f = chain_mod.tx_fee_safe(MEMPOOL[t], utxo)
                old_fee += max(0, f or 0)
            if fee <= old_fee:
                return {"status": "rejected",
                        "reason": f"замена только дороже: конфликтующая "
                                  f"комиссия {old_fee}, ваша {fee}"}

        # 2) Лимит размера: вытесняем самую дешёвую, если новая дороже.
        #    Конфликты уйдут сами — их не считаем и не выбираем жертвой.
        # Лимиты: по числу И по байтам. Вытесняем самые дешёвые, пока новая
        # не влезет; конфликтующие уйдут сами (аудит-13, M-2).
        size = chain_mod.tx_wire_size(tx)
        evicted = None
        while tid not in MEMPOOL and (
                len(MEMPOOL) - len(clash) >= MEMPOOL_MAX_TX
                or _mempool_bytes_locked() + size > MEMPOOL_MAX_BYTES):
            cheapest_tid, cheapest_fee = None, None
            for t, other in MEMPOOL.items():
                if t in clash:
                    continue
                f = chain_mod.tx_fee_safe(other, utxo)
                f = -1 if f is None else f
                if cheapest_fee is None or f < cheapest_fee:
                    cheapest_tid, cheapest_fee = t, f
            if cheapest_tid is None or fee <= cheapest_fee:
                return {"status": "rejected",
                        "reason": f"мемпул полон: минимальная комиссия "
                                  f"{cheapest_fee}, ваша {fee}"}
            _mempool_drop_locked(cheapest_tid)
            evicted = cheapest_tid

        for t in clash:
            _mempool_drop_locked(t)
        _mempool_put_locked(tid, tx)

    _save_mempool()
    if clash:
        print(f"[Master] мемпул: {len(clash)} конфликтующих tx заменено "
              f"более дорогой {tid[:12]}…")
    if evicted:
        print(f"[Master] мемпул: вытеснена дешёвая tx {evicted[:12]}… "
              f"(комиссия новой {fee})")
    print(f"[Master] 📥 tx {tid[:12]}… принята в мемпул (комиссия {fee})")
    return {"status": "accepted", "txid": tid}


@app.get("/tx/mempool")
def tx_mempool(request: Request = None, full: int = 0):
    """Мемпул: по умолчанию только txid (публично), тела — с loopback.

    Полные тела всех tx — усилитель памяти: при мемпуле в сотни МБ любой
    незалогиненный клиент получал копию (аудит-11, F-07).
    """
    if request is not None and not _ip_rate_ok(
            "mempool", _client_ip(request), CHAIN_READ_PER_MIN):
        raise HTTPException(status_code=429,
                            detail=f"слишком много запросов: не больше "
                                   f"{CHAIN_READ_PER_MIN} в минуту")
    with MEMPOOL_LOCK:
        txs = [dict(tx) for tx in MEMPOOL.values()]
    txs.sort(key=lambda t: t.get("txid") or "")
    out = {"count": len(txs), "txids": [t.get("txid") for t in txs]}
    # Локальность проверяется тем же _is_loopback_client, что и везде: иначе
    # за same-host прокси полные тела мемпула уходили внешнему клиенту
    # (аудит-19, L-03).
    local = True if request is None else _is_loopback_client(request)
    if full and local:
        out["txs"] = txs
    return out


@app.get("/work/height")
def work_height(element: str, request: Request = None):
    """
    Публичная справка: «поддерживаешь элемент, какая высота цепочки?».

    Воркера здесь НЕ регистрируем: worker_id без подписи — это бесплатное
    право на DFT-прогоны за счёт мастера. Доставка готового результата
    другому мастеру: POST /register-worker (с подписью) → /submit-result ready.
    """
    if request is not None and not _ip_rate_ok(
            "height", _client_ip(request), CHAIN_READ_PER_MIN):
        raise HTTPException(status_code=429,
                            detail=f"слишком много запросов: не больше "
                                   f"{CHAIN_READ_PER_MIN} в минуту")
    if element != CONFIG["element"]:
        raise HTTPException(status_code=404,
                            detail=f"элемент {element} не поддерживается")
    if BUSY.is_set():
        return {"status": "busy", "reason": "master is syncing"}
    h, sha = _local_head()
    return {"status": "ok", "element": element, "height": h,
            "head_sha256": sha}


@app.get("/peers")
def peers_public(request: Request = None):
    """
    Публичный список адресов мастеров — то, что нужно воркерам для gossip.
    Секрета нет: ровно эти URL мастер и так сообщает воркерам.
    """
    if request is not None and not _ip_rate_ok(
            "peers", _client_ip(request), PEERS_PER_MIN):
        raise HTTPException(status_code=429,
                            detail=f"слишком много запросов: не больше "
                                   f"{PEERS_PER_MIN} в минуту")
    height, _sha = _local_head()
    peers = [str(p) for p in (CONFIG.get("peers") or []) if str(p).strip()]
    return {"element": CONFIG["element"], "height": height, "peers": peers}


@app.get("/get_masters")
def get_masters(request: Request = None, element: str | None = None,
                limit: int = 8):
    """Живые мастера для воркеров и пиров (gossip/Gnutella-подобный обмен).

    Отдаём только тех, кто ответил на пинг не позже PEER_ALIVE_SEC, свежих —
    первыми. Воркер — клиент без порта, поэтому узнавать мастеров ему больше
    негде.
    """
    if request is not None and not _ip_rate_ok(
            "get_masters", _client_ip(request), PEERS_PER_MIN):
        raise HTTPException(status_code=429,
                            detail=f"слишком много запросов: не больше "
                                   f"{PEERS_PER_MIN} в минуту")
    if element and element != CONFIG["element"]:
        raise HTTPException(status_code=404,
                            detail=f"элемент {element} не поддерживается")
    now = time.time()
    alive = [p for p in (CONFIG.get("peers") or [])
             if _peer_is_alive(p, now)]
    with _PEER_STATE_LOCK:
        alive.sort(key=lambda p: -float(
            (_PEER_STATE.get(_peer_key(p)) or {}).get("last_ok") or 0.0))
    limit = max(1, min(int(limit or 8), 32))
    h, _sha = _local_head()
    return {"element": CONFIG["element"], "height": h,
            "masters": alive[:limit]}


@app.get("/chain/height")
def chain_height(request: Request = None):
    # Без лимита 300 запросов держали индекс (аудит-19, H-02).
    if request is not None and not _ip_rate_ok(
            "height", _client_ip(request), CHAIN_READ_PER_MIN):
        raise HTTPException(status_code=429,
                            detail=f"слишком много запросов: не больше "
                                   f"{CHAIN_READ_PER_MIN} в минуту")
    h, sha = _local_head()
    return {"element": CONFIG["element"], "height": h, "head_sha256": sha}


@app.get("/chain/block/{seq}")
def chain_block(seq: int, request: Request = None):
    if request is not None and not _ip_rate_ok(
            "chain", _client_ip(request), CHAIN_READ_PER_MIN):
        raise HTTPException(status_code=429,
                            detail=f"слишком много запросов: не больше "
                                   f"{CHAIN_READ_PER_MIN} в минуту")
    from fastapi.responses import FileResponse
    for b in chain_mod.list_blocks(CONFIG["output_dir"]):
        if b["seq"] == seq:
            try:
                size = os.path.getsize(b["path"])
            except OSError:
                size = 0
            if request is not None and not _bytes_rate_ok(
                    "block", _client_ip(request), size):
                raise HTTPException(status_code=429,
                                    detail="слишком много байт цепочки в минуту")
            return FileResponse(b["path"], media_type="application/zip", filename=b["name"])
    raise HTTPException(status_code=404, detail="block not found")


@app.get("/chain/blob/{sha}")
def chain_blob(sha: str, request: Request = None):
    if request is not None and not _ip_rate_ok(
            "blob", _client_ip(request), CHAIN_READ_PER_MIN):
        raise HTTPException(status_code=429,
                            detail=f"слишком много запросов: не больше "
                                   f"{CHAIN_READ_PER_MIN} в минуту")
    from fastapi.responses import FileResponse
    if not re.fullmatch(r"[0-9a-f]{64}", sha):
        raise HTTPException(status_code=400, detail="bad sha256")
    # Раздаём только то, на что ссылается принятый блок: иначе узел
    # превращается в файлообменник для скачанного из редиректа (H-01).
    with _BLOB_LOCK:
        used = f"blobs/{sha}.wfn" in _BLOB_USED
    if not used:
        raise HTTPException(status_code=404, detail="blob not found")
    path = os.path.join(chain_mod.blobs_dir(CONFIG["output_dir"]), f"{sha}.wfn")
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail="blob not found")
    if request is not None:
        try:
            size = os.path.getsize(path)
        except OSError:
            size = 0
        if not _bytes_rate_ok("blob", _client_ip(request), size):
            raise HTTPException(status_code=429,
                                detail="слишком много байт состояния в минуту")
    return FileResponse(path, media_type="application/octet-stream")


class Announce(BaseModel):
    height: int
    element: str | None = None


# ---------- синхронизация: один поток, не чаще раза в N секунд ----------
# /chain/announce без auth: раньше каждый запрос поднимал свой поток синка,
# и 300 запросов за секунду давали 301 поток с сокетами к «чёрной дыре».
ANNOUNCE_MIN_INTERVAL = 3.0
_ANNOUNCE_LOCK = threading.Lock()
_ANNOUNCE_LAST = 0.0
_SYNC_ACTIVE = threading.Event()


def _start_sync(reason: str) -> bool:
    """Запускает sync_all_peers в одном потоке (single-flight + кулдаун)."""
    global _ANNOUNCE_LAST
    now = time.time()
    with _ANNOUNCE_LOCK:
        if _SYNC_ACTIVE.is_set() or now - _ANNOUNCE_LAST < ANNOUNCE_MIN_INTERVAL:
            return False
        _ANNOUNCE_LAST = now
        _SYNC_ACTIVE.set()

    def run():
        try:
            sync_all_peers()
        finally:
            _SYNC_ACTIVE.clear()

    threading.Thread(target=run, daemon=True, name=f"sync:{reason}").start()
    return True


@app.post("/chain/announce")
def chain_announce(a: Announce, request: Request = None):
    if request is not None and not _ip_rate_ok(
            "announce", _client_ip(request), CHAIN_READ_PER_MIN):
        raise HTTPException(status_code=429,
                            detail=f"слишком много анонсов: не больше "
                                   f"{CHAIN_READ_PER_MIN} в минуту")
    if a.element and a.element != CONFIG["element"]:
        return {"ok": False, "reason": "element mismatch"}
    local, _ = _local_head()
    started = False
    if a.height > local:
        started = _start_sync("announce")
    return {"ok": True, "local": local, "sync_started": started}


# =====================================================================
# АДМИН-API ДЛЯ master-cli.py (управление работающим мастером)
# =====================================================================
ADMIN_TOKEN = os.environ.get("MASTER_ADMIN_TOKEN", "").strip()
ADMIN_SETTINGS = {
    "verbose_cp2k": bool,
    "atom_diameter": float,
    # coinbase_confirmations — настройка кошелька (wallet.py --set-confirmations),
    # не мастера: из админ-API убрана.
}


def _check_admin(token: str | None = None):
    """Совместимость: доступ уже ограничен middleware (только localhost)."""
    return None


def _persist_config_value(key: str, value):
    """Сохраняет значение в src/config.json, не ломая формат {value, help}."""
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        raw = json.load(f)
    entry = raw.get(key)
    if isinstance(entry, dict) and "value" in entry:
        entry["value"] = value
    else:
        raw[key] = {"value": value, "help": "изменено через master-cli"}
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(raw, f, ensure_ascii=False, indent=2)


class ConfigUpdate(BaseModel):
    key: str
    value: object


@app.get("/admin/status")
def admin_status(token: str | None = None):
    _check_admin(token)
    with task_queue_lock:
        active_by_worker = {info["worker_id"]: sid for sid, info in active_tasks.items()}
        workers = []
        for wid, rec in sorted(registered_workers.items()):
            sid = active_by_worker.get(wid)
            workers.append({
                "worker_id": wid,
                "name": rec.get("name"),
                "pubkey": (rec.get("pubkey_hash") or "")[:16],
                "active_task": sid,
                "age_sec": (round(time.time() - active_tasks[sid]["time_sent"], 1)
                            if sid else None),
                "last_seen_sec": (round(time.time() - rec["last_seen"], 1)
                                  if rec.get("last_seen") else None),
            })
        return {
            "paused": PAUSED,
            "element": CONFIG["element"],
            "potential": CONFIG["potential"],
            "pending": len(pending_tasks),
            "active": len(active_tasks),
            "verifying": len(verifying_tasks),
            "completed": len(completed_tasks),
            "failed": len(failed_tasks),
            "workers": workers,
            "config": {k: CONFIG.get(k) for k in ADMIN_SETTINGS},
        }


@app.get("/admin/config")
def admin_config_list(token: str | None = None):
    _check_admin(token)
    return {k: {"value": CONFIG.get(k), "type": t.__name__} for k, t in ADMIN_SETTINGS.items()}


@app.post("/admin/config")
def admin_config_set(update: ConfigUpdate, token: str | None = None):
    _check_admin(token)
    key = update.key
    if key not in ADMIN_SETTINGS:
        raise HTTPException(status_code=400,
                            detail=f"Нельзя менять {key!r}; доступно: {sorted(ADMIN_SETTINGS)}")
    try:
        if ADMIN_SETTINGS[key] is bool:
            if isinstance(update.value, str):
                value = update.value.strip().lower() in ("1", "true", "yes", "on")
            else:
                value = bool(update.value)
        else:
            value = ADMIN_SETTINGS[key](update.value)
    except (TypeError, ValueError) as e:
        raise HTTPException(status_code=400, detail=f"Неверное значение: {e}")

    if key == "atom_diameter":
        # Та же канонизация, что при записи блока (3 знака, усечение),
        # иначе следующий блок молча разошёлся бы с цепочкой.
        try:
            value = consensus.canonical_diameter(value)
        except (ValueError, ArithmeticError) as e:
            raise HTTPException(status_code=400, detail=f"atom_diameter: {e}")

    CONFIG[key] = value
    _persist_config_value(key, value)
    print(f"[Master] ⚙ настройка {key} = {value!r} (изменена через admin API)")
    return {"status": "ok", "key": key, "value": value}


@app.post("/admin/pause")
def admin_pause(token: str | None = None):
    global PAUSED
    _check_admin(token)
    PAUSED = True
    print("[Master] ⏸ выдача задач приостановлена (master-cli pause)")
    return {"status": "ok", "paused": True}


@app.post("/admin/resume")
def admin_resume(token: str | None = None):
    global PAUSED
    _check_admin(token)
    PAUSED = False
    print("[Master] ▶ выдача задач возобновлена (master-cli resume)")
    return {"status": "ok", "paused": False}


@app.get("/admin/chain")
def admin_chain(verify: bool = False, token: str | None = None):
    _check_admin(token)
    element = CONFIG["element"]
    blocks = chain_mod.list_blocks(CONFIG["output_dir"])
    result = {
        "element": element,
        # list_blocks отдаёт "system" (слаг цепочки), а не "element":
        # ключ "element" давал KeyError на первой же высоте (аудит-7, L5).
        "blocks": [{k: b[k] for k in ("seq", "system", "n_atoms", "name")}
                   for b in blocks],
    }
    if verify:
        result["chain"] = chain_mod.verify_chain(
            CONFIG["output_dir"], element,
            multiplicity_check=lambda n: _effective_multiplicity(n, CONFIG))
    return result


class PeerAdd(BaseModel):
    url: str


def _persist_peers(peers: list[str]):
    with open(CONFIG["peers_file"], "w", encoding="utf-8") as f:
        json.dump(peers, f, ensure_ascii=False, indent=2)


@app.get("/admin/peers")
def admin_peers(token: str | None = None):
    _check_admin(token)
    return {"peers": list(CONFIG.get("peers") or []), "height": _local_head()[0]}


@app.post("/admin/peers")
def admin_peer_add(req: PeerAdd, token: str | None = None):
    _check_admin(token)
    url = _normalize_peer(req.url)
    if not url:
        raise HTTPException(status_code=400, detail="пустой url")
    import netpolicy
    # URL приходит из панели/CLI, но мастер потом сам ходит по нему: фильтр
    # схемы и адресов (link-local/метаданные) — обязателен, плюс просим
    # доказать ключ узла, если он сейчас доступен (аудит-10, M6).
    if not netpolicy.url_allowed(url):
        raise HTTPException(status_code=400,
                            detail="адрес пира недопустим (только http(s), "
                                   "без link-local/метаданных)")
    from urllib.parse import urlparse
    host = urlparse(url).hostname or ""
    if host not in ("127.0.0.1", "localhost", "::1") and not _peer_is_master(url):
        raise HTTPException(status_code=400,
                            detail="по адресу не отвечает мастер с подписью "
                                   "ключа узла")
    peers = list(CONFIG.get("peers") or [])
    if url not in peers:
        peers.append(url)
        CONFIG["peers"] = peers
        _persist_peers(peers)
    print(f"[Master] + пир {url}")
    return {"status": "ok", "peers": peers}


@app.delete("/admin/peers")
def admin_peer_del(url: str, token: str | None = None):
    _check_admin(token)
    target = _normalize_peer(url)
    peers = [p for p in (CONFIG.get("peers") or [])
             if _normalize_peer(p) != target]
    CONFIG["peers"] = peers
    _persist_peers(peers)
    print(f"[Master] − пир {target}")
    return {"status": "ok", "peers": peers}


@app.post("/admin/sync")
def admin_sync(token: str | None = None):
    _check_admin(token)
    return {"catch_up": catch_up_chain()}


@app.get("/admin/keys")
def admin_keys(token: str | None = None):
    _check_admin(token)
    wallet = CONFIG["wallet"]
    keys = wallet.keys()
    current = wallet.latest_key()
    return {"current": current["id"] if current else None,
            "count": len(keys), "keys": keys}


@app.post("/admin/keys/new")
def admin_keys_new(token: str | None = None):
    _check_admin(token)
    key = CONFIG["wallet"].add_key()
    print(f"[Master] 🔑 новый ключ #{key['id']}: {key['address']}")
    return {"status": "ok", "key": key}


class PasswordChange(BaseModel):
    old: str
    new: str


@app.post("/admin/passwd")
def admin_passwd(req: PasswordChange, token: str | None = None):
    _check_admin(token)
    try:
        CONFIG["wallet"].change_password(req.old, req.new)
    except wallet_store.WalletError as e:
        raise HTTPException(status_code=400, detail=str(e))
    print("[Master] 🔐 пароль мастера изменён")
    return {"status": "ok"}


@app.get("/admin/balances")
def admin_balances(token: str | None = None):
    _check_admin(token)
    master_addresses = CONFIG["wallet"].addresses()
    conf = int(CONFIG.get("coinbase_confirmations", chain_mod.DEFAULT_CONFIRMATIONS))
    all_bal = chain_mod.balances(CONFIG["output_dir"], None, conf)
    return {
        "confirmations": conf,
        "master": {a: b for a, b in all_bal.items() if a in master_addresses},
        "workers": {a: b for a, b in all_bal.items() if a not in master_addresses},
    }


def run_fastapi_server(port: int):
    uvicorn.run(app, host=MASTER_BIND, port=port, log_level="warning")

# ---------- main ----------
def main():
    install_tee_logger()
    if ADMIN_TOKEN:
        # Админ-токен идёт по открытому HTTP: в LAN его можно перехватить.
        # Полноценное решение — TLS или конверт (см. AUDIT §31/L-04).
        print("[main] ! MASTER_ADMIN_TOKEN задан: /admin принимает X-Admin-Token "
              "по открытому HTTP. Держите узел в доверенной сети или ставьте TLS.")
    install_signal_handlers()
    write_pid()
    write_status("running")

    exit_code = 0
    final_state = "finished"
    try:
        _main_impl()
    except _Terminated as e:
        print(f"\n[main] Остановлено: {e}")
        exit_code = 130
        final_state = "stopped"
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else 1
        exit_code = code
        final_state = "failed" if code != 0 else "finished"
        raise
    except Exception as e:
        print(f"\n[main] Ошибка: {e}")
        traceback.print_exc()
        exit_code = 1
        final_state = "failed"
    finally:
        try:
            print("\n[main] Формирую архив артефактов...")
            archive_maker.make_artifacts_archive(CONFIG)
        except Exception as e:
            print(f"[main] Ошибка при упаковке: {e}")
        try:
            _save_mempool(force=True)
        except Exception:  # noqa: BLE001
            pass
        remove_pid()
        write_status(final_state, exit_code=exit_code)
        restore_std_logger()


def _main_impl():
    global pending_tasks

    # До всего остального: без шифрования не открываемся в сеть (аудит, H1).
    _check_secure_transport()

    args = get_args()
    # Порт: --port важнее, иначе из config.json, иначе 8000
    port = args.port
    _master_password.override = args.password
    if args.password:
        print("[Master] ⚠ пароль передан в --password: он виден в ps и "
              "/proc/<pid>/cmdline. Используйте MASTER_PASSWORD.")

    global CONFIG, pending_tasks, LOG_FILE, PID_FILE, STATUS_FILE, ARCHIVE_FILE
    results_dir = args.results_dir or os.environ.get("MASTER_RESULTS_DIR")
    if results_dir:
        CONFIG = load_config(CONFIG_PATH, results_root=results_dir)
        LOG_FILE = CONFIG["log_file"]
        PID_FILE = CONFIG["pid_file"]
        STATUS_FILE = CONFIG["status_file"]
        ARCHIVE_FILE = CONFIG["archive_file"]
    CONFIG["peers"] = _collect_peers(args)

    # Лимиты узла: config.json -> "cluster" (env важнее). Авто-конкурентность
    # проверок, если явно не задана (R2/R3).
    cluster_info = _apply_cluster_settings()
    print(f"[Master] Кластер: одновременных проверок "
          f"{cluster_info['verify_max_concurrent']}"
          f"{' (авто)' if cluster_info['auto'] else ''}, "
          f"воркеров до {cluster_info['max_registered_workers']}, "
          f"проверок/час на воркера {cluster_info['verify_quota_per_hour']}, "
          f"на узел {cluster_info['ready_quota_total_per_hour']}")

    if port is None:
        port = int(CONFIG.get("port") or 8000)

    print("=" * 60)
    print(f"ЗАПУСК В РЕЖИМЕ СЕРВЕРА (ПОРТ: {port})")
    print(f"Элемент: {CONFIG['element']} | Псевдопотенциал: {CONFIG['potential']} (q={CONFIG['n_valence']})")
    print(f"Мастер раздаёт ТОЛЬКО число атомов — структуру генерирует воркер")
    print(f"Приёмка: один прогон CP2K от -RESTART.wfn, SCF за "
          f"{cp2k_runner.RESTART_VERIFY_SCF} шагов; E/силы/gap/mag — от мастера")
    print(f"Рабочий каталог: {CONFIG['output_dir']}")
    print("=" * 60)

    os.makedirs(CONFIG["output_dir"], exist_ok=True)
    _load_mempool()

    # Кошелёк мастера: --wallet NAME + --password / MASTER_PASSWORD.
    # Кошелёк — самостоятельная сущность и НЕ создаётся на лету: только явно
    # (wallet.py create / кнопка «Создать» в панели). Опечатка в имени не должна
    # молча заводить пустой кошелёк и уводить туда эмиссию.
    conn = wallet_store.open_db(CONFIG["wallet_store_db"])
    CONFIG["wallet_conn"] = conn
    wallet_name = args.wallet or os.environ.get("MASTER_WALLET")
    try:
        wallet = wallet_store.open_wallet(conn, wallet_name, _master_password())
    except wallet_store.WalletError as e:
        print(f"[Master] ✗ {e}")
        sys.exit(2)
    CONFIG["wallet"] = wallet
    mkey = wallet.latest_key()
    print(f"[Master] Кошелёк «{wallet.name}»: адресов {len(wallet.keys())}, "
          f"ключ #{mkey['id']}: {mkey['address']}")
    print(f"[Master] Подтверждений до доступности баланса: "
          f"{CONFIG.get('coinbase_confirmations')}")

    # Проверка цепочки при старте — работаем только с целой цепочкой.
    # Полная (deep) проверка с генерацией геометрии каждого блока на 100k
    # блоков занимает часы; если маркер подтверждает, что цепочка уже
    # проверялась и файлы не менялись, дорогие части пропускаем (аудит-19,
    # M-08). MASTER_VERIFY_FULL=1 форсирует полную проверку.
    force_full = os.environ.get("MASTER_VERIFY_FULL", "").strip().lower() in (
        "1", "true", "yes", "on")
    deep = force_full or not chain_mod.marker_matches(
        CONFIG["output_dir"], CONFIG["element"])
    chk = chain_mod.verify_chain(
        CONFIG["output_dir"], CONFIG["element"],
        multiplicity_check=lambda n: _effective_multiplicity(n, CONFIG),
        deep=deep)
    if not chk["ok"]:
        print("[Master] ✗ цепочка блоков повреждена:")
        for p in chk["problems"][:10]:
            print(f"  - {p}")
        sys.exit(3)
    print(f"[Master] Цепочка блоков: {chk['blocks']} блок(ов), целая")
    with _BLOB_LOCK:
        _BLOB_USED.update(chk.get("used_blobs") or ())
    print(f"[Master] Blobs: используемых {len(_BLOB_USED)}, "
          f"чистка мусора раз в 10 мин")
    if _quarantine_sweep():
        print("[Master] quarantine: старые карантинные блоки удалены")
    # Индекс — производное: сверяем COUNT/SUM UTXO с файлами (O(n), только на
    # старте). Расхождение — перестройка, а не молча неверные балансы.
    try:
        import chain_index as chain_index_mod
        parity = chain_index_mod.assert_parity(CONFIG["output_dir"])
        if parity["ok"]:
            print(f"[Master] Индекс UTXO: {parity['index_count']} выходов — "
                  f"совпадает с файлами (по множеству)")
        else:
            print(f"[Master] ⚠ индекс UTXO расходился с файлами "
                  f"({parity['reason']}) — пересобран из блоков")
    except Exception as e:  # noqa: BLE001
        print(f"[Master] ! сверка индекса не удалась: {e}")

    CONFIG["cp2k_version"] = cp2k_runner.cp2k_version(CONFIG)
    CONFIG["cp2k_build"] = cp2k_runner.cp2k_build(CONFIG)
    print(f"[Master] CP2K {CONFIG['cp2k_version']}")
    _check_cp2k_build()
    _check_chain_chemistry()
    _check_chain_charge()
    _dry_run_cp2k_input()
    if CONFIG["peers"]:
        print(f"[Master] Пиры: {', '.join(CONFIG['peers'])}")
        threading.Thread(target=catch_up_chain, daemon=True).start()

    threading.Thread(target=_watchdog_loop, daemon=True).start()
    threading.Thread(target=_mempool_flush_loop, daemon=True).start()
    threading.Thread(target=_gossip_loop, daemon=True).start()
    threading.Thread(target=_peer_ping_loop, daemon=True).start()
    threading.Thread(target=_blob_gc_loop, daemon=True).start()
    try:
        _export_frames_from_chain()
    except Exception as e:  # noqa: BLE001
        print(f"[Master] ! экспорт кадров из цепочки: {e}")

    # Энергия изолированного атома — один раз, для энергии связи в кадрах
    print("\n" + "=" * 60)
    print("ЭНЕРГИЯ ИЗОЛИРОВАННОГО АТОМА (для энергии связи)")
    print("=" * 60)
    CONFIG["e_isolated_atom"] = None
    per_element = {}
    for sym, cnt in CONFIG["composition"].items():
        piece = dict(CONFIG)
        piece["element"] = sym
        piece["potential"] = cp2k_runner.get_potential(sym)
        piece["isolated_atom_energy_file"] = CONFIG["isolated_atom_energy_files"][sym]
        per_element[sym] = cp2k_runner.calculate_isolated_atom_energy(piece)
    if all(v is not None for v in per_element.values()):
        total = sum(per_element[s] * c for s, c in CONFIG["composition"].items())
        CONFIG["e_isolated_atom"] = total / CONFIG["formula_size"]
        print(f"[Master] E_iso по элементам: {per_element}")
        print(f"[Master] Средняя E_iso на атом: {CONFIG['e_isolated_atom']:.6f} eV")
    else:
        print("[Master] E_iso не посчитана — E_binding в кадрах будет отсутствовать")

    # 1) Постановка задач: мастер НЕ генерирует структуры, только число атомов
    print("\n" + "=" * 60)
    print("ПОСТАНОВКА ЗАДАЧ (без генерации структур мастером)")
    print("=" * 60)

    failed_ids = _load_id_set(CONFIG["failed_ids_file"])
    with task_queue_lock:
        failed_tasks.update(failed_ids)

    _sync_stage("старт")
    stage = CONFIG["_stage_info"]
    print(f"[Master] Расписание: этап {stage['stage']}, кластер n={stage['n_atoms']}, "
          f"{stage['blocks']} блоков на этап (уже сделано {stage['done']})")
    with task_queue_lock:
        print(f"[Server] Очередь заполнена. Всего задач: {len(pending_tasks)}")
    print(f"[Server] Поднимаю FastAPI сервер на http://0.0.0.0:{port} ...")

    server_thread = threading.Thread(target=run_fastapi_server, args=(port,), daemon=True)
    server_thread.start()

    print("\n[Шаг с воркерами] Сервер готов принимать регистрацию и выдавать задачи. Нажмите Ctrl+C для выхода.")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\n[Server] Остановка сервера.")


if __name__ == "__main__":
    main()