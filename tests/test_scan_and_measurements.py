"""Проверка охвата сканов с текстом на полях и исправлений технических обозначений."""
import json
import shutil

import pymupdf
import pytest
from conftest import FONT
from test_pipeline_regressions import _jsx, _process, _rules, _word

from app import core, workflow
from app.pipeline import autofix, edits, preflight
from app.pipeline.common import PageIndex
from app.settings_schema import DEFAULTS


def _scan(folder, text, native=""):
    with pymupdf.open() as img:
        img.new_page(width=560, height=740)
        base = img[0].get_pixmap().tobytes()
    with pymupdf.open() as pdf:
        p = pdf.new_page(width=560, height=760)
        p.insert_image((0, 0, 560, 740), stream=base)
        p.insert_text((10, 750), text, fontname="dv", fontfile=FONT)
        if native:
            p.insert_text((40, 100), native, fontname="dv", fontfile=FONT)
        pdf.save(folder / "source.pdf")


@pytest.mark.parametrize("footer,technical", [("Стр. 1", True), ("Страница 1", False),
                                               ("Принципиальные схемы", True), ("1", True)])
def test_scan_with_footer_still_gets_ocr(tmp_path, monkeypatch, footer, technical):
    _scan(tmp_path, footer)

    def ocr(page, **kwargs):
        for i, text in enumerate(("▪ Открыть кран.", "▪ Выключить насос.")):
            page.insert_text((50, 95 + 15 * i), text, fontname="dv", fontfile=FONT)
        return page.get_textpage()

    monkeypatch.setattr(pymupdf.Page, "get_textpage_ocr", ocr)
    s = _process(tmp_path, _rules(ocr_enabled=True, preflight_enabled=technical))
    assert s["verify"]["ok"] and s["coverage"]["checked_pages"] == 1
    assert s["preflight"]["ocr_done"] == [1]
    f, = s["findings"]
    assert f["rule"] == "list_end" and f["fix"] == "Открыть кран;"
    assert f["manual"] and not edits.plan(f)
    assert json.loads((tmp_path / "dump.json").read_text())["lines"][0]["ocr"]


@pytest.mark.parametrize("technical,ocr_enabled,noise", [
    (True, False, ""), (False, False, ""), (True, True, ""), (True, True, "ЕJ"),
    (True, True, "Страница 1"), (True, True, "Принципиальные схемы"),
    (True, True, "TAT =: - TTA рЕ 7 ЕЕм= а А о £74 Vf [FA — : =. — —// - SS ЕЕЁЕЕЕ $ WZ"),
    (True, True, "ЕЕЕЕЕЕ"),
])
def test_footer_or_noise_alone_cannot_pass_approval(tmp_path, monkeypatch, technical, ocr_enabled, noise):
    _scan(tmp_path, "Принципиальные схемы")

    def ocr(page, **kwargs):
        if noise:
            page.insert_text((55, 150), noise, fontname="dv", fontfile=FONT)
        return page.get_textpage()

    monkeypatch.setattr(pymupdf.Page, "get_textpage_ocr", ocr)
    s = _process(tmp_path, _rules(ocr_enabled=ocr_enabled, preflight_enabled=technical))
    assert s["coverage"]["unread_pages"] == [1] and s["coverage"]["partial"]
    assert "неполная" in s["meta"]["summary"]
    if ocr_enabled:
        assert s["preflight"]["ocr_skipped"] == [1]
    monkeypatch.setattr(core, "load_state", lambda _: s)
    assert workflow.blockers({"id": 42, "verify_ok": True}) == ["не удалось прочитать ни одной страницы"]


def test_background_does_not_hide_native_text(tmp_path, monkeypatch):
    _scan(tmp_path, "Стр. 1", "Длина 100мм.")
    monkeypatch.setattr(pymupdf.Page, "get_textpage_ocr", lambda *a, **kw: pytest.fail("лишний OCR"))
    state = _process(tmp_path, _rules(ocr_enabled=True))
    assert not state["preflight"]["scans"] and not state["coverage"]["partial"]
    assert state["findings"][0]["fix"] == "Длина 100\xa0мм."


def test_scan_annotation_explains_the_change_without_copying_ocr_errors(tmp_path, monkeypatch):
    _scan(tmp_path, "Стр. 1")

    def ocr(page, **kwargs):
        for i, text in enumerate(("Согласно ТУ 27.51,25-010-", "5615385-2018", "▪ Открыть кран.", "▪ Закрыть кран.")):
            page.insert_text((45, 100 + i * 14), text, fontname="dv", fontfile=FONT)
        return page.get_textpage()

    monkeypatch.setattr(pymupdf.Page, "get_textpage_ocr", ocr)
    state = _process(tmp_path, _rules(ocr_enabled=True, report_formats=["docx", "pdf_annot"]))
    assert state["verify"]["ok"]
    code, point = sorted(state["findings"], key=lambda f: f["rule"])
    assert code["rule"] == "designation_break" and point["rule"] == "list_end"
    assert all(f["ocr"] and "OCR" in f["clause"] and not edits.plan(f) for f in (code, point))
    assert "27.51,25" in code["src"] and "27.51,25" not in edits.explanation(code)
    with pymupdf.open(tmp_path / state["verify"]["files"]["pdf_annot"]) as pdf:
        page = pdf[0]
        notes = [a.info["content"] for a in page.annots()]
    assert len(notes) == 2 and all("Как правильно" not in note and "27.51,25" not in note for note in notes)
    assert any("точка с запятой" in note for note in notes)
    assert any("Обозначение разорвано" in note for note in notes)
    corrected = dict(code, edited=True, fix="ТУ 27.51.25-010-5615385-2018")
    assert corrected["fix"] in edits.explanation(corrected)


@pytest.mark.parametrize("text", ["1200 3450", "100 мм", "100 В", "3.5кВт", "ТУ 27.51.25-010-5615385-2018",
                                  "Размеры 20 × 40 мм", "СП 30.13330.2020"])
def test_ocr_number_table_is_readable(text):
    assert preflight._readable_ocr([{"text": text, "y": 120, "height": 12}], 760, {})
    assert not preflight._readable_ocr([{"text": text, "y": 730, "height": 12}], 760, {})


def _corrections(text, ocr=False, **options):
    idx = PageIndex({"lines": [{"pdf_page": 1, "lines": [{"text": text}], "ocr": ocr}]})
    hits = autofix.typography(idx, dict(DEFAULTS, **options))
    return autofix.dedupe(autofix.build_findings(hits, 5)[0])


@pytest.mark.parametrize("src, expected", [
    ('Патрубки G 1" (внутр.) и G 2" (наруж.)', 'Патрубки G 1″ (внутр.) и G 2″ (наруж.)'),
    ('Кран G 1/2" и G 1 ½" серии "Тип 2"', 'Кран G 1/2″ и G 1 ½″ серии «Тип 2»'),
    ('Модель "тип G 2"', 'Модель «тип G 2»'),
    ('Модель "2"', 'Модель «2»'),
    ("Давление 10бар.", "Давление 10\xa0бар."),
    ("Давление P=3.5бар", "Давление P = 3,5\xa0бар"),
    ("Объем V=3.5л", "Объем V = 3,5\xa0л"),
    ("Температура 12.6°C", "Температура 12,6\xa0°C"),
    ("Напряжение 100В", "Напряжение 100\xa0В"),
    ("Габариты 2x3x4мм", "Габариты 2 × 3 × 4\xa0мм"),
    ("Сечение 4*5 мм", "Сечение 4 × 5 мм"),
    ("Габариты 41х39х1.5мм", "Габариты 41 × 39 × 1,5\xa0мм"),
    ("Габариты 2.5x3.5мм", "Габариты 2,5 × 3,5\xa0мм"),
    ("Сечение 2.5*2.5мм", "Сечение 2,5 × 2,5\xa0мм"),
    ("Габариты 2.1 × 3.7 × 4.6 мм", "Габариты 2,1 × 3,7 × 4,6 мм"),
])
def test_technical_corrections_in_report_word_and_script(tmp_path, src, expected):
    f, = _corrections(src)
    assert f["fix"] == expected == edits.apply(src, edits.plan(f))
    assert _word(tmp_path, src, [f])[1] == expected
    if shutil.which("node"):
        assert _jsx(tmp_path, src, [f]) == expected
    assert not _corrections(expected)


@pytest.mark.parametrize("text", ["Артикул AB12*34CD", "Запрос *100*5#", "Изделие AB12*34",
                                  "Изделие 12*34CD", "Артикул 12*34", "Код № 12x34", "AB-12*34-CD"])
def test_preserve_article_and_service_codes(text):
    assert not _corrections(text)


def test_measurements_and_quote_settings_are_independent():
    for mode in ("ru", "en"):
        assert not _corrections('G 1" и G 2"', typo_inch=False, quote_style=mode)
        assert not _corrections('G 1" и G 2"', ocr=True, quote_style=mode)
    assert not _corrections("Тип 4*5 мм", typo_times=False)
    assert _corrections("2.5x3.5 мм", typo_times=False)[0]["fix"] == "2,5x3,5 мм"
    assert _corrections("2,5x3,5 mm", decimal_separator="dot")[0]["fix"] == "2.5 × 3.5 mm"
    assert _corrections("Толщина 1,2мм", decimal_separator="dot")[0]["fix"] == "Толщина 1.2\xa0мм"
