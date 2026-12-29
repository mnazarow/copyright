"""Отказы конвертера, выбор исходника и границы допуска при проверке макета."""
import hashlib
import io
import os
import signal
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pymupdf
import pytest
from docx import Document

from app.pipeline import office, style


@pytest.mark.parametrize("ext,signature", [
    (".DOC", b"\xd0\xcf\x11\xe0"), (".Docx", b"PK\x03\x04"),
    (".odt", b"PK\x03\x04"), (".RTF", b"{\\rtf"),
])
def test_source_fingerprint_and_legacy_filename(tmp_path, ext, signature):
    name = "Архивная копия" + ext
    assert office.is_office(name) and office.is_office(name, signature + b"data")
    assert not office.is_office(name, signature[:-1])
    assert not office.is_office(name + ".tmp", signature)
    source = tmp_path / ("source" + ext.lower())
    (tmp_path / "source.pdf").write_bytes(b"preview")
    with pytest.raises(RuntimeError, match="Word"):
        office.checked_source(tmp_path, {"filename": name})
    data = signature + b"a" * (1024 * 1024)
    source.write_bytes(data)
    job = {"filename": name, "source_sha256": hashlib.sha256(data).hexdigest()}
    assert office.checked_source(tmp_path, job) == str(source)
    source.write_bytes(data[:-1] + b"b")
    with pytest.raises(RuntimeError, match="контрольная сумма"):
        office.checked_source(tmp_path, job)
    source.rename(tmp_path / "other")
    source.symlink_to(tmp_path / "other")
    assert office.find_source(tmp_path) is None
    with pytest.raises(RuntimeError, match="не найден"):
        office.checked_source(tmp_path, {"source_name": source.name})


def test_no_converter_or_path_fallback(monkeypatch, tmp_path):
    monkeypatch.setattr(office, "shutil", SimpleNamespace(which=lambda name: None))
    monkeypatch.setattr(office, "os", SimpleNamespace(path=SimpleNamespace(exists=lambda path: False)))
    assert office.soffice() is None
    with pytest.raises(RuntimeError, match="нужен LibreOffice"):
        office.to_pdf(tmp_path / "source.docx", tmp_path / "source.pdf")
    monkeypatch.setattr(office.os.path, "exists", lambda path: path.startswith("/Applications/"))
    assert office.soffice().endswith("/MacOS/soffice")


@pytest.mark.parametrize("name", ["source_converted.docx", "exports/report.docx", "../source.pdf"])
def test_derived_files_are_not_originals(tmp_path, name):
    with pytest.raises(RuntimeError, match="Некорректное имя"):
        office.checked_source(tmp_path, {"source_name": name})


@pytest.fixture
def converter(tmp_path, monkeypatch):
    """Имитируем только подпроцесс. Временный каталог, форматы и выходные файлы настоящие."""
    events = []
    monkeypatch.setattr(office, "_running", set())
    monkeypatch.setattr(office, "soffice", lambda: "/tests/soffice")
    monkeypatch.delenv("KORREKTOR_PARENT_PID", raising=False)
    monkeypatch.setattr(office, "_descendants", lambda pid: [])
    monkeypatch.setattr(office, "os", SimpleNamespace(
        path=os.path, environ=os.environ, killpg=lambda pid, sig: events.append(("group", pid, sig)),
    ))

    class Process:
        pid = 100
        returncode = 0

        def __init__(self, cmd, **kwargs):
            self.directory = Path(cmd[cmd.index("--outdir") + 1])
            self.fmt = cmd[cmd.index("--convert-to") + 1]
            self.own_group = kwargs["start_new_session"]
            self.cmd = cmd
            assert kwargs["env"]["HOME"] == str(self.directory)
            assert cmd[0] == "/tests/soffice" and "--headless" in cmd

        def communicate(self, timeout=None):
            assert (self, self.own_group) in office._running
            events.append(("wait", timeout))
            return state.run(self, timeout)

        def kill(self):
            events.append(("kill", self.pid))

    state = SimpleNamespace(events=events, run=None)
    monkeypatch.setattr(office, "subprocess", SimpleNamespace(
        Popen=Process, PIPE=subprocess.PIPE, TimeoutExpired=subprocess.TimeoutExpired,
    ))
    yield state
    assert not office._running


def _write_file(path, fmt):
    if fmt == "pdf":
        with pymupdf.open() as pdf:
            pdf.new_page().insert_text((20, 40), "Valid")
            pdf.save(path)
    else:
        doc = Document()
        doc.add_paragraph("Пример")
        doc.save(path)


@pytest.mark.parametrize("fmt,worker", [("pdf", False), ("docx", True)])
def test_office_conversion_and_isolated_profiles(tmp_path, monkeypatch, converter, fmt, worker):
    if worker:
        monkeypatch.setenv("KORREKTOR_PARENT_PID", "1")
    profiles = []

    def run(proc, timeout):
        assert timeout == 15 and proc.own_group is not worker
        assert "-env:UserInstallation=" + (proc.directory.resolve() / "profile").as_uri() in proc.cmd
        profiles.append(proc.directory)
        _write_file(proc.directory / ("document." + fmt), fmt)
        return "", ""

    # Путь к профилю может включать пробелы, кириллицу и знаки шаблона glob.
    temp = tmp_path / "Профиль [1]"
    temp.mkdir()
    monkeypatch.setattr(office, "tempfile", SimpleNamespace(mkdtemp=lambda prefix: tempfile.mkdtemp(prefix=prefix, dir=temp)))
    converter.run = run
    destination = tmp_path / ("отчёт." + fmt)
    for _ in range(2):
        fn = office.to_pdf if fmt == "pdf" else office.to_docx
        assert fn(tmp_path / "document.odt", destination, timeout=15) == destination
        assert destination.stat().st_size > 0 and not profiles[-1].exists()
    assert profiles[0] != profiles[1]
    assert sum(event[0] == "group" for event in converter.events) == (0 if worker else 2)


@pytest.mark.parametrize("fmt,defect", [
    ("pdf", "missing"), ("docx", "exit"), ("pdf", "empty"), ("pdf", "header"),
    ("docx", "empty"), ("docx", "header"), ("docx", "wrong_archive"), ("pdf", "multiple"),
    ("pdf", "protected"), ("pdf", "link"),
])
def test_incomplete_output_preserves_previous_copy(tmp_path, converter, fmt, defect):
    dirs = []

    def run(proc, timeout):
        dirs.append(proc.directory)
        out = proc.directory / ("source." + fmt)
        if defect in ("multiple", "exit"):
            _write_file(out, fmt)
            if defect == "multiple":
                _write_file(proc.directory / "unexpected.pdf", "pdf")
            else:
                proc.returncode = 9
        elif defect == "wrong_archive":
            with ZipFile(out, "w") as archive:
                archive.writestr("readme.txt", "Не документ Word")
        elif defect == "protected":
            with pymupdf.open() as pdf:
                pdf.new_page()
                pdf.save(out, encryption=pymupdf.PDF_ENCRYPT_AES_256, owner_pw="a", user_pw="b")
        elif defect == "link":
            out.symlink_to(dest)
        elif defect == "empty":
            out.touch()
        elif defect == "header":
            out.write_bytes(b"%PDF-1.7" if fmt == "pdf" else b"PK\x03\x04")
        return "", "partial"

    converter.run = run
    dest = tmp_path / ("current." + fmt)
    dest.write_bytes(b"previous")
    with pytest.raises(RuntimeError, match="LibreOffice"):
        office.convert(tmp_path / "source.odt", dest, fmt)
    assert dest.read_bytes() == b"previous"
    assert dirs and not dirs[0].exists()


def test_memory_failure_is_distinct_from_damaged_file(tmp_path, monkeypatch):
    def fail(path):
        raise MemoryError

    monkeypatch.setattr(pymupdf, "open", fail)
    with pytest.raises(MemoryError):
        office._check_output(tmp_path / "test.pdf", "pdf")


def test_plain_text_converter_preserves_utf8(tmp_path, converter):
    def run(proc, timeout):
        (proc.directory / "text.txt").write_text("Ток 5 А", encoding="utf-8")
        return "", ""

    converter.run = run
    path = office.convert(tmp_path / "source.rtf", tmp_path / "text.txt", "txt")
    assert path.read_text(encoding="utf-8") == "Ток 5 А"


@pytest.mark.parametrize("worker", [False, True])
def test_timeout_reaps_converter_and_releases_slot(tmp_path, monkeypatch, converter, worker):
    if worker:
        monkeypatch.setenv("KORREKTOR_PARENT_PID", "1")
    dirs = []

    def run(proc, timeout):
        dirs.append(proc.directory)
        if timeout is not None:
            raise subprocess.TimeoutExpired("soffice", timeout)
        return "", ""

    converter.run = run
    with pytest.raises(RuntimeError, match="за 7 с"):
        office.to_pdf(tmp_path / "a.odt", tmp_path / "a.pdf", timeout=7)
    kill = ("kill", 100) if worker else ("group", 100, signal.SIGKILL)
    assert converter.events == [("wait", 7), kill, ("wait", None)]
    assert not dirs[0].exists() and not office._running


def test_cancellation_while_process_exits(monkeypatch):
    events = []

    def gone(*args):
        raise ProcessLookupError

    def kill(pid, sig):
        events.append((pid, sig))
        if pid == 11:
            raise ProcessLookupError

    class Child:
        pid = 10
        kill = staticmethod(gone)

    monkeypatch.setattr(office, "os", SimpleNamespace(killpg=gone, kill=kill))
    monkeypatch.setattr(office, "_running", {(Child(), True)})
    monkeypatch.setattr(office, "_descendants", lambda pid: [11, 12])
    office.kill_running()
    assert events == [(11, signal.SIGKILL), (12, signal.SIGKILL)]


def test_proc_tree_handles_vanished_and_unrelated_processes(monkeypatch):
    records = {"7": "7 (worker) S 1", "8": "8 (app) S 7", "9": "9 (helper)) S 8", "11": "11 (other) R 1",
               "12": "truncated", "13": "13 (other) R ???"}

    def read_stat(path):
        pid = path.split("/")[2]
        if pid not in records:
            raise FileNotFoundError
        return io.StringIO(records[pid])

    monkeypatch.setattr(office, "open", read_stat, raising=False)
    monkeypatch.setattr(office, "os", SimpleNamespace(listdir=lambda path: [*records, "self", "42"]))
    assert office._descendants(7) == [8, 9]

    def no_proc(path):
        raise FileNotFoundError

    monkeypatch.setattr(office.os, "listdir", no_proc)
    assert office._descendants(7) == []


def _document(path, pages):
    with pymupdf.open() as doc:
        for rotation, spans in pages:
            page = doc.new_page(width=350, height=570)
            for text, x, y, size, color, font in spans:
                page.insert_text((x, y), text, fontsize=size, color=color, fontname=font)
            page.set_rotation(rotation)
        doc.save(path)
    return path


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_style_rotation_preserves_insets(tmp_path, rotation):
    regular = [("Element", 60, 455, 11, (0, 0, 0), "helv")]
    edge = [("Edge", 4, 170, 11, (0, 0, 0), "helv")]
    path = _document(tmp_path / "page.pdf", [(rotation, regular), (rotation, edge)])
    issue, = style.check(path, {"style_margin_mm": 10})["issues"]
    assert issue["kind"] == "margin" and issue["pages"] == [2] and issue["sample"] == "Edge"


@pytest.mark.parametrize("size,ok", [(9.7, True), (10.3, True), (9.69, False), (10.31, False)])
def test_print_size_tolerance_includes_endpoints(tmp_path, size, ok):
    path = _document(tmp_path / "page.pdf", [(0, [("Test", 60, 200, size, (0, 0, 0), "helv")])])
    result = style.check(path, {"style_sizes": "8, 10; 12"})
    assert result["ok"] is ok
    assert style.summary(result) == ("соответствует стандарту" if ok else "нарушений: 1")


def test_style_statistics_and_profile_use_same_character_count(tmp_path):
    red = [("   Val  ", 60, 120, 7, (1, 0, 0), "helv")]
    path = _document(tmp_path / "style.pdf", [(0, red), (90, red)])
    result = style.check(path, {"style_fonts": "Arial", "style_min_size": 8, "style_sizes": "10",
                                "style_colors": "invalid; #00ff00", "style_color_tolerance": 0})
    assert {x["kind"] for x in result["issues"]} == {"min_size", "font", "color"}
    for item in result["issues"]:
        assert item["share"] == 100 and item["chars"] == 6
        assert item["pages"] == [1, 2] and item["sample"] == "Val"
    assert result["profile"]["colors"] == [{"color": "#ff0000", "share": 100}]


def test_font_limit_color_distance_and_empty_page(tmp_path):
    spans = [("Text", 50, 50, 10, (0, 0, 0), "helv"), ("Code", 50, 80, 10, (0, 0, 0), "cour"),
             ("   ", 50, 120, 8, (1, 0, 0), "tiro")]
    path = _document(tmp_path / "layout.pdf", [(0, spans), (0, [])])
    cfg = {"style_colors": "#030400", "style_color_tolerance": 5, "style_max_fonts": 1}
    result = style.check(path, cfg)
    issue, = result["issues"]
    assert issue["kind"] == "max_fonts" and issue["pages"] == []
    assert len(result["profile"]["fonts"]) == 2
    assert all(f["share"] == 50 for f in result["profile"]["fonts"])
    cfg.update(style_max_fonts=2, style_color_tolerance=4)
    issue, = style.check(path, cfg)["issues"]
    assert issue["kind"] == "color" and issue["share"] == 100
    assert not style.configured({"style_sizes": "invalid", "style_colors": "#xyz"})
    assert style.summary(None) == ""
    assert "стандарт не задан" in style.summary(style.check(path, {}))
