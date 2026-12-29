"""Отличаем отсутствие основного текста от ошибки распознавания."""
import json
from unittest.mock import Mock

import pymupdf
import pytest
import test_storage_regressions as fixtures
import test_web_more_admin as web
from conftest import FONT
from test_backup_consistency import _review
from test_pipeline_regressions import _process, _rules

from app import core
from app.pipeline import preflight, run
from app.pipeline.common import Cancelled

storage = fixtures.storage
client = web.client


def _write(page, text, y):
    page.insert_text((38, y), text, fontname="dv", fontfile=FONT)


def _list(page, y):
    for i, text in enumerate(("▪ Установить насос.", "▪ Проверить клапан.", "▪ Отключить питание.")):
        _write(page, text, y + i * 16)


def _pages(folder):
    with pymupdf.open() as doc, pymupdf.open() as temp:
        source = temp.new_page(width=300, height=100)
        _list(source, 25)
        image = source.get_pixmap().tobytes()
        for footer in ("", "Колонтитул каталога"):
            page = doc.new_page()
            page.insert_image((0, 150, 300, 250), stream=image)
            if footer:
                _write(page, footer, 820)
        # У третьей страницы нет растров, только залитые контуры.
        page = doc.new_page()
        shape = page.new_shape()
        for i in range(180):
            x = 20 + i * 2
            shape.draw_bezier((x, 100), (x + 1, 94), (x + 1, 105), (x + 2, 100))
        shape.finish(fill=(0, 0, 0))
        shape.commit()
        # Мало контуров, срабатывание по числу кривых невозможно.
        doc.new_page().draw_rect((35, 100, 450, 650), fill=(.88,) * 3)
        doc.new_page().draw_rect((-1, -1, 605, 850), color=None, fill=(.98, .97, .96))
        doc.new_page()
        for text in ("ТУ", "100"):
            _write(doc.new_page(), text, 230)
        doc.save(folder / "source.pdf")


@pytest.mark.parametrize("technical", [False, True])
def test_partial_raster_and_vector_pages_get_ocr_but_empty_fill_does_not(tmp_path, monkeypatch, technical):
    _pages(tmp_path)
    calls = []

    def scan(page, **kw):
        calls.append(page.number + 1)
        if page.number < 3:
            _list(page, 175)
        return page.get_textpage()

    monkeypatch.setattr(pymupdf.Page, "get_textpage_ocr", scan)
    state = _process(tmp_path, _rules(ocr_enabled=True, preflight_enabled=technical))
    assert calls == [1, 2, 3, 4]
    pf = state["preflight"]
    assert pf["ocr_done"] == [1, 2, 3] and pf["ocr_skipped"] == [4]
    assert pf["empty"] == [5, 6] and pf["placeholders"] == [4]
    assert not pf["ocr_failed"] and not pf["ocr_disabled"]
    assert state["coverage"]["unread_pages"] == [4, 5, 6]
    assert state["coverage"]["checked_pages"] == 5
    assert state["verify"]["ok"]
    points = [f for f in state["findings"] if f["rule"] == "list_end"]
    assert [f["fix"] for f in points] == ["Установить насос;", "Проверить клапан;"]
    assert [[f["page"], *(o["page"] for o in f["occurrences"])] for f in points] == [[1, 2, 3]] * 2
    header = " ".join(state["meta"]["header_lines"])
    assert "не проверялся" not in header and "ошибка OCR" not in header
    data = json.loads((tmp_path / "dump.json").read_text())
    assert data["lines"][1]["foot"] == ["Колонтитул каталога"]
    assert not any("Колонтитул" in r["text"] for r in data["lines"][1]["lines"])


def test_disabled_ocr_is_not_a_failed_or_empty_attempt(tmp_path, monkeypatch):
    _pages(tmp_path)
    monkeypatch.setattr(pymupdf.Page, "get_textpage_ocr", lambda *_a, **_kw: pytest.fail("OCR выключен"))
    state = _process(tmp_path, _rules(ocr_enabled=False))
    pf = state["preflight"]
    assert pf["ocr_disabled"] == [1, 2, 3, 4]
    assert not (pf["ocr_failed"] or pf["ocr_skipped"] or pf["ocr_done"])
    assert state["coverage"]["unread_pages"] == [1, 2, 3, 4, 5, 6]
    assert "OCR выключен" in " ".join(state["meta"]["header_lines"])


def test_recognized_curves_do_not_make_summary_partial():
    pf = {"curves": [1], "ocr_done": [1]}
    meta = run.make_meta("Тест", {"pages_count": 1, "lines": []}, [], pf, {}, [1], [1])
    assert "неполная" not in meta["summary"]
    assert "не проверялся" not in " ".join(meta["header_lines"])


@pytest.mark.parametrize("y", [15, 935])
def test_recognize_list_in_margin_but_not_single_running_title(y):
    lines = [{"text": s, "y": y + i * 16, "height": 12}
             for i, s in enumerate(["▪ Проверить клапан.", "▪ Отключить питание."])]
    assert preflight._readable_ocr(lines, 1000, {})
    assert not preflight._readable_ocr(lines[:1], 1000, {})
    assert not preflight._readable_ocr(lines, 1000, {"head": [lines[0]["text"]]})
    assert not preflight._readable_ocr([dict(lines[0], text="Принципиальные схемы")], 1000, {})


@pytest.mark.parametrize("text", ["", "Страница 1 из 5", "1"])
def test_ocr_flag_alone_does_not_prove_readability(text):
    assert not preflight.has_text({"ocr": True, "lines": [{"text": text, "y": 775}], "page_height": 800})


def _dump(n):
    return {"lines": [{"pdf_page": i, "lines": []} for i in range(1, n + 1)]}


def test_bad_ocr_output_is_local_and_processing_can_be_cancelled(monkeypatch):
    with pymupdf.open() as doc:
        for _ in range(3):
            doc.new_page()
        real = pymupdf.Page.get_text

        def get_text(page, *args, **kwargs):
            if page.number == 1:
                return {"blocks": [{"lines": [{"spans": [{"text": "плохие координаты"}]}]}]}
            return real(page, *args, **kwargs)

        def scan(page, **kw):
            _list(page, 160)
            return page.get_textpage()

        monkeypatch.setattr(pymupdf.Page, "get_textpage_ocr", scan)
        monkeypatch.setattr(pymupdf.Page, "get_text", get_text)
        data = _dump(3)
        assert preflight._ocr_pages(doc, [1, 2, 3], data, Mock()) == [1, 3]
        assert data["ocr"]["failed"] == [2] and not data["lines"][1]["lines"]
        stop = Mock(side_effect=[False, True])
        with pytest.raises(Cancelled):
            preflight._ocr_pages(doc, [1, 2, 3], _dump(3), Mock(), stop)


@pytest.mark.parametrize("correct", [0, 90])
def test_rotation_prefers_readable_text_and_leaves_original_untouched(monkeypatch, correct):
    with pymupdf.open() as doc:
        doc.new_page().set_rotation(90)
        def scan(page, **kw):
            if page.rotation == correct:
                _list(page, 180)
            else:
                _write(page, "Sia5 43 45 928 cod ss2 sir", 180)
            return page.get_textpage()
        monkeypatch.setattr(pymupdf.Page, "get_textpage_ocr", scan)
        data = _dump(1)
        assert preflight._ocr_pages(doc, [1], data, pytest.fail) == [1]
        assert doc[0].rotation == 90
        assert any("Установить насос." in r["text"] for r in data["lines"][0]["lines"])


@pytest.mark.parametrize("first_ok", [True, False])
def test_failed_second_orientation_preserves_first_result_and_rotation(monkeypatch, first_ok):
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.set_rotation(270)
        original = [{"text": "Текст на скане"}] if first_ok else []
        monkeypatch.setattr(preflight, "_ocr_lines", Mock(side_effect=[original, RuntimeError("сбой")]))
        if first_ok:
            assert preflight._ocr_page(page, {}) == original
        else:
            with pytest.raises(RuntimeError, match="сбой"):
                preflight._ocr_page(page, {})
        assert page.rotation == 270


@pytest.mark.parametrize("second_ok", [False, True])
def test_failed_first_orientation_retries_upright_scan(monkeypatch, second_ok):
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.set_rotation(90)
        upright = [{"text": "Подпись на схеме"}] if second_ok else []
        reader = Mock(side_effect=[RuntimeError("поворот"), upright])
        monkeypatch.setattr(preflight, "_ocr_lines", reader)
        if second_ok:
            assert preflight._ocr_page(page, {}) == upright
        else:
            with pytest.raises(RuntimeError, match="поворот"):
                preflight._ocr_page(page, {})
        assert reader.call_count == 2 and page.rotation == 90


def test_empty_page_without_dump_and_vector_page_with_footer():
    with pymupdf.open() as doc:
        doc.new_page()
        page = doc.new_page()
        page.draw_rect((45, 200, 200, 230), fill=(0,))
        result = preflight._preflight(doc, {"ocr_enabled": True}, {"lines": [
            {"pdf_page": 2, "lines": [], "foot": ["Принципиальные схемы"]}]})
        assert result["vector_pages"] == [2]


def test_job_explains_ocr_results_and_links_to_pages(storage, client):
    jid, _, state = _review(storage)
    state.update(pages=5, warnings=["нет доступного основного текста"])
    state["coverage"].update(checked_pages=1, unread_pages=[2, 3, 4, 5], partial=True)
    state["preflight"].update(ocr_done=[1], ocr_skipped=[2], ocr_failed=[3], ocr_disabled=[4], empty=[5])
    core.save_state(jid, state)
    api = client.get(f"/api/jobs/{jid}").json()
    assert api["ocr"] == {"done": [1], "skipped": [2], "failed": [3], "disabled": [4], "empty": [5]}
    html = client.get(f"/job/{jid}").text
    for n, reason in enumerate(("OCR не обнаружил", "Ошибка OCR", "Распознавание выключено", "Пустые страницы"), 2):
        assert reason in html and f'href="/job/{jid}/page/{n}.png"' in html
    assert "пропущена из-за ошибки" not in html
    del state["preflight"]["ocr_disabled"]
    core.save_state(jid, state)
    assert "ocr" not in client.get(f"/api/jobs/{jid}").json()
    assert f'href="/job/{jid}/page/2.png"' in client.get(f"/job/{jid}").text
