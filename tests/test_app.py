"""Тесты чистой логики окна: отметка, таймер, состояния, обёртка потока, сохранение.

Ни один тест не создаёт Tk-окно и не зависит от дисплея.
"""

import contextlib
import io
import os
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from queue import Queue
from unittest import mock

import app
from analysis import Frame
from report import render_html
from test_analysis import demo_rows

PROJECT_ROOT = Path(__file__).resolve().parent.parent


# --- двойники -----------------------------------------------------------------

class FakeClock:
    def __init__(self, value=0):
        self.value = value

    def __call__(self):
        return self.value


class FakeThread:
    def __init__(self, alive=True):
        self.alive = alive

    def is_alive(self):
        return self.alive


class Harness:
    """Подставной запуск рабочего потока: запоминает вызовы и отдаёт FakeThread."""

    def __init__(self):
        self.calls = []
        self.threads = []
        self.fail_next = None

    def __call__(self, cancel, msg_queue):
        if self.fail_next is not None:
            error = self.fail_next
            self.fail_next = None
            raise error
        thread = FakeThread(True)
        self.calls.append((cancel, msg_queue))
        self.threads.append(thread)
        return thread


class NoSleepCancel:
    """Событие отмены без сна: wait() возвращает заранее заданные результаты."""

    def __init__(self, wait_results=()):
        self.flag = False
        self.wait_results = list(wait_results)
        self.wait_calls = []

    def is_set(self):
        return self.flag

    def set(self):
        self.flag = True

    def wait(self, timeout):
        self.wait_calls.append(timeout)
        result = self.wait_results.pop(0) if self.wait_results else False
        if result:
            self.flag = True
        return bool(result)


def snap(at_ms, cpu=10.0, ram=40.0, processes=None, unreadable=0):
    return Frame(at_ms * 1_000_000, cpu, ram, dict(processes or {}), unreadable)


def make_recording_session(start_ns=0, origin_ns=0):
    clock = FakeClock(start_ns)
    harness = Harness()
    session = app.Session(clock=clock, start_worker=harness)
    assert session.start() is True
    clock.value = origin_ns
    session.queue.put(("started", origin_ns))
    assert session.poll() is True
    assert session.state == app.RECORDING
    return session, clock, harness


def make_view_session(mark_ms=1500, origin_ns=1_000_000_000, rows=None):
    clock = FakeClock(0)
    harness = Harness()
    session = app.Session(clock=clock, start_worker=harness)
    assert session.start() is True
    clock.value = origin_ns
    session.queue.put(("started", origin_ns))
    session.poll()
    clock.value = origin_ns + mark_ms * 1_000_000
    assert session.mark() == mark_ms
    session.queue.put(("ready", demo_rows() if rows is None else rows))
    session.poll()
    assert session.state == app.VIEW
    return session, clock, harness


# --- чистые функции -----------------------------------------------------------

class TestAcceptMark(unittest.TestCase):
    def test_first_valid_click_is_kept(self):
        self.assertEqual(app.accept_mark(None, 0, 0), 0)  # ноль — валидная отметка
        self.assertEqual(app.accept_mark(0, 0, 5_000_000_000), 0)
        self.assertEqual(app.accept_mark(1234, 0, 2_000_000_000), 1234)
        self.assertEqual(app.accept_mark(0, 10, 999_999_999_999), 0)

    def test_boundaries_and_floor(self):
        origin = 7_000_000_000
        self.assertEqual(app.accept_mark(None, origin, origin), 0)
        self.assertEqual(app.accept_mark(None, origin, origin + 999_999), 0)
        self.assertEqual(app.accept_mark(None, origin, origin + 1_999_999), 1)
        self.assertEqual(app.accept_mark(None, origin, origin + 59_999_999_999), 59_999)
        self.assertIsNone(app.accept_mark(None, origin, origin + 60_000_000_000))
        self.assertIsNone(app.accept_mark(None, origin, origin + 60_000_000_001))
        self.assertIsNone(app.accept_mark(None, origin, origin - 1))
        self.assertIsNone(app.accept_mark(None, origin, origin - 1_000_000_000))
        # После отклонённого позднего клика предыдущая отметка не появляется.
        self.assertIsNone(app.accept_mark(None, origin, origin + 100_000_000_000))

    def test_two_clicks_keep_first(self):
        # Первая допустимая отметка сохраняется, вторая игнорируется.
        first = app.accept_mark(None, 0, 1_000_000_000)
        self.assertEqual(first, 1000)
        self.assertEqual(app.accept_mark(first, 0, 2_000_000_000), 1000)
        self.assertEqual(app.accept_mark(first, 0, 50_000_000_000), 1000)


class TestRemainingSeconds(unittest.TestCase):
    def test_formula_edges(self):
        origin = 10_000_000_000
        cases = {
            0: 60,
            1: 60,                 # ceil(59,999) = 60
            999: 60,
            1000: 59,
            1001: 59,
            59000: 1,
            59001: 1,
            59999: 1,
            60000: 0,
            60001: 0,
            65000: 0,
        }
        for elapsed_ms, expected in cases.items():
            with self.subTest(elapsed_ms=elapsed_ms):
                self.assertEqual(
                    app.remaining_seconds(origin, origin + elapsed_ms * 1_000_000),
                    expected,
                )


class TestCloseAction(unittest.TestCase):
    def test_actions(self):
        self.assertEqual(app.close_action(app.PREPARING, False), "confirm_cancel")
        self.assertEqual(app.close_action(app.RECORDING, False), "confirm_cancel")
        self.assertEqual(app.close_action(app.RECORDING, True), "confirm_cancel")
        self.assertEqual(app.close_action(app.CANCELLING, False), "wait_cancel")
        self.assertEqual(app.close_action(app.CANCELLING, True), "wait_cancel")
        self.assertEqual(app.close_action(app.VIEW, True), "confirm_discard")
        self.assertEqual(app.close_action(app.VIEW, False), "close")
        self.assertEqual(app.close_action(app.READY, True), "close")
        self.assertEqual(app.close_action(app.ERROR, True), "close")


class TestFocusTarget(unittest.TestCase):
    def test_focus_targets(self):
        self.assertEqual(app.focus_target(app.READY), "start")
        self.assertEqual(app.focus_target(app.READY, True), "start")
        self.assertEqual(app.focus_target(app.PREPARING), "status")
        self.assertEqual(app.focus_target(app.PREPARING, True), "status")
        self.assertEqual(app.focus_target(app.RECORDING, True), "mark")
        self.assertEqual(app.focus_target(app.RECORDING, False), "status")
        self.assertEqual(app.focus_target(app.CANCELLING), "status")
        self.assertEqual(app.focus_target(app.CANCELLING, True), "status")
        self.assertEqual(app.focus_target(app.VIEW), "preview")
        self.assertEqual(app.focus_target(app.ERROR), "retry")
        self.assertIsNone(app.focus_target("unknown"))

    def test_automatic_focus_never_targets_destructive_cancel(self):
        for state in (app.READY, app.PREPARING, app.RECORDING, app.CANCELLING,
                      app.VIEW, app.ERROR, "unknown"):
            for mark_enabled in (False, True):
                with self.subTest(state=state, mark_enabled=mark_enabled):
                    self.assertNotEqual(app.focus_target(state, mark_enabled), "cancel")


# --- обёртка потока -----------------------------------------------------------

def final_messages(messages):
    return [m for m in messages if m and m[0] in ("ready", "cancelled", "error")]


class TestWorker(unittest.TestCase):
    def make_success_read(self, cores_ignored=None):
        snapshots = [snap(0, 0.0, 50.0), snap(1000, 10.0, 51.0),
                     snap(2000, 20.0, 52.0), snap(59_100, 30.0, 53.0),
                     snap(92_000, 99.0, 80.0)]
        state = {"n": 0}

        def read(cancel):
            index = state["n"]
            state["n"] += 1
            return snapshots[index]

        return read, state

    def test_success_publishes_started_then_single_ready(self):
        read, state = self.make_success_read()
        messages = []
        cancel = NoSleepCancel()

        def cpu_count(logical=None):
            self.assertIs(logical, True)
            return 4

        app.worker(cancel, messages.append, read=read, cpu_count=cpu_count)

        self.assertEqual(len(messages), 2)
        self.assertEqual(messages[0], ("started", 0))
        kind, rows = messages[1]
        self.assertEqual(kind, "ready")
        self.assertEqual(len(rows), 4)
        self.assertEqual([(r.start_ms, r.end_ms) for r in rows],
                         [(0, 1000), (1000, 2000), (2000, 59100), (59100, 60000)])
        self.assertIsNone(rows[-1].cpu)  # конец пропуска обрезан на 60 000 мс
        self.assertEqual(len(final_messages(messages)), 1)
        self.assertEqual(state["n"], 5)
        self.assertEqual(cancel.wait_calls, [1.0, 1.0, 1.0, 1.0])

    def test_valid_cores_bounds_work(self):
        for cores in (1, 64):
            with self.subTest(cores=cores):
                read, _ = self.make_success_read()
                messages = []
                app.worker(
                    NoSleepCancel(), messages.append, read=read,
                    cpu_count=lambda logical=True, c=cores: c,
                )
                self.assertEqual([m[0] for m in messages], ["started", "ready"])
                self.assertEqual(len(final_messages(messages)), 1)

    def test_cancel_before_started_and_after_started(self):
        # Отмена во время подготовки: read поднимает Cancelled — один исход.
        def cancelling_read(cancel):
            raise app.Cancelled()

        messages = []
        app.worker(NoSleepCancel(), messages.append, read=cancelling_read,
                   cpu_count=lambda logical=True: 4)
        self.assertEqual(messages, [("cancelled",)])

        # Отмена в ожидании после started: started + cancelled.
        messages = []
        read_calls = {"n": 0}

        def read_once(cancel):
            read_calls["n"] += 1
            return snap(0)

        app.worker(NoSleepCancel([True]), messages.append, read=read_once,
                   cpu_count=lambda logical=True: 4)
        self.assertEqual(messages, [("started", 0), ("cancelled",)])
        self.assertEqual(read_calls["n"], 1)
        self.assertEqual(len(final_messages(messages)), 1)

        # Отмена во время чтения второго снимка.
        messages = []
        state = {"n": 0}

        def read_then_cancel(cancel):
            state["n"] += 1
            if state["n"] == 1:
                return snap(0)
            raise app.Cancelled()

        app.worker(NoSleepCancel(), messages.append, read=read_then_cancel,
                   cpu_count=lambda logical=True: 4)
        self.assertEqual(messages, [("started", 0), ("cancelled",)])
        self.assertEqual(len(final_messages(messages)), 1)

    def test_missing_or_invalid_cpu_count(self):
        read_called = {"n": 0}

        def read(cancel):
            read_called["n"] += 1
            return snap(0)

        for value in (None, 0, 65, -1, True, 4.0, "4"):
            with self.subTest(value=value):
                messages = []
                logical_args = []

                def cpu_count(logical=None, v=value):
                    logical_args.append(logical)
                    return v

                app.worker(NoSleepCancel(), messages.append, read=read,
                           cpu_count=cpu_count)
                self.assertEqual(messages, [("error", app.CORES_ERROR)])
                self.assertEqual(logical_args, [True])
                self.assertEqual(read_called["n"], 0)

        # Исключение при чтении числа CPU не раскрывает сырой текст.
        def broken_cpu_count(logical=None):
            raise OSError(r"C:\Users\secret-user\psutil failure")

        messages = []
        app.worker(NoSleepCancel(), messages.append, read=read,
                   cpu_count=broken_cpu_count)
        self.assertEqual(messages, [("error", app.READ_ERROR)])
        self.assertEqual(len(final_messages(messages)), 1)

    def test_unexpected_errors_use_short_safe_text_and_hide_partial_rows(self):
        messages = []
        state = {"n": 0}

        def read_failing_on_second(cancel):
            state["n"] += 1
            if state["n"] == 1:
                return snap(0)
            raise OSError(r"C:\Users\secret-user\private\locked.tmp")

        app.worker(NoSleepCancel(), messages.append, read=read_failing_on_second,
                   cpu_count=lambda logical=True: 4)
        self.assertEqual([m[0] for m in messages], ["started", "error"])
        self.assertEqual(messages[1], ("error", app.READ_ERROR))
        self.assertEqual(len(final_messages(messages)), 1)
        flat = repr(messages)
        self.assertNotIn("secret-user", flat)
        self.assertNotIn("private", flat)
        self.assertNotIn("locked", flat)

        # Нарушение последовательности снимков (часы назад) — тоже error.
        snapshots = [snap(5000), snap(4000)]
        reads = {"n": 0}

        def bad_read(cancel):
            i = reads["n"]
            reads["n"] += 1
            return snapshots[i]

        messages = []
        app.worker(NoSleepCancel(), messages.append, read=bad_read,
                   cpu_count=lambda logical=True: 4)
        self.assertEqual(messages[0], ("started", 5_000_000_000))
        self.assertEqual(messages[1], ("error", app.READ_ERROR))
        self.assertEqual(len(final_messages(messages)), 1)

    def test_default_cpu_count_and_read_resolved_at_call_time(self):
        read, _ = self.make_success_read()
        messages = []
        with mock.patch.object(app.psutil, "cpu_count", return_value=4) as cpu_count:
            app.worker(NoSleepCancel(), messages.append, read=read)
        cpu_count.assert_called_once_with(logical=True)
        self.assertEqual([m[0] for m in messages], ["started", "ready"])


# --- Session ------------------------------------------------------------------

class TestSessionStartAndMessages(unittest.TestCase):
    def test_initial_state(self):
        clock = FakeClock()
        harness = Harness()
        session = app.Session(clock=clock, start_worker=harness)
        self.assertEqual(session.state, app.READY)
        self.assertFalse(session.is_active())
        self.assertFalse(session.needs_discard_confirm())
        self.assertIsNone(session.mark())
        self.assertIsNone(session.remaining())
        self.assertFalse(session.cancel())
        self.assertFalse(session.discard_report())
        self.assertFalse(session.mark_saved("/tmp/x"))
        self.assertFalse(session.save_failed())
        self.assertFalse(session.poll())
        self.assertEqual(harness.calls, [])

    def test_two_rapid_starts_spawn_only_one_worker(self):
        clock = FakeClock()
        harness = Harness()
        session = app.Session(clock=clock, start_worker=harness)

        self.assertTrue(session.start())
        self.assertEqual(session.state, app.PREPARING)
        self.assertTrue(session.is_active())
        first_event = session.cancel_event
        first_queue = session.queue
        self.assertIsInstance(first_event, threading.Event)
        self.assertIsInstance(first_queue, Queue)
        self.assertFalse(first_event.is_set())

        self.assertFalse(session.start())  # второй быстрый клик
        self.assertFalse(session.start())
        self.assertEqual(len(harness.calls), 1)
        self.assertIs(session.cancel_event, first_event)
        self.assertIs(session.queue, first_queue)
        self.assertEqual(session.state, app.PREPARING)

    def test_start_failure_from_thread_launcher_becomes_error(self):
        clock = FakeClock()
        harness = Harness()
        harness.fail_next = RuntimeError("cannot start thread")
        session = app.Session(clock=clock, start_worker=harness)
        self.assertFalse(session.start())
        self.assertEqual(session.state, app.ERROR)
        self.assertEqual(session.error_message, app.READ_ERROR)
        self.assertIsNone(session.thread)
        self.assertIsNone(session.cancel_event)
        self.assertIsNone(session.queue)
        # Повтор доступен.
        self.assertTrue(session.start())
        self.assertEqual(session.state, app.PREPARING)
        self.assertEqual(len(harness.calls), 1)

    def test_started_transitions_preparing_to_recording(self):
        session, clock, harness = make_recording_session(origin_ns=50_000_000)
        self.assertEqual(session.state, app.RECORDING)
        self.assertEqual(session.origin_ns, 50_000_000)
        self.assertEqual(session.remaining(), 60)
        self.assertTrue(session.is_active())
        # Повторный started игнорируется.
        session.queue.put(("started", 123))
        self.assertFalse(session.poll())
        self.assertEqual(session.origin_ns, 50_000_000)
        self.assertEqual(session.state, app.RECORDING)

    def test_mark_uses_fresh_clock_and_keeps_first_click(self):
        origin = 1_000_000_000
        session, clock, _ = make_recording_session(origin_ns=origin)
        self.assertEqual(session.mark_ms, None)
        # Отметка ровно на старте: ноль сохраняется.
        self.assertEqual(session.mark(), 0)
        self.assertEqual(session.mark_ms, 0)
        clock.value = origin + 1_234_000_000
        self.assertEqual(session.mark(), 0)  # второе нажатие не меняет первое
        self.assertEqual(session.mark_ms, 0)

        session2, clock2, _ = make_recording_session(origin_ns=origin)
        clock2.value = origin + 1_500_000_000
        self.assertEqual(session2.mark(), 1500)
        clock2.value = origin + 2_000_000_000
        self.assertEqual(session2.mark(), 1500)
        self.assertEqual(session2.mark_ms, 1500)

    def test_mark_at_and_after_60_seconds_is_rejected(self):
        origin = 2_000_000_000
        session, clock, _ = make_recording_session(origin_ns=origin)
        clock.value = origin + 59_999_000_000
        self.assertEqual(session.mark(), 59_999)
        self.assertEqual(session.mark_ms, 59_999)

        session2, clock2, _ = make_recording_session(origin_ns=origin)
        clock2.value = origin + 60_000_000_000
        self.assertIsNone(session2.mark())
        self.assertIsNone(session2.mark_ms)
        clock2.value = origin + 70_000_000_000
        self.assertIsNone(session2.mark())
        self.assertIsNone(session2.mark_ms)

    def test_mark_ignored_outside_recording(self):
        clock = FakeClock()
        harness = Harness()
        session = app.Session(clock=clock, start_worker=harness)
        self.assertIsNone(session.mark())  # READY
        session.start()
        clock.value = 10**12
        self.assertIsNone(session.mark())  # PREPARING
        self.assertEqual(session.state, app.PREPARING)
        self.assertIsNone(session.mark_ms)

    def test_remaining_and_timer_text_inputs(self):
        origin = 3_000_000_000
        session, clock, _ = make_recording_session(origin_ns=origin)
        clock.value = origin
        self.assertEqual(session.remaining(), 60)
        clock.value = origin + 1_000_000_000
        self.assertEqual(session.remaining(), 59)
        clock.value = origin + 59_001_000_000
        self.assertEqual(session.remaining(), 1)
        clock.value = origin + 60_000_000_000
        self.assertEqual(session.remaining(), 0)
        clock.value = origin + 65_000_000_000
        self.assertEqual(session.remaining(), 0)


class TestSessionCancelAndFinish(unittest.TestCase):
    def test_normal_finish_builds_view_with_mark_and_clears_queue(self):
        origin = 1_000_000_000
        session, clock, harness = make_recording_session(origin_ns=origin)
        clock.value = origin + 1_500_000_000
        self.assertEqual(session.mark(), 1500)
        # До ready представления нет.
        self.assertIsNone(session.view)
        session.queue.put(("ready", demo_rows()))
        self.assertTrue(session.poll())
        self.assertEqual(session.state, app.VIEW)
        self.assertIsNotNone(session.view)
        self.assertEqual(session.rows, demo_rows())
        self.assertEqual(session.view["summary"][1], "Момент нажатия 1,500 с")
        self.assertIsNone(session.queue)
        self.assertIsNone(session.save_error)
        self.assertIsNone(session.saved_path)
        self.assertTrue(session.needs_discard_confirm())
        self.assertFalse(session.is_active())
        self.assertIsNone(session.remaining())
        # В просмотре отметка и отмена больше не принимаются.
        self.assertIsNone(session.mark())
        self.assertFalse(session.cancel())
        self.assertEqual(session.mark_ms, 1500)
        # Поток ещё жив: poll без сообщений ничего не меняет.
        self.assertFalse(session.poll())
        self.assertEqual(session.state, app.VIEW)

    def test_ready_is_discarded_when_cancel_came_first(self):
        session, clock, harness = make_recording_session(origin_ns=0)
        clock.value = 1_000_000_000
        self.assertEqual(session.mark(), 1000)
        # ready уже лежит в очереди, но пользователь нажал отмену до poll().
        session.queue.put(("ready", demo_rows()))
        self.assertTrue(session.cancel())
        self.assertEqual(session.state, app.CANCELLING)
        self.assertIsNone(session.mark_ms)
        self.assertTrue(session.cancel_event.is_set())
        self.assertFalse(session.is_active())
        self.assertFalse(session.start())  # старт заблокирован отменой
        self.assertEqual(len(harness.calls), 1)

        # Поток ещё не вышел: ready отброшен, состояние остаётся «Отмена…».
        thread = harness.threads[0]
        session.poll()
        self.assertEqual(session.state, app.CANCELLING)
        self.assertIsNone(session.view)
        self.assertIsNone(session.rows)
        self.assertIsNone(session.mark_ms)
        self.assertFalse(session.start())
        self.assertEqual(len(harness.calls), 1)

        # Поток вышел — отмена доведена до конца, данные очищены.
        thread.alive = False
        self.assertTrue(session.poll())
        self.assertEqual(session.state, app.READY)
        self.assertIsNone(session.view)
        self.assertIsNone(session.rows)
        self.assertIsNone(session.origin_ns)
        self.assertIsNone(session.queue)
        self.assertIsNone(session.cancel_event)
        self.assertIsNone(session.thread)
        self.assertFalse(session.needs_discard_confirm())
        # После выхода потока доступен новый старт с новыми событием и очередью.
        self.assertTrue(session.start())
        self.assertEqual(len(harness.calls), 2)
        self.assertIsNot(session.cancel_event, harness.calls[0][0])
        self.assertIsNot(session.queue, harness.calls[0][1])
        self.assertEqual(session.state, app.PREPARING)

    def test_cancel_with_started_and_ready_already_queued_in_preparing(self):
        clock = FakeClock()
        harness = Harness()
        session = app.Session(clock=clock, start_worker=harness)
        session.start()
        q = session.queue
        q.put(("started", 0))
        q.put(("ready", demo_rows()))
        self.assertTrue(session.cancel())  # пользователь успел за время подготовки
        self.assertEqual(session.state, app.CANCELLING)
        self.assertTrue(session.cancel_event.is_set())
        session.poll()
        self.assertEqual(session.state, app.CANCELLING)  # поток ещё жив
        self.assertIsNone(session.view)
        harness.threads[0].alive = False
        session.poll()
        self.assertEqual(session.state, app.READY)
        self.assertIsNone(session.view)
        self.assertIsNone(session.rows)

    def test_cancel_in_preparing_waits_for_cancelled_outcome(self):
        clock = FakeClock()
        harness = Harness()
        session = app.Session(clock=clock, start_worker=harness)
        session.start()
        self.assertTrue(session.cancel())
        self.assertEqual(session.state, app.CANCELLING)
        q = session.queue
        q.put(("cancelled",))
        session.poll()
        self.assertEqual(session.state, app.CANCELLING)
        harness.threads[0].alive = False
        session.poll()
        self.assertEqual(session.state, app.READY)

    def test_cancel_after_rows_built_publishes_no_partial_rows(self):
        snapshots = [snap(0, 0.0, 50.0), snap(1000, 10.0, 51.0),
                     snap(2000, 20.0, 52.0)]
        state = {"n": 0}

        def read(cancel):
            image = snapshots[state["n"]]
            state["n"] += 1
            return image

        # Первый wait — False (появляется строка 0–1000), второй — True (отмена).
        cancel = NoSleepCancel([False, True])
        messages = []
        app.worker(cancel, messages.append, read=read,
                   cpu_count=lambda logical=True: 4)
        self.assertEqual([m[0] for m in messages], ["started", "cancelled"])
        self.assertEqual(len(messages), 2)
        self.assertEqual(len(final_messages(messages)), 1)
        self.assertEqual(state["n"], 2)  # частично построенная строка не опубликована

    def test_cancel_ignores_error_outcome(self):
        session, _, harness = make_recording_session(origin_ns=0)
        self.assertTrue(session.cancel())
        session.queue.put(("error", app.READ_ERROR))
        harness.threads[0].alive = False
        session.poll()
        self.assertEqual(session.state, app.READY)
        self.assertIsNone(session.error_message)
        self.assertIsNone(session.view)

    def test_cancel_then_started_message_is_ignored(self):
        clock = FakeClock()
        harness = Harness()
        session = app.Session(clock=clock, start_worker=harness)
        session.start()
        self.assertTrue(session.cancel())
        q = session.queue
        q.put(("started", 0))
        session.poll()
        self.assertEqual(session.state, app.CANCELLING)
        self.assertIsNone(session.origin_ns)
        harness.threads[0].alive = False
        session.poll()
        self.assertEqual(session.state, app.READY)

    def test_thread_exit_without_final_message_still_finishes_cancel(self):
        session, _, harness = make_recording_session(origin_ns=0)
        session.cancel()
        harness.threads[0].alive = False
        self.assertTrue(session.poll())
        self.assertEqual(session.state, app.READY)
        self.assertIsNone(session.thread)


class TestSessionErrorsAndRetry(unittest.TestCase):
    def test_error_in_preparing_clears_data_and_allows_retry(self):
        clock = FakeClock()
        harness = Harness()
        session = app.Session(clock=clock, start_worker=harness)
        session.start()
        session.queue.put(("error", app.CORES_ERROR))
        session.poll()
        self.assertEqual(session.state, app.ERROR)
        self.assertEqual(session.error_message, app.CORES_ERROR)
        self.assertIsNone(session.queue)
        self.assertIsNone(session.view)
        self.assertIsNone(session.rows)
        # Пока старый поток не вышел, новый старт заблокирован.
        self.assertFalse(session.start())
        self.assertEqual(len(harness.calls), 1)
        harness.threads[0].alive = False
        session.poll()
        self.assertIsNone(session.thread)
        self.assertTrue(session.start())
        self.assertEqual(session.state, app.PREPARING)
        self.assertIsNone(session.error_message)
        self.assertEqual(len(harness.calls), 2)
        self.assertIsNot(session.cancel_event, harness.calls[0][0])
        self.assertIsNot(session.queue, harness.calls[0][1])

    def test_error_in_recording_clears_partial_values_and_raw_text(self):
        origin = 1_000_000_000
        session, clock, harness = make_recording_session(origin_ns=origin)
        clock.value = origin + 500_000_000
        self.assertEqual(session.mark(), 500)
        session.queue.put(("error", r"C:\Users\secret-user\locked"))
        session.poll()
        self.assertEqual(session.state, app.ERROR)
        self.assertEqual(session.error_message, app.READ_ERROR)
        self.assertNotIn("secret-user", session.error_message)
        self.assertIsNone(session.origin_ns)
        self.assertIsNone(session.mark_ms)
        self.assertIsNone(session.rows)
        self.assertIsNone(session.view)
        self.assertIsNone(session.save_error)
        self.assertIsNone(session.saved_path)
        self.assertIsNone(session.queue)
        self.assertFalse(session.is_active())
        self.assertFalse(session.cancel())

    def test_worker_thread_death_without_outcome_becomes_recoverable_error(self):
        session, _, harness = make_recording_session(origin_ns=0)
        self.assertEqual(session.state, app.RECORDING)
        # Поток завершился, так и не прислав ready/cancelled/error.
        harness.threads[0].alive = False
        self.assertTrue(session.poll())
        self.assertEqual(session.state, app.ERROR)
        self.assertEqual(session.error_message, app.READ_ERROR)
        self.assertIsNone(session.thread)
        self.assertIsNone(session.queue)
        self.assertIsNone(session.view)
        # Повтор доступен и начинает с нового нуля.
        self.assertTrue(session.start())
        self.assertEqual(session.state, app.PREPARING)
        self.assertEqual(len(harness.calls), 2)

        # То же самое в подготовке до первого снимка.
        clock = FakeClock()
        harness2 = Harness()
        session2 = app.Session(clock=clock, start_worker=harness2)
        session2.start()
        harness2.threads[0].alive = False
        session2.poll()
        self.assertEqual(session2.state, app.ERROR)
        self.assertEqual(session2.error_message, app.READ_ERROR)
        self.assertTrue(session2.start())

    def test_error_with_safe_cores_message_is_preserved(self):
        clock = FakeClock()
        harness = Harness()
        session = app.Session(clock=clock, start_worker=harness)
        session.start()
        session.queue.put(("error", app.CORES_ERROR))
        session.poll()
        self.assertEqual(session.error_message, app.CORES_ERROR)
        self.assertEqual(
            app.CORES_ERROR, "Для записи нужно от 1 до 64 логических процессоров"
        )

    def test_malformed_ready_becomes_error_without_partial_view(self):
        session, _, _ = make_recording_session(origin_ns=0)
        session.queue.put(("ready", (object(),)))
        session.poll()
        self.assertEqual(session.state, app.ERROR)
        self.assertEqual(session.error_message, app.READ_ERROR)
        self.assertIsNone(session.rows)
        self.assertIsNone(session.view)

    def test_permission_denied_during_read_is_generic_error(self):
        session, _, _ = make_recording_session(origin_ns=0)
        session.handle_message(("error", "PermissionError: C:\\secret"))
        self.assertEqual(session.error_message, app.READ_ERROR)


class TestSessionViewSaveAndDiscard(unittest.TestCase):
    def test_discard_requires_thread_exit_before_next_start(self):
        session, clock, harness = make_view_session()
        old_thread = harness.threads[0]
        self.assertEqual(session.state, app.VIEW)
        self.assertTrue(session.discard_report())
        self.assertEqual(session.state, app.READY)
        self.assertIsNone(session.view)
        self.assertIsNone(session.rows)
        self.assertIsNone(session.mark_ms)
        self.assertFalse(session.discard_report())  # уже READY
        # Старый поток (приславший ready) формально ещё жив — старт запрещён.
        self.assertTrue(old_thread.alive)
        self.assertFalse(session.start())
        self.assertEqual(len(harness.calls), 1)
        old_thread.alive = False
        self.assertTrue(session.start())
        self.assertEqual(len(harness.calls), 2)
        self.assertEqual(session.state, app.PREPARING)
        self.assertIsNot(session.cancel_event, harness.calls[0][0])
        self.assertIsNot(session.queue, harness.calls[0][1])

    def test_save_failure_keeps_view_and_retry_works(self):
        session, _, _ = make_view_session(mark_ms=500)
        view_before = session.view
        rows_before = session.rows
        self.assertTrue(session.save_failed())
        self.assertEqual(session.state, app.VIEW)
        self.assertEqual(session.save_error, app.SAVE_ERROR)
        self.assertEqual(
            session.save_error,
            "Не удалось сохранить файл. Выберите другую папку или проверьте свободное место",
        )
        self.assertIs(session.view, view_before)
        self.assertEqual(session.rows, rows_before)
        self.assertIsNone(session.saved_path)
        self.assertTrue(session.needs_discard_confirm())

        target = Path(r"C:\Отчёты\pc-minute-2.html")
        self.assertTrue(session.mark_saved(target))
        self.assertEqual(session.saved_path, target)
        self.assertIsNone(session.save_error)
        self.assertEqual(session.state, app.VIEW)
        self.assertIs(session.view, view_before)
        self.assertFalse(session.needs_discard_confirm())

    def test_failed_second_save_keeps_already_saved_status(self):
        session, _, _ = make_view_session()
        first = Path(r"C:\Отчёты\pc-minute.html")
        self.assertTrue(session.mark_saved(first))
        self.assertFalse(session.needs_discard_confirm())
        self.assertTrue(session.save_failed())
        self.assertEqual(session.saved_path, first)  # первая копия существует
        self.assertEqual(session.save_error, app.SAVE_ERROR)
        self.assertFalse(session.needs_discard_confirm())
        second = Path(r"C:\Другая\pc-minute-2.html")
        self.assertTrue(session.mark_saved(second))
        self.assertEqual(session.saved_path, second)
        self.assertIsNone(session.save_error)

    def test_mark_saved_and_save_failed_only_in_view(self):
        session, _, _ = make_recording_session(origin_ns=0)
        self.assertFalse(session.mark_saved(Path("/tmp/x")))
        self.assertFalse(session.save_failed())
        self.assertIsNone(session.save_error)


class TestAttemptSave(unittest.TestCase):
    def test_cancelled_directory_dialog_does_nothing(self):
        session, _, _ = make_view_session()
        view_before = session.view
        calls = []

        def save_func(directory, html):
            calls.append((directory, html))
            return Path(directory) / "pc-minute.html"

        for directory in (None, "", ()):
            with self.subTest(directory=directory):
                self.assertIsNone(
                    app.attempt_save(session, directory, save_func=save_func)
                )
        self.assertEqual(calls, [])
        self.assertEqual(session.state, app.VIEW)
        self.assertIs(session.view, view_before)
        self.assertIsNone(session.save_error)
        self.assertIsNone(session.saved_path)
        self.assertTrue(session.needs_discard_confirm())

    def test_success_builds_html_before_save_and_records_path(self):
        session, _, _ = make_view_session(mark_ms=1500)
        expected_html = render_html(session.view)
        calls = []

        def save_func(directory, html):
            calls.append((directory, html))
            return Path(directory) / "pc-minute-2.html"

        target = app.attempt_save(session, "C:/Отчёты", save_func=save_func)
        self.assertEqual(target, Path("C:/Отчёты") / "pc-minute-2.html")
        self.assertEqual(len(calls), 1)
        directory, html = calls[0]
        self.assertEqual(directory, Path("C:/Отчёты"))
        self.assertEqual(html, expected_html)
        self.assertTrue(html.startswith("<!doctype html>"))
        self.assertEqual(session.saved_path, target)
        self.assertIsNone(session.save_error)
        self.assertEqual(session.state, app.VIEW)
        self.assertFalse(session.needs_discard_confirm())

    def test_save_failure_keeps_view_intact_and_allows_retry(self):
        session, _, _ = make_view_session(mark_ms=1500)
        view_before = session.view
        rows_before = session.rows
        mark_before = session.mark_ms

        def failing_save(directory, html):
            raise OSError(r"C:\Users\secret-user\locked\pc-minute.html")

        result = app.attempt_save(session, "C:/Отчёты", save_func=failing_save)
        self.assertIsNone(result)
        self.assertEqual(session.state, app.VIEW)
        self.assertIs(session.view, view_before)
        self.assertEqual(session.rows, rows_before)
        self.assertEqual(session.mark_ms, mark_before)
        self.assertEqual(session.save_error, app.SAVE_ERROR)
        self.assertNotIn("secret-user", session.save_error)
        self.assertIsNone(session.saved_path)
        self.assertTrue(session.needs_discard_confirm())
        # Просмотр по-прежнему доступен для чтения.
        self.assertEqual(session.view["summary"][1], "Момент нажатия 1,500 с")

        def working_save(directory, html):
            return Path(directory) / "pc-minute.html"

        target = app.attempt_save(session, "C:/Другая", save_func=working_save)
        self.assertEqual(target, Path("C:/Другая") / "pc-minute.html")
        self.assertEqual(session.saved_path, target)
        self.assertIsNone(session.save_error)
        self.assertIs(session.view, view_before)

    def test_save_only_from_view(self):
        clock = FakeClock()
        harness = Harness()
        session = app.Session(clock=clock, start_worker=harness)
        called = {"n": 0}

        def save_func(directory, html):
            called["n"] += 1
            return Path(directory) / "pc-minute.html"

        session.start()
        self.assertIsNone(app.attempt_save(session, "C:/Отчёты", save_func=save_func))
        self.assertEqual(called["n"], 0)

    def test_default_save_on_non_windows_sets_save_error_not_crash(self):
        if os.name == "nt":
            self.skipTest("Проверка не-Windows ветки")
        session, _, _ = make_view_session()
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            result = app.attempt_save(session, directory)
            self.assertIsNone(result)
            self.assertEqual(session.state, app.VIEW)
            self.assertEqual(session.save_error, app.SAVE_ERROR)
            self.assertIsNotNone(session.view)


# --- реальный рабочий поток с подменённым worker -----------------------------

class TestSessionWithRealThread(unittest.TestCase):
    def test_default_worker_spawn_posts_to_queue_and_poll_clears_thread(self):
        def fake_worker(cancel, notify):
            notify(("error", app.CORES_ERROR))

        with mock.patch.object(app, "worker", fake_worker):
            session = app.Session()
            self.assertTrue(session.start())
            thread = session.thread
            self.assertIsInstance(thread, threading.Thread)
            thread.join(timeout=2)
            self.assertFalse(thread.is_alive())
            session.poll()
            self.assertEqual(session.state, app.ERROR)
            self.assertEqual(session.error_message, app.CORES_ERROR)
            self.assertIsNone(session.thread)
            self.assertIsNone(session.queue)
            # Повтор после ошибки запускает новый поток.
            self.assertTrue(session.start())
            second = session.thread
            second.join(timeout=2)
            session.poll()
            self.assertEqual(session.state, app.ERROR)
            self.assertIsNot(second, thread)


# --- платформа и импорт -------------------------------------------------------

class TestPlatform(unittest.TestCase):
    def test_platform_supported_checks_windows_and_64_bit(self):
        with mock.patch.object(app.sys, "platform", "win32"):
            with mock.patch.object(app.struct, "calcsize", return_value=8):
                self.assertTrue(app.platform_supported())
            with mock.patch.object(app.struct, "calcsize", return_value=4):
                self.assertFalse(app.platform_supported())
        with mock.patch.object(app.sys, "platform", "linux"):
            with mock.patch.object(app.struct, "calcsize", return_value=8):
                self.assertFalse(app.platform_supported())

    def test_main_unsupported_platform_returns_nonzero_and_message(self):
        cases = [("linux", 8), ("darwin", 8), ("win32", 4)]
        for platform_name, pointer_size in cases:
            with self.subTest(platform=platform_name, pointer=pointer_size):
                stderr = io.StringIO()
                with mock.patch.object(app.sys, "platform", platform_name):
                    with mock.patch.object(app.struct, "calcsize", return_value=pointer_size):
                        with contextlib.redirect_stderr(stderr):
                            code = app.main()
                self.assertNotEqual(code, 0)
                self.assertIn("Для записи нужна Windows 11 x64", stderr.getvalue())
                self.assertEqual(stderr.getvalue().strip(),
                                 "Для записи нужна Windows 11 x64")
                self.assertNotIn("tkinter", sys.modules)

    @unittest.skipIf(sys.platform == "win32", "На Windows запуск app.py открыл бы окно")
    def test_running_app_script_on_unsupported_os_exits_with_message(self):
        result = subprocess.run(
            [sys.executable, "app.py"],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Для записи нужна Windows 11 x64", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_importing_app_does_not_import_tkinter_or_open_window(self):
        code = (
            "import sys; sys.path.insert(0, '.'); import app; "
            "assert 'tkinter' not in sys.modules, 'tkinter imported'; "
            "assert 'app' in sys.modules; print('ok')"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "ok")


if __name__ == "__main__":
    unittest.main()
