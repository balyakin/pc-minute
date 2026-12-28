"""«Минута нагрузки»: окно, состояния, рабочий поток и сохранение отчёта.

При импорте модуль не открывает окно и не запускает запись. Проверка
платформы выполняется до импорта Tk (и до импорта psutil при запуске
сценарием), а весь Tk-код создаётся только внутри _run_gui().
"""

from __future__ import annotations

import math
import struct
import sys
import threading
import time
from pathlib import Path
from queue import Empty, Queue
from typing import Any, Callable

PLATFORM_ERROR = "Для записи нужна Windows 11 x64"
READ_ERROR = "Не удалось прочитать системные показатели. Повторите запись"
SAVE_ERROR = (
    "Не удалось сохранить файл. Выберите другую папку или проверьте свободное место"
)
DISCARD_QUESTION = "Отбросить несохранённый отчёт?"
CLOSE_RECORDING_QUESTION = "Идёт запись. Отменить её и закрыть?"

READY = "ready"
PREPARING = "preparing"
RECORDING = "recording"
CANCELLING = "cancelling"
VIEW = "view"
ERROR = "error"


def platform_supported() -> bool:
    """Граница поддержки: Windows и 64-битный интерпретатор."""
    return sys.platform == "win32" and struct.calcsize("P") == 8


# При запуске сценарием проверяем платформу до импорта psutil, report и Tk,
# чтобы на неподдерживаемой ОС сообщение работало и без установленных Tk/psutil.
# При импорте модуля (например, тестами) этот блок не срабатывает.
if __name__ == "__main__" and not platform_supported():
    print(PLATFORM_ERROR, file=sys.stderr)
    raise SystemExit(2)

import psutil  # noqa: E402

from analysis import DURATION_MS, Row  # noqa: E402
from collector import (  # noqa: E402
    CORES_ERROR,
    Cancelled,
    read_frame,
    record,
    valid_cores,
)
from report import (  # noqa: E402
    presentation,
    preview_text,
    render_html,
    save_report,
)


def accept_mark(previous_ms: int | None, origin_ns: int, click_ns: int) -> int | None:
    """Первая допустимая отметка в диапазоне [0, 60 000) мс; ноль — валиден."""
    if previous_ms is not None:
        return previous_ms
    elapsed = (click_ns - origin_ns) // 1_000_000
    return elapsed if 0 <= elapsed < DURATION_MS else None


def remaining_seconds(origin_ns: int, now_ns: int) -> int:
    """Остаток записи в секундах: max(0, ceil((60 000 - elapsed_ms) / 1000))."""
    elapsed_ms = (now_ns - origin_ns) // 1_000_000
    return max(0, math.ceil((DURATION_MS - elapsed_ms) / 1000))


def close_action(state: str, unsaved: bool) -> str:
    """Что делать при закрытии окна в данном состоянии."""
    if state in (PREPARING, RECORDING):
        return "confirm_cancel"
    if state == CANCELLING:
        return "wait_cancel"
    if state == VIEW and unsaved:
        return "confirm_discard"
    return "close"


def focus_target(state: str, mark_enabled: bool = False) -> str | None:
    """Куда переводить фокус при входе в состояние.

    Автоматический фокус никогда не попадает на «Отменить запись»: иначе
    повторное нажатие Enter/Space сразу после старта или отметки отменяло бы
    запись. В подготовке, отмене и после выключения отметки фокус остаётся на
    нейтральном тексте статуса; до «Отменить запись» можно дойти Tab.
    """
    if state == READY:
        return "start"
    if state == PREPARING:
        return "status"
    if state == RECORDING:
        return "mark" if mark_enabled else "status"
    if state == CANCELLING:
        return "status"
    if state == VIEW:
        return "preview"
    if state == ERROR:
        return "retry"
    return None


def worker(
    cancel,
    notify: Callable[[tuple], None],
    *,
    read: Callable[[Any], Any] | None = None,
    cpu_count: Callable[..., Any] | None = None,
) -> None:
    """Обёртка рабочего потока: один раз читает число CPU и публикует один исход.

    notify принимает ровно одно сообщение-кортеж: ("started", origin_ns) из
    record(), затем ровно один конечный исход ("ready", rows), ("cancelled",)
    или ("error", короткий_текст). Сырые сообщения исключений наружу не
    передаются.
    """
    read = read_frame if read is None else read
    cpu_count = psutil.cpu_count if cpu_count is None else cpu_count

    def emit(*message: Any) -> None:
        notify(message)

    try:
        cores = cpu_count(logical=True)
    except Exception:
        notify(("error", READ_ERROR))
        return
    if not valid_cores(cores):
        notify(("error", CORES_ERROR))
        return
    try:
        rows = record(cores, read, cancel, emit)
    except Cancelled:
        notify(("cancelled",))
    except Exception:
        notify(("error", READ_ERROR))
    else:
        notify(("ready", rows))


def _start_default_worker(cancel, msg_queue: Queue):
    thread = threading.Thread(
        target=worker,
        args=(cancel, msg_queue.put),
        name="pc-minute-recorder",
        daemon=True,
    )
    thread.start()
    return thread


class Session:
    """Состояние одного окна без зависимости от Tk.

    Все методы вызываются только из основного потока. Рабочий поток получает
    лишь событие отмены и функцию queue.put, а общается с окном через очередь.
    """

    def __init__(
        self,
        *,
        clock: Callable[[], int] = time.monotonic_ns,
        start_worker: Callable[[threading.Event, Queue], Any] | None = None,
    ) -> None:
        self.clock = clock
        self._start_worker = start_worker or _start_default_worker
        self.state: str = READY
        self.cancel_event: threading.Event | None = None
        self.queue: Queue | None = None
        self.thread: Any = None
        self.origin_ns: int | None = None
        self.mark_ms: int | None = None
        self.rows: tuple[Row, ...] | None = None
        self.view: dict[str, Any] | None = None
        self.saved_path: Path | None = None
        self.save_error: str | None = None
        self.error_message: str | None = None

    # --- проверки состояния -------------------------------------------------
    def thread_alive(self) -> bool:
        if self.thread is None:
            return False
        try:
            return bool(self.thread.is_alive())
        except Exception:
            return False

    def is_active(self) -> bool:
        return self.state in (PREPARING, RECORDING)

    def needs_discard_confirm(self) -> bool:
        return self.state == VIEW and self.saved_path is None

    # --- действия пользователя ---------------------------------------------
    def start(self) -> bool:
        """Начать новую запись из READY или ERROR; старый поток должен выйти."""
        if self.state not in (READY, ERROR):
            return False
        if self.thread_alive():
            return False
        self.cancel_event = threading.Event()
        self.queue = Queue()
        self.origin_ns = None
        self.mark_ms = None
        self.rows = None
        self.view = None
        self.saved_path = None
        self.save_error = None
        self.error_message = None
        self.state = PREPARING
        try:
            self.thread = self._start_worker(self.cancel_event, self.queue)
        except Exception:
            self.cancel_event = None
            self.queue = None
            self.thread = None
            self.state = ERROR
            self.error_message = READ_ERROR
            return False
        return True

    def mark(self) -> int | None:
        """Зафиксировать момент нажатия по свежим показаниям часов."""
        if self.state != RECORDING or self.origin_ns is None:
            return None
        value = accept_mark(self.mark_ms, self.origin_ns, self.clock())
        if value is not None:
            self.mark_ms = value
        return value

    def remaining(self) -> int | None:
        if self.state != RECORDING or self.origin_ns is None:
            return None
        return remaining_seconds(self.origin_ns, self.clock())

    def cancel(self) -> bool:
        """Явная отмена: без подтверждения, только из подготовки или записи."""
        if self.state not in (PREPARING, RECORDING):
            return False
        self.state = CANCELLING
        self.mark_ms = None
        if self.cancel_event is not None:
            self.cancel_event.set()
        return True

    def discard_report(self) -> bool:
        """Отбросить просмотр (после подтверждения) и вернуться к старту."""
        if self.state != VIEW:
            return False
        self._clear_current()
        self.state = READY
        return True

    def mark_saved(self, path: Path | str) -> bool:
        if self.state != VIEW:
            return False
        self.saved_path = Path(path)
        self.save_error = None
        return True

    def save_failed(self) -> bool:
        if self.state != VIEW:
            return False
        self.save_error = SAVE_ERROR
        return True

    # --- внутренние переходы ------------------------------------------------
    @staticmethod
    def _safe_error(message: Any) -> str:
        return message if message in (CORES_ERROR, READ_ERROR) else READ_ERROR

    def _clear_current(self) -> None:
        self.cancel_event = None
        self.queue = None
        self.origin_ns = None
        self.mark_ms = None
        self.rows = None
        self.view = None
        self.saved_path = None
        self.save_error = None
        self.error_message = None

    def _enter_error(self, message: str) -> None:
        self._clear_current()
        self.error_message = message
        self.state = ERROR

    def _finish_cancel(self) -> None:
        self._clear_current()
        self.thread = None
        self.state = READY

    def handle_message(self, message: Any) -> bool:
        """Обработать одно сообщение очереди; вернуть True при изменении."""
        if not isinstance(message, tuple) or not message:
            return False
        kind = message[0]

        if self.state == CANCELLING:
            # Любой конечный исход во время отмены лишь подтверждает выход
            # потока; ready и error отбрасываются, отметка уже очищена.
            if kind in ("ready", "cancelled", "error"):
                if not self.thread_alive():
                    self._finish_cancel()
                return True
            return False

        if self.state == PREPARING:
            if kind == "started" and len(message) >= 2:
                self.origin_ns = message[1]
                self.state = RECORDING
                return True
            if kind == "error":
                raw = message[1] if len(message) > 1 else None
                self._enter_error(self._safe_error(raw))
                return True
            if kind == "cancelled":
                self._clear_current()
                self.state = READY
                return True
            return False

        if self.state == RECORDING:
            if kind == "ready":
                raw_rows = message[1] if len(message) > 1 else ()
                try:
                    rows = tuple(raw_rows)
                    view = presentation(rows, self.mark_ms)
                except Exception:
                    self._enter_error(READ_ERROR)
                    return True
                self.rows = rows
                self.view = view
                self.queue = None
                self.state = VIEW
                return True
            if kind == "error":
                raw = message[1] if len(message) > 1 else None
                self._enter_error(self._safe_error(raw))
                return True
            if kind == "cancelled":
                self._clear_current()
                self.state = READY
                return True
            return False

        return False

    def poll(self) -> bool:
        """Забрать сообщения очереди и завершить отмену после выхода потока."""
        changed = False
        while self.queue is not None:
            try:
                message = self.queue.get_nowait()
            except Empty:
                break
            if self.handle_message(message):
                changed = True
        if self.state == CANCELLING and not self.thread_alive():
            self._finish_cancel()
            changed = True
        elif (
            self.state in (PREPARING, RECORDING)
            and self.thread is not None
            and self.queue is not None
            and not self.thread_alive()
        ):
            # Поток завершился, не прислав ни одного конечного исхода
            # (например, из-за BaseException). Не оставляем окно в вечной
            # записи: показываем ошибку и разрешаем повтор.
            self._enter_error(READ_ERROR)
            self.thread = None
            changed = True
        elif (
            self.queue is None
            and self.thread is not None
            and not self.thread_alive()
        ):
            self.thread = None
            changed = True
        return changed


def attempt_save(
    session: Session,
    directory: str | Path | None,
    *,
    save_func: Callable[[Path, str], Path] | None = None,
) -> Path | None:
    """Обработчик сохранения для окна: отмена диалога и ошибка не очищают просмотр.

    HTML полностью строится в памяти до вызова save_report(). При ошибке
    просмотр и данные остаются доступны, а в состоянии появляется сообщение
    SAVE_ERROR. Возвращает путь сохранённого файла или None.
    """
    if session.state != VIEW or session.view is None:
        return None
    if not directory:
        return None
    if save_func is None:
        save_func = save_report
    try:
        html = render_html(session.view)
        target = Path(save_func(Path(directory), html))
    except Exception:
        session.save_failed()
        return None
    session.mark_saved(target)
    return target


def _run_gui() -> int:
    """Создать окно и войти в цикл Tk. Импорт Tk происходит только здесь."""
    import tkinter as tk
    from tkinter import filedialog, font as tkfont, ttk

    session = Session()
    root = tk.Tk()
    root.title("Минута нагрузки")

    # Размер окна подстраивается под доступный экран, в том числе при
    # масштабировании Windows 150 %, когда логический экран меньше.
    screen_w = max(1, root.winfo_screenwidth())
    screen_h = max(1, root.winfo_screenheight())
    win_w = min(980, max(520, int(screen_w * 0.9)), max(360, screen_w - 40))
    win_h = min(780, max(380, int(screen_h * 0.85)), max(300, screen_h - 60))
    pos_x = max(0, (screen_w - win_w) // 2)
    pos_y = max(0, (screen_h - win_h) // 3)
    root.geometry(f"{win_w}x{win_h}+{pos_x}+{pos_y}")
    root.minsize(min(480, win_w), min(380, win_h))

    BG = "#f3f5f8"
    FG = "#16212e"
    MUTED = "#3d4b5c"
    RING = "#111827"
    PREVIEW_BORDER = "#c3cedb"
    ERROR_COLOR = "#a4161a"
    SUCCESS_COLOR = "#1b5e20"
    root.configure(bg=BG)

    # Масштаб Tk (пикселей на пункт) для отступов и рамок фокуса.
    try:
        tk_scale = float(root.tk.call("tk", "scaling")) / (96.0 / 72.0)
    except (tk.TclError, ValueError):
        tk_scale = 1.0
    tk_scale = min(3.0, max(1.0, tk_scale))

    def px(value: int) -> int:
        return max(1, int(round(value * tk_scale)))

    family = "Segoe UI" if sys.platform == "win32" else "DejaVu Sans"
    try:
        families = set(tkfont.families(root))
    except tk.TclError:
        families = set()
    if family not in families:
        family = tkfont.nametofont("TkDefaultFont").actual("family")

    base_font = tkfont.Font(root=root, family=family, size=11)
    title_font = tkfont.Font(root=root, family=family, size=19, weight="bold")
    subtitle_font = tkfont.Font(root=root, family=family, size=11)
    status_font = tkfont.Font(root=root, family=family, size=14, weight="bold")
    button_font = tkfont.Font(root=root, family=family, size=11, weight="bold")
    preview_font = tkfont.Font(root=root, family=family, size=10)

    style = ttk.Style(root)
    if "clam" in style.theme_names():
        style.theme_use("clam")
    style.configure(".", background=BG, foreground=FG, font=base_font)
    style.configure("TFrame", background=BG)
    style.configure("TLabel", background=BG, foreground=FG, font=base_font)
    style.configure("Title.TLabel", font=title_font)
    style.configure("Subtitle.TLabel", font=subtitle_font, foreground=MUTED)
    style.configure("Status.TLabel", font=status_font)
    style.configure("Info.TLabel", font=base_font, foreground=MUTED)
    style.configure("Error.TLabel", font=base_font, foreground=ERROR_COLOR)
    style.configure(
        "Primary.TButton",
        font=button_font,
        padding=(px(16), px(9)),
        background="#0b5cad",
        foreground="#ffffff",
        borderwidth=0,
        focuscolor="#0b5cad",
    )
    style.map(
        "Primary.TButton",
        background=[
            ("disabled", "#9db6cf"),
            ("pressed", "#083b70"),
            ("active", "#094b8e"),
        ],
        foreground=[("disabled", "#f4f7fa")],
    )
    style.configure(
        "Secondary.TButton",
        font=button_font,
        padding=(px(14), px(8)),
        background="#e1e7ee",
        foreground=FG,
        borderwidth=1,
        focuscolor="#e1e7ee",
    )
    style.map(
        "Secondary.TButton",
        background=[
            ("disabled", "#eef1f5"),
            ("pressed", "#c7d2de"),
            ("active", "#d3dce6"),
        ],
        foreground=[("disabled", "#8a96a3")],
    )

    def make_button(parent: tk.Misc, text: str, command, kind: str = "secondary"):
        """Кнопка с заметной рамкой фокуса и одиночным Enter/Space."""
        holder = tk.Frame(
            parent,
            bg=BG,
            bd=0,
            highlightthickness=px(3),
            highlightbackground=BG,
            highlightcolor=RING,
            takefocus=0,
        )
        btn = ttk.Button(
            holder,
            text=text,
            command=command,
            style="Primary.TButton" if kind == "primary" else "Secondary.TButton",
            takefocus=True,
        )
        btn.pack(fill="both", expand=True)

        def on_focus_in(_event=None):
            holder.configure(highlightbackground=RING, highlightcolor=RING)

        def on_focus_out(_event=None):
            holder.configure(highlightbackground=BG, highlightcolor=RING)

        def on_return(_event=None):
            # Возврат "break" останавливает возможную классовую привязку Tk,
            # поэтому Enter вызывает команду ровно один раз. Space остаётся
            # штатной привязке ttk.Button.
            btn.invoke()
            return "break"

        btn.bind("<FocusIn>", on_focus_in)
        btn.bind("<FocusOut>", on_focus_out)
        btn.bind("<Return>", on_return)
        btn.holder = holder  # type: ignore[attr-defined]
        return btn

    # --- виджеты -------------------------------------------------------------
    root.columnconfigure(0, weight=1)
    root.rowconfigure(0, weight=1)
    outer = ttk.Frame(root, padding=(px(18), px(14), px(18), px(14)))
    outer.grid(row=0, column=0, sticky="nsew")
    outer.columnconfigure(0, weight=1)
    # Строка 4 (предпросмотр) растягивается по высоте; шапка, сообщения и
    # кнопки сохраняют естественную высоту.

    title_label = ttk.Label(outer, text="Минута нагрузки", style="Title.TLabel")
    title_label.grid(row=0, column=0, sticky="w")
    subtitle_label = ttk.Label(
        outer,
        text="Запустите запись, повторите действие и отметьте момент задержки",
        style="Subtitle.TLabel",
        justify="left",
    )
    subtitle_label.grid(row=1, column=0, sticky="ew", pady=(px(2), 0))

    msg_frame = ttk.Frame(outer)
    msg_frame.grid(row=2, column=0, sticky="ew", pady=(px(12), 0))
    msg_frame.columnconfigure(0, weight=1)

    # Статус — нейтральная фокус-цель в подготовке, отмене и после
    # выключения отметки: у него видна рамка фокуса, а Enter/Space ничего
    # не делают, поэтому случайное повторное нажатие не отменяет запись.
    status_holder = tk.Frame(
        msg_frame,
        bg=BG,
        bd=0,
        highlightthickness=px(3),
        highlightbackground=BG,
        highlightcolor=RING,
        takefocus=0,
    )
    status_holder.grid(row=0, column=0, sticky="w")
    status_label = ttk.Label(
        status_holder,
        text="",
        style="Status.TLabel",
        justify="left",
        takefocus=False,
    )
    status_label.pack(padx=px(2), pady=px(1))

    def status_focus_in(_event=None):
        # Статус — нейтральная фокус-цель: пока он в фокусе, Tab уводит на
        # следующую доступную кнопку, а вне фокуса он не попадает в обход Tab.
        status_label.configure(takefocus=True)
        status_holder.configure(highlightbackground=RING, highlightcolor=RING)

    def status_focus_out(_event=None):
        status_label.configure(takefocus=False)
        status_holder.configure(highlightbackground=BG, highlightcolor=RING)

    status_label.bind("<FocusIn>", status_focus_in)
    status_label.bind("<FocusOut>", status_focus_out)
    status_holder.grid_remove()
    info_label = ttk.Label(
        msg_frame,
        text=(
            "В отчёт попадут загрузка CPU, занятая память "
            "и имена самых активных программ"
        ),
        style="Info.TLabel",
        justify="left",
    )
    info_label.grid(row=1, column=0, sticky="w", pady=(px(6), 0))
    info_label.grid_remove()
    error_label = ttk.Label(msg_frame, text="", style="Error.TLabel", justify="left")
    error_label.grid(row=1, column=0, sticky="w", pady=(px(6), 0))
    error_label.grid_remove()
    save_label = ttk.Label(msg_frame, text="", style="Info.TLabel", justify="left")
    save_label.grid(row=1, column=0, sticky="w", pady=(px(6), 0))
    save_label.grid_remove()

    buttons_frame = ttk.Frame(outer)
    buttons_frame.grid(row=3, column=0, sticky="w", pady=(px(12), 0))
    # Превью занимает отдельную строку и растягивается по высоте; кнопки
    # остаются на месте при любом размере окна.
    outer.rowconfigure(4, weight=1)

    start_btn = make_button(buttons_frame, "Начать запись", lambda: None, "primary")
    mark_btn = make_button(buttons_frame, "Отметить задержку", lambda: None, "primary")
    cancel_btn = make_button(buttons_frame, "Отменить запись", lambda: None, "secondary")
    save_btn = make_button(buttons_frame, "Сохранить HTML…", lambda: None, "primary")
    new_btn = make_button(buttons_frame, "Новая запись", lambda: None, "secondary")
    retry_btn = make_button(buttons_frame, "Повторить", lambda: None, "primary")
    # holders раскладываются по колонкам при показе; grid_remove сохраняет
    # параметры и убирает скрытые кнопки из обхода Tab.
    start_btn.holder.grid(row=0, column=0, sticky="w")
    mark_btn.holder.grid(row=0, column=0, sticky="w")
    cancel_btn.holder.grid(row=0, column=1, sticky="w", padx=(px(8), 0))
    save_btn.holder.grid(row=0, column=0, sticky="w")
    new_btn.holder.grid(row=0, column=1, sticky="w", padx=(px(8), 0))
    retry_btn.holder.grid(row=0, column=0, sticky="w")
    for btn in (start_btn, mark_btn, cancel_btn, save_btn, new_btn, retry_btn):
        btn.holder.grid_remove()
    # Колонка 0 всегда сохраняет ширину самой широкой основной кнопки, чтобы
    # в подготовке «Отменить запись» не оказалась на месте «Начать запись»
    # под вторым кликом двойного нажатия мышью.
    buttons_frame.update_idletasks()
    primary_col_width = max(
        btn.holder.winfo_reqwidth()
        for btn in (start_btn, mark_btn, save_btn, retry_btn)
    )
    buttons_frame.columnconfigure(0, minsize=primary_col_width)

    preview_border = tk.Frame(
        outer,
        bg="#ffffff",
        bd=0,
        highlightthickness=px(3),
        highlightbackground=PREVIEW_BORDER,
        highlightcolor=RING,
    )
    preview_border.grid(row=4, column=0, sticky="nsew", pady=(px(12), 0))
    preview_border.columnconfigure(0, weight=1)
    preview_border.rowconfigure(0, weight=1)
    preview = tk.Text(
        preview_border,
        wrap="word",
        state="disabled",
        relief="flat",
        bd=0,
        highlightthickness=0,
        bg="#ffffff",
        fg=FG,
        font=preview_font,
        padx=px(12),
        pady=px(10),
        takefocus=True,
        insertwidth=0,
        selectbackground="#b7d3f2",
        selectforeground=FG,
    )
    preview.grid(row=0, column=0, sticky="nsew")
    scrollbar = ttk.Scrollbar(preview_border, orient="vertical", command=preview.yview)
    scrollbar.grid(row=0, column=1, sticky="ns")
    preview.configure(yscrollcommand=scrollbar.set)
    preview_border.grid_remove()

    def preview_focus_in(_event=None):
        preview_border.configure(highlightbackground=RING)

    def preview_focus_out(_event=None):
        preview_border.configure(highlightbackground=PREVIEW_BORDER)

    def copy_selection(_event=None):
        try:
            selected = preview.get("sel.first", "sel.last")
        except tk.TclError:
            return "break"
        try:
            root.clipboard_clear()
            root.clipboard_append(selected)
        except tk.TclError:
            pass
        return "break"

    preview.bind("<FocusIn>", preview_focus_in)
    preview.bind("<FocusOut>", preview_focus_out)
    preview.bind("<Control-c>", copy_selection)
    preview.bind("<Control-C>", copy_selection)

    def update_wrap(_event=None):
        try:
            width = outer.winfo_width()
        except tk.TclError:
            return
        if width <= 1:
            return
        wrap = max(px(220), width - px(36))
        for label in (subtitle_label, info_label, error_label, save_label):
            label.configure(wraplength=wrap)

    outer.bind("<Configure>", update_wrap)

    class Gui:
        def __init__(self) -> None:
            self.session = session
            self._last_state: str | None = None
            self._shown_view: dict[str, Any] | None = None
            self._status_text: str | None = None
            self._error_text: str | None = None
            self._save_text: tuple[str, str] | None = None
            self._dialog_open = False
            self._close_requested = False
            self._pending_start = False
            self._destroyed = False
            self._after_id: str | None = None

            start_btn.configure(command=self.on_start)
            mark_btn.configure(command=self.on_mark)
            cancel_btn.configure(command=self.on_cancel)
            save_btn.configure(command=self.on_save)
            new_btn.configure(command=self.on_new)
            retry_btn.configure(command=self.on_start)

        # --- фокус -----------------------------------------------------------
        def _focus(self, widget) -> None:
            if self._dialog_open or self._destroyed:
                return
            try:
                if widget is status_label:
                    # Tk надёжно переводит фокус на ttk.Label только с
                    # включённым takefocus; вне фокуса статус из обхода Tab
                    # исключается обработчиком FocusOut.
                    status_label.configure(takefocus=True)
                widget.focus_set()
            except tk.TclError:
                pass

        def _mark_enabled(self, remaining: int | None) -> bool:
            s = self.session
            return (
                s.state == RECORDING
                and s.mark_ms is None
                and remaining is not None
                and remaining > 0
            )

        def _apply_focus_for_state(
            self, remaining: int | None = None, mark_enabled: bool | None = None
        ) -> None:
            s = self.session
            if mark_enabled is None:
                if remaining is None and s.state == RECORDING:
                    remaining = s.remaining()
                mark_enabled = self._mark_enabled(remaining)
            widgets = {
                "start": start_btn,
                "status": status_label,
                "mark": mark_btn,
                "preview": preview,
                "retry": retry_btn,
            }
            target = widgets.get(focus_target(s.state, mark_enabled))
            if target is not None:
                self._focus(target)

        # --- отрисовка состояния --------------------------------------------
        def sync(self) -> None:
            if self._destroyed:
                return
            s = self.session
            state = s.state
            remaining = s.remaining() if state == RECORDING else None
            mark_enabled = self._mark_enabled(remaining)

            # Статус, информация, ошибка записи и сообщение о сохранении.
            status_text = ""
            if state == READY:
                status_text = "Готово к записи"
            elif state == PREPARING:
                status_text = "Подготовка первого замера…"
            elif state == RECORDING:
                if remaining is not None and remaining > 0:
                    status_text = f"Идёт запись · осталось {remaining} с"
                else:
                    status_text = "Завершение замера…"
            elif state == CANCELLING:
                status_text = "Отмена…"
            if status_text:
                if status_text != self._status_text:
                    status_label.configure(text=status_text)
                    self._status_text = status_text
                status_holder.grid()
            else:
                status_holder.grid_remove()
                self._status_text = None

            if state == READY:
                info_label.grid()
            else:
                info_label.grid_remove()

            if state == ERROR:
                text = s.error_message or READ_ERROR
                if text != self._error_text:
                    error_label.configure(text=text)
                    self._error_text = text
                error_label.grid()
            else:
                error_label.grid_remove()
                self._error_text = None

            save_info: tuple[str, str] | None = None
            if state == VIEW:
                if s.save_error:
                    save_info = (s.save_error, ERROR_COLOR)
                elif s.saved_path is not None:
                    save_info = (
                        f"Файл сохранён: {s.saved_path.name} "
                        f"в папке {s.saved_path.parent}",
                        SUCCESS_COLOR,
                    )
            if save_info is not None:
                if save_info != self._save_text:
                    save_label.configure(text=save_info[0], foreground=save_info[1])
                    self._save_text = save_info
                save_label.grid()
            else:
                save_label.grid_remove()
                self._save_text = None

            # Предпросмотр всего будущего отчёта.
            if state == VIEW and s.view is not None:
                if self._shown_view is not s.view:
                    content = preview_text(s.view)
                    preview.configure(state="normal")
                    preview.delete("1.0", "end")
                    preview.insert("1.0", content)
                    preview.configure(state="disabled")
                    preview.yview_moveto(0.0)
                    self._shown_view = s.view
                preview_border.grid()
            else:
                if self._shown_view is not None:
                    preview.configure(state="normal")
                    preview.delete("1.0", "end")
                    preview.configure(state="disabled")
                    preview.yview_moveto(0.0)
                    self._shown_view = None
                preview_border.grid_remove()

            # Кнопки: видимы только доступные в текущем состоянии.
            self._show(start_btn, state == READY)
            self._show(mark_btn, state == RECORDING)
            self._show(cancel_btn, state in (PREPARING, RECORDING))
            self._show(save_btn, state == VIEW)
            self._show(new_btn, state == VIEW)
            self._show(retry_btn, state == ERROR)
            if mark_enabled:
                mark_btn.state(["!disabled"])
                mark_btn.configure(takefocus=True)
            else:
                mark_btn.state(["disabled"])
                mark_btn.configure(takefocus=False)

            # Если кнопка отметки только что выключилась и была в фокусе,
            # переводим фокус на нейтральный статус, а не на «Отменить
            # запись»: повторный Enter/Space не должен отменять запись.
            if (
                state == RECORDING
                and not mark_enabled
                and not self._dialog_open
                and root.focus_get() is mark_btn
            ):
                self._focus(status_label)

            previous_state = self._last_state
            self._last_state = state
            if state != previous_state:
                self._apply_focus_for_state(remaining, mark_enabled)

        def _show(self, btn, visible: bool) -> None:
            if visible:
                btn.holder.grid()
            else:
                btn.holder.grid_remove()

        # --- обработчики кнопок ---------------------------------------------
        def _start_recording(self) -> bool:
            started = self.session.start()
            if (
                not started
                and self.session.state in (READY, ERROR)
                and self.session.thread_alive()
            ):
                # Старый поток уже прислал исход, но ещё не завершился;
                # новый старт будет разрешён из poll(), когда он выйдет.
                self._pending_start = True
            else:
                self._pending_start = False
            self.sync()
            return started

        def on_start(self) -> None:
            if self.session.state not in (READY, ERROR):
                return
            self._start_recording()

        def on_mark(self) -> None:
            if self.session.state != RECORDING or self.session.mark_ms is not None:
                return
            before = self.session.mark_ms
            value = self.session.mark()
            self.sync()
            if value is not None and before is None:
                # Если отметку поставили мышью, а фокус до этого был на
                # «Отменить запись», уводим его на нейтральный статус, чтобы
                # случайный Enter не отменил уже отмеченную запись.
                if not self._dialog_open and root.focus_get() is cancel_btn:
                    self._focus(status_label)

        def on_cancel(self) -> None:
            if self.session.cancel():
                self.sync()

        def on_new(self) -> None:
            if self.session.state != VIEW:
                return
            if self.session.needs_discard_confirm():
                if not self._confirm(DISCARD_QUESTION, "Отбросить", "Остаться"):
                    self.sync()
                    return
            if self.session.state != VIEW:
                return
            self.session.discard_report()
            self._start_recording()

        def on_save(self) -> None:
            if self.session.state != VIEW:
                return
            try:
                directory = filedialog.askdirectory(
                    parent=root,
                    mustexist=True,
                    title="Выберите папку для сохранения отчёта",
                )
            except tk.TclError:
                return
            if not directory:
                return
            attempt_save(self.session, directory)
            self.sync()
            self._focus(save_btn)

        # --- подтверждения и закрытие ---------------------------------------
        def _confirm(self, question: str, confirm_text: str, safe_text: str) -> bool:
            previous_focus = None
            try:
                previous_focus = root.focus_get()
            except tk.TclError:
                previous_focus = None
            self._dialog_open = True
            dialog = tk.Toplevel(root)
            dialog.title("Минута нагрузки")
            dialog.configure(bg=BG)
            dialog.resizable(False, False)
            dialog.transient(root)
            body = ttk.Frame(dialog, padding=(px(20), px(16)))
            body.pack(fill="both", expand=True)
            try:
                parent_w = max(px(280), root.winfo_width())
            except tk.TclError:
                parent_w = px(640)
            wrap = max(px(240), min(px(520), int(parent_w * 0.62)))
            ttk.Label(
                body, text=question, style="Info.TLabel", justify="left", wraplength=wrap
            ).pack(anchor="w")
            btns = ttk.Frame(body)
            btns.pack(anchor="e", pady=(px(16), 0))
            chosen = {"confirm": False}

            def choose(confirm: bool) -> None:
                chosen["confirm"] = confirm
                try:
                    dialog.destroy()
                except tk.TclError:
                    pass

            confirm_btn = make_button(
                btns, confirm_text, lambda: choose(True), "secondary"
            )
            safe_btn = make_button(btns, safe_text, lambda: choose(False), "primary")
            confirm_btn.holder.grid(row=0, column=0, padx=(0, px(8)))
            safe_btn.holder.grid(row=0, column=1)

            dialog.bind("<Escape>", lambda _event: (choose(False), "break")[1])
            dialog.protocol("WM_DELETE_WINDOW", lambda: choose(False))

            dialog.update_idletasks()
            dw = dialog.winfo_reqwidth()
            dh = dialog.winfo_reqheight()
            rx = root.winfo_rootx()
            ry = root.winfo_rooty()
            rw = root.winfo_width()
            rh = root.winfo_height()
            dx = rx + max(0, (rw - dw) // 2)
            dy = ry + max(0, (rh - dh) // 2)
            dialog.geometry(f"+{dx}+{dy}")

            try:
                dialog.grab_set()
            except tk.TclError:
                pass
            try:
                safe_btn.focus_set()
                dialog.wait_window()
            finally:
                self._dialog_open = False
            if self._destroyed:
                return chosen["confirm"]

            # Возвращаем фокус туда, где он был, если виджет ещё доступен;
            # иначе — на элемент, положенный текущему состоянию.
            restored = False
            if previous_focus is not None:
                try:
                    if (
                        previous_focus.winfo_exists()
                        and previous_focus.winfo_ismapped()
                        and not (
                            previous_focus.winfo_class() == "TButton"
                            and previous_focus.instate(["disabled"])
                        )
                    ):
                        previous_focus.focus_set()
                        restored = True
                except tk.TclError:
                    restored = False
            if not restored:
                self._apply_focus_for_state()
            return chosen["confirm"]

        def on_close(self) -> None:
            if self._destroyed:
                return
            action = close_action(
                self.session.state, self.session.needs_discard_confirm()
            )
            if action == "confirm_cancel":
                if not self._confirm(
                    CLOSE_RECORDING_QUESTION, "Отменить и закрыть", "Продолжить"
                ):
                    # Пользователь остался; запись могла завершиться за время
                    # открытого вопроса, поэтому просто приводим окно к факту.
                    self.sync()
                    return
                if self.session.state in (PREPARING, RECORDING):
                    self.session.cancel()
                    self._close_requested = True
                    self.sync()
                    return
                if self.session.state == CANCELLING:
                    self._close_requested = True
                    self.sync()
                    return
                # Запись завершилась, пока был открыт вопрос: закрываемся по
                # общим правилам (например, предложим отбросить новый отчёт).
                self.on_close()
                return
            if action == "wait_cancel":
                self._close_requested = True
                self.sync()
                return
            if action == "confirm_discard":
                if not self._confirm(DISCARD_QUESTION, "Отбросить", "Остаться"):
                    self.sync()
                    return
                if self.session.state == VIEW and self.session.saved_path is None:
                    self._destroy()
                else:
                    self.on_close()
                return
            self._destroy()

        # --- цикл опроса очереди --------------------------------------------
        def poll(self) -> None:
            if self._destroyed:
                return
            self._after_id = None
            try:
                self.session.poll()
                if (
                    self._pending_start
                    and self.session.state in (READY, ERROR)
                    and not self.session.thread_alive()
                ):
                    self._pending_start = False
                    self._start_recording()
                else:
                    self.sync()
                if (
                    self._close_requested
                    and self.session.state == READY
                    and not self.session.thread_alive()
                ):
                    self._destroy()
                    return
            finally:
                if not self._destroyed and self._after_id is None:
                    self._after_id = root.after(100, self.poll)

        def _destroy(self) -> None:
            if self._destroyed:
                return
            self._destroyed = True
            if self._after_id is not None:
                try:
                    root.after_cancel(self._after_id)
                except tk.TclError:
                    pass
                self._after_id = None
            try:
                root.destroy()
            except tk.TclError:
                pass

    def layout_on_root_resize(event):
        if event.widget is root:
            update_wrap()

    gui = Gui()
    root.protocol("WM_DELETE_WINDOW", gui.on_close)
    root.bind("<Configure>", layout_on_root_resize, add="+")
    root.update_idletasks()
    update_wrap()
    gui.sync()
    gui._after_id = root.after(100, gui.poll)
    root.mainloop()
    return 0


def main(argv: list[str] | None = None) -> int:
    """Точка входа: на неподдерживаемой ОС сообщение и ненулевой код."""
    if not platform_supported():
        print(PLATFORM_ERROR, file=sys.stderr)
        return 2
    try:
        return _run_gui()
    except Exception as exc:  # без консоли в windowed-сборке сообщение не видно
        print(f"Не удалось запустить окно: {type(exc).__name__}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
