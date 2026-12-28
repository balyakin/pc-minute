"""Чистые вычисления отчёта «Минута нагрузки»: типы, интервалы, отметка и пик.

Модуль не зависит от Windows, Tk, psutil и часов: на вход подаются уже
прочитанные снимки, на выходе — неизменяемые строки отчёта.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Iterable, Sequence

DURATION_MS = 60_000
MAX_INTERVAL_MS = 2_500


@dataclass(frozen=True)
class Frame:
    """Один снимок системы, сделанный в рабочем потоке."""

    at_ns: int
    cpu: float  # общий CPU, первый результат потока игнорируется в make_row
    ram: float  # процент занятой физической памяти
    # (pid, created) -> (нормализованное имя, время CPU в секундах)
    processes: dict[tuple[int, float], tuple[str, float]]
    unreadable: int  # процессы, пропущенные при этом чтении


@dataclass(frozen=True)
class Row:
    """Строка отчёта за один интервал между соседними снимками."""

    start_ms: int
    end_ms: int
    cpu: float | None  # None у строки «Пропуск»
    ram: float | None
    top: tuple[tuple[str, float], ...]
    matched: int | None  # число сопоставленных экземпляров до группировки
    unreadable: int | None  # пропущены при чтении правого снимка


def make_row(prev: Frame, cur: Frame, origin_ns: int, cores: int) -> Row:
    """Построить строку интервала между двумя соседними снимками.

    Публичные границы — целые миллисекунды от нуля (момента завершения
    базового снимка), округлённые вниз. Интервал длиннее MAX_INTERVAL_MS
    превращается в «Пропуск»; снимок справа становится новой базой.
    """
    start = (prev.at_ns - origin_ns) // 1_000_000
    end = (cur.at_ns - origin_ns) // 1_000_000
    if not (0 <= start < DURATION_MS and end > start and 1 <= cores <= 64):
        raise ValueError("Нарушена последовательность замеров")
    if end - start > MAX_INTERVAL_MS:
        return Row(start, min(end, DURATION_MS), None, None, (), None, None)

    elapsed_s = (cur.at_ns - prev.at_ns) / 1_000_000_000
    totals: dict[str, float] = defaultdict(float)
    matched = 0
    for key, (name, seconds) in cur.processes.items():
        old = prev.processes.get(key)
        if old is None or old[0] != name or seconds < old[1]:
            continue
        matched += 1
        delta = seconds - old[1]
        if delta > 0:
            totals[name] += delta
    # Доля ограничивается 100 % только у своей группы; избыток другим не
    # перераспределяется. Равные доли упорядочиваются по имени (кодовая
    # точка Unicode, без системной локали).
    shares = [
        (name, min(100.0, used * 100 / (elapsed_s * cores)))
        for name, used in totals.items()
    ]
    shares.sort(key=lambda item: (-item[1], item[0]))
    return Row(start, end, cur.cpu, cur.ram, tuple(shares[:3]), matched, cur.unreadable)


def marked_row(rows: Sequence[Row], mark_ms: int | None) -> Row | None:
    """Найти строку, к которой относится отметка «Момент нажатия».

    Отметка на правой границе принадлежит интервалу слева; отметка 0
    относится к первой строке. Для пропуска возвращается сам пропуск.
    """
    if mark_ms is None:
        return None
    for row in rows:
        if row.start_ms < mark_ms <= row.end_ms or (mark_ms == row.start_ms == 0):
            return row
    return None


def peak_row(rows: Iterable[Row]) -> Row | None:
    """Строка с максимальным общим CPU; при равенстве — самая ранняя."""
    return max(
        (row for row in rows if row.cpu is not None),
        key=lambda row: row.cpu,
        default=None,
    )
