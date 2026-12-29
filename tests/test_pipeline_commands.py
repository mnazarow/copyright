"""Командные скрипты извлечения, сборки и проверки на реальных временных PDF и DOCX."""
import json
import runpy
import sys
from pathlib import Path

import pytest
from conftest import make_pdf
from docx import Document
from docx.enum.section import WD_ORIENT
from docx.shared import Cm
from test_pipeline_regressions import _process, _rules

from app.pipeline import run

SCRIPTS = Path(run.SCRIPTS)


def execute(monkeypatch, directory, name, *args):
    script = str(SCRIPTS / name)
    with monkeypatch.context() as m:
        m.chdir(directory)
        m.syspath_prepend(str(SCRIPTS))
        m.setattr(sys, "argv", [script, *map(str, args)])
        # extract импортирует соседние модули так же, как при прямом запуске.
        m.setattr(sys, "modules", sys.modules.copy())
        return runpy.run_path(script, run_name="__main__")


def test_extract_coordinates_pages_and_candidates(tmp_path, monkeypatch):
    original = tmp_path / "Паспорт № 2.pdf"
    make_pdf(str(original), pages=2, lines=["1. Вводные сведения", "Насосы.Оборудование", "Мощность 100кВт",
                                            "Стандарт ГОСТ P 123", "См. стр. 999, на стр. 0, по стр. 1001, см. стр. 2", "Размер 5х10 мм", "Зазор  20 мм"])
    before = original.read_bytes()
    out = execute(monkeypatch, tmp_path, "extract.py", original, "--png", "pages")
    out["doc"].close()
    data = json.loads((tmp_path / "dump.json").read_text())
    assert data["pages_count"] == 2 and [p["pdf_page"] for p in data["lines"]] == [1, 2]
    assert all(any(row["text"] == "Мощность 100кВт" and row["right"] > row["x"] for row in page["lines"])
               for page in data["lines"])
    assert {(r["target"], r["exists"]) for r in data["page_refs"]} == {
        (999, False), (0, False), (1001, False), (2, True),
    }
    assert {r["page"] for r in data["number_unit_no_gap"]} == {1, 2}
    assert len(list((tmp_path / "pages").glob("*.png"))) == 2
    assert original.read_bytes() == before


@pytest.mark.parametrize("damage,reason", [(None, ""), ("orientation", "ориентация"), ("margin", "поля"),
                                            ("font", "шрифт"), ("letter", "U+0451"), ("data", "колонок")])
def test_build_and_independent_verifier(tmp_path, monkeypatch, capsys, damage, reason):
    make_pdf(str(tmp_path / "source.pdf"), pages=1, lines=["Мощность насоса 100кВтт.", "Давление 10-20 бар."])
    state = _process(tmp_path, _rules())
    assert state["verify"]["ok"] and state["verify"]["count"] >= 1
    output = tmp_path / "повторная сборка.docx"
    execute(monkeypatch, tmp_path, "build.py", "findings.json", output)
    doc = Document(output)
    if damage == "orientation":
        doc.sections[0].orientation = WD_ORIENT.PORTRAIT
    elif damage == "margin":
        doc.sections[0].left_margin = Cm(3)
    elif damage == "font":
        doc.styles["Normal"].font.name = "Other"
    elif damage == "letter":
        doc.add_paragraph("Ёмкость")
    elif damage == "data":
        doc.tables[0].cell(0, 0).text = "Неизвестное поле"
    if damage:
        doc.save(output)
    capsys.readouterr()
    with pytest.raises(SystemExit) as result:
        execute(monkeypatch, tmp_path, "verify.py", output, "findings.json", "dump.json")
    stdout = capsys.readouterr().out
    assert result.value.code == int(bool(damage)), stdout
    if damage:
        assert any(reason in s for s in stdout.splitlines() if s.startswith("FAIL")), stdout
    else:
        assert "25/25 PASS" in stdout


@pytest.mark.parametrize("with_chars", [False, True])
def test_merge_font_fragments_keeps_columns_separate(tmp_path, monkeypatch, with_chars):
    make_pdf(str(tmp_path / "input.pdf"), pages=1)
    script = execute(monkeypatch, tmp_path, "extract.py")
    script["doc"].close()

    def fragment(x, y, text):
        span = {"text": text, "size": 10}
        if with_chars:
            span["chars"] = [{"bbox": (x + 4 * i, y, x + 4 * (i+1), y + 10), "c": c} for i, c in enumerate(text)]
        return {"bbox": (x, y, x + 4 * len(text), y + 10), "spans": [span]}

    parts = [fragment(12, 0, "мм"), fragment(0, 0, "100"), fragment(70, 0, "Цена"), fragment(0, 20, "Размер")]
    if with_chars:
        parts += [fragment(12, 0, "м"), fragment(16, 0, " ")]
    merged = script["merge_baseline"](parts)
    assert [ln["spans"][0]["text"] for ln in merged] == ["100мм", "Цена", "Размер"]
    assert merged[0]["bbox"] == (0, 0, 20, 10) and all("_src" not in ln for ln in merged)


def test_tables_contents_placeholders_and_blank_page(tmp_path, monkeypatch, capsys):
    import pymupdf
    from conftest import FONT

    def print_lines(page, lines):
        for i, line in enumerate(lines):
            page.insert_text((45, 100 + i * 20), line, fontfile=FONT, fontname="dv")

    with pymupdf.open() as doc:
        print_lines(doc.new_page(), ["Монтаж ....... 3", "Гарантия ....... 99", "Паспорт ....... 0",
                                     "Уход ....... 2", "Уход ....... 2"])
        print_lines(doc.new_page(), ["Монтаж", "Давление воды 10 20", "Давление воды 10 25",
                                     "1 ряд 0 100", "2 ряд 110 200", "3 ряд 200 300", "4 ряд 200 300",
                                     "Текст с ошибкой в cлове"])
        for title in ("", "Внутри есть подпись"):
            pg = doc.new_page()
            pg.draw_rect((40, 40, 400, 400), fill=(0.85,) * 3)
            if title:
                print_lines(pg, [title])
        doc.new_page()
        doc.save(tmp_path / "input.pdf")

    monkeypatch.setenv("KORREKTOR_PROGRESS", "1")
    monkeypatch.setenv("KORREKTOR_HANGING_WORDS", "и на")
    result = execute(monkeypatch, tmp_path, "extract.py")
    result["doc"].close()
    data = json.loads((tmp_path / "dump.json").read_text())
    assert data["empty_pages"] == [5]
    assert [x["page"] for x in data["placeholders"]] == [3]
    assert len(data["table_issues"]) == 3
    assert {x["text"] for x in data["toc_issues"]} == {"Монтаж", "Гарантия", "Паспорт"}
    assert "cлове" in data["mixed_alphabet_tokens"]
    assert "@progress 5/5" in capsys.readouterr().err
