"""Тесты представления, HTML, экранирования, состава файла и сохранения."""

import os
import tempfile
import threading
import unittest
from html.parser import HTMLParser
from pathlib import Path
from unittest import mock

import report
from analysis import Frame, Row, make_row
from collector import process_name
from report import (
    HEADERS,
    html_table_body,
    percent,
    presentation,
    preview_text,
    program_list,
    render_html,
    row_cells,
    save_report,
    seconds,
)
from test_analysis import demo_rows

VOID_TAGS = {"meta", "br", "hr", "img", "link", "input", "area", "base", "col",
             "embed", "param", "source", "track", "wbr"}


# --- HTML-парсер для проверок -------------------------------------------------

class Node:
    def __init__(self, tag, attrs):
        self.tag = tag
        self.attrs = dict(attrs)
        self.children = []

    def text(self):
        parts = []
        for child in self.children:
            parts.append(child if isinstance(child, str) else child.text())
        return "".join(parts)

    def iter_nodes(self):
        yield self
        for child in self.children:
            if isinstance(child, Node):
                yield from child.iter_nodes()


class TreeParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Node("#document", [])
        self.stack = [self.root]
        self.comments = []
        self.decls = []
        self.closed_tags = []

    def handle_decl(self, decl):
        self.decls.append(decl)

    def handle_comment(self, data):
        self.comments.append(data)

    def handle_starttag(self, tag, attrs):
        node = Node(tag, attrs)
        self.stack[-1].children.append(node)
        if tag not in VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.stack[-1].children.append(Node(tag, attrs))

    def handle_endtag(self, tag):
        self.closed_tags.append(tag)
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                break

    def handle_data(self, data):
        self.stack[-1].children.append(data)


def parse_html(text):
    parser = TreeParser()
    parser.feed(text)
    parser.close()
    return parser


def by_tag(parser_or_node, tag):
    nodes = parser_or_node.root.iter_nodes() if isinstance(parser_or_node, TreeParser) else parser_or_node.iter_nodes()
    return [node for node in nodes if node.tag == tag]


def extract_table(parser):
    tables = by_tag(parser, "table")
    assert len(tables) == 1
    table = tables[0]
    captions = [n.text() for n in table.iter_nodes() if n.tag == "caption"]
    headers = []
    for thead in [n for n in table.iter_nodes() if n.tag == "thead"]:
        headers = [(th.text(), th.attrs.get("scope")) for th in thead.iter_nodes() if th.tag == "th"]
    rows = []
    for tbody in [n for n in table.iter_nodes() if n.tag == "tbody"]:
        for tr in [n for n in tbody.iter_nodes() if n.tag == "tr"]:
            cells = [td.text() for td in tr.children if isinstance(td, Node) and td.tag == "td"]
            rows.append(cells)
    return captions, headers, rows


# --- форматирование -----------------------------------------------------------

class TestFormatting(unittest.TestCase):
    def test_seconds(self):
        self.assertEqual(seconds(0), "0,000")
        self.assertEqual(seconds(1), "0,001")
        self.assertEqual(seconds(999), "0,999")
        self.assertEqual(seconds(1000), "1,000")
        self.assertEqual(seconds(1500), "1,500")
        self.assertEqual(seconds(59999), "59,999")
        self.assertEqual(seconds(60000), "60,000")
        self.assertEqual(seconds(60300), "60,300")

    def test_percent(self):
        self.assertEqual(percent(0.0), "0,0 %")
        self.assertEqual(percent(0.04), "0,0 %")
        self.assertEqual(percent(12.5), "12,5 %")
        self.assertEqual(percent(62.5), "62,5 %")
        self.assertEqual(percent(75.0), "75,0 %")
        self.assertEqual(percent(100.0), "100,0 %")

    def test_program_list_variants(self):
        gap = Row(0, 1000, None, None, (), None, None)
        self.assertEqual(program_list(gap), "Нет измерения")

        no_match = Row(0, 1000, 10.0, 40.0, (), 0, 0)
        self.assertEqual(program_list(no_match), "Нет сопоставимых процессов")

        no_growth = Row(0, 1000, 10.0, 40.0, (), 2, 1)
        self.assertEqual(program_list(no_growth), "Нет прироста CPU")

        normal = Row(0, 1000, 75.0, 55.0, (("sync.exe", 25.0), ("editor.exe", 12.5)), 4, 0)
        self.assertEqual(program_list(normal), "sync.exe — 25,0 % · editor.exe — 12,5 %")

        tiny = Row(0, 1000, 10.0, 40.0, (("tiny.exe", 0.04), ("next.exe", 0.004),
                                          ("zero.exe", 0.0)), 3, 0)
        self.assertEqual(
            program_list(tiny),
            "tiny.exe — <0,1 % · next.exe — <0,1 % · zero.exe — 0,0 %",
        )

    def test_row_cells_measured_and_gap(self):
        row = Row(1000, 2000, 75.0, 55.0, (("sync.exe", 25.0),), 4, 0)
        self.assertEqual(
            row_cells(row, False),
            ("1,000–2,000", "75,0 %", "55,0 %", "sync.exe — 25,0 %", "4", "0"),
        )
        self.assertEqual(
            row_cells(row, True),
            ("1,000–2,000 · Момент нажатия", "75,0 %", "55,0 %",
             "sync.exe — 25,0 %", "4", "0"),
        )
        gap = Row(2000, 5000, None, None, (), None, None)
        self.assertEqual(
            row_cells(gap, False),
            ("2,000–5,000 · Пропуск", "—", "—", "Нет измерения", "—", "—"),
        )
        self.assertEqual(
            row_cells(gap, True),
            ("2,000–5,000 · Момент нажатия · Пропуск", "—", "—", "Нет измерения", "—", "—"),
        )

    def test_zero_counters_are_printed_as_zero(self):
        row = Row(0, 1000, 0.0, 0.0, (), 0, 0)
        cells = row_cells(row, False)
        self.assertEqual(cells[1], "0,0 %")
        self.assertEqual(cells[2], "0,0 %")
        self.assertEqual(cells[4], "0")
        self.assertEqual(cells[5], "0")


# --- представление ------------------------------------------------------------

EXPECTED_DEMO_ROWS = [
    ("0,000–1,000", "62,5 %", "54,0 %",
     "editor.exe — 25,0 % · sync.exe — 12,5 %", "3", "1"),
    ("1,000–2,000 · Момент нажатия", "75,0 %", "55,0 %",
     "sync.exe — 25,0 % · editor.exe — 12,5 %", "4", "0"),
    ("2,000–5,000 · Пропуск", "—", "—", "Нет измерения", "—", "—"),
    ("5,000–6,000", "75,0 %", "56,0 %", "editor.exe — 12,5 %", "2", "0"),
]


class TestPresentation(unittest.TestCase):
    def setUp(self):
        self.rows = demo_rows()
        self.view = presentation(self.rows, 1500)

    def test_contract_and_headers(self):
        self.assertEqual(set(self.view), {"summary", "headers", "rows", "notes"})
        self.assertIsInstance(self.view["summary"], list)
        self.assertIsInstance(self.view["rows"], list)
        self.assertIsInstance(self.view["notes"], list)
        self.assertEqual(self.view["headers"], list(HEADERS))
        self.assertEqual(
            self.view["headers"],
            ["Интервал, с", "Общий CPU", "Занятая память", "Программы по CPU",
             "Сопоставлено процессов", "Пропущено при чтении"],
        )
        self.assertTrue(all(isinstance(line, str) for line in self.view["summary"]))
        self.assertTrue(all(isinstance(cells, tuple) and len(cells) == 6
                            for cells in self.view["rows"]))
        self.assertTrue(all(isinstance(v, str) for cells in self.view["rows"] for v in cells))

    def test_first_summary_line_and_table_rows(self):
        self.assertEqual(
            self.view["summary"][0],
            "Длительность 6,000 с. Измерено интервалов 3. Пропущено 1",
        )
        self.assertEqual(self.view["rows"], EXPECTED_DEMO_ROWS)
        self.assertEqual(len(self.view["rows"]), 4)
        self.assertTrue(all(len(cells) == 6 for cells in self.view["rows"]))

    def test_mark_and_peak_blocks_contain_all_six_cells(self):
        summary = self.view["summary"]
        self.assertEqual(summary[1], "Момент нажатия 1,500 с")
        # Блок отметки: интервал 1,000–2,000 с (вторая строка).
        self.assertEqual(summary[2:8], [
            "Интервал: 1,000–2,000 с",
            "Общий CPU: 75,0 %",
            "Занятая память: 55,0 %",
            "Программы по CPU: sync.exe — 25,0 % · editor.exe — 12,5 %",
            "Сопоставлено процессов: 4",
            "Пропущено при чтении: 0",
        ])
        # Пик — тоже вторая строка (75,0 % раньше последней строки с 75,0 %).
        peak_at = summary.index("Пик общего CPU")
        self.assertEqual(summary[peak_at + 1:peak_at + 7], [
            "Интервал: 1,000–2,000 с",
            "Общий CPU: 75,0 %",
            "Занятая память: 55,0 %",
            "Программы по CPU: sync.exe — 25,0 % · editor.exe — 12,5 %",
            "Сопоставлено процессов: 4",
            "Пропущено при чтении: 0",
        ])
        self.assertEqual(summary.count("Пик общего CPU"), 1)

    def test_values_in_summary_and_table_come_from_same_formatters(self):
        summary_text = "\n".join(self.view["summary"])
        mark_cells = self.view["rows"][1]
        for cell in mark_cells[1:]:
            self.assertIn(cell, summary_text)
        self.assertIn("1,000–2,000", summary_text)
        # В таблице отметка стоит только у выбранной строки.
        marked = [cells[0] for cells in self.view["rows"] if "Момент нажатия" in cells[0]]
        self.assertEqual(marked, ["1,000–2,000 · Момент нажатия"])

    def test_no_mark(self):
        view = presentation(self.rows, None)
        self.assertEqual(view["summary"][1], "Момент нажатия не отмечен")
        self.assertIn("Пик общего CPU", view["summary"])
        self.assertNotIn("Момент нажатия 1,500 с", view["summary"])
        self.assertFalse(any("Момент нажатия" in cells[0] for cells in view["rows"]))
        self.assertEqual(view["rows"][1][0], "1,000–2,000")
        self.assertEqual(view["rows"][1][1:], EXPECTED_DEMO_ROWS[1][1:])

    def test_mark_in_gap_saves_gap_bounds_and_message(self):
        view = presentation(self.rows, 2500)
        summary = view["summary"]
        self.assertEqual(summary[1], "Момент нажатия 2,500 с")
        self.assertEqual(summary[2], "Для момента нажатия нет измерения")
        self.assertIn("Интервал: 2,000–5,000 с · Пропуск", summary)
        self.assertIn("Общий CPU: —", summary)
        self.assertIn("Занятая память: —", summary)
        self.assertIn("Программы по CPU: Нет измерения", summary)
        # Пик остаётся корректным (вторая строка).
        peak_at = summary.index("Пик общего CPU")
        self.assertEqual(summary[peak_at + 1], "Интервал: 1,000–2,000 с")
        self.assertEqual(summary[peak_at + 2], "Общий CPU: 75,0 %")
        # Пропуск помечен и в таблице.
        self.assertEqual(
            view["rows"][2],
            ("2,000–5,000 · Момент нажатия · Пропуск", "—", "—", "Нет измерения", "—", "—"),
        )
        marked = [i for i, cells in enumerate(view["rows"]) if "Момент нажатия" in cells[0]]
        self.assertEqual(marked, [2])

    def test_zero_mark_is_valid_and_selects_first_row(self):
        view = presentation(self.rows, 0)
        self.assertEqual(view["summary"][1], "Момент нажатия 0,000 с")
        self.assertEqual(view["rows"][0][0], "0,000–1,000 · Момент нажатия")
        self.assertEqual(view["rows"][1][0], "1,000–2,000")
        # В сводке отметки — показатели первой строки, а пика — второй.
        self.assertIn("Общий CPU: 62,5 %", view["summary"])
        peak_at = view["summary"].index("Пик общего CPU")
        self.assertEqual(view["summary"][peak_at + 2], "Общий CPU: 75,0 %")

    def test_mark_on_right_boundary_belongs_to_left_row(self):
        view = presentation(self.rows, 1000)
        self.assertEqual(view["summary"][1], "Момент нажатия 1,000 с")
        self.assertEqual(view["rows"][0][0], "0,000–1,000 · Момент нажатия")
        self.assertIn("Общий CPU: 62,5 %", view["summary"])
        self.assertEqual(view["rows"][1][0], "1,000–2,000")

    def test_mark_outside_recording_has_no_measurement(self):
        view = presentation(self.rows, 99_000)
        self.assertEqual(view["summary"][1], "Момент нажатия 99,000 с")
        self.assertEqual(view["summary"][2], "Для момента нажатия нет измерения")
        self.assertFalse(any("Момент нажатия" in cells[0] for cells in view["rows"]))
        self.assertIn("Пик общего CPU", view["summary"])

    def test_all_intervals_skipped(self):
        origin = 0
        prev = Frame(origin, 0.0, 50.0, {}, 0)
        cur = Frame(90_000_000_000, 99.0, 80.0, {(1, 1.0): ("x.exe", 5.0)}, 2)
        rows = (make_row(prev, cur, origin, 4),)
        self.assertEqual((rows[0].start_ms, rows[0].end_ms), (0, 60000))
        self.assertIsNone(rows[0].cpu)

        view = presentation(rows, 30000)
        self.assertEqual(view["rows"], [
            ("0,000–60,000 · Момент нажатия · Пропуск", "—", "—",
             "Нет измерения", "—", "—"),
        ])
        summary = view["summary"]
        self.assertEqual(
            summary[0],
            "Длительность 60,000 с. Измерено интервалов 0. Пропущено 1",
        )
        self.assertEqual(summary[1], "Момент нажатия 30,000 с")
        self.assertEqual(summary[2], "Для момента нажатия нет измерения")
        self.assertIn("Интервал: 0,000–60,000 с · Пропуск", summary)
        self.assertEqual(summary.count("Интервал: 0,000–60,000 с · Пропуск"), 1)
        self.assertIn("За время записи нет измеренных интервалов", summary)
        self.assertNotIn("Пик общего CPU: 99,0 %", summary)
        self.assertNotIn("99,0 %", "\n".join(summary + [c for r in view["rows"] for c in r]))
        self.assertFalse(any("Общий CPU: 99" in line for line in summary))

        view_no_mark = presentation(rows, None)
        self.assertEqual(view_no_mark["summary"][1], "Момент нажатия не отмечен")
        self.assertIn("За время записи нет измеренных интервалов", view_no_mark["summary"])
        self.assertEqual(view_no_mark["rows"][0][0], "0,000–60,000 · Пропуск")

    def test_actual_duration_taken_from_last_row(self):
        rows = (
            Row(0, 1000, 10.0, 40.0, (), 0, 0),
            Row(1000, 60300, 50.0, 45.0, (), 0, 0),
        )
        view = presentation(rows, 1000)
        self.assertTrue(view["summary"][0].startswith("Длительность 60,300 с."))
        self.assertEqual(view["rows"][-1][0], "1,000–60,300")
        self.assertEqual(view["rows"][-1][1], "50,0 %")

    def test_equal_peaks_pick_earliest_and_zero_peak_is_valid(self):
        rows = (
            Row(0, 1000, 0.0, 10.0, (), 0, 0),
            Row(1000, 2000, 0.0, 20.0, (), 0, 0),
        )
        view = presentation(rows, None)
        peak_at = view["summary"].index("Пик общего CPU")
        self.assertEqual(view["summary"][peak_at + 1], "Интервал: 0,000–1,000 с")
        self.assertEqual(view["summary"][peak_at + 2], "Общий CPU: 0,0 %")
        self.assertNotIn("За время записи нет измеренных интервалов", view["summary"])

        rows_high = (
            Row(0, 1000, 50.0, 10.0, (), 0, 0),
            Row(1000, 2000, 50.0, 20.0, (), 0, 0),
        )
        view_high = presentation(rows_high, None)
        peak_at = view_high["summary"].index("Пик общего CPU")
        self.assertEqual(view_high["summary"][peak_at + 1], "Интервал: 0,000–1,000 с")

    def test_no_match_vs_no_growth_and_system_values_kept(self):
        rows = (
            Row(0, 1000, 10.0, 40.0, (), 0, 0),
            Row(1000, 2000, 0.0, 41.0, (), 2, 1),
        )
        view = presentation(rows, 1500)
        self.assertEqual(
            view["rows"][0],
            ("0,000–1,000", "10,0 %", "40,0 %", "Нет сопоставимых процессов", "0", "0"),
        )
        self.assertEqual(
            view["rows"][1],
            ("1,000–2,000 · Момент нажатия", "0,0 %", "41,0 %",
             "Нет прироста CPU", "2", "1"),
        )
        self.assertIn("Программы по CPU: Нет прироста CPU", view["summary"])
        self.assertIn("Общий CPU: 0,0 %", view["summary"])
        self.assertIn("Занятая память: 41,0 %", view["summary"])

    def test_tiny_share_and_special_names_in_summary_and_table(self):
        row = Row(
            0, 1000, 12.5, 40.0,
            (("a&b.exe", 0.04), ("<img onerror=x>.exe", 12.5)), 2, 0,
        )
        view = presentation((row,), 500)
        expected_programs = "a&b.exe — <0,1 % · <img onerror=x>.exe — 12,5 %"
        self.assertEqual(view["rows"][0][3], expected_programs)
        self.assertIn(f"Программы по CPU: {expected_programs}", view["summary"])
        self.assertIn("Общий CPU: 12,5 %", view["summary"])
        self.assertEqual(view["rows"][0][1], "12,5 %")

    def test_notes_cover_interpretation_limits(self):
        notes = "\n".join(self.view["notes"])
        for fragment in (
            "общего CPU",
            "правой границе интервала",
            "конце замера",
            "не охватывает процессы, появившиеся или исчезнувшие между обходами",
            "Момент нажатия",
            "нажатия кнопки",
            "не устанавливает причину",
            "Пропуск",
            "2,500 с",
            "утечку памяти",
            "GPU",
            "без даты, имени компьютера и часового пояса",
        ):
            self.assertIn(fragment, notes)

    def test_empty_rows_are_handled_gracefully(self):
        view = presentation((), None)
        self.assertEqual(
            view["summary"][0],
            "Длительность 0,000 с. Измерено интервалов 0. Пропущено 0",
        )
        self.assertEqual(view["summary"][1], "Момент нажатия не отмечен")
        self.assertIn("За время записи нет измеренных интервалов", view["summary"])
        self.assertEqual(view["rows"], [])

    def test_preview_contains_all_summary_cells_and_notes(self):
        text = preview_text(self.view)
        for line in self.view["summary"]:
            self.assertIn(line, text)
        for note in self.view["notes"]:
            self.assertIn(note, text)
        headers = self.view["headers"]
        for cells in self.view["rows"]:
            self.assertEqual(len(cells), len(headers))
            for header, cell in zip(headers, cells):
                self.assertIn(f"{header}: {cell}", text)
        self.assertIn("Все интервалы", text)
        self.assertNotIn("<html", text)


# --- HTML --------------------------------------------------------------------

ALLOWED_TAGS = {
    "html", "head", "meta", "title", "style", "body", "div", "header", "main",
    "section", "h1", "h2", "p", "ul", "li", "table", "caption", "thead", "tbody",
    "tr", "th", "td", "footer",
}
ALLOWED_ATTRS = {
    "html": {"lang"},
    "meta": {"charset", "name", "content"},
    "section": {"aria-labelledby", "id"},
    "h2": {"id"},
    "div": {"class"},
    "ul": {"class"},
    "p": {"class"},
    "th": {"scope"},
}


class TestRenderHtml(unittest.TestCase):
    def setUp(self):
        self.rows = demo_rows()
        self.view = presentation(self.rows, 1500)
        self.html = render_html(self.view)
        self.parser = parse_html(self.html)

    def test_document_shell(self):
        self.assertTrue(self.html.startswith("<!doctype html>\n"))
        self.assertEqual(self.parser.decls, ["doctype html"])
        html_nodes = by_tag(self.parser, "html")
        self.assertEqual(len(html_nodes), 1)
        self.assertEqual(html_nodes[0].attrs.get("lang"), "ru")
        metas = by_tag(self.parser, "meta")
        self.assertEqual(metas[0].attrs.get("charset"), "utf-8")
        viewport = [m for m in metas if m.attrs.get("name") == "viewport"]
        self.assertEqual(len(viewport), 1)
        titles = by_tag(self.parser, "title")
        self.assertEqual(len(titles), 1)
        self.assertIn("Минута нагрузки", titles[0].text())
        h1 = by_tag(self.parser, "h1")
        self.assertEqual(len(h1), 1)
        self.assertEqual(h1[0].text(), "Минута нагрузки")
        h2 = by_tag(self.parser, "h2")
        self.assertEqual([n.text() for n in h2], ["Сводка", "Все интервалы", "Пояснения"])
        for node in h2:
            self.assertTrue(node.attrs.get("id"))

    def test_summary_and_notes_match_view(self):
        summary_items = [li.text() for li in by_tag(by_tag(self.parser, "ul")[0], "li")]
        self.assertEqual(summary_items, self.view["summary"])
        uls = by_tag(self.parser, "ul")
        self.assertEqual(len(uls), 2)
        notes_items = [li.text() for li in uls[1].iter_nodes() if li.tag == "li"]
        self.assertEqual(notes_items, self.view["notes"])

    def test_table_structure_cells_and_headers(self):
        captions, headers, rows = extract_table(self.parser)
        self.assertEqual(len(captions), 1)
        self.assertTrue(captions[0].strip())
        self.assertEqual([h[0] for h in headers], self.view["headers"])
        self.assertEqual([h[1] for h in headers], ["col"] * 6)
        self.assertEqual(rows, [list(r) for r in self.view["rows"]])
        self.assertEqual(len(rows), 4)
        self.assertTrue(all(len(r) == 6 for r in rows))
        self.assertEqual(rows[0], list(EXPECTED_DEMO_ROWS[0]))
        self.assertEqual(rows[1], list(EXPECTED_DEMO_ROWS[1]))
        self.assertEqual(rows[2], list(EXPECTED_DEMO_ROWS[2]))
        self.assertEqual(rows[3], list(EXPECTED_DEMO_ROWS[3]))
        self.assertEqual(html_table_body(self.view).count("<tr>"), 4)
        # В теле таблицы только td, без th.
        tbody = by_tag(self.parser, "tbody")[0]
        self.assertEqual(by_tag(tbody, "th"), [])

    def test_order_mark_then_peak_then_all_intervals(self):
        text = self.parser.root.text()
        # В сводке сначала блок отметки, затем пик, затем раздел всех интервалов.
        mark_pos = text.index("Момент нажатия 1,500 с")
        peak_pos = text.index("Пик общего CPU")
        intervals_pos = text.index("Все интервалы")
        table_header_pos = text.index("Интервал, с")
        self.assertLess(mark_pos, peak_pos)
        self.assertLess(peak_pos, intervals_pos)
        self.assertLess(intervals_pos, table_header_pos)
        # Пик идёт после отметки и до таблицы; пояснения — после таблицы.
        self.assertLess(table_header_pos, text.index("Пояснения"))

    def test_no_script_external_resources_or_hidden_data(self):
        tags = {node.tag for node in self.parser.root.iter_nodes() if node.tag != "#document"}
        self.assertTrue(tags <= ALLOWED_TAGS, tags - ALLOWED_TAGS)
        for node in self.parser.root.iter_nodes():
            allowed = ALLOWED_ATTRS.get(node.tag, set())
            for name in node.attrs:
                self.assertIn(name, allowed, f"{node.tag}:{name}")
                self.assertFalse(name.lower().startswith("on"))
        self.assertEqual(self.parser.comments, [])
        lowered = self.html.lower()
        for forbidden in (
            "<script", "</script", "<link", "<img", "<iframe", "<object", "<embed",
            "<audio", "<video", "<source", "<form", "<input", "<button", "<a ",
            "src=", "href=", "javascript:", "http://", "https://", "//", "@import",
            "url(", "expression(", "<base", "<svg", "<canvas", "<template",
        ):
            self.assertNotIn(forbidden, lowered, forbidden)
        style_text = by_tag(self.parser, "style")[0].text().lower()
        self.assertIn("@media print", style_text)
        self.assertIn("overflow-x: auto", style_text)
        self.assertIn("overflow-wrap: anywhere", style_text)
        self.assertIn("font-size: 100%", style_text)
        # Скрытых элементов и атрибутов нет.
        self.assertNotIn("hidden", lowered)
        self.assertNotIn("display: none", style_text)
        self.assertNotIn("visibility: hidden", style_text)

    def test_html_has_no_bom_and_is_utf8_friendly(self):
        self.assertFalse(self.html.startswith("\ufeff"))
        encoded = self.html.encode("utf-8")
        self.assertEqual(encoded[:15], b"<!doctype html>")
        self.assertIn("Момент нажатия", encoded.decode("utf-8"))

    def test_escaping_synthetic_names_and_tiny_share(self):
        row = Row(
            0, 1000, 12.5, 40.0,
            (("a&b.exe", 0.04), ("<img onerror=x>.exe", 12.5), ('"q".exe', 1.0)),
            3, 0,
        )
        view = presentation((row,), 500)
        html = render_html(view)
        self.assertNotIn("<img", html.lower())
        self.assertIn("&lt;img onerror=x&gt;.exe", html)
        self.assertIn("a&amp;b.exe", html)
        self.assertIn("&lt;0,1 %", html)
        self.assertIn("&quot;q&quot;.exe", html)
        self.assertNotIn("&amp;lt;", html)  # ровно одно экранирование
        self.assertNotIn("&amp;amp;", html)

        parser = parse_html(html)
        self.assertEqual(by_tag(parser, "img"), [])
        for node in parser.root.iter_nodes():
            self.assertNotIn("onerror", node.attrs)
        _, _, rows = extract_table(parser)
        self.assertEqual(rows, [list(view["rows"][0])])
        self.assertEqual(
            rows[0][3],
            'a&b.exe — <0,1 % · <img onerror=x>.exe — 12,5 % · "q".exe — 1,0 %',
        )
        # Текст ячеек после разбора совпадает с обычным текстом представления.
        summary_items = [li.text() for li in by_tag(by_tag(parser, "ul")[0], "li")]
        self.assertEqual(summary_items, view["summary"])
        self.assertTrue(any("<0,1 %" in line for line in summary_items))

    def test_file_contains_no_paths_pids_birth_times_or_raw_identifiers(self):
        unique_user = "fixture-user-UNIQUE-938471"
        pid = 987654321
        born = 1234567890.25
        raw_path = f"C:\\Users\\{unique_user}\\Tools\\VerySecretTool.EXE"
        name = process_name(raw_path)
        self.assertEqual(name, "verysecrettool.exe")
        origin = 4_000_000_000
        prev = Frame(origin, 0.0, 50.0, {(pid, born): (name, 0.0)}, 0)
        cur = Frame(origin + 1_000_000_000, 20.0, 51.0, {(pid, born): (name, 0.5)}, 0)
        row = make_row(prev, cur, origin, 4)
        view = presentation((row,), 500)
        html = render_html(view)
        preview = preview_text(view)
        summary_text = "\n".join(view["summary"] + view["notes"] +
                                 [c for r in view["rows"] for c in r])

        self.assertIn("verysecrettool.exe", html)
        for leaked in (
            unique_user, "fixture-user", "Users", "Tools", "VerySecretTool",
            raw_path, str(pid), "987654321", "1234567890", "1234567890.25",
            "create_time", "created", "processes", "pid",
        ):
            self.assertNotIn(leaked, html, leaked)
            self.assertNotIn(leaked, preview, leaked)
            self.assertNotIn(leaked, summary_text, leaked)

        parser = parse_html(html)
        self.assertEqual(parser.comments, [])
        for node in parser.root.iter_nodes():
            for value in node.attrs.values():
                for leaked in (unique_user, str(pid), "1234567890", "VerySecretTool"):
                    self.assertNotIn(leaked, value or "")
        # В документе только относительное время, без даты и года.
        self.assertNotRegex(html, r"\b20\d\d-\d\d-\d\d\b")
        self.assertIn("0,000–1,000", html)
        self.assertNotIn("4,000", html.split("Все интервалы", 1)[1].split("0,000–1,000")[0])

    def test_html_is_deterministic(self):
        self.assertEqual(render_html(self.view), self.html)


# --- сохранение ---------------------------------------------------------------

def list_dir(directory: Path):
    return sorted(p.name for p in directory.iterdir())


def make_windows_rename(lock=None, *, fail_targets=(), fail_always=False, calls=None):
    """Двойник os.rename с семантикой Windows: существующая цель -> FileExistsError."""
    lock = lock or threading.Lock()
    real_rename = os.rename

    def win_rename(src, dst):
        with lock:
            if calls is not None:
                calls.append((Path(src), Path(dst)))
            if fail_always:
                raise PermissionError("rename denied")
            destination = Path(dst)
            if destination.name in fail_targets:
                raise PermissionError("rename denied for target")
            if destination.exists():
                raise FileExistsError(str(destination))
            real_rename(src, dst)

    return win_rename


class TestSaveReportCrossPlatform(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.dir = self.root / "Отчёты"
        self.dir.mkdir()
        self.html1 = "<!doctype html><html lang=\"ru\"><body>первый</body></html>"
        self.html2 = "<!doctype html><html lang=\"ru\"><body>второй</body></html>"

    def tearDown(self):
        self._tmp.cleanup()

    def test_platform_guard_on_non_windows(self):
        if os.name == "nt":
            self.skipTest("Проверка только для не-Windows")
        with self.assertRaisesRegex(RuntimeError, "Сохранение поддерживается на Windows"):
            save_report(self.dir, self.html1)
        self.assertEqual(list_dir(self.dir), [])

    def test_two_saves_distinct_names_full_bytes_and_existing_preserved(self):
        rename = make_windows_rename()
        first = report._save_report(self.dir, self.html1, rename=rename)
        self.assertEqual(first, self.dir / "pc-minute.html")
        self.assertEqual(first.read_bytes(), self.html1.encode("utf-8"))
        self.assertFalse(first.read_bytes().startswith(b"\xef\xbb\xbf"))

        second = report._save_report(self.dir, self.html2, rename=rename)
        self.assertEqual(second, self.dir / "pc-minute-2.html")
        self.assertEqual(second.read_bytes(), self.html2.encode("utf-8"))
        # Первый файл сохранил контрольные байты.
        self.assertEqual(first.read_bytes(), self.html1.encode("utf-8"))
        self.assertEqual(list_dir(self.dir), ["pc-minute-2.html", "pc-minute.html"])

        third = report._save_report(self.dir, self.html1, rename=rename)
        self.assertEqual(third.name, "pc-minute-3.html")
        self.assertEqual(third.read_bytes(), self.html1.encode("utf-8"))
        self.assertEqual(list_dir(self.dir),
                         ["pc-minute-2.html", "pc-minute-3.html", "pc-minute.html"])

    def test_preexisting_files_with_control_bytes_are_untouched(self):
        sentinel1 = b"CONTROL-BYTES-1\x00\xff\xfe"
        sentinel2 = b"CONTROL-BYTES-2\r\n"
        (self.dir / "pc-minute.html").write_bytes(sentinel1)
        (self.dir / "pc-minute-2.html").write_bytes(sentinel2)
        rename = make_windows_rename()
        target = report._save_report(self.dir, self.html1, rename=rename)
        self.assertEqual(target, self.dir / "pc-minute-3.html")
        self.assertEqual((self.dir / "pc-minute.html").read_bytes(), sentinel1)
        self.assertEqual((self.dir / "pc-minute-2.html").read_bytes(), sentinel2)
        self.assertEqual(target.read_bytes(), self.html1.encode("utf-8"))
        self.assertFalse(any(name.startswith(".pc-minute-") for name in list_dir(self.dir)))

    def test_fsync_before_closed_rename_and_utf8_no_bom(self):
        events = []
        base_rename = make_windows_rename()

        def logging_rename(src, dst):
            events.append(("rename", Path(src), Path(dst)))
            return base_rename(src, dst)

        def fake_fsync(fd):
            events.append(("fsync", fd))
            os.fsync(fd)  # настоящий fsync допустим

        target = report._save_report(
            self.dir, self.html1, rename=logging_rename, fsync=fake_fsync
        )
        self.assertEqual(target.name, "pc-minute.html")
        # fsync вызван до rename; временный файл к моменту rename уже закрыт и лежит в папке.
        self.assertEqual([e[0] for e in events], ["fsync", "rename"])
        self.assertIsInstance(events[0][1], int)
        src, dst = events[1][1], events[1][2]
        self.assertEqual(src.parent, self.dir)
        self.assertTrue(src.name.startswith(".pc-minute-"))
        self.assertTrue(src.name.endswith(".tmp"))
        self.assertEqual(dst, self.dir / "pc-minute.html")
        payload = target.read_bytes()
        self.assertEqual(payload, self.html1.encode("utf-8"))
        self.assertFalse(payload.startswith(b"\xef\xbb\xbf"))
        self.assertEqual(list_dir(self.dir), ["pc-minute.html"])

    def test_fsync_failure_has_no_final_file_and_removes_temp(self):
        (self.dir / "other.txt").write_bytes(b"keep")
        rename_calls = []

        def failing_fsync(fd):
            raise OSError("disk full")

        with self.assertRaises(OSError):
            report._save_report(
                self.dir, self.html1,
                rename=make_windows_rename(calls=rename_calls),
                fsync=failing_fsync,
            )
        self.assertEqual(rename_calls, [])
        self.assertEqual(list_dir(self.dir), ["other.txt"])
        self.assertEqual((self.dir / "other.txt").read_bytes(), b"keep")
        # Настоящий os.fsync, подменённый через модуль, тоже приводит к очистке.
        with mock.patch.object(report.os, "fsync", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                report._save_report(self.dir, self.html2, rename=make_windows_rename())
        self.assertEqual(list_dir(self.dir), ["other.txt"])

    def test_rename_failure_removes_temp_and_keeps_existing_files(self):
        sentinel = b"SENTINEL-CONTROL-BYTES"
        (self.dir / "pc-minute.html").write_bytes(sentinel)
        calls = []
        with self.assertRaises(PermissionError):
            report._save_report(
                self.dir, self.html1,
                rename=make_windows_rename(fail_always=True, calls=calls),
            )
        self.assertEqual(len(calls), 1)
        self.assertEqual(list_dir(self.dir), ["pc-minute.html"])
        self.assertEqual((self.dir / "pc-minute.html").read_bytes(), sentinel)

        # Первая цель занята (FileExistsError), вторая запрещена (PermissionError).
        calls.clear()
        rename = make_windows_rename(fail_targets={"pc-minute-2.html"}, calls=calls)
        with self.assertRaises(PermissionError):
            report._save_report(self.dir, self.html2, rename=rename)
        self.assertEqual([dst.name for _, dst in calls],
                         ["pc-minute.html", "pc-minute-2.html"])
        self.assertEqual(list_dir(self.dir), ["pc-minute.html"])
        self.assertEqual((self.dir / "pc-minute.html").read_bytes(), sentinel)

    def test_parallel_saves_with_simulated_windows_rename(self):
        count = 8
        barrier = threading.Barrier(count)
        lock = threading.Lock()
        results = [None] * count
        errors = []

        def worker(index):
            try:
                payload = f"<!doctype html><p>отчёт {index}</p>"
                barrier.wait(timeout=5)
                target = report._save_report(
                    self.dir, payload, rename=make_windows_rename(lock=lock)
                )
                results[index] = (target, payload)
            except Exception as exc:  # pragma: no cover - сообщается в assert
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(count)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        self.assertEqual(errors, [])
        paths = [item[0] for item in results]
        self.assertEqual(len(set(paths)), count)
        self.assertEqual({p.name for p in paths},
                         {"pc-minute.html"} | {f"pc-minute-{n}.html" for n in range(2, count + 1)})
        for target, payload in results:
            self.assertEqual(target.read_bytes(), payload.encode("utf-8"))
        self.assertFalse(any(name.startswith(".pc-minute-") for name in list_dir(self.dir)))

    def test_missing_directory_fails_without_creating_files(self):
        missing = self.dir / "нет-такой-папки"
        with self.assertRaises(OSError):
            report._save_report(missing, self.html1, rename=make_windows_rename())
        self.assertFalse(missing.exists())
        self.assertEqual(list_dir(self.dir), [])


@unittest.skipUnless(os.name == "nt", "Требуется настоящая файловая система Windows")
class TestSaveReportWindows(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.dir = self.root / "Отчёты"
        self.dir.mkdir()
        self.html1 = "<!doctype html><html lang=\"ru\"><body>первый</body></html>"
        self.html2 = "<!doctype html><html lang=\"ru\"><body>второй</body></html>"

    def tearDown(self):
        self._tmp.cleanup()

    def test_real_save_twice_and_existing_bytes_intact(self):
        first = save_report(self.dir, self.html1)
        self.assertEqual(first.name, "pc-minute.html")
        self.assertEqual(first.read_bytes(), self.html1.encode("utf-8"))
        second = save_report(self.dir, self.html2)
        self.assertEqual(second.name, "pc-minute-2.html")
        self.assertEqual(second.read_bytes(), self.html2.encode("utf-8"))
        self.assertEqual(first.read_bytes(), self.html1.encode("utf-8"))
        self.assertEqual(list_dir(self.dir), ["pc-minute-2.html", "pc-minute.html"])
        self.assertFalse(any(n.startswith(".pc-minute-") for n in list_dir(self.dir)))

    def test_real_preexisting_file_is_not_overwritten(self):
        sentinel = b"CONTROL-BYTES\x00\xff"
        (self.dir / "pc-minute.html").write_bytes(sentinel)
        target = save_report(self.dir, self.html2)
        self.assertEqual(target.name, "pc-minute-2.html")
        self.assertEqual((self.dir / "pc-minute.html").read_bytes(), sentinel)
        self.assertEqual(target.read_bytes(), self.html2.encode("utf-8"))

    def test_real_parallel_saves_get_distinct_names(self):
        count = 6
        barrier = threading.Barrier(count)
        results = [None] * count
        errors = []

        def worker(index):
            try:
                payload = f"<!doctype html><p>отчёт {index}</p>"
                barrier.wait(timeout=10)
                results[index] = (save_report(self.dir, payload), payload)
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(count)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        self.assertEqual(errors, [])
        self.assertEqual(len({p for p, _ in results}), count)
        for target, payload in results:
            self.assertEqual(target.read_bytes(), payload.encode("utf-8"))
        self.assertFalse(any(n.startswith(".pc-minute-") for n in list_dir(self.dir)))

    def test_real_rename_failure_leaves_no_new_file_or_temp(self):
        sentinel = b"KEEP"
        (self.dir / "pc-minute.html").write_bytes(sentinel)
        with mock.patch.object(report.os, "rename", side_effect=PermissionError("denied")):
            with self.assertRaises(PermissionError):
                save_report(self.dir, self.html1)
        self.assertEqual(list_dir(self.dir), ["pc-minute.html"])
        self.assertEqual((self.dir / "pc-minute.html").read_bytes(), sentinel)

    def test_real_fsync_failure_leaves_no_new_file_or_temp(self):
        with mock.patch.object(report.os, "fsync", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                save_report(self.dir, self.html1)
        self.assertEqual(list_dir(self.dir), [])


if __name__ == "__main__":
    unittest.main()
