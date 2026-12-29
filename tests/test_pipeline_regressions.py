"""Проверяем изменения текста, источники, технические числа и полноту отчета."""
import hashlib
import json
import shutil
import subprocess
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import pymupdf
import pytest
from conftest import make_pdf
from docx import Document

from app import langcmp
from app.pipeline import (
    autofix,
    docx_review,
    edits,
    indesign,
    llm,
    office,
    products,
    run,
)
from app.pipeline.common import PageIndex
from app.settings_schema import DEFAULTS


def _rules(**kw):
    return {**DEFAULTS, "mode": "rules", "lt_enabled": False, "hunspell_enabled": False,
            "products_enabled": False, "report_formats": ["docx", "json"], **kw}


def _process(folder, settings, name="demo"):
    return run.process(str(folder), name, settings, lambda m: None, lambda *a: None)


def _word(folder, text, findings):
    doc = Document()
    doc.add_paragraph(text)
    doc.save(folder / "in.docx")
    result = docx_review.review(folder / "in.docx", findings, folder / "out.docx")
    with zipfile.ZipFile(folder / "out.docx") as z:
        root = ET.fromstring(z.read("word/document.xml"))
        # После принятия всех исправлений остаются w:t, но не w:delText.
        accepted = "".join(t.text or "" for t in root.iter("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}t"))
    return result, accepted


def _jsx(folder, text, findings):
    js, _ = indesign.build(findings, "test", 1)
    (folder / "test.jsx").write_text(js, encoding="ascii")
    (folder / "stories.json").write_text(json.dumps({"stories": [{"text": text}]}), encoding="utf-8")
    mock = Path(__file__).parent / "js" / "indesign_mock.js"
    raw = subprocess.check_output(["node", str(mock), str(folder / "test.jsx"), str(folder / "stories.json")],
                                  timeout=30)
    return json.loads(raw)["stories"][0]


@pytest.mark.parametrize("lines, target, count", [
    (["Масса 12000кг"], "Масса 12 000 кг", 1),
    (["Длина 20мм, ширина 40мм."], "Длина 20 мм, ширина 40 мм.", 2),
    (["Насос установлен в", "помещении"], "Насос установлен в помещении", 1),
    (["Объем V=8л"], "Объем V = 8 л", 1),
])
def test_export_matches_report(tmp_path, lines, target, count):
    text = " ".join(lines)
    dump = {"lines": [{"pdf_page": 1, "lines": [{"block": 1, "text": t} for t in lines]}]}
    idx = PageIndex(dump)
    hits = autofix.typography(idx, DEFAULTS)
    if len(lines) > 1:
        dump["dangling_prepositions"] = [{"block": 1, "page": 1, "tail": lines[0]}]
        hits += autofix.hanging(idx, dump, DEFAULTS)[0]
    findings = autofix.dedupe(autofix.build_findings(hits, 5)[0])
    f, = findings
    assert edits.apply(text, f["edits"]) == f["fix"] == target
    assert _word(tmp_path, text, findings) == ((count, count, 0), target)
    if shutil.which("node"):
        assert _jsx(tmp_path, text, findings) == target


@pytest.mark.parametrize("text", ["Насос 12мм другой", "Насос 12мм тут. Насос 12мм тут.", "Насос 12мм тут."])
def test_unsafe_edits_do_not_change_document(tmp_path, text):
    f = {"type": "Типографика", "rule": "unit", "page": 1, "src": "Насос 12мм тут.",
         "bad": "12мм", "good": "12 мм", "fix": "Насос 12 мм тут."}
    if text == f["src"]:
        f["edits"] = [{"start": 6, "old": "12мм", "new": "12"}]  # не воспроизводит исправленную цитату
    assert _word(tmp_path, text, [f]) == ((1, 0, 0), text)
    if shutil.which("node"):
        assert _jsx(tmp_path, text, [f]) == text


@pytest.mark.skipif(not shutil.which("node"), reason="Node.js не установлен")
@pytest.mark.parametrize("left,right", [
    ("20мм, 40мм", "20 мм, 40 мм"),
    ("20мм, 40мм | 20мм, 40мм", "20мм, 40мм | 20мм, 40мм"),
])
def test_indesign_group_keeps_original_position(tmp_path, left, right):
    f = {"type": "Типографика", "rule": "unit", "page": 1, "src": "20мм, 40мм",
         "bad": "20мм … 40мм", "good": "20 мм … 40 мм", "fix": "20 мм, 40 мм"}
    # После первой замены цитата из второго экземпляра совпадет с промежуточным результатом.
    assert _jsx(tmp_path, left + " | 20мм, 40 мм", [f]) == right + " | 20мм, 40 мм"


def test_word_never_matches_across_tracked_edits(tmp_path):
    findings = [{"type": "Орфография", "src": "ABC", "bad": "B", "good": "b", "fix": "AbC"},
                {"type": "Орфография", "src": "AC", "bad": "AC", "good": "XY", "fix": "XY"}]
    assert _word(tmp_path, "ABC", findings) == ((1, 1, 1), "AbC")


def test_combining_changes_uses_original_offsets(tmp_path):
    base = {"type": "Орфография", "page": 1, "note": "", "src": "альфа бета", "rule": "term"}
    findings = autofix.dedupe([dict(base, bad="альфа", good="бета", fix="бета бета"),
                               dict(base, bad="бета", good="гамма", fix="альфа гамма")])
    assert findings[0]["fix"] == "бета гамма"
    assert _word(tmp_path, base["src"], findings) == ((2, 2, 0), "бета гамма")


def test_source_separate_and_verified_on_rebuild(tmp_path):
    doc = Document()
    doc.add_paragraph("Тестовая строка 20мм")
    path = tmp_path / "source.docx"
    doc.save(path)
    original = path.read_bytes()
    make_pdf(str(tmp_path / "source.pdf"), pages=1, lines=["Тестовая строка 20мм"])
    st = _rules(_source_name=path.name, _source_sha256=hashlib.sha256(original).hexdigest(),
                report_filename="{name}", report_formats=["docx", "docx_review"])
    state = _process(tmp_path, st, "source")
    assert state["verify"]["files"]["docx"] == "exports/source.docx"
    assert "docx_review" in state["verify"]["files"]
    assert run.build_report(tmp_path, state, st, print)["ok"]
    assert path.read_bytes() == original
    path.write_bytes(b"changed")
    with pytest.raises(RuntimeError, match="контрольная сумма"):
        run.build_report(tmp_path, state, st, print)


def test_old_report_is_not_a_word_source(tmp_path):
    (tmp_path / "source.v1_корректура.docx").touch()
    path = tmp_path / "source.pdf"
    path.touch()
    assert office.find_source(tmp_path) is None
    assert office.checked_source(tmp_path, {"filename": "source.v1.pdf"}) == str(path)
    with pytest.raises(RuntimeError):
        office.checked_source(tmp_path, {"source_name": "../source.pdf"})


@pytest.mark.parametrize("ru,en", [
    ("−15,5 °С", "-15.5 °C"), ("−15–−10 °С", "-15–-10 °C"), ("10 - 20 мм", "10–20 mm"),
    ("12 500,3 мм", "12,500.3 mm"), ("−12 500", "-12,500"), ("+12 500 мм", "12500 mm")
])
def test_numbers_in_two_languages(ru, en):
    assert langcmp.extract(ru, "ru") == langcmp.extract(en, "en")
    assert langcmp.extract("−20 °С", "ru")[0] != langcmp.extract("+20 °C", "en")[0]


@pytest.mark.parametrize("ref,value,unit,ok", [
    ("12500", "12 500", "мм", True), ("12500", "12 500", "мм", True),
    ("15", "−15", "°С", False), ("-15", "-15", "°С", True), ("-15", "+15", "°С", False)
])
def test_product_measurements(ref, value, unit, ok):
    table = products.parse(f"Артикул;Значение, {unit}\nAA-123;{ref}".encode())
    dump = {"lines": [{"pdf_page": 1, "lines": [{"text": f"Модель AA-123 {value} {unit}"}]}]}
    assert products.check(dump, table, {})["ok"] is ok
    assert (products._cell_num(value) == float(ref)) is ok


@pytest.mark.parametrize("header,unit", [("°С", "°C"), ("°C", "° С")])
def test_product_temperature_with_mixed_alphabets(header, unit):
    table = products.parse(f"Артикул;Температура, {header}\nAA-123;15".encode())
    dump = {"lines": [{"pdf_page": 1, "lines": [{"text": f"Модель AA-123 −15 {unit}"}]}]}
    assert not products.check(dump, table, {})["ok"]


def test_pdf_table_columns_keep_signs_and_groups(tmp_path):
    source = tmp_path / "table.pdf"
    font = Path(__file__).parents[1] / "app" / "static" / "fonts" / "DejaVuSans.ttf"
    with pymupdf.open() as d:
        p = d.new_page()
        for y, cells in [(100, ("Артикул", "Температура", "Длина")), (124, ("AA-123", "−15", "12 500"))]:
            for i, c in enumerate(cells):
                p.insert_text((50 + 150 * i, y), c, fontfile=str(font), fontname="dv", fontsize=11)
        d.save(source)
    table = products.parse("Артикул;Температура, °С;Длина, мм\nAA-123;15;12500".encode())
    issue, = products.check_tables(str(source), table, {})
    assert "в таблице -15 °С" in issue["detail"]


def test_ocr_keeps_page_alive_and_records_failures(tmp_path, monkeypatch):
    with pymupdf.open() as d:
        p = d.new_page()
        p.insert_text((40, 80), "Sample OCR page", fontsize=20)
        image = p.get_pixmap().tobytes()
    with pymupdf.open() as d:
        for _ in range(3):
            p = d.new_page()
            p.insert_image(p.rect, stream=image)
        d.save(tmp_path / "source.pdf")

    def ocr(page, **kw):
        if page.number == 0:
            raise RuntimeError("нет словаря")
        if page.number == 2:
            page.insert_text((50, 80), "Readable text")
        return page.get_textpage()

    monkeypatch.setattr(pymupdf.Page, "get_textpage_ocr", ocr)
    state = _process(tmp_path, _rules(ocr_enabled=True))
    pf = state["preflight"]
    assert pf["ocr_done"] == [3] and pf["ocr_skipped"] == [2] and pf["ocr_failed"] == [1]
    assert state["coverage"]["checked_pages"] == 1 and state["coverage"]["unread_pages"] == [1, 2]
    assert state["coverage"]["partial"] and state["warnings"]
    assert "неполная" in state["meta"]["summary"] and "согласованы" not in state["meta"]["summary"]


def test_skipped_rule_is_not_reviewed(tmp_path):
    make_pdf(str(tmp_path / "source.pdf"), pages=1, lines=["Давление 10-20 бар"])
    state = _process(tmp_path, _rules(passes=["layout"]))
    assert state["coverage"]["partial"] and not state["reviewed"]
    assert state["skipped_categories"][0]["category"] == "дефис в диапазоне"
    assert any("Пропущены категории" in h for h in state["meta"]["header_lines"])
    assert state["verify"]["ok"]


def test_skipped_candidate_reports_reason(tmp_path):
    make_pdf(str(tmp_path / "source.pdf"), pages=1, lines=["Высота 200мм"])
    state = _process(tmp_path, _rules(passes=[]))
    assert state["coverage"]["partial"] and not state["findings"]
    assert any("число слитно с единицей" in h for h in state["meta"]["header_lines"])
    assert state["verify"]["ok"]


def test_filtered_report_matches_state(tmp_path):
    make_pdf(str(tmp_path / "source.pdf"), pages=1, lines=["Давление 10-20 бар"])
    state = _process(tmp_path, _rules(report_reviewed_only=True))
    data = json.loads((tmp_path / "findings.json").read_text(encoding="utf-8"))
    assert len(state["findings"]) == 1 and not data["findings"]
    assert data["document"]["totals"] == state["meta"]["totals"]
    assert state["coverage"]["found"] == 1 and state["coverage"]["included"] == 0
    assert "После отбора" in state["meta"]["summary"]


@pytest.mark.parametrize("reply,finish,failed", [
    ('{"findings":[]}', "stop", False), ('{"findings":"не список"}', "stop", True),
    ('{"findings":[]}', "length", True),
    ('{"findings":[{"page":1,"type":"Орфография","src":"Насос","bad":"Насос","fix":"Насосы","good":"Насосы"},',
     "length", True)
])
def test_ai_coverage(monkeypatch, reply, finish, failed):
    dump = {"lines": [{"pdf_page": n, "lines": [{"text": "Насос"}]} for n in [1, 2]]}
    monkeypatch.delenv("KORREKTOR_AI_MOCK", raising=False)
    monkeypatch.setattr(llm, "request", lambda *a, **kw: {"text": reply, "finish": finish, "seconds": 0, "chars": len(reply)})
    report = {}
    llm.run(dump, PageIndex(dump), _rules(ai_provider="openai", ai_max_pages=1, ai_retries=0), "", print,
            report=report)
    assert bool(report["failed"]) is failed
    assert report["ok"] == (0 if failed else 1)
    assert report["skipped"][0]["pages"] == "стр. 2" and "лимит страниц" in llm.not_checked(report)


def test_explicit_ai_without_provider_warns(tmp_path, monkeypatch):
    monkeypatch.delenv("KORREKTOR_AI_MOCK", raising=False)
    make_pdf(str(tmp_path / "source.pdf"), pages=1)
    state = _process(tmp_path, _rules(mode="rules_ai", ai_provider="none"))
    assert state["ai"]["failed"][0]["kind"] == "config"
    assert state["coverage"]["partial"] and llm.not_checked(state["ai"]) in state["meta"]["header_lines"]


def test_blank_page_inside_ai_request(monkeypatch):
    dump = {"lines": [{"pdf_page": n, "lines": [] if n == 2 else [{"text": "Насос"}]} for n in (1, 2, 3)]}
    monkeypatch.delenv("KORREKTOR_AI_MOCK", raising=False)
    monkeypatch.setattr(llm, "request", lambda *a, **kw: {"text": '{"findings":[]}', "finish": "stop", "seconds": 0, "chars": 15})
    report = {}
    llm.run(dump, PageIndex(dump), _rules(ai_provider="openai", ai_pages_per_request=3), "", print, report=report)
    assert report["ok"] == report["chunks"] == 2
    assert report["skipped"][0]["pages"] == "стр. 2" and report["skipped"][0]["kind"] == "empty"
