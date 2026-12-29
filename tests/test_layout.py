"""Списки из инструкций по монтажу и границы физических строк в PDF."""
import json

import pytest
from conftest import make_pdf

from app.pipeline import autofix, edits, layout, run
from app.pipeline.common import PageIndex
from app.settings_schema import DEFAULTS


def check(*lines, passes=("text", "layout"), **st):
    rows = [{"text": line, "block": 0, "line": i, "y": 10 * i} if isinstance(line, str) else line
            for i, line in enumerate(lines)]
    idx = PageIndex({"lines": [{"pdf_page": 1, "lines": rows}]})
    hits = layout.check(idx, st, passes)
    return autofix.dedupe(autofix.build_findings(hits, 5)[0])


@pytest.mark.parametrize("left,right", [
    ("а-", "кация"), ("акаци-", "я"), ("ст-", "вол"), ("цен-", "тр"),
    ("ра-", "йон"), ("кол-", "ьцо"), ("от-", "ъезд"), ("кам-", "ин"),
    ("ма-", "сса"), ("русс-", "кий"), ("кол\u00ad", "ьцо"), ("нагр-", "еватель"),
])
def test_bad_break(left, right):
    f, = check("Проверяем " + left, right + " здесь.")
    assert f["rule"] == "line_break" and f["type"] == "Орфография"
    assert left[:-1] + right in f["fix"] and not edits.plan(f)


@pytest.mark.parametrize("left,right", [
    ("за-", "полнении"), ("эле-", "мент"), ("рай-", "он"), ("коль-", "цо"), ("отъ-", "езд"),
    ("бе-", "заварийный"), ("без-", "аварийный"), ("мас-", "са"), ("со-", "жженный"),
    ("сес-", "тра"), ("се-", "стра"), ("сест-", "ра"), ("двух-", "атомный"), ("парк-", "отель"),
    ("бак-", "аккумулятор"), ("водо-", "нагреватель"), ("по-", "русски"), ("насос-", "дозатор"),
])
def test_allowed_break(left, right):
    assert not check(left, right)


@pytest.mark.parametrize("left,right,expected", [
    ("ТУ 27.51.25-010-", "5615385-2018", "ТУ 27.51.25-010-5615385-2018"),
    ("ГОСТ", "12.1.038-82", "ГОСТ 12.1.038-82"), ("SPL-", "200", "SPL-200"),
    ("20-", "й", "20-й"),
])
def test_code(left, right, expected):
    f, = check("Согласно " + left, right + ".")
    assert f["rule"] == "designation_break" and f["good"] == expected
    assert not edits.plan(f)


@pytest.mark.parametrize("a,b", [("•", "•"), ("▪", "▪"), ("–", "–"), ("1.", "2."), ("а)", "б)"), ("1)", "2)")])
def test_list(a, b):
    f, = check(a + " Установить бак. Проверить", "надежность опоры.", b + " Закрыть крышку.")
    assert f["fix"] == "Установить бак. Проверить надежность опоры;"
    assert edits.apply(f["src"], edits.plan(f)) == f["fix"]


def test_controls_and_false_positives():
    assert not check("• Установить насос;", "• Проверить давление.")
    assert not check("• Количество 5 шт.", "• Установить насос.")
    assert not check("1.1. Заголовок.", "1.2. Другая глава.")
    assert not check("Текст абзаца.", "Другое предложение.")
    assert not check("• Текст.", "• Еще текст.", list_punctuation=False)
    assert not check("ра-", "йон", line_breaks=False)
    assert not check("ра-", "йон", passes=["text"])
    assert not check("• Текст.", "• Еще текст.", passes=["layout"])
    assert not check({"text": "ра-", "x": 5, "y": 5, "right": 48, "height": 10},
                     {"text": "йон", "x": 180, "y": 17, "right": 239, "height": 10})


def test_separate_glyph():
    def line(text, x, y):
        return {"text": text, "x": x, "y": y, "height": 10, "right": x + 7}
    f, = check(line("▪", 11, 45), line("Установить бак.", 27, 45),
               line("▪", 11, 58), line("Подключить воду.", 27, 58))
    assert f["fix"] == "Установить бак;"


# Строки и знаки воспроизведены по двум снимкам. Тексты не зависят от конкретных шрифтов PDF.
INSTRUCTION = [
    "** допустимое отклонение фактического веса согласно ТУ 27.51.25-010-",
    "5615385-2018",
    "3.2 Порядок установки",
    "Установку и запуск производить в следующей последовательности:",
    "▪ Установить бак на плоскую горизонтальную площадку.",
    "▪ Смонтировать защитный наружный кожух.",
    "▪ Установить воздушный клапан (при необходимости).",
    "▪ Установить нагревательные элементы (ТЭНы), термостат (если требуется).",
    "▪ Установить термометр и манометр (при необходимости).",
    "▪ Произвести подключение к сети водоснабжения.",
    "▪ Установить заглушки на свободные от подключений патрубки.",
    "▪ Заполнить теплообменник теплоносителем (для водонагревателя со змеевиком).",
    "▪ Заполнить водонагреватель и систему водой и проверить герметичность соединений, при за-",
    "полнении «стравить» воздух при помощи воздушного клапана.",
    "▪ Произвести заземление водонагревателя в соответствии с ГОСТ 12.1.030-81, ГОСТ 12.1.038-82,",
    "а также «Правилами устройства электроустановок».",
    "▪ Произвести электроподключение нагревательных элементов. Каждый нагревательный эле-",
    "мент должен быть заземлен согласно ГОСТ 13268-88.",
]


def test_pdf_report(tmp_path):
    make_pdf(str(tmp_path / "source.pdf"), pages=1, lines=INSTRUCTION)
    st = dict(DEFAULTS, mode="rules", lt_enabled=False, hunspell_enabled=False, ai_provider="none")
    state = run.process(str(tmp_path), "Инструкция", st, lambda _: None, lambda *_: None)
    v = state["verify"]
    assert v["ok"] and v["passed"] == 25, v["checks"]
    rows = state["findings"]
    points = [f for f in rows if f["rule"] == "list_end"]
    assert len(points) == 10, [f["src"] for f in points]
    assert all(f["src"].endswith(".") and f["fix"] == f["src"][:-1] + ";" for f in points)
    assert not any("13268" in f["src"] or "элементов." in f["bad"] for f in points)
    assert not any(f["rule"] == "line_break" for f in rows)
    assert [f["good"] for f in rows if f["rule"] == "designation_break"] == ["ТУ 27.51.25-010-5615385-2018"]
    export = json.loads((tmp_path / v["files"]["json"]).read_text())
    assert sum(f["type"] == "Пунктуация" for f in export["findings"]) == 10


def test_ocr_marks_and_technical_footnote():
    # Реальные варианты OCR квадратного маркера, знаков и отдельных спанов одной строки.
    def row(text, x, y, right):
        return {"text": text, "x": x, "y": y, "height": 10, "right": right, "block": y}
    lines = [
        row("** Согласно ТУ", 10, 10, 95), row("27.51,25-010-", 103, 10, 200), row("5615385-2018", 10, 23, 82),
        row("„ Установить бак,", 10, 50, 92), row('"', 10, 65, 13), row("Подключить воду.", 22, 65, 125),
        row(". Проверить соедине-", 10, 80, 133), row("ние.", 10, 95, 28),
    ]
    idx = PageIndex({"lines": [{"pdf_page": 1, "lines": lines, "ocr": True}]})
    found = layout.check(idx, {}, {"text", "layout"})
    assert [h["rule"] for h in found] == ["designation_break", "list_end", "list_end"]
    assert [h["good"] for h in found] == ["27.51,25-010-5615385-2018", "Установить бак;", "Подключить воду;"]
    assert not edits.plan(dict(autofix.to_finding(found[1]), manual=True))
    # В обычном тексте пунктуационные знаки сами по себе не становятся маркерами.
    assert not check(*lines[3:])


def test_abbreviation():
    f, = check("Согласно ГО-", "СТ 123-45.")
    assert f["rule"] == "designation_break" and f["good"] == "ГОСТ"


def test_list_keeps_final_period_when_same_line_has_two_sentences():
    f, = check("• Снять крышку.", "• Проверить давление. Открыть клапан.")
    assert f["fix"] == "Снять крышку;"


def test_technical_codes_do_not_trigger_in_dimensions():
    assert not check("Параметры 10-", "20 мм")


def test_ocr_looks_at_glyph_before_treating_a_letter_as_a_marker():
    import pymupdf
    from conftest import FONT

    from app.pipeline.preflight import _solid_marker
    with pymupdf.open() as doc:
        page = doc.new_page()
        for i, char in enumerate(["▪", "и"]):
            page.insert_text((65, 100 + i * 22), char, fontsize=14, fontname="dv", fontfile=FONT)
        assert _solid_marker(page, {"bbox": (66.2, 89.2, 73.2, 100.5)})
        assert not _solid_marker(page, {"bbox": (66.2, 111.2, 73.2, 122.5)})
    lines = [{"text": "и Включить насос.", "block": 1, "y": 10, "bullet": True},
             {"text": "и Проверить уровень.", "block": 2, "y": 22, "bullet": True},
             {"text": "и снять показания.", "block": 3, "y": 34}]
    idx = PageIndex({"lines": [{"pdf_page": 1, "lines": lines, "ocr": True}]})
    f, = layout.check(idx, {}, {"text", "layout"})
    assert f["good"] == "Включить насос;"


@pytest.mark.parametrize("left,right", [
    ("завод-", "изготовитель"), ("завода-", "изготовителя"), ("инженер-", "электрик"),
    ("Инженеру-", "электрику"), ("ИНЖЕНЕР-", "ЭЛЕКТРИК"), ("насос-", "агрегат"),
    ("ЭЛЕ-", "МЕНТ"), ("ЗА-", "ПОЛНЕНИИ"), ("РАЙ-", "ОН"),
])
def test_compounds_and_allowed_capital_breaks(left, right):
    assert not check(left, right)


def test_hyphen_confirmed_by_context_or_whitelist():
    assert not check("Смеситель-аэратор проверен.", "Новый смеситель-", "аэратор.")
    assert not check("Смеситель-", "аэратор.", whitelist="смеситель-аэратор")


def test_capital_breaks_and_gost_letter():
    bad, = check("ОСМОТРЕТЬ РА-", "ЙОН МОНТАЖА.")
    assert bad["rule"] == "line_break" and bad["good"] == "РАЙОН" and not edits.plan(bad)
    standard, = check("Маркировка по ГОСТ", "Р 12.4.026-2015.")
    assert standard["good"] == "ГОСТ Р 12.4.026-2015"
    assert standard["rule"] == "designation_break" and not edits.plan(standard)
    assert not check("Указанный ГОСТ", "Рекомендуется применять.")
    for left in ("ГОСТ Р", "ГОСТ Р"):
        standard, = check(left, "МЭК 60204-1-2007, ГОСТ 30804.6.2-2013.")
        assert standard["good"] == "ГОСТ Р МЭК 60204-1-2007"


def test_multisentence_uppercase_lists_and_numbered_headings():
    a, b = check("А) Включить питание.", "Проверить кнопку пуска.", "Б) Установить ток.", "В) Закрыть дверцу.")
    assert a["fix"] == "Включить питание. Проверить кнопку пуска;"
    assert b["fix"] == "Установить ток;"
    assert not check("1. Правила монтажа.", "2. Правила эксплуатации.")
    assert not check("А. Иванов.", "А. Петров.")
    assert not check("1. Окончание.", "1. Другой перечень.")


def _run_layout(tmp_path, pages):
    import pymupdf
    from conftest import FONT
    with pymupdf.open() as doc:
        for rows in pages:
            page = doc.new_page(width=650, height=842)
            for row in rows:
                x, y, text = (55, *row) if len(row) == 2 else row
                page.insert_text((x, y), text, fontname="dv", fontfile=FONT, fontsize=11)
        doc.save(tmp_path / "source.pdf")
    st = dict(DEFAULTS, mode="rules", hunspell_enabled=False, lt_enabled=False, ai_provider="none",
              ocr_enabled=False, products_enabled=False, report_formats=["docx", "json", "pdf_annot"])
    state = run.process(str(tmp_path), "Макет", st, lambda _: None, lambda *_: None)
    assert state["verify"]["ok"], state["verify"]["checks"]
    return state["findings"], tmp_path / state["verify"]["files"]["pdf_annot"]


def test_repeated_endings_highlight_only_intermediate_periods(tmp_path):
    import pymupdf
    rows = [(100, "Проверить обратный клапан."), (145, "▪ Сначала открыть обратный клапан."),
            (163, "▪ Проверить обратный клапан."), (181, "▪ Проверить обратный клапан."),
            (199, "▪ Затем закрыть обратный клапан.")]
    findings, annotated = _run_layout(tmp_path, [rows])
    assert len([f for f in findings if f["rule"] == "list_end"]) == 2
    with pymupdf.open(annotated) as pdf:
        page = pdf[0]
        marks = [p for a in page.annots() for p in a.vertices[::4]]
        dots = page.search_for(".")
        assert sorted((round(x), round(y)) for x, y in marks) == sorted(
            (round(r.x0), round(r.y0)) for r in dots[1:-1])


def test_join_list_at_page_edge_and_ignore_running_titles(tmp_path):
    head = (45, "▪ Общая шапка.")
    findings, _ = _run_layout(tmp_path, [
        [head, (733, "▪ Включить насос."), (751, "▪ Проверить давление."), (810, "Страница 1")],
        [head, (63, "▪ Снять крышку."), (81, "▪ Выключить насос."), (810, "Страница 2")],
        [head, (100, "Другой раздел"), (118, "▪ Снять кожух."), (136, "▪ Открыть кран.")],
    ])
    assert [(f["page"], f["fix"]) for f in findings if f["rule"] == "list_end"] == [
        (1, "Включить насос;"), (1, "Проверить давление;"), (2, "Снять крышку;"), (3, "Снять кожух;")]


def test_first_point_in_top_margin_and_sparse_pages(tmp_path):
    findings, _ = _run_layout(tmp_path, [
        [(100, "▪ Снять заглушку."), (118, "▪ Проверить трубу.")],
        [(100, "▪ Открыть кран."), (118, "▪ Проверить клапан.")],
        [(50, "▪Удалить защиту."), (68, "▪Снять крышку."), (86, "▪Подать воду.")],
    ])
    assert [f["fix"] for f in findings if f["rule"] == "list_end"] == [
        "Снять заглушку;", "Проверить трубу;", "Открыть кран;", "Удалить защиту;", "Снять крышку;"]


def test_same_break_two_pages_one_report_row_two_annotations(tmp_path):
    import pymupdf
    rows = [(100, "Проверить ра-"), (118, "йон подключения.")]
    findings, annotated = _run_layout(tmp_path, [rows, [(y, s.upper()) for y, s in rows]])
    f, = [f for f in findings if f["rule"] == "line_break"]
    assert "также стр. 2" in f["clause"]
    with pymupdf.open(annotated) as pdf:
        for page in pdf:
            note, = list(page.annots())
            assert note.type[1] == "Highlight"
            assert ("РАЙОН" if page.number else "район") in note.info["content"]


def test_highlight_correct_range_and_every_unit(tmp_path):
    import pymupdf
    _findings, annotated = _run_layout(tmp_path, [[
        (100, "ГОСТ 10-20 и трубы диаметром 10-20 мм."), (125, "Размеры 20мм, 120мм, 25мм."),
    ]])
    with pymupdf.open(annotated) as pdf:
        page = pdf[0]
        ranges = page.search_for("10-20")
        assert len(ranges) == 2
        marks = [p for a in page.annots() for p in a.vertices[::4]]
        assert len(marks) == 4
        assert (round(marks[0][0]), round(marks[0][1])) == (round(ranges[1].x0), round(ranges[1].y0))
        assert sorted(round(x) for x, y in marks[1:]) == sorted(
            round(page.search_for(unit)[0].x0) for unit in ("20мм", "120мм", "25мм"))


def test_ocr_highlights_both_halves_of_code_without_searchable_text(tmp_path):
    import pymupdf

    from app.pipeline import preflight
    left, right = [230, 100, 291, 110], [20, 113, 85, 123]
    rows = [{"text": "Согласно ТУ", "block": 1, "y": 100, "height": 10, "x": 20, "right": 225, "last_box": [205, 100, 225, 110]},
            {"text": "27.51.25-010-", "block": 1, "y": 100, "height": 10, "x": 230, "right": 291, "last_box": left},
            {"text": "5615385-2018", "block": 2, "y": 113, "height": 10, "x": 20, "right": 85, "first_box": right}]
    idx = PageIndex({"lines": [{"pdf_page": 1, "lines": rows, "ocr": True}]})
    hits = layout.check(idx, {}, {"layout"})
    f, = autofix.dedupe(autofix.build_findings(hits, 5)[0])
    assert f["break_boxes"] == [left, right] and not edits.plan(f)
    with pymupdf.open() as doc:
        doc.new_page()
        doc.save(tmp_path / "source.pdf")
    assert preflight.annotate(tmp_path / "source.pdf", [f], tmp_path / "result.pdf") == 1
    with pymupdf.open(tmp_path / "result.pdf") as doc:
        page = doc[0]
        anno, = list(page.annots())
        assert anno.type[1] == "Highlight"
        assert anno.vertices[::4] == [(230, 100), (20, 113)]


@pytest.mark.parametrize("order", [(0, 1, 2, 3), (0, 2, 1, 3), (1, 0, 3, 2)])
def test_lists_run_down_each_column_regardless_of_pdf_order(tmp_path, order):
    import pymupdf
    rows = [(60, 100, "▪ Включить насос."), (315, 100, "▪ Закрыть клапан."),
            (60, 118, "▪ Проверить уровень."), (315, 118, "▪ Подключить воду.")]
    findings, annotated = _run_layout(tmp_path, [[rows[i] for i in order]])
    assert [f["fix"] for f in findings if f["rule"] == "list_end"] == ["Включить насос;", "Закрыть клапан;"]
    with pymupdf.open(annotated) as pdf:
        page = pdf[0]
        points = sorted((round(a.vertices[0][0]), round(a.vertices[0][1])) for a in page.annots())
        assert points == sorted((round(r.x0), round(r.y0)) for r in page.search_for(".") if r.y0 < 100)


def test_column_order_does_not_create_cross_column_quotes(tmp_path):
    rows = [(60, 100, "▪ Проверить"), (315, 100, "См. ГОСТ Р МЭК 60204-"),
            (60, 118, "герметичность."), (315, 118, "1-2007."),
            (60, 136, "▪ Включить насос.")]
    findings, _ = _run_layout(tmp_path, [rows])
    point, = [f for f in findings if f["rule"] == "list_end"]
    standard, = [f for f in findings if f["rule"] == "designation_break"]
    assert point["src"] == "герметичность." and point["manual"] and not edits.plan(point)
    assert "ГОСТ Р МЭК 60204-1-2007" in standard["fix"] and not edits.plan(standard)


def test_two_lists_separated_by_a_heading_and_a_multisentence_item(tmp_path):
    rows = [(100, "▪ Подготовить бак."), (118, "▪ Снять упаковку."), (136, "Проверка оборудования."),
            (154, "▪ Проверить корпус."), (172, "Открыть крышку."), (190, "▪ Проверить опоры.")]
    findings, _ = _run_layout(tmp_path, [rows])
    assert [f["fix"] for f in findings if f["rule"] == "list_end"] == [
        "Подготовить бак;", "Проверить корпус. Открыть крышку;"]


@pytest.mark.parametrize("a,b,c", [("▪", "▪", "▪"), ("1.", "2.", "3."), ("а)", "б)", "в)")])
def test_item_spans_pages_and_ends_before_next_marker(tmp_path, a, b, c):
    import pymupdf
    findings, annotated = _run_layout(tmp_path, [
        [(724, a + " Установить бак."), (742, b + " Проверить герметичность"), (813, "Страница 1")],
        [(73, "соединений."), (91, c + " Включить насос."), (813, "Страница 2")],
    ])
    points = [f for f in findings if f["rule"] == "list_end"]
    assert [(f["page"], f["fix"]) for f in points] == [(1, "Установить бак;"), (2, "соединений;")]
    assert points[1]["manual"] and not edits.plan(points[1]) and "стр. 1" in points[1]["note"]
    with pymupdf.open(annotated) as pdf:
        page = pdf[1]
        note, = list(page.annots())
        dot = page.search_for(".")[0]
        assert note.vertices[0] == pytest.approx((dot.x0, dot.y0), abs=.01)


def test_cross_page_transitions_require_real_continuations(tmp_path):
    pages = [
        [(742, "2. Подготовить оборудование")],
        [(73, "для монтажа."), (91, "1. Первая операция."), (742, "▪ Снять защиту.")],
        [(73, "Проверка оборудования."), (91, "▪ Проверить герметичность."), (742, "Согласно ТУ 27.51.25-010-")],
        [(315, 73, "5615385-2018."), (120, "Согласно ГОСТ 1234-")],
        [(73, "2020.")],
    ]
    findings, _ = _run_layout(tmp_path, pages)
    assert not [f for f in findings if f["rule"] in {"list_end", "designation_break"}]


def test_two_page_tu_both_halves_and_original_digits(tmp_path):
    import pymupdf
    findings, annotated = _run_layout(tmp_path, [
        [(754, "Габариты по ТУ 27.51.25-010-"), (813, "Страница 1")],
        [(73, "5615385-2018."), (813, "Страница 2")],
    ])
    f, = [f for f in findings if f["rule"] == "designation_break"]
    assert f["page"] == 1 and f["src"].endswith("ТУ 27.51.25-010-")
    assert f["good"] == "ТУ 27.51.25-010-5615385-2018" and "стр. 2" in f["note"]
    assert not edits.plan(f)
    with pymupdf.open(annotated) as pdf:
        for page, query in zip(pdf, ["ТУ 27.51.25-010-", "5615385-2018"]):
            note, = list(page.annots())
            assert note.type[1] == "Highlight" and len(note.vertices) == 4
            assert f["good"] in note.info["content"]
            rect, = page.search_for(query)
            assert note.vertices[0] == pytest.approx((rect.x0, rect.y0), abs=.01)


def test_repeated_whole_references_and_two_real_breaks(tmp_path):
    import pymupdf
    rows = [(100 + i * 18, t) for i, t in enumerate([
        "См. ГОСТ 31839-2012.", "Уточнить по ГОСТ 31839-2012.", "См. также ГОСТ 31839-2012.",
        "Согласно ГОСТ", "31839-2012.", "Согласно ГОСТ", "31839-2012.",
    ])]
    findings, annotated = _run_layout(tmp_path, [rows])
    f, = [f for f in findings if f["rule"] == "designation_break"]
    assert len(f["occurrences"]) == 1
    with pymupdf.open(annotated) as pdf:
        page = pdf[0]
        marks = [pt for note in page.annots() for pt in note.vertices[::4]]
        rects = sorted([(r.x0, r.y0) for r in page.search_for("ГОСТ")[-2:] + page.search_for("31839-2012")[-2:]])
        assert len(marks) == len(rects) == 4
        for point, expected in zip(sorted(marks), rects):
            assert point == pytest.approx(expected, abs=.01)


def test_sp_and_multiple_gost_parts_are_detected_and_highlighted(tmp_path):
    import pymupdf
    findings, annotated = _run_layout(tmp_path, [
        [(100, "Установка по СП"), (118, "30.13330.2020.")],
        [(100, "Согласно ГОСТ Р МЭК"), (118, "60204-1-2007.")],
        [(100, "Согласно ГОСТ Р МЭК 60204-"), (118, "1-2007.")],
    ])
    breaks = [f for f in findings if f["rule"] == "designation_break"]
    assert [f["good"] for f in breaks] == ["СП 30.13330.2020", "ГОСТ Р МЭК 60204-1-2007"]
    with pymupdf.open(annotated) as pdf:
        for page in pdf:
            note, = list(page.annots())
            assert note.type[1] == "Highlight" and len(note.vertices) == 8


def test_unanchored_old_break_skips_other_references(tmp_path):
    import pymupdf

    from app.pipeline import preflight
    source, target = tmp_path / "source.pdf", tmp_path / "marked.pdf"
    make_pdf(str(source), pages=1, lines=["Согласно ГОСТ 31839-2012.", "Согласно ГОСТ", "31839-2012."])
    legacy, = check("Согласно ГОСТ", "31839-2012.")
    assert not legacy.get("break_parts")
    assert preflight.annotate(source, [legacy], target) == 0
    with pymupdf.open(target) as pdf:
        page = pdf[0]
        note, = list(page.annots())
        assert note.type[1] == "Text"
