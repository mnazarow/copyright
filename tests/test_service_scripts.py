"""Сборка документации и демонстрационных заданий в изолированной копии данных."""
import datetime as dt
import json
import os
import runpy
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
import test_storage_regressions as fixtures
from docx import Document
from docx.enum.style import WD_STYLE_TYPE
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm
from test_backup_consistency import _review

from app import backup, core, reports
from app.settings_schema import S
from scripts import build_docs, demo_data

ROOT = Path(__file__).resolve().parents[1]
storage = fixtures.storage


@pytest.fixture
def manual(tmp_path, monkeypatch):
    base = tmp_path / "Сборка с пробелами"
    prompts, docs = base / "app/prompts", base / "docs"
    prompts.mkdir(parents=True)
    (docs / "images").mkdir(parents=True)
    shutil.copyfile(ROOT / "docs/images/logo.png", docs / "images/logo.png")
    (base / "VERSION").write_text("2.4.3\n", encoding="utf-8")
    (docs / "index.md").write_text("# Введение\n\n## Обзор\n\n![Кнопка](images/logo.png)\n", encoding="utf-8")
    monkeypatch.setattr(build_docs, "ROOT", str(base))
    monkeypatch.setattr(build_docs, "DOCS", str(docs))
    monkeypatch.setattr(build_docs, "OUT", str(docs / "test.docx"))
    monkeypatch.setattr(build_docs, "PAGES", ["index"])
    return docs


def test_word_markup_unique_anchors_links_notes_and_prompt_versions(manual):
    prompts = manual.parent / "app/prompts"
    (prompts / "custom_prompt.md").touch()
    assert build_docs.prompt_version() == ""
    for v in ("5.9", "5.10", "5.2.1"):
        (prompts / f"MASTER-PROMPT_CORRECTOR_v{v}.md").touch()
    assert build_docs.prompt_version() == "v5.10"
    content = build_docs.prepare("index", """# Проверка
## Мой раздел
## Мой раздел
### Мой раздел
#### Особый {#custom}
[тут](#мой-раздел) [далее](usage.md#список) [начало](usage.md)
![Форма](images/ui.png)
!!! tip
    ✅ Первый абзац

    ❌ Второй ⛔

!!! warning "Не пропустите"
    Пример

Снова текст
""")
    assert content.startswith("# Проверка {#раздел-index}")
    assert "{#index-мой-раздел}" in content and "{#index-мой-раздел_2}" in content
    assert "#### Особый {#custom}\n" in content
    assert "[тут](#index-мой-раздел) [далее](#usage-список) [начало](#раздел-usage)" in content
    assert str(manual / "images/ui.png") in content
    assert "> **Совет.** ✓ Первый абзац ✗ Второй стоп" in content
    assert "> **Не пропустите.** Пример" in content and content.endswith("Снова текст")


def test_reference_styles_contents_tables_scaled_images_and_page_numbers(manual):
    raw = manual / "raw.docx"
    doc = Document()
    for name in ("Source Code", "Verbatim Char", "Hyperlink"):
        if name not in doc.styles:
            doc.styles.add_style(name, WD_STYLE_TYPE.CHARACTER)
    for level, title in enumerate(("Оглавление раздела", "Подраздел"), 1):
        heading = doc.add_heading(title, level=level)
        start = OxmlElement("w:bookmarkStart")
        start.set(qn("w:name"), f"chapter-{level}")
        start.set(qn("w:id"), str(level))
        if level == 1:
            heading._p.addprevious(start)
        else:
            heading._p.append(start)
        end = OxmlElement("w:bookmarkEnd")
        end.set(qn("w:id"), str(level))
        heading._p.addnext(end)
    table = doc.add_table(rows=2, cols=1)
    table._tbl.tblPr.append(OxmlElement("w:tblBorders"))
    table.cell(0, 0).text, table.cell(1, 0).text = "Поле", "Значение"
    for width, height in ((25, 5), (8, 30)):
        image = doc.add_picture(str(manual / "images/logo.png"), width=Cm(width), height=Cm(height))
        image._inline.docPr.set("descr", "Схема")
    doc.save(raw)
    build_docs.style_reference(raw)
    build_docs.finish(raw, build_docs.OUT, "2.4.3")
    out = Document(build_docs.OUT)
    assert out.core_properties.subject == "Версия 2.4.3"
    assert out.styles["Normal"].font.name == "Arial"
    assert out.styles["Heading 2"].font.size.pt == 15
    assert out.styles["Source Code"].font.name == "Consolas"
    assert out.sections[0].left_margin.cm == pytest.approx(2, abs=.01)
    assert out.element.body.xpath(".//w:hyperlink/@w:anchor") == ["chapter-1", "chapter-2"]
    assert out.element.body.xpath(".//w:br/@w:type") == ["page", "page"]
    table, = out.tables
    assert len(table._tbl.xpath("w:tblPr/w:tblBorders")) == 1
    assert table._tbl.xpath("w:tblPr/w:tblW/@w:w") == ["5000"]
    assert table._tbl.xpath("w:tr[1]/w:trPr/w:tblHeader")
    assert table._tbl.xpath("w:tr[1]/w:tc/w:tcPr/w:shd/@w:fill") == [build_docs.NAVY]
    assert table.cell(0, 0).paragraphs[0].runs[0].bold
    assert [p.text for p in out.paragraphs].count("Схема") == 2
    assert all(im.width <= Cm(17) and im.height <= Cm(21) for im in out.inline_shapes)
    assert out.inline_shapes[1].width / out.inline_shapes[1].height == pytest.approx(5)
    footer = out.sections[0].footer.paragraphs[0]
    assert "2.4.3" in footer.text and footer._p.xpath(".//w:instrText/text()") == ["PAGE"]


def test_manual_build_and_failures_leave_previous_document_intact(manual, monkeypatch):
    old = Path(build_docs.OUT)
    old.write_bytes(b"previous")
    calls = []

    def convert(cmd, check):
        assert cmd[0] == "pandoc" and check
        calls.append(cmd)
        dest = cmd[cmd.index("-o") + 1]
        if "--print-default-data-file" in cmd:
            Document().save(dest)
        else:
            assert "-smart" in cmd[cmd.index("-f") + 1]
            assert cmd[cmd.index("--resource-path") + 1] == str(manual)
            assert "{#раздел-index}" in Path(cmd[1]).read_text(encoding="utf-8")
            assert Document(cmd[cmd.index("--reference-doc") + 1]).styles["Normal"].font.name == "Arial"
            if len(calls) == 2:
                raise subprocess.CalledProcessError(1, cmd)
            doc = Document()
            doc.add_heading("Введение", level=1)
            doc.save(dest)

    with monkeypatch.context() as patch:
        patch.setattr(build_docs.subprocess, "run", convert)
        with pytest.raises(subprocess.CalledProcessError):
            build_docs.main()
        assert not Path(calls[-1][1]).exists() and old.read_bytes() == b"previous"
        build_docs.main()
    assert len(calls) == 4 and Document(old).core_properties.subject == "Версия 2.4.3"
    if shutil.which("pandoc"):
        build_docs.main()
        with ZipFile(old) as archive:
            assert not archive.testzip()
        assert len(Document(old).inline_shapes) == 2


def test_settings_manual_matches_schema_and_never_prints_secret_defaults(tmp_path, monkeypatch):
    # Скрипт исполняется при загрузке модуля. Перенаправляем единственную запись в tmp_path.
    output = tmp_path / "settings.md"
    write = Path.write_text

    def redirect(path, *args, **kwargs):
        assert path == ROOT / "docs/settings.md"
        return write(output, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(sys, "path", list(sys.path))
        patch.setattr(Path, "write_text", redirect)
        script = runpy.run_path(str(ROOT / "scripts/gen_settings_doc.py"))
    text = output.read_text(encoding="utf-8")
    assert text == (ROOT / "docs/settings.md").read_text(encoding="utf-8")
    for entry in S:
        assert text.count("*Имя:* `" + entry["key"] + "`") == 1
    assert script["dflt"]({"type": "secret", "default": "hidden"}) == "не задан"
    assert script["dflt"]({"type": "multi", "options": [], "default": []}) == "ничего"
    assert script["dflt"]({"type": "select", "options": [], "default": "custom"}) == "custom"


def _demo(monkeypatch, path, *args):
    monkeypatch.setattr(sys, "argv", ["demo_data.py", "--data", str(path), *args])
    demo_data.main()


@pytest.mark.parametrize("name,kind", [
    ("Мини-каталог", "Обзорный каталог"), ("Обзорный КАТАЛОГ БТП", "Обзорный каталог"),
    ("Обзорная брошюра", "Брошюра"), ("ПАСПОРТ", "Паспорт изделия"), ("Водоснабжение", "Каталог"),
])
def test_demo_document_types(name, kind):
    assert demo_data.doc_type_of(name) == kind


@pytest.mark.parametrize("args", [("--count", "0"), ("--count", "-2"), ("--days", "-3"), ("--count", "1.2")])
def test_invalid_demo_arguments_leave_data_untouched(monkeypatch, tmp_path, args):
    with pytest.raises(SystemExit) as ex:
        _demo(monkeypatch, tmp_path, *args)
    assert ex.value.code == 2 and not list(tmp_path.iterdir())


def test_no_database_or_no_samples_do_not_disable_retention(monkeypatch, tmp_path, storage):
    missing = tmp_path / "empty"
    missing.mkdir()
    with pytest.raises(SystemExit, match="korrektor.db"):
        _demo(monkeypatch, missing)
    assert not list(missing.iterdir())
    (missing / "korrektor.db").touch()
    with pytest.raises(SystemExit, match="таблицы"):
        _demo(monkeypatch, missing)
    before = Path(core.SETTINGS_FILE).read_bytes()
    jid = core.create_job("", "Нет данных", "нет.pdf", 0, {})
    core.update_job(jid, status="done")
    with pytest.raises(SystemExit, match="Нет готовых"):
        _demo(monkeypatch, core.DATA)
    assert Path(core.SETTINGS_FILE).read_bytes() == before


def test_demo_copies_rebuild_independently_and_can_be_removed(storage, monkeypatch):
    jid, folder, state = _review(storage)
    before = {p.relative_to(folder): p.read_bytes() for p in folder.rglob("*") if p.is_file()}
    original = core.get_job(jid)
    _demo(monkeypatch, core.DATA, "--count", "4", "--seed", "7", "--days", "180")
    assert core.load_settings()["retention_days"] == 0
    with core.db() as db:
        jobs = [dict(row) for row in db.execute("SELECT * FROM jobs WHERE owner='demo' ORDER BY id")]
    assert len(jobs) == 4
    for i, job in enumerate(jobs, 1):
        assert job["name"] == f"test v{i} (демо)" and job["batch"].startswith("demo-")
        assert job["created"] <= job["started"] <= job["finished"]
        copy = Path(core.job_dir(job["id"]))
        report = state["verify"]["files"]["docx"]
        assert not (copy / report).samefile(folder / report)
        cloned = core.load_state(job["id"])
        reports.validate_state(cloned)
        assert cloned["coverage"]["found"] == len(cloned["findings"])
        assert [f["id"] for f in cloned["findings"]] == list(range(1, len(cloned["findings"]) + 1))
        assert all(step["sec"] >= 0 for step in json.loads((copy / "timing.json").read_text(encoding="utf-8")))
        assert reports.dirty(job)
    # Отчет от исходной проверки нельзя отдавать под именем демо-копии.
    demo = jobs[0]
    with core.state_lock(demo["id"]):
        current = reports.current(demo)
    assert not reports.dirty(core.get_job(demo["id"]))
    assert current["verify"]["count"] == current["coverage"]["included"]
    assert {p: (folder / p).read_bytes() for p in before} == before
    assert backup.verify(backup.run())["ok"]
    with core.db() as db:
        db.execute("INSERT INTO job_events(job, action) VALUES(?, 'take')", (demo["id"],))
        db.execute("INSERT INTO job_events(job, action) VALUES(?, 'take')", (jid,))
    unrelated = core.create_job("demo-private", "Рабочий документ", "текст.pdf", 0, {})
    for _ in range(2):
        _demo(monkeypatch, core.DATA, "--remove")
    assert core.get_job(jid) == original and core.get_job(unrelated)
    assert not any(core.get_job(j["id"]) or Path(core.job_dir(j["id"])).exists() for j in jobs)
    with core.db() as db:
        assert [row[0] for row in db.execute("SELECT job FROM job_events")] == [jid]
    assert {p: (folder / p).read_bytes() for p in before} == before


def test_demo_copy_error_rolls_back_rows_files_and_retention(storage, monkeypatch):
    jid, folder, _ = _review(storage)
    before = Path(core.SETTINGS_FILE).read_bytes()
    copy = demo_data._link

    def fail(src, dst):
        if Path(dst) == Path(core.JOBS, str(jid + 2), "source.pdf"):
            raise OSError("нет места")
        copy(src, dst)

    monkeypatch.setattr(demo_data, "_link", fail)
    with pytest.raises(OSError, match="нет места"):
        _demo(monkeypatch, core.DATA, "--count", "3")
    with core.db() as db:
        assert [j[0] for j in db.execute("SELECT id FROM jobs")] == [jid]
    assert list(Path(core.JOBS).iterdir()) == [folder]
    assert Path(core.SETTINGS_FILE).read_bytes() == before


def test_demo_created_early_in_the_morning_has_no_future_completion(storage, monkeypatch):
    _review(storage)

    class Clock(dt.datetime):
        @classmethod
        def now(cls):
            return cls(2026, 12, 28, 2, 0)

    monkeypatch.setattr(demo_data, "dt", SimpleNamespace(datetime=Clock, timedelta=dt.timedelta))
    monkeypatch.setattr(demo_data, "EXTRA", [])
    _demo(monkeypatch, core.DATA, "--days", "1", "--count", "1")
    with core.db() as db:
        row, = db.execute("SELECT * FROM jobs WHERE owner='demo'")
    assert row["created"] < row["started"] < row["finished"] <= Clock.now().isoformat()
    assert row["batch"] == "demo-20261228"


def test_demo_old_schema_missing_settings_and_link_fallback(tmp_path, monkeypatch):
    folder = tmp_path / "jobs/1"
    (folder / "pages").mkdir(parents=True)
    (folder / "pages/1.png").write_bytes(b"PNG")
    verify = {"ok": True, "passed": 2, "total": 2, "checks": [
        {"name": "«Как правильно» не повторяет", "ok": True}, {"name": "Шрифт", "ok": True}]}
    state = {"pages": 1, "verify": verify, "findings": [{"rule": "candidate", "edited": True}]}
    (folder / "state.json").write_text(json.dumps(state), encoding="utf-8")
    (folder / "stats.json").write_text("{}", encoding="utf-8")
    with closing(sqlite3.connect(tmp_path / "korrektor.db")) as db, db:
        db.execute("CREATE TABLE jobs(id INTEGER PRIMARY KEY, batch, name, filename, created, finished, status, "
                   "progress, step, pages, findings, verify_ok, verify_score, size, settings)")
        db.execute("INSERT INTO jobs(id, status, name, filename, size) VALUES(1,'done','паспорт','a.pdf',1)")

    def cross_device(*args):
        raise OSError("другая файловая система")

    monkeypatch.setattr(os, "link", cross_device)
    _demo(monkeypatch, tmp_path, "--count", "32", "--seed", "7", "--days", "7")
    copies = [p for p in folder.parent.iterdir() if p != folder]
    assert len(copies) == 32 and not (tmp_path / "settings.json").exists()
    for copy in copies:
        assert (copy / "pages/1.png").read_bytes() == b"PNG" and not (copy / "stats.json").exists()
        data = json.loads((copy / "state.json").read_text(encoding="utf-8"))
        assert all("edited" not in f for f in data["findings"])
        if not data["verify"]["ok"]:
            assert data["verify"]["checks"][0]["detail"] == "демо"
    _demo(monkeypatch, tmp_path, "--remove")
    assert list(folder.parent.iterdir()) == [folder]
