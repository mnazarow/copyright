"""Адрес конечного знака списка после преобразования Word → PDF и повторной записи в макет."""
import shutil
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest
from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from test_document_edits import _find
from test_pipeline_regressions import _jsx

from app.pipeline import docx_review


def _review(folder, doc, findings):
    source = folder / "source.docx"
    out = folder / "review.docx"
    doc.save(source)
    original = source.read_bytes()
    status = docx_review.review(source, findings, out)
    assert source.read_bytes() == original
    with ZipFile(out) as z:
        root = ET.fromstring(z.read("word/document.xml"))
    return status, root


def _accepted(root):
    return ["".join(t.text or "" for t in p.iter(qn("w:t"))) for p in root.iter(qn("w:p"))]


@pytest.mark.parametrize("item,pdf", [
    ("Установить  бак.", "Установить бак."),
    ("Уста\u00adновить бак.", "Установить бак."),
    ("Установить\u200b бак.", "Установить бак."),
    ("Установить\u202fбак.", "Установитьбак."),
    ("Установить\u00a0бак.", "Установить бак."),
    ("Установить\nбак.", "Установить бак."),
    ("Установить\tбак.", "Установить бак."),
])
def test_list_prefers_marker_to_exact_prose_and_preserves_inline_layout(tmp_path, item, pdf):
    other = pdf
    f, = _find("• " + pdf, "• Снять крышку.", other)
    lines = ["• " + item, "• Снять крышку.", other]
    doc = Document()
    doc.add_paragraph().add_run(lines[0]).bold = True
    for line in lines[1:]:
        doc.add_paragraph(line)
    status, root = _review(tmp_path, doc, [f])
    assert status == (1, 1, 0)
    expected = [lines[0][:-1] + ";", *lines[1:]]
    assert _accepted(root) == [s.replace("\n", "").replace("\t", "") for s in expected]
    assert len(list(root.iter(qn("w:br")))) == item.count("\n")
    assert len(list(root.iter(qn("w:tab")))) == item.count("\t")
    assert [t.text for t in root.iter(qn("w:delText"))] == ["."]
    inserted, = root.iter(qn("w:ins"))
    assert inserted.find(".//" + qn("w:b")) is not None
    if shutil.which("node"):
        after = _jsx(tmp_path, "\n".join(lines), [f])
        assert after == "\n".join(expected)
        assert _jsx(tmp_path, after, [f]) == after


@pytest.mark.parametrize("first,second", [("•", "•"), ("1.", "2."), ("а)", "б)")])
def test_already_fixed_list_never_targets_standalone_sentence(tmp_path, first, second):
    f, = _find(first + " Установить бак.", second + " Снять крышку.")
    lines = [first + " Установить бак;", second + " Снять крышку.", "Установить бак."]
    doc = Document()
    for line in lines:
        doc.add_paragraph(line)
    status, root = _review(tmp_path, doc, [f])
    assert status[1] == 0 and _accepted(root) == lines
    if shutil.which("node"):
        text = "\r".join(lines)
        assert _jsx(tmp_path, text, [f]) == text


def test_normalized_duplicates_with_two_markers_are_ambiguous(tmp_path):
    f, = _find("• Установить бак.", "• Снять крышку.")
    lines = ["• Установить бак.", "• Уста\u00adновить  бак."]
    doc = Document()
    for line in lines:
        doc.add_paragraph(line)
    status, root = _review(tmp_path, doc, [f])
    assert status[1] == 0 and _accepted(root) == lines
    if shutil.which("node"):
        text = "\r".join(lines)
        assert _jsx(tmp_path, text, [f]) == text


def test_repeated_script_also_preserves_prose_when_unit_changed(tmp_path):
    lines = ["• Поставить бак 5л.", "• Открыть вентиль.", "Поставить бак 5л."]
    findings = _find(*lines[:2])
    expected = ["• Поставить бак 5\xa0л;", *lines[1:]]
    doc = Document()
    for line in expected:
        doc.add_paragraph(line)
    point, = [f for f in findings if f["rule"] == "list_end"]
    status, root = _review(tmp_path, doc, [point])
    assert status[1] == 0 and _accepted(root) == expected
    if shutil.which("node"):
        after = _jsx(tmp_path, "\r".join(lines), findings)
        assert after == "\r".join(expected)
        assert _jsx(tmp_path, after, findings) == after


def test_long_point_retains_original_position(tmp_path):
    line = "• Установить бак на плоскую горизонтальную площадку рядом с местом для подключения трубопровода."
    f, = _find(line, "• Снять крышку.")
    assert len(f["src"].split()) == 10
    doc = Document()
    doc.add_paragraph(line)
    status, root = _review(tmp_path, doc, [f])
    assert status == (1, 1, 0) and _accepted(root) == [line[:-1] + ";"]
    if shutil.which("node"):
        assert _jsx(tmp_path, line, [f]) == line[:-1] + ";"


def test_revision_ids_avoid_existing_edits(tmp_path):
    doc = Document()
    p = doc.add_paragraph()
    for rid in (1, 2, 9001, 9002):
        revision = OxmlElement("w:ins")
        revision.set(qn("w:id"), str(rid))
        revision.set(qn("w:author"), "Автор")
        revision.append(p.add_run("Старое изменение. ")._r)
        p._p.append(revision)
    doc.add_paragraph("• Установить бак.")
    status, root = _review(tmp_path, doc, _find("• Установить бак.", "• Снять крышку."))
    assert status == (1, 1, 0)
    revs = [e for e in root.iter() if e.tag in (qn("w:ins"), qn("w:del"))]
    assert len({x.get(qn("w:id")) for x in revs}) == len(revs) == 6
    assert {x.get(qn("w:id")) for x in revs if x.get(qn("w:author")) == "Автор"} == {"1", "2", "9001", "9002"}
