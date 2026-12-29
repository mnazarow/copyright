"""Проверяем отказы машинной проверки DOCX и извлечение неоднозначных блоков PDF."""
import json
import zipfile

import pymupdf
import pytest
from conftest import FONT
from docx import Document
from test_pipeline_commands import execute

from app.pipeline.common import AUTHOR


@pytest.fixture
def report(tmp_path):
    item = {"page": 1, "clause": "обзор", "type": "Типографика", "src": "Ширина 10мм", "bad": "10мм",
            "fix": "Ширина 10 мм", "good": "10 мм", "note": "Пробел"}
    return {"document": {"header_lines": [], "totals": "Замечания", "summary": "Проверено"},
            "findings": [item]}


def build(tmp_path, monkeypatch, report, dump=None):
    (tmp_path / "findings.json").write_text(json.dumps(report))
    if dump is not None:
        (tmp_path / "dump.json").write_text(json.dumps(dump))
    execute(monkeypatch, tmp_path, "build.py")
    return tmp_path / "otchet.docx"


def diagnostics(tmp_path, monkeypatch, capsys):
    capsys.readouterr()
    with pytest.raises(SystemExit) as status:
        execute(monkeypatch, tmp_path, "verify.py")
    out = capsys.readouterr().out
    assert status.value.code == 1, out
    return "\n".join(s for s in out.splitlines() if s.startswith("FAIL"))


def test_verifier_detects_substitution_outside_highlight(tmp_path, monkeypatch, report, capsys):
    output = build(tmp_path, monkeypatch, report, {
        "lines": [{"pdf_page": 1, "lines": [{"text": "Ширина 10мм"}]}]})
    doc = Document(output)
    source = doc.tables[0].cell(1, 3)
    next(r for r in source.paragraphs[0].runs if "Ширина" in r.text).text = "Высота "
    doc.save(output)
    assert "цитат" in diagnostics(tmp_path, monkeypatch, capsys)


def test_verifier_missing_sources_summary_and_styles(tmp_path, monkeypatch, report, capsys):
    item, = report["findings"]
    report["findings"] += [
        dict(item, type="Структура", fix="—", good="—", bad=None, note=""),
        dict(item, type="Другое", bad="нет текста", good="-", fix="Проверить"),
        dict(item, type=AUTHOR, bad="10мм … 10мм", good="—", fix="—"),
        dict(item, good="Ширина", fix=item["src"])]
    path = build(tmp_path, monkeypatch, report)
    doc = Document(path)
    doc.tables[0].cell(2, 1).text = ""
    for p in doc.paragraphs:
        if p.text == "Итог":
            p.text = ""
    doc.save(path)
    errors = diagnostics(tmp_path, monkeypatch, capsys)
    for message in ["без адреса", "красным", "зеленым", "пусто", "выдуманные", "дубли:", "без комментариев",
                    "повторяет оригинал", "маркеры", "не найден заголовок", "нет dump.json"]:
        assert message in errors, errors


def test_missing_candidates_pages_categories_and_reference(tmp_path, monkeypatch, report, capsys):
    item, = report["findings"]
    report["findings"].append(dict(item, page=3))
    report["skipped_categories"] = [{"category": "пропуск", "reason": "выключено"},
                                     {"category": "формат", "reason": "выключено"}]
    report["document"]["header_lines"] = ["Пропущен формат"]
    report["coverage"] = {"partial": True}
    dump = {"lines": [{"pdf_page": 1, "lines": []}], "number_unit_no_gap": [{"text": "10мм"}, {"text": "20мм"}],
            "table_issues": ["ряд"], "empty_pages": [1], "placeholders": [{"page": 1}]}
    build(tmp_path, monkeypatch, report, dump)
    (tmp_path / "reference_findings.json").write_text(json.dumps({"findings": [{"key": "Ширина"}, {"key": "Нет"}]}))
    errors = diagnostics(tmp_path, monkeypatch, capsys)
    for message in ("цитаты нет", "нет такой страницы", "20мм", "категория: таблицы", "не обозначен пропуск: пропуск",
                    "серые заглушки", "пустые страницы", "не найдено 1: ['Нет']"):
        assert message in errors, errors
    assert "не обозначен пропуск: формат" not in errors


def test_zip_read_failure_after_open(tmp_path, monkeypatch, report):
    build(tmp_path, monkeypatch, report)
    original = zipfile.ZipFile.read

    def read(z, name, *args, **kwargs):
        if name == "word/comments-malformed.xml":
            raise zipfile.BadZipFile("поврежденный элемент")
        return original(z, name, *args, **kwargs)

    with zipfile.ZipFile(tmp_path / "otchet.docx", "a") as z:
        z.writestr("word/comments-malformed.xml", "")
    monkeypatch.setattr(zipfile.ZipFile, "read", read)
    with pytest.raises(RuntimeError, match="DOCX"):
        execute(monkeypatch, tmp_path, "verify.py")


def test_extract_multiline_block_printed_number_and_floating_figures(tmp_path, monkeypatch):
    monkeypatch.setenv("KORREKTOR_HANGING_WORDS", "и")
    with pymupdf.open() as doc:
        p = doc.new_page()
        p.insert_text((20, 28), "77")
        p.insert_text((40, 95), "Начало и\n...\n   \nторец-\nнасоса\nошибка c кодом\n10-5\n1 ряд шум нет\n"
                      "2 ряд от 1 10\n3 ряд от 10 20\nРаздел описания ........ 1\nКонец",
                      fontfile=FONT, fontname="dv", lineheight=1.15)
        p.insert_image((20, 710, 120, 810), pixmap=p.get_pixmap(clip=(0, 0, 10, 10)))
        p.draw_circle((400, 200), 120, fill=(.8,)*3)
        p.draw_rect((10, 10, 15, 15))
        p.draw_rect((10, 290, 250, 500), fill=(1, 0, 0))
        p.draw_rect((10, 510, 250, 700), fill=(.8,)*3)
        p.draw_rect((300, 510, 550, 700), fill=(.8,)*3)
        doc.save(tmp_path / "input.pdf")
    monkeypatch.setattr(pymupdf.Page, "get_image_info", bad_image_info)
    result = execute(monkeypatch, tmp_path, "extract.py")
    result["doc"].close()
    data = json.loads((tmp_path / "dump.json").read_text())
    assert data["lines"][0]["printed"] == 77
    assert [t["tail"] for t in data["dangling_prepositions"]] == ["Начало и"]
    assert data["latin_single_letters"] == [{"page": 1, "text": "c кодом"}]
    assert len(data["placeholders"]) == 2
    assert not data["table_issues"] and not data["toc_issues"]
    assert not data["typography"]["дефис в диапазоне"]

    def fragment(x, text):
        box = (x, 12, x + 2, 20)
        return {"bbox": box, "spans": [{"chars": [{"bbox": box, "c": text}]}]}

    row = result["_join"]([fragment(0, "а"), fragment(8, "б"), fragment(10, " "), fragment(10, " ")])
    assert row["spans"][0]["text"] == "а б "


def bad_image_info(page):
    raise RuntimeError("повреждение изображения")
