"""Тесты чистых вычислений: строки интервалов, отметка и пик."""

import unittest

from analysis import (
    DURATION_MS,
    MAX_INTERVAL_MS,
    Frame,
    Row,
    make_row,
    marked_row,
    peak_row,
)


def sample(at_ms, cpu, ram, entries, unreadable=0):
    """Снимок из контрольного набора: время в миллисекундах от нуля."""
    return Frame(at_ms * 1_000_000, cpu, ram, entries, unreadable)


def frame_ns(at_ns, cpu=10.0, ram=40.0, entries=None, unreadable=0):
    """Снимок с произвольным монотонным временем в наносекундах."""
    return Frame(at_ns, cpu, ram, {} if entries is None else entries, unreadable)


def demo_rows():
    """Контрольная фикстура из §9 ТЗ: отметка 1,500 с даёт вторую строку."""
    editor_a, editor_b = (10, 100.0), (11, 200.0)
    sync, old_pid, new_pid = (30, 300.0), (77, 700.0), (77, 701.0)
    points = [
        sample(0, 0, 50, {editor_a: ("editor.exe", 2), editor_b: ("editor.exe", 1),
                           sync: ("sync.exe", 0), old_pid: ("old.exe", 100)}),
        sample(1000, 62.5, 54, {editor_a: ("editor.exe", 2.5), editor_b: ("editor.exe", 1.5),
                                sync: ("sync.exe", 0.5), new_pid: ("new.exe", 99)}, 1),
        sample(2000, 75, 55, {editor_a: ("editor.exe", 2.75), editor_b: ("editor.exe", 1.75),
                               sync: ("sync.exe", 1.5), new_pid: ("new.exe", 99)}),
        sample(5000, 98, 70, {editor_a: ("editor.exe", 4), sync: ("sync.exe", 2)}),
        sample(6000, 75, 56, {editor_a: ("editor.exe", 4.5), sync: ("sync.exe", 2)}),
    ]
    return tuple(make_row(a, b, points[0].at_ns, 4) for a, b in zip(points, points[1:]))


def check_demo():
    """Проверки контрольного примера; вызывается из unittest и извне."""
    first, second, gap, last = rows = demo_rows()
    assert first.top == (("editor.exe", 25.0), ("sync.exe", 12.5))
    assert (first.matched, first.unreadable) == (3, 1)
    assert second.top == (("sync.exe", 25.0), ("editor.exe", 12.5))
    assert (second.cpu, second.ram, second.matched) == (75, 55, 4)
    assert gap.cpu is None and gap.ram is None and gap.top == ()
    assert last.top == (("editor.exe", 12.5),)
    assert marked_row(rows, None) is None
    assert marked_row(rows, 0) is first and marked_row(rows, 1000) is first
    assert marked_row(rows, 1500) is second and marked_row(rows, 5000) is gap
    assert peak_row(rows) is second


class TestDemoFixture(unittest.TestCase):
    def test_demo(self):
        check_demo()
        first, second, gap, last = demo_rows()
        self.assertEqual((first.start_ms, first.end_ms), (0, 1000))
        self.assertEqual((first.cpu, first.ram), (62.5, 54))
        self.assertEqual((second.start_ms, second.end_ms), (1000, 2000))
        self.assertEqual((gap.start_ms, gap.end_ms), (2000, 5000))
        self.assertIsNone(gap.matched)
        self.assertIsNone(gap.unreadable)
        self.assertEqual((last.start_ms, last.end_ms), (5000, 6000))
        self.assertEqual((last.cpu, last.ram, last.matched, last.unreadable),
                         (75, 56, 2, 0))
        # Повторное использование PID 77 не смешивает old.exe и new.exe.
        self.assertNotIn("old.exe", [name for name, _ in second.top])
        self.assertNotIn("new.exe", [name for name, _ in second.top])
        self.assertEqual(DURATION_MS, 60_000)
        self.assertEqual(MAX_INTERVAL_MS, 2_500)


class TestIntervals(unittest.TestCase):
    def test_boundary_2500_is_measured(self):
        origin = 0
        prev = frame_ns(origin, entries={(1, 1.0): ("a.exe", 0.0)})
        cur = frame_ns(2_500_000_000, cpu=20.0, ram=44.0,
                       entries={(1, 1.0): ("a.exe", 1.0)}, unreadable=2)
        row = make_row(prev, cur, origin, 4)
        self.assertEqual((row.start_ms, row.end_ms), (0, 2500))
        self.assertEqual(row.cpu, 20.0)
        self.assertEqual(row.ram, 44.0)
        self.assertEqual(row.top, (("a.exe", 10.0),))
        self.assertEqual((row.matched, row.unreadable), (1, 2))

    def test_boundary_2501_is_gap(self):
        origin = 0
        prev = frame_ns(origin, entries={(1, 1.0): ("a.exe", 0.0)})
        cur = frame_ns(2_501_000_000, cpu=99.0, ram=88.0,
                       entries={(1, 1.0): ("a.exe", 99.0)}, unreadable=3)
        row = make_row(prev, cur, origin, 4)
        self.assertEqual(row, Row(0, 2501, None, None, (), None, None))
        self.assertIsNone(row.cpu)
        self.assertIsNone(row.ram)
        self.assertIsNone(row.matched)
        self.assertIsNone(row.unreadable)

    def test_zero_negative_and_sub_millisecond_intervals_raise(self):
        origin = 1_000_000_000
        prev = frame_ns(origin)
        for bad_cur in (
            frame_ns(origin),               # ровно ноль
            frame_ns(origin - 1),           # обратный ход
            frame_ns(origin + 999_999),     # меньше миллисекунды: границы совпали
        ):
            with self.assertRaises(ValueError):
                make_row(prev, bad_cur, origin, 4)

    def test_invalid_origin_sequence_and_cores_raise(self):
        with self.assertRaises(ValueError):
            make_row(frame_ns(99), frame_ns(1_000_099), 100, 4)  # начало < 0
        with self.assertRaises(ValueError):
            make_row(frame_ns(60_000_000_000), frame_ns(61_000_000_000),
                     0, 4)  # начало >= 60 000 мс
        for cores in (0, 65, -1):
            with self.assertRaises(ValueError):
                make_row(frame_ns(0), frame_ns(1_000_000_000), 0, cores)
        # Границы 1 и 64 допустимы.
        for cores in (1, 64):
            row = make_row(frame_ns(0), frame_ns(1_000_000_000), 0, cores)
            self.assertEqual(row.end_ms, 1000)

    def test_nonzero_clock_origin_gives_relative_zero(self):
        origin = 5_000_000_000_000
        prev = frame_ns(origin, entries={(1, 1.0): ("a.exe", 0.0)})
        cur = frame_ns(origin + 1_000_000_000, entries={(1, 1.0): ("a.exe", 0.25)})
        row = make_row(prev, cur, origin, 4)
        self.assertEqual((row.start_ms, row.end_ms), (0, 1000))
        self.assertEqual(row.top, (("a.exe", 6.25),))

    def test_millisecond_floor_rounding(self):
        origin = 7_000_000_000
        prev = frame_ns(origin + 999_999)
        cur = frame_ns(origin + 2_000_000)
        row = make_row(prev, cur, origin, 4)
        # (prev-origin)//1e6 == 0, (cur-origin)//1e6 == 2.
        self.assertEqual((row.start_ms, row.end_ms), (0, 2))

    def test_gap_right_snapshot_becomes_new_base(self):
        origin = 0
        base = frame_ns(origin, entries={(1, 1.0): ("a.exe", 0.0)})
        after_gap = frame_ns(5_000_000_000, cpu=98.0, ram=70.0,
                             entries={(1, 1.0): ("a.exe", 5.0)})
        nxt = frame_ns(6_000_000_000, cpu=30.0, ram=60.0,
                       entries={(1, 1.0): ("a.exe", 6.0)})
        gap = make_row(base, after_gap, origin, 4)
        self.assertIsNone(gap.cpu)
        self.assertEqual((gap.start_ms, gap.end_ms), (0, 5000))
        row = make_row(after_gap, nxt, origin, 4)
        self.assertEqual((row.start_ms, row.end_ms), (5000, 6000))
        self.assertEqual(row.cpu, 30.0)
        self.assertEqual(row.top, (("a.exe", 25.0),))
        self.assertEqual(row.matched, 1)

    def test_gap_clipped_to_duration_but_last_measured_row_not_clipped(self):
        origin = 0
        base = frame_ns(0)
        # Пропуск, начинающийся до минуты и заканчивающийся после неё.
        gap = make_row(frame_ns(59_100_000_000), frame_ns(92_000_000_000), origin, 4)
        self.assertEqual((gap.start_ms, gap.end_ms), (59100, 60000))
        self.assertIsNone(gap.cpu)
        # Пропуск целиком до минуты не обрезается.
        gap2 = make_row(frame_ns(10_000_000_000), frame_ns(13_000_000_000), origin, 4)
        self.assertEqual((gap2.start_ms, gap2.end_ms), (10000, 13000))
        # Последняя корректная строка сохраняет фактический конец 60 300 мс.
        prev = frame_ns(59_100_000_000, entries={(1, 1.0): ("a.exe", 1.0)})
        cur = frame_ns(60_300_000_000, cpu=12.0, ram=34.0,
                       entries={(1, 1.0): ("a.exe", 1.2)})
        last = make_row(prev, cur, origin, 4)
        self.assertEqual((last.start_ms, last.end_ms), (59100, 60300))
        self.assertEqual((last.cpu, last.ram), (12.0, 34.0))
        self.assertAlmostEqual(last.top[0][1], 0.2 * 100 / (1.2 * 4))
        # База без процессов не должна ронять создание пропуска.
        self.assertIsNotNone(base)


class TestMatchingAndRanking(unittest.TestCase):
    def test_pid_reuse_name_change_and_decrease_are_not_matched(self):
        prev = frame_ns(0, entries={
            (77, 700.0): ("old.exe", 100.0),
            (10, 1.0): ("renamed.exe", 1.0),
            (11, 1.0): ("down.exe", 2.0),
            (12, 1.0): ("zero.exe", 3.0),
        })
        cur = frame_ns(1_000_000_000, entries={
            (77, 701.0): ("new.exe", 99.0),      # новый экземпляр с тем же PID
            (10, 1.0): ("other.exe", 2.0),       # имя изменилось
            (11, 1.0): ("down.exe", 1.5),        # счётчик уменьшился
            (12, 1.0): ("zero.exe", 3.0),        # нулевой прирост
        })
        row = make_row(prev, cur, 0, 4)
        self.assertEqual(row.matched, 1)
        self.assertEqual(row.top, ())
        # new.exe появится в рейтинге только со следующего снимка.
        nxt = frame_ns(2_000_000_000, entries={
            (77, 701.0): ("new.exe", 99.5),
            (12, 1.0): ("zero.exe", 3.0),
        })
        row2 = make_row(cur, nxt, 0, 4)
        self.assertEqual(row2.matched, 2)
        self.assertEqual(row2.top, (("new.exe", 12.5),))

    def test_instances_are_grouped_before_sorting(self):
        prev = frame_ns(0, entries={
            (1, 1.0): ("a.exe", 0.0),
            (2, 1.0): ("a.exe", 0.0),
            (3, 1.0): ("b.exe", 0.0),
            (4, 1.0): ("c.exe", 0.0),
            (5, 1.0): ("d.exe", 0.0),
        })
        cur = frame_ns(1_000_000_000, entries={
            (1, 1.0): ("a.exe", 0.5),
            (2, 1.0): ("a.exe", 0.5),
            (3, 1.0): ("b.exe", 1.0),
            (4, 1.0): ("c.exe", 1.0),
            (5, 1.0): ("d.exe", 1.0),
        })
        row = make_row(prev, cur, 0, 4)
        self.assertEqual(row.matched, 5)
        # Четыре имени с равной долей 25,0 %: в тройке первые три по имени.
        self.assertEqual(row.top, (("a.exe", 25.0), ("b.exe", 25.0), ("c.exe", 25.0)))

    def test_share_capped_at_100_per_group_without_redistribution(self):
        prev = frame_ns(0, entries={
            (1, 1.0): ("a.exe", 0.0),
            (2, 1.0): ("b.exe", 0.0),
            (3, 1.0): ("c.exe", 0.0),
        })
        cur = frame_ns(1_000_000_000, entries={
            (1, 1.0): ("a.exe", 10.0),   # 1000 % -> 100,0 %
            (2, 1.0): ("b.exe", 8.0),    # 800 % -> 100,0 %
            (3, 1.0): ("c.exe", 0.5),    # 50 % остаётся 50,0 %
        })
        row = make_row(prev, cur, 0, 1)
        self.assertEqual(row.top, (("a.exe", 100.0), ("b.exe", 100.0), ("c.exe", 50.0)))

    def test_empty_dicts_and_zero_increment(self):
        row = make_row(frame_ns(0), frame_ns(1_000_000_000), 0, 4)
        self.assertEqual(row.matched, 0)
        self.assertEqual(row.top, ())
        self.assertEqual((row.cpu, row.ram), (10.0, 40.0))

        prev = frame_ns(0, entries={(1, 1.0): ("a.exe", 2.0)})
        cur = frame_ns(1_000_000_000, entries={(1, 1.0): ("a.exe", 2.0)})
        row2 = make_row(prev, cur, 0, 4)
        self.assertEqual(row2.matched, 1)
        self.assertEqual(row2.top, ())

    def test_frames_are_frozen(self):
        frame = frame_ns(0, entries={})
        with self.assertRaises(Exception):
            frame.cpu = 1.0  # type: ignore[misc]
        row = Row(0, 1000, 1.0, 2.0, (), 0, 0)
        with self.assertRaises(Exception):
            row.cpu = 5.0  # type: ignore[misc]


class TestMarkedAndPeak(unittest.TestCase):
    def setUp(self):
        self.rows = demo_rows()
        self.first, self.second, self.gap, self.last = self.rows

    def test_marked_row_boundaries(self):
        self.assertIsNone(marked_row(self.rows, None))
        self.assertIsNone(marked_row(self.rows, -1))
        self.assertIs(marked_row(self.rows, 0), self.first)
        self.assertIs(marked_row(self.rows, 1), self.first)
        self.assertIs(marked_row(self.rows, 999), self.first)
        # Отметка на правой границе принадлежит строке слева.
        self.assertIs(marked_row(self.rows, 1000), self.first)
        self.assertIs(marked_row(self.rows, 1001), self.second)
        self.assertIs(marked_row(self.rows, 1500), self.second)
        self.assertIs(marked_row(self.rows, 2000), self.second)
        self.assertIs(marked_row(self.rows, 2001), self.gap)
        self.assertIs(marked_row(self.rows, 3500), self.gap)
        self.assertIs(marked_row(self.rows, 5000), self.gap)
        self.assertIs(marked_row(self.rows, 5001), self.last)
        self.assertIs(marked_row(self.rows, 6000), self.last)
        self.assertIsNone(marked_row(self.rows, 6001))

    def test_marked_row_zero_requires_first_row_starting_at_zero(self):
        rows = (Row(10, 20, 1.0, 2.0, (), 0, 0),)
        # Ноль — специальная отметка только для первой строки с началом 0;
        # левая граница обычной строки ей не принадлежит.
        self.assertIsNone(marked_row(rows, 0))
        self.assertIsNone(marked_row(rows, 10))
        self.assertIs(marked_row(rows, 11), rows[0])
        self.assertIs(marked_row(rows, 20), rows[0])

    def test_peak_earliest_on_tie_and_zero_is_valid(self):
        gap = Row(0, 1000, None, None, (), None, None)
        zero_early = Row(1000, 2000, 0.0, 10.0, (), 0, 0)
        zero_late = Row(2000, 3000, 0.0, 20.0, (), 0, 0)
        rows = (gap, zero_early, zero_late)
        self.assertIs(peak_row(rows), zero_early)
        self.assertIsNone(peak_row((gap,)))

        equal_early = Row(0, 1000, 50.0, 1.0, (), 0, 0)
        equal_late = Row(1000, 2000, 50.0, 2.0, (), 0, 0)
        self.assertIs(peak_row((equal_early, equal_late)), equal_early)
        self.assertIs(peak_row((equal_late, equal_early)), equal_late)

    def test_peak_skips_gap_with_higher_raw_cpu(self):
        # В пропуске cpu=None, даже если снимок справа был горячим.
        self.assertIs(peak_row(self.rows), self.second)
        self.assertEqual(peak_row(()), None)
        self.assertIsNone(peak_row((self.gap,)))


if __name__ == "__main__":
    unittest.main()
