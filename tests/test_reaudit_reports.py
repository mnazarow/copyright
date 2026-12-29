"""Сверка отчета с замечаниями и границы независимых фрагментов."""
import pytest
from docx import Document
from docx.shared import RGBColor
from test_document_edits import _both, _find
from test_pipeline_commands import execute
from test_pipeline_more_commands import build, diagnostics

from app.pipeline.run import Coverage


@pytest.mark.parametrize("quote,current", [
    ("Код 5.", "Код 5.6."), ("Приготовить бак.", "Приготовить бак..."), ("Домены test.", "Домены test.by.")
])
def test_list_point_inside_revised_token_is_not_a_target(tmp_path, quote, current):
    findings = _find("• " + quote, "• Подключить насос.")
    assert len(findings) == 1 and findings[0]["rule"] == "list_end"
    text = "• " + current
    _both(tmp_path, text, findings, text, 0)


@pytest.mark.parametrize("prefix", ["11. ", "См. пункт 1. ", "", "1. "])
def test_manually_reworded_list_item_still_requires_the_right_marker(tmp_path, prefix):
    item, = _find("1. Поставить бак.", "2. Подключить насос.")
    item.update(edited=True, bad="Поставить бак.", good="Разместить бак;", fix="Разместить бак;")
    del item["edits"]
    target = prefix == "1. "
    text = prefix + item["src"]
    _both(tmp_path, text, [item], prefix + item["fix"] if target else text, int(target))


@pytest.fixture
def data():
    item = {"page": 1, "clause": "обзор", "type": "Типографика",
            "src": "Бак 20л и 20л", "bad": "20л", "fix": "Бак 20 л и 20л", "good": "20 л",
            "note": "Пробел перед обозначением единицы"}
    return {"document": {"header_lines": ["Раздел 1"], "totals": "Одно замечание", "summary": "Проверено"},
            "findings": [item]}


def _dump(data):
    return {"lines": [{"pdf_page": 1, "lines": [{"text": data["findings"][0]["src"]}]}]}


@pytest.mark.parametrize("field,value", [
    (0, "2"), (1, "стр. 2, обзор"), (2, "Орфография"), (5, "Пояснение к другой строке"),
    ("Раздел 1", "Раздел 2"), ("Одно замечание", "Три замечания"), ("Проверено", "Замечаний нет")
])
def test_substituted_metadata_or_row(tmp_path, monkeypatch, capsys, data, field, value):
    path = build(tmp_path, monkeypatch, data, _dump(data))
    doc = Document(path)
    if isinstance(field, int):
        doc.tables[0].cell(1, field).text = value
    else:
        next(p for p in doc.paragraphs if p.text == field).text = value
    doc.save(path)
    assert "FAIL" in diagnostics(tmp_path, monkeypatch, capsys)


@pytest.mark.parametrize("cell,marked", [(3, "20л"), (4, "20 л")])
def test_misplaced_highlight_with_unchanged_text(tmp_path, monkeypatch, capsys, data, cell, marked):
    path = build(tmp_path, monkeypatch, data, _dump(data))
    doc = Document(path)
    p = doc.tables[0].cell(1, cell).paragraphs[0]
    original = p.text
    p.clear()
    p.add_run(original[:-3])
    r = p.add_run(original[-3:])
    r.bold = True
    r.font.color.rgb = RGBColor.from_string("C00000" if cell == 3 else "008000")
    assert p.text == original and marked in p.text
    doc.save(path)
    assert "FAIL" in diagnostics(tmp_path, monkeypatch, capsys)


def test_split_highlight_and_line_breaks_are_valid(tmp_path, monkeypatch, capsys, data):
    item, = data["findings"]
    item.update(src="Бак\r20л и 20л", bad="20л … 20л", fix="Бак\r20 л и 20 л", good="20 л … 20 л")
    path = build(tmp_path, monkeypatch, data, _dump(data))
    doc = Document(path)
    p = doc.tables[0].cell(1, 3).paragraphs[0]
    p.runs[-2].text = "20"
    r = p.add_run("л")
    r.bold = True
    r.font.color.rgb = RGBColor.from_string("C00000")
    doc.save(path)
    with pytest.raises(SystemExit) as result:
        execute(monkeypatch, tmp_path, "verify.py")
    assert result.value.code == 0, capsys.readouterr().out


def test_candidate_cannot_span_unrelated_findings_or_batches(tmp_path, monkeypatch, capsys, data):
    data["rejected"] = [{"text": "м. Длина 20"}, {"text": "мм"}]
    dump = _dump(data)
    dump["number_unit_no_gap"] = [{"text": "20мм"}]
    build(tmp_path, monkeypatch, data, dump)
    assert "20мм" in diagnostics(tmp_path, monkeypatch, capsys)
    tracker = Coverage(data["findings"], data["rejected"])
    assert not tracker.has("20мм") and not tracker.has("20лм")
    for _ in range(400):
        tracker.add("мм, длина 20")
    assert not tracker.has("20мм")
    for _ in range(400):
        tracker.add("мм, ширина 10")
    assert not tracker.has("20мм") and tracker.has("ширина10")
