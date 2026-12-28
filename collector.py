"""Сбор системных показателей Windows и ограниченная по времени запись.

Модуль не знает о Tk: он читает счётчики psutil, строит снимки Frame и
выдаёт строки Row через переданную функцию read. В тестах read, отмена и
уведомления подменяются, поэтому настоящая минутная пауза не нужна.
"""

from __future__ import annotations

import math
import ntpath
import time
import unicodedata
from typing import Callable

import psutil

from analysis import DURATION_MS, Frame, Row, make_row

CORES_ERROR = "Для записи нужно от 1 до 64 логических процессоров"


class Cancelled(Exception):
    """Запись отменена пользователем."""


def valid_cores(cores: object) -> bool:
    """Допустимое число логических процессоров: целое от 1 до 64."""
    return (
        isinstance(cores, int)
        and not isinstance(cores, bool)
        and 1 <= cores <= 64
    )


def process_name(raw: str) -> str:
    """Нормализовать имя процесса в базовое имя Windows в нижнем регистре.

    Берётся только последний компонент пути (разделители Windows и «/»),
    удаляются управляющие и форматирующие символы (включая двунаправленное
    форматирование), пробелы по краям, затем применяется casefold().
    Пустые имена, «.», «..» и имена длиннее 255 символов отбрасываются.
    Нестроковое значение считается непригодным именем.
    """
    if not isinstance(raw, str):
        return ""
    base = ntpath.basename(raw)
    name = "".join(
        c for c in base if not unicodedata.category(c).startswith("C")
    )
    name = name.strip().casefold()
    if name in ("", ".", "..") or len(name) > 255:
        return ""
    return name


def _valid_number(value: object, *, positive: bool) -> bool:
    """Конечное число нужного знака; нечисловое значение — непригодно."""
    try:
        if not math.isfinite(value):  # type: ignore[arg-type]
            return False
        return value > 0 if positive else value >= 0  # type: ignore[operator]
    except TypeError:
        return False


def read_frame(cancel) -> Frame:
    """Прочитать один снимок системы.

    Ошибка отдельного процесса увеличивает unreadable ровно на единицу и не
    прерывает обход. Невозможность перечислить процессы или прочитать общие
    счётчики пробрасывается как ошибка записи. Метка времени берётся
    последним действием.
    """
    values: dict[tuple[int, float], tuple[str, float]] = {}
    unreadable = 0
    for pid in psutil.pids():
        if cancel.is_set():
            raise Cancelled()
        if pid == 0:
            continue
        try:
            proc = psutil.Process(pid)
            with proc.oneshot():
                born = proc.create_time()
                name = process_name(proc.name())
                times = proc.cpu_times()
                used = times.user + times.system
            if (
                not name
                or not _valid_number(born, positive=True)
                or not _valid_number(used, positive=False)
                or not proc.is_running()
            ):
                unreadable += 1
                continue
            values[(pid, born)] = (name, used)
        except (
            psutil.NoSuchProcess,
            psutil.AccessDenied,
            TypeError,
            ValueError,
            OverflowError,
        ):
            # Процесс исчез, отказал в доступе, сменился во время чтения или
            # вернул непригодные значения — ровно один штраф и продолжаем.
            unreadable += 1
    ram = psutil.virtual_memory().percent
    cpu = psutil.cpu_percent(interval=None)
    if not (0 <= ram <= 100 and 0 <= cpu <= 100):
        raise ValueError("Недопустимый системный счётчик")
    return Frame(time.monotonic_ns(), cpu, ram, values, unreadable)


def record(
    cores: int | None,
    read: Callable[[object], Frame],
    cancel,
    notify: Callable[..., None],
) -> tuple[Row, ...]:
    """Снять базовый снимок и вести запись примерно DURATION_MS миллисекунд.

    Каждый следующий снимок делается через одну секунду после завершения
    предыдущего; пропущенные тики не догоняются. notify("started", origin)
    вызывается один раз после базового снимка. Исход сеанса (ready, cancelled,
    error) публикует обёртка потока в app.py.
    """
    if not valid_cores(cores):
        raise ValueError(CORES_ERROR)
    previous = read(cancel)
    origin = previous.at_ns
    if cancel.is_set():
        raise Cancelled()
    notify("started", origin)
    rows = []
    while not cancel.wait(1.0):
        current = read(cancel)
        if cancel.is_set():
            raise Cancelled()
        row = make_row(previous, current, origin, cores)
        rows.append(row)
        if row.end_ms >= DURATION_MS:
            return tuple(rows)
        previous = current
    raise Cancelled()
