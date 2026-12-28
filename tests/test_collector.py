"""Тесты нормализации имён, чтения снимка (двойники psutil) и цикла record."""

import unittest
from types import SimpleNamespace
from unittest import mock

import collector
from analysis import Frame
from collector import (
    CORES_ERROR,
    Cancelled,
    process_name,
    read_frame,
    record,
    valid_cores,
)


# --- двойники psutil ---------------------------------------------------------

class FakeNoSuchProcess(Exception):
    pass


class FakeAccessDenied(Exception):
    pass


class FakeProcess:
    """Процесс-двойник: значения и отказы по каждому методу."""

    def __init__(
        self,
        pid,
        *,
        born=100.0,
        name="app.exe",
        user=0.0,
        system=0.0,
        running=True,
        errors=None,
        log=None,
        on_read=None,
    ):
        self.pid = pid
        self.born = born
        self._name = name
        self.user = user
        self.system = system
        self.running = running
        self.errors = dict(errors or {})
        self.log = log
        self.on_read = on_read

    def _call(self, method):
        if self.log is not None:
            self.log.append((self.pid, method))
        if self.on_read is not None:
            self.on_read(self.pid, method)
        error = self.errors.get(method)
        if error is not None:
            raise error

    def oneshot(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def create_time(self):
        self._call("create_time")
        return self.born

    def name(self):
        self._call("name")
        return self._name

    def cpu_times(self):
        self._call("cpu_times")
        return SimpleNamespace(user=self.user, system=self.system)

    def is_running(self):
        self._call("is_running")
        return self.running


class FakePsutil:
    """Минимальный двойник модуля psutil для read_frame."""

    NoSuchProcess = FakeNoSuchProcess
    AccessDenied = FakeAccessDenied

    def __init__(
        self,
        pids=(),
        processes=None,
        *,
        ram=55.5,
        cpu=12.5,
        pids_error=None,
        ram_error=None,
        cpu_error=None,
        calls=None,
    ):
        self.pids_value = list(pids)
        self.processes = dict(processes or {})
        self.ram = ram
        self.cpu = cpu
        self.pids_error = pids_error
        self.ram_error = ram_error
        self.cpu_error = cpu_error
        self.calls = calls if calls is not None else []

    def pids(self):
        self.calls.append("pids")
        if self.pids_error is not None:
            raise self.pids_error
        return list(self.pids_value)

    def Process(self, pid):
        self.calls.append(("Process", pid))
        item = self.processes.get(pid)
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            item = item()
        return item

    def virtual_memory(self):
        self.calls.append("virtual_memory")
        if self.ram_error is not None:
            raise self.ram_error
        return SimpleNamespace(percent=self.ram)

    def cpu_percent(self, interval=None):
        self.calls.append(("cpu_percent", interval))
        if self.cpu_error is not None:
            raise self.cpu_error
        return self.cpu


class CancelFlag:
    """Событие отмены без сна и потоков."""

    def __init__(self, flag=False):
        self.flag = flag

    def is_set(self):
        return self.flag

    def set(self):
        self.flag = True


def run_read_frame(fake, *, now_ns=987_654_321, cancel=None):
    """Вызвать read_frame с подменёнными psutil и monotonic_ns."""
    cancel = cancel or CancelFlag()
    with mock.patch.object(collector, "psutil", fake):
        with mock.patch.object(
            collector.time, "monotonic_ns", return_value=now_ns
        ) as monotonic:
            frame = read_frame(cancel)
    return frame, monotonic


# --- нормализация имён -------------------------------------------------------

class TestProcessName(unittest.TestCase):
    def test_windows_path_and_case(self):
        self.assertEqual(
            process_name(r"C:\Users\fixture-user\Tools\EdItOr.ExE"),
            "editor.exe",
        )
        self.assertEqual(
            process_name("C:/Users/fixture-user/Tools/EdItOr.ExE"),
            "editor.exe",
        )
        self.assertEqual(process_name(r"D:\a\b\STRASSE.EXE"), "strasse.exe")
        self.assertEqual(process_name("Straße.exe"), "strasse.exe")
        self.assertEqual(process_name("ЕЖ.EXE"), "еж.exe")

    def test_control_format_and_bidi_removed(self):
        raw = "  \u202eEvil\u200b\u2066\u202c.EXE  "
        self.assertEqual(process_name(raw), "evil.exe")
        self.assertEqual(process_name("C:\\x\\a\u0000b\u0007c.exe"), "abc.exe")
        self.assertEqual(process_name("\u202e\u2066"), "")

    def test_trimmed_and_rejected_names(self):
        for raw in ("", "   ", ".", "..", " \u202e. ", "C:\\dir\\", "C:\\", "\t\n"):
            with self.subTest(raw=raw):
                self.assertEqual(process_name(raw), "")

    def test_length_limit(self):
        self.assertEqual(process_name("A" * 255 + ".exe"), "")  # 259 > 255
        self.assertEqual(process_name("A" * 255), "a" * 255)
        self.assertEqual(process_name("Я" * 255), "я" * 255)

    def test_non_string_is_rejected(self):
        self.assertEqual(process_name(None), "")  # type: ignore[arg-type]


# --- read_frame --------------------------------------------------------------

class TestReadFrame(unittest.TestCase):
    def test_collects_normalized_processes_and_excludes_idle(self):
        calls = []
        procs = {
            0: AssertionError("PID 0 (простой) не должен читаться"),
            10: FakeProcess(
                10,
                born=1700000000.5,
                name=r"C:\Users\fixture-user\Tools\EdItOr.ExE",
                user=1.25,
                system=0.5,
            ),
            11: FakeProcess(11, born=5.0, name="Idle.EXE", user=0.0, system=0.0),
            12: FakeProcess(12, born=6.0, name=" \u202eRun\u200b.EXE ", user=2.0, system=1.0),
        }
        fake = FakePsutil(pids=[0, 10, 11, 12], processes=procs, ram=55.0, cpu=42.5, calls=calls)

        def monotonic_side_effect():
            calls.append("monotonic_ns")
            return 777

        cancel = CancelFlag()
        with mock.patch.object(collector, "psutil", fake):
            with mock.patch.object(
                collector.time, "monotonic_ns", side_effect=monotonic_side_effect
            ):
                frame = read_frame(cancel)

        self.assertEqual(frame.at_ns, 777)
        self.assertEqual(frame.cpu, 42.5)
        self.assertEqual(frame.ram, 55.0)
        self.assertEqual(frame.unreadable, 0)
        self.assertEqual(
            frame.processes,
            {
                (10, 1700000000.5): ("editor.exe", 1.75),
                (11, 5.0): ("idle.exe", 0.0),
                (12, 6.0): ("run.exe", 3.0),
            },
        )
        # PID 0 пропущен без штрафа и без создания Process(0).
        self.assertNotIn(("Process", 0), calls)
        # Общие счётчики читаются в конце обхода: память, CPU, затем метка.
        self.assertEqual(calls[0], "pids")
        self.assertIn(("cpu_percent", None), calls)
        self.assertLess(calls.index("virtual_memory"), calls.index(("cpu_percent", None)))
        self.assertEqual(calls[-1], "monotonic_ns")
        last_process_call = max(
            i for i, item in enumerate(calls)
            if isinstance(item, tuple)
            and len(item) == 2
            and (item[0] == "Process" or isinstance(item[0], int))
        )
        self.assertLess(last_process_call, calls.index("virtual_memory"))

    def test_failures_counted_once_and_reading_continues(self):
        calls = []
        procs = {
            2: FakeAccessDenied("access"),
            3: FakeProcess(3, errors={"create_time": FakeNoSuchProcess("gone")}),
            4: FakeProcess(4, errors={"name": FakeAccessDenied("name")}),
            5: FakeProcess(5, errors={"cpu_times": FakeNoSuchProcess("zombie")}),
            6: FakeProcess(6, born=10.0, name="reused.exe", running=False),
            7: FakeProcess(7, errors={"is_running": FakeNoSuchProcess("gone")}),
            8: FakeProcess(8, name=""),
            9: FakeProcess(9, name=" \u202e  "),
            10: FakeProcess(10, born=0.0, name="zero-born.exe"),
            11: FakeProcess(11, born=-5.0, name="neg-born.exe"),
            12: FakeProcess(12, born=float("nan"), name="nan-born.exe"),
            13: FakeProcess(13, born=float("inf"), name="inf-born.exe"),
            14: FakeProcess(14, name="neg-cpu.exe", user=-1.0, system=0.0),
            15: FakeProcess(15, name="nan-cpu.exe", user=float("nan"), system=0.0),
            16: FakeProcess(16, name="inf-cpu.exe", user=0.0, system=float("inf")),
            17: FakeProcess(17, born=None, name="none-born.exe"),
            18: FakeProcess(18, name=None),
            19: FakeProcess(19, errors={"cpu_times": TypeError("bad times")}),
            20: FakeProcess(20, born=20.0, name="healthy-zero.exe", user=0.0, system=0.0),
            21: FakeProcess(21, born=21.0, name="Healthy.exe", user=3.0, system=2.0),
        }
        pids = [0] + list(range(2, 22))
        fake = FakePsutil(pids=pids, processes=procs, calls=calls)
        frame, _ = run_read_frame(fake)

        self.assertEqual(frame.unreadable, 18)
        self.assertEqual(
            frame.processes,
            {
                (20, 20.0): ("healthy-zero.exe", 0.0),
                (21, 21.0): ("healthy.exe", 5.0),
            },
        )
        self.assertNotIn(("Process", 0), calls)
        # Каждый сбой — ровно один штраф; новые исправные процессы прочитаны.
        for pid in range(20, 22):
            self.assertIn(("Process", pid), calls)
        self.assertEqual(frame.cpu, 12.5)
        self.assertEqual(frame.ram, 55.5)

    def test_zombie_and_access_denied_on_constructor(self):
        procs = {
            1: FakeNoSuchProcess("gone"),
            2: FakeAccessDenied("denied"),
            3: FakeProcess(3, born=3.0, name="ok.exe", user=1.0),
        }
        frame, _ = run_read_frame(FakePsutil(pids=[1, 2, 3], processes=procs))
        self.assertEqual(frame.unreadable, 2)
        self.assertEqual(frame.processes, {(3, 3.0): ("ok.exe", 1.0)})

    def test_empty_pid_list_still_reads_counters(self):
        fake = FakePsutil(pids=[], processes={}, ram=0.0, cpu=0.0)
        frame, _ = run_read_frame(fake, now_ns=5)
        self.assertEqual(frame.processes, {})
        self.assertEqual(frame.unreadable, 0)
        self.assertEqual((frame.ram, frame.cpu, frame.at_ns), (0.0, 0.0, 5))

    def test_valid_system_counter_boundaries(self):
        for ram, cpu in ((0.0, 0.0), (100.0, 100.0), (50.25, 99.75)):
            with self.subTest(ram=ram, cpu=cpu):
                frame, _ = run_read_frame(FakePsutil(ram=ram, cpu=cpu))
                self.assertEqual((frame.ram, frame.cpu), (ram, cpu))

    def test_invalid_system_counters_raise(self):
        for ram, cpu in (
            (-0.1, 10.0),
            (100.1, 10.0),
            (float("nan"), 10.0),
            (50.0, -1.0),
            (50.0, 100.1),
            (50.0, float("nan")),
        ):
            with self.subTest(ram=ram, cpu=cpu):
                fake = FakePsutil(ram=ram, cpu=cpu)
                with self.assertRaisesRegex(ValueError, "Недопустимый системный счётчик"):
                    run_read_frame(fake)

    def test_global_read_errors_propagate(self):
        calls = []
        fake = FakePsutil(pids_error=OSError("pids failed"), calls=calls)
        with self.assertRaises(OSError):
            run_read_frame(fake)
        self.assertEqual(calls, ["pids"])

        with self.assertRaises(RuntimeError):
            run_read_frame(FakePsutil(ram_error=RuntimeError("ram failed")))
        with self.assertRaises(RuntimeError):
            run_read_frame(FakePsutil(cpu_error=RuntimeError("cpu failed")))

        # При ошибке счётчика метка времени не берётся.
        fake = FakePsutil(ram=150.0)
        with mock.patch.object(collector, "psutil", fake):
            with mock.patch.object(collector.time, "monotonic_ns") as monotonic:
                with self.assertRaises(ValueError):
                    read_frame(CancelFlag())
        monotonic.assert_not_called()

    def test_cancel_before_pids_stops_without_reading(self):
        calls = []
        fake = FakePsutil(
            pids=[0, 10],
            processes={10: FakeProcess(10)},
            calls=calls,
        )
        with mock.patch.object(collector, "psutil", fake):
            with self.assertRaises(Cancelled):
                read_frame(CancelFlag(True))
        self.assertEqual(calls, ["pids"])

    def test_cancel_during_process_walk_stops_and_skips_counters(self):
        calls = []
        cancel = CancelFlag()

        def on_read(pid, method):
            if pid == 10 and method == "create_time":
                cancel.set()

        procs = {
            10: FakeProcess(10, name="first.exe", on_read=on_read),
            11: FakeProcess(11, name="second.exe"),
        }
        fake = FakePsutil(pids=[0, 10, 11], processes=procs, calls=calls)
        with mock.patch.object(collector, "psutil", fake):
            with self.assertRaises(Cancelled):
                read_frame(cancel)
        self.assertIn(("Process", 10), calls)
        self.assertNotIn(("Process", 11), calls)
        self.assertNotIn("virtual_memory", calls)
        self.assertNotIn(("cpu_percent", None), calls)


# --- record ------------------------------------------------------------------

def frame(at_ms, cpu=10.0, ram=40.0, processes=None, unreadable=0):
    return Frame(at_ms * 1_000_000, cpu, ram, dict(processes or {}), unreadable)


class ScriptedCancel:
    """Событие отмены с заданным сценарием wait(); ничего не ждёт."""

    def __init__(self, wait_results=()):
        self.flag = False
        self.wait_results = list(wait_results)
        self.wait_calls = []

    def is_set(self):
        return self.flag

    def wait(self, timeout):
        self.wait_calls.append(timeout)
        result = self.wait_results.pop(0) if self.wait_results else False
        if isinstance(result, BaseException):
            raise result
        if callable(result):
            result = result()
        if result:
            self.flag = True
        return bool(result)


class TestRecord(unittest.TestCase):
    @staticmethod
    def make_reader(snapshots, state=None):
        state = state if state is not None else {"reads": 0}
        snapshots = list(snapshots)

        def read(cancel):
            index = state["reads"]
            state["reads"] += 1
            return snapshots[index]

        return read, state

    def test_success_path_uses_one_second_waits_and_cancels_cleanly(self):
        base_ns = 5_000_000_000
        snapshots = [
            Frame(base_ns + 0, 0.0, 50.0, {(1, 1.0): ("a.exe", 0.0)}, 0),
            Frame(base_ns + 1_000_000_000, 50.0, 51.0, {(1, 1.0): ("a.exe", 1.0)}, 0),
            Frame(base_ns + 2_000_000_000, 30.0, 52.0, {(1, 1.0): ("a.exe", 1.5)}, 0),
            Frame(base_ns + 3_000_000_000, 20.0, 53.0, {(1, 1.0): ("a.exe", 2.0)}, 0),
            Frame(base_ns + 4_000_000_000, 99.0, 99.0, {}, 0),  # не должен читаться
        ]
        read, state = self.make_reader(snapshots)
        cancel = ScriptedCancel([False, False, True])
        events = []

        with self.assertRaises(Cancelled):
            record(4, read, cancel, lambda *args: events.append(args))

        self.assertEqual(events, [("started", base_ns)])
        self.assertEqual(state["reads"], 3)
        self.assertEqual(cancel.wait_calls, [1.0, 1.0, 1.0])
        self.assertTrue(cancel.flag)

    def test_finishes_at_60_300_preserving_actual_end_and_no_extra_reads(self):
        # Относительные времена: 0, 1000, 2000, 59100, 60300, 61300 мс.
        # 2000->59100 — пропуск (заканчивается до минуты, цикл продолжается),
        # 59100->60300 — последняя корректная строка с фактическим концом.
        base_ns = 5_000_000_000
        timeline = [
            (0, 0.0, 50.0, 0.0),
            (1_000, 10.0, 51.0, 0.5),
            (2_000, 20.0, 52.0, 1.0),
            (59_100, 98.0, 70.0, 9.0),
            (60_300, 30.0, 60.0, 15.0),
            (61_300, 1.0, 1.0, 16.0),  # после финиша не читается
        ]
        snapshots = [
            Frame(base_ns + at * 1_000_000, cpu, ram, {(1, 1.0): ("a.exe", used)}, 0)
            for at, cpu, ram, used in timeline
        ]
        read, state = self.make_reader(snapshots)
        cancel = ScriptedCancel()
        events = []

        rows = record(4, read, cancel, lambda *args: events.append(args))

        self.assertEqual(events, [("started", base_ns)])
        self.assertEqual(len(rows), 4)
        self.assertEqual(
            [(r.start_ms, r.end_ms) for r in rows],
            [(0, 1000), (1000, 2000), (2000, 59100), (59100, 60300)],
        )
        self.assertIsNone(rows[2].cpu)  # пропуск 57,1 с, обрезать не нужно
        self.assertIsNone(rows[2].ram)
        self.assertEqual(rows[3].end_ms, 60300)  # фактический конец не обрезан
        self.assertEqual(rows[3].cpu, 30.0)
        # 15,0 - 9,0 = 6,0 с за 1,2 с * 4 CPU = 125 % -> ограничено 100 %.
        self.assertEqual(rows[3].top, (("a.exe", 100.0),))
        self.assertEqual(state["reads"], 5)  # шестой снимок после финиша не прочитан
        self.assertEqual(cancel.wait_calls, [1.0, 1.0, 1.0, 1.0])
        self.assertFalse(cancel.flag)

    def test_gap_ending_after_minute_is_clipped_and_stops(self):
        points = [
            (0, 10.0), (1_000, 20.0), (2_000, 30.0), (59_100, 40.0), (92_000, 99.0),
        ]
        snapshots = [frame(at, cpu=cpu) for at, cpu in points]
        read, state = self.make_reader(snapshots)
        cancel = ScriptedCancel()
        events = []
        rows = record(4, read, cancel, lambda *args: events.append(args))
        self.assertEqual([(r.start_ms, r.end_ms) for r in rows],
                         [(0, 1000), (1000, 2000), (2000, 59100), (59100, 60000)])
        self.assertIsNone(rows[-1].cpu)
        self.assertIsNone(rows[-1].ram)
        self.assertEqual(state["reads"], 5)
        self.assertEqual(len(events), 1)
        self.assertEqual(cancel.wait_calls, [1.0, 1.0, 1.0, 1.0])

    def test_cancel_during_preparation_returns_no_result(self):
        # read возвращает базовый снимок, но за это время пришла отмена.
        cancel = ScriptedCancel()
        read, state = self.make_reader([frame(0), frame(1000)])

        def cancelling_read(c):
            cancel.flag = True
            return read(c)

        events = []
        with self.assertRaises(Cancelled):
            record(4, cancelling_read, cancel, lambda *args: events.append(args))
        self.assertEqual(events, [])  # started не отправлен
        self.assertEqual(cancel.wait_calls, [])
        self.assertEqual(state["reads"], 1)

    def test_cancel_while_waiting_raises_cancelled(self):
        read, state = self.make_reader([frame(0), frame(1000)])
        cancel = ScriptedCancel([True])
        events = []
        with self.assertRaises(Cancelled):
            record(4, read, cancel, lambda *args: events.append(args))
        self.assertEqual(events, [("started", 0)])
        self.assertEqual(state["reads"], 1)
        self.assertEqual(cancel.wait_calls, [1.0])

    def test_cancel_during_read_of_next_snapshot(self):
        cancel = ScriptedCancel([False, False])
        snapshots = [frame(0), frame(1000), frame(2000)]
        reads = {"n": 0}

        def read(c):
            i = reads["n"]
            reads["n"] += 1
            result = snapshots[i]
            if i == 1:
                cancel.flag = True  # отмена пришла во время чтения снимка
            return result

        events = []
        with self.assertRaises(Cancelled):
            record(4, read, cancel, lambda *args: events.append(args))
        self.assertEqual(events, [("started", 0)])
        self.assertEqual(reads["n"], 2)

    def test_cancelled_raised_by_read_propagates(self):
        def read(cancel):
            raise Cancelled()

        events = []
        with self.assertRaises(Cancelled):
            record(4, read, ScriptedCancel(), lambda *args: events.append(args))
        self.assertEqual(events, [])

    def test_invalid_cores_raise_before_reading(self):
        def read(cancel):
            raise AssertionError("read не должен вызываться")

        for cores in (None, 0, -1, 65, 100, True, False, 4.0, "4"):
            with self.subTest(cores=cores):
                events = []
                with self.assertRaisesRegex(ValueError, CORES_ERROR):
                    record(cores, read, ScriptedCancel(), lambda *a: events.append(a))
                self.assertEqual(events, [])

    def test_valid_cores_bounds(self):
        self.assertTrue(valid_cores(1))
        self.assertTrue(valid_cores(64))
        self.assertFalse(valid_cores(None))
        self.assertFalse(valid_cores(0))
        self.assertFalse(valid_cores(65))
        self.assertFalse(valid_cores(True))
        self.assertFalse(valid_cores(4.0))

    def test_read_error_propagates_without_extra_notifications(self):
        calls = {"n": 0}

        def read(cancel):
            calls["n"] += 1
            if calls["n"] == 1:
                return frame(0)
            raise OSError(r"C:\Users\secret\file locked")

        events = []
        with self.assertRaises(OSError):
            record(4, read, ScriptedCancel([False]), lambda *args: events.append(args))
        # record не публикует конечный исход: это делает обёртка worker.
        self.assertEqual(events, [("started", 0)])

    def test_sequence_violation_propagates(self):
        read, _ = self.make_reader([frame(5_000), frame(4_000)])
        with self.assertRaisesRegex(ValueError, "Нарушена последовательность замеров"):
            record(4, read, ScriptedCancel([False]), lambda *args: None)


if __name__ == "__main__":
    unittest.main()
