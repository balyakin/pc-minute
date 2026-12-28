"""Единое текстовое представление отчёта, HTML и сохранение файла.

`presentation()` превращает строки Row и относительную отметку в обычный
текст: его используют и окно предварительного просмотра, и render_html().
HTML самодостаточен: без JavaScript, внешних ресурсов и путей.
"""

from __future__ import annotations

import os
from html import escape
from itertools import count
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Sequence

from analysis import Row, marked_row, peak_row

HEADERS: tuple[str, ...] = (
    "Интервал, с",
    "Общий CPU",
    "Занятая память",
    "Программы по CPU",
    "Сопоставлено процессов",
    "Пропущено при чтении",
)

NOTES: tuple[str, ...] = (
    "Доли программ показаны относительно общего CPU компьютера: 100 % — это все "
    "логические процессоры, занятые в течение всего интервала. Время CPU нескольких "
    "экземпляров с одним именем суммируется до расчёта доли; из-за последовательного "
    "чтения процессов доли приблизительны и в сумме могут не совпадать с общим CPU.",
    "«Занятая память» — доля занятой физической памяти на правой границе интервала "
    "(в конце замера). Память не приписывается отдельным программам из списка CPU.",
    "«Сопоставлено процессов» — число экземпляров, которые удалось сравнить с "
    "предыдущим снимком. Экземпляры с нулевым приростом входят в это число, но не "
    "показываются в списке программ. В список попадают до трёх имён с наибольшим "
    "приростом времени CPU за интервал; имена сгруппированы по базовому имени "
    "исполняемого файла в нижнем регистре.",
    "«Пропущено при чтении» — число экземпляров процессов, которые не удалось "
    "прочитать при правом замере интервала: процесс исчез, отказано в доступе, "
    "сменился во время чтения или вернул непригодные значения. Это число не "
    "охватывает процессы, появившиеся или исчезнувшие между обходами.",
    "«Пропуск» появляется, когда между соседними снимками прошло больше 2,500 с: "
    "данных с обычным разрешением за этот отрезок нет, поэтому интервал не "
    "участвует в выборе пика. Снимок после пропуска становится новой базой. "
    "Интервалы короче шага могут усредняться, а последняя корректная строка может "
    "выходить за 60,000 с — её фактическая длительность показана в таблице.",
    "«Момент нажатия» — время обработки нажатия кнопки «Отметить задержку» "
    "интерфейсом программы относительно нуля записи. Отметка на правой границе "
    "интервала относится к интервалу слева. Совпадение по времени само по себе не "
    "устанавливает причину задержки.",
    "Измеряются только общая загрузка CPU, занятая физическая память и имена самых "
    "активных программ. По этим данным нельзя определить утечку памяти, ожидание "
    "диска, нагрузку GPU или сети и исходную причину задержки. В отчёте только "
    "относительное время записи: без даты, имени компьютера и часового пояса.",
)


def seconds(ms: int) -> str:
    """Миллисекунды в секунды с тремя знаками и десятичной запятой."""
    return f"{ms // 1000},{ms % 1000:03d}"


def percent(value: float) -> str:
    """Процент с одним знаком и десятичной запятой."""
    return f"{value:.1f}".replace(".", ",") + " %"


def program_list(row: Row) -> str:
    """Колонка «Программы по CPU» обычным текстом."""
    if row.cpu is None:
        return "Нет измерения"
    if not row.top:
        return "Нет прироста CPU" if row.matched else "Нет сопоставимых процессов"
    parts = []
    for name, share in row.top:
        value = (
            "<0,1 %"
            if share > 0 and f"{share:.1f}" == "0.0"
            else percent(share)
        )
        parts.append(f"{name} — {value}")
    return " · ".join(parts)


def row_cells(row: Row, selected: bool) -> tuple[str, ...]:
    """Шесть ячеек строки таблицы; selected добавляет метку отметки."""
    label = f"{seconds(row.start_ms)}–{seconds(row.end_ms)}"
    if selected:
        label += " · Момент нажатия"
    if row.cpu is None:
        return (label + " · Пропуск", "—", "—", program_list(row), "—", "—")
    return (
        label,
        percent(row.cpu),
        percent(row.ram),
        program_list(row),
        str(row.matched),
        str(row.unreadable),
    )


def _interval_text(row: Row) -> str:
    text = f"{seconds(row.start_ms)}–{seconds(row.end_ms)} с"
    if row.cpu is None:
        text += " · Пропуск"
    return text


def _detail_lines(row: Row) -> list[str]:
    """Все шесть показателей строки с понятными подписями для сводки."""
    cells = row_cells(row, False)
    return [
        f"Интервал: {_interval_text(row)}",
        f"Общий CPU: {cells[1]}",
        f"Занятая память: {cells[2]}",
        f"Программы по CPU: {cells[3]}",
        f"Сопоставлено процессов: {cells[4]}",
        f"Пропущено при чтении: {cells[5]}",
    ]


def presentation(rows: Sequence[Row], mark_ms: int | None) -> dict[str, Any]:
    """Собрать единое представление отчёта из строк и отметки.

    Возвращает словарь с ключами summary (список строк с подписями), headers
    (шесть названий колонок), rows (список шестёрок обычного текста) и notes
    (пояснения). Никаких сырых Frame, Row или путей в представлении нет.
    """
    rows = list(rows)
    duration_ms = rows[-1].end_ms if rows else 0
    measured = sum(1 for row in rows if row.cpu is not None)
    skipped = len(rows) - measured
    selected = marked_row(rows, mark_ms)

    summary: list[str] = [
        f"Длительность {seconds(duration_ms)} с. "
        f"Измерено интервалов {measured}. Пропущено {skipped}"
    ]

    if mark_ms is None:
        summary.append("Момент нажатия не отмечен")
    else:
        summary.append(f"Момент нажатия {seconds(mark_ms)} с")
        if selected is None:
            summary.append("Для момента нажатия нет измерения")
        else:
            if selected.cpu is None:
                summary.append("Для момента нажатия нет измерения")
            summary.extend(_detail_lines(selected))

    peak = peak_row(rows)
    summary.append("Пик общего CPU")
    if peak is None:
        summary.append("За время записи нет измеренных интервалов")
    else:
        summary.extend(_detail_lines(peak))

    table_rows = [row_cells(row, row is selected) for row in rows]
    return {
        "summary": summary,
        "headers": list(HEADERS),
        "rows": table_rows,
        "notes": list(NOTES),
    }


def preview_text(view: dict[str, Any]) -> str:
    """Обычный текст для прокручиваемого предпросмотра в окне."""
    lines: list[str] = ["Минута нагрузки", "", "Сводка"]
    lines.extend(view["summary"])
    lines.extend(["", "Все интервалы", ""])
    headers = view["headers"]
    for cells in view["rows"]:
        for header, cell in zip(headers, cells):
            lines.append(f"{header}: {cell}")
        lines.append("")
    if view["rows"]:
        lines.pop()
    lines.extend(["", "Пояснения"])
    for note in view["notes"]:
        lines.append(f"— {note}")
    return "\n".join(lines) + "\n"


def html_table_body(view: dict[str, Any]) -> str:
    """Тело таблицы: каждая ячейка экранируется ровно один раз при вставке."""
    parts = []
    for cells in view["rows"]:
        parts.append(
            "<tr>" + "".join(f"<td>{escape(v)}</td>" for v in cells) + "</tr>"
        )
    return "<tbody>" + "".join(parts) + "</tbody>"


_STYLE = """
:root { color-scheme: light; }
* { box-sizing: border-box; }
html { font-size: 100%; }
body {
  margin: 0;
  background: #f3f5f8;
  color: #16212e;
  font-family: system-ui, -apple-system, "Segoe UI", Roboto, "Noto Sans", Arial, sans-serif;
  font-size: 1rem;
  line-height: 1.55;
}
.page { max-width: 72rem; margin: 0 auto; padding: 1.5rem 1.25rem 2.5rem; }
header h1 { margin: 0 0 0.35rem; font-size: 2rem; line-height: 1.2; }
.lead { margin: 0; color: #3d4b5c; overflow-wrap: anywhere; }
h2 {
  margin: 2rem 0 0.75rem;
  padding-bottom: 0.3rem;
  border-bottom: 1px solid #c3cedb;
  font-size: 1.35rem;
  line-height: 1.25;
}
.summary { margin: 0; padding-left: 1.25rem; }
.summary li { margin: 0.3rem 0; overflow-wrap: anywhere; }
.table-wrap {
  overflow-x: auto;
  border: 1px solid #c3cedb;
  border-radius: 0.35rem;
  background: #ffffff;
}
table { width: 100%; min-width: 54rem; border-collapse: collapse; font-size: 0.95rem; }
caption { caption-side: top; padding: 0.6rem 0.7rem; text-align: left; font-weight: 600; }
th, td {
  padding: 0.5rem 0.65rem;
  border: 1px solid #c3cedb;
  text-align: left;
  vertical-align: top;
  overflow-wrap: anywhere;
  word-break: break-word;
}
thead th { background: #e5edf5; font-weight: 600; }
tbody tr:nth-child(even) td { background: #f7f9fc; }
.notes { margin: 0; padding-left: 1.25rem; }
.notes li { margin: 0.45rem 0; overflow-wrap: anywhere; }
footer { margin-top: 2rem; color: #4a5868; font-size: 0.9rem; }
@page { margin: 14mm; }
@media print {
  body { background: #ffffff; color: #000000; font-size: 10pt; }
  .page { max-width: none; margin: 0; padding: 0; }
  h2 { break-after: avoid; }
  .table-wrap { overflow: visible; border: none; border-radius: 0; }
  table { min-width: 0; font-size: 9.5pt; }
  th, td { padding: 0.3rem 0.4rem; }
  thead { display: table-header-group; }
  tr { break-inside: avoid; }
  tbody tr:nth-child(even) td { background: transparent; }
  footer { margin-top: 1rem; }
}
""".strip()


def render_html(view: dict[str, Any]) -> str:
    """Собрать самодостаточный HTML-документ из готового представления."""
    summary_items = "".join(f"<li>{escape(line)}</li>" for line in view["summary"])
    head_cells = "".join(
        f'<th scope="col">{escape(header)}</th>' for header in view["headers"]
    )
    notes_items = "".join(f"<li>{escape(note)}</li>" for note in view["notes"])
    table_body = html_table_body(view)
    return (
        "<!doctype html>\n"
        '<html lang="ru">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        "<title>Минута нагрузки — отчёт</title>\n"
        f"<style>{_STYLE}</style>\n"
        "</head>\n"
        "<body>\n"
        '<div class="page">\n'
        "<header>\n"
        "<h1>Минута нагрузки</h1>\n"
        '<p class="lead">Отчёт о минутной записи нагрузки компьютера: '
        "момент нажатия, пик общего CPU и все интервалы.</p>\n"
        "</header>\n"
        "<main>\n"
        '<section aria-labelledby="summary-heading">\n'
        '<h2 id="summary-heading">Сводка</h2>\n'
        f'<ul class="summary">{summary_items}</ul>\n'
        "</section>\n"
        '<section aria-labelledby="intervals-heading">\n'
        '<h2 id="intervals-heading">Все интервалы</h2>\n'
        '<div class="table-wrap">\n'
        "<table>\n"
        "<caption>Интервалы записи по порядку</caption>\n"
        f"<thead><tr>{head_cells}</tr></thead>\n"
        f"{table_body}\n"
        "</table>\n"
        "</div>\n"
        "</section>\n"
        '<section aria-labelledby="notes-heading">\n'
        '<h2 id="notes-heading">Пояснения</h2>\n'
        f'<ul class="notes">{notes_items}</ul>\n'
        "</section>\n"
        "</main>\n"
        "<footer>Файл отчёта программы «Минута нагрузки». "
        "Для просмотра достаточно браузера; сеть не требуется.</footer>\n"
        "</div>\n"
        "</body>\n"
        "</html>\n"
    )


def _save_report(
    directory: Path | str,
    html: str,
    *,
    rename=None,
    fsync=None,
) -> Path:
    """Записать HTML во временный файл выбранной папки и опубликовать переименованием.

    rename и fsync можно подменить в тестах; save_report() всегда использует
    os.rename и os.fsync. Удаляется только временный файл текущего вызова.
    """
    directory = Path(directory)
    rename = os.rename if rename is None else rename
    fsync = os.fsync if fsync is None else fsync
    payload = html.encode("utf-8")
    temp: Path | None = None
    try:
        with NamedTemporaryFile(
            dir=directory,
            prefix=".pc-minute-",
            suffix=".tmp",
            delete=False,
        ) as out:
            temp = Path(out.name)
            out.write(payload)
            out.flush()
            fsync(out.fileno())
        for n in count(1):
            filename = "pc-minute.html" if n == 1 else f"pc-minute-{n}.html"
            target = directory / filename
            try:
                rename(temp, target)
            except FileExistsError:
                continue
            temp = None
            return target
    finally:
        if temp is not None:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                # ОС могла не разрешить удаление временного файла: он может
                # остаться в выбранной папке, но исходная ошибка важнее.
                pass


def save_report(directory: Path, html: str) -> Path:
    """Сохранить отчёт в выбранную папку на Windows.

    На Windows os.rename не перезаписывает существующую цель и сообщает о
    конфликте FileExistsError, поэтому имя pc-minute-2.html и далее подбирается
    по результату самого переименования. На других ОС сохранение запрещено.
    """
    if os.name != "nt":
        raise RuntimeError("Сохранение поддерживается на Windows")
    return _save_report(directory, html)
