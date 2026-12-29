"""Границы этапов задания, остановка, ошибки экспортов и частичные результаты."""
import io
import json
import subprocess
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock

import pymupdf
import pytest
from docx import Document
from test_pipeline_regressions import _process, _rules

from app import analytics
from app.pipeline import images, products, run, style
from app.pipeline.common import AUTHOR, Cancelled


def test_process_stream_error_and_slow_callback(monkeypatch, tmp_path):
    broken = io.StringIO("сбой чтения")
    broken.close()
    proc = Mock(stdout=broken, stderr=io.StringIO("фрагмент\n"), returncode=0)
    proc.wait.side_effect = [subprocess.TimeoutExpired("test", 1)] * 2 + [0]
    monkeypatch.setattr(run.subprocess, "Popen", Mock(return_value=proc))
    clock = iter([0, 1, 1, 16, 16, 16, 16])
    monkeypatch.setattr(run, "time", Mock(time=lambda: next(clock)))
    beat = Mock(side_effect=OSError("журнал заполнен"))
    assert run.sh(["extract.py"], tmp_path, beat=beat) == (0, "", "фрагмент\n")
    beat.assert_called_once_with(16)


def test_cancel_defends_against_wait_error(monkeypatch, tmp_path):
    proc = Mock(stdout=io.StringIO(), stderr=io.StringIO())
    proc.wait.side_effect = [subprocess.TimeoutExpired("test", 1), OSError("ожидание")]
    monkeypatch.setattr(run.subprocess, "Popen", Mock(return_value=proc))
    with pytest.raises(Cancelled):
        run.sh(["extract.py"], tmp_path, should_stop=lambda: True)
    proc.kill.assert_called_once()


def test_render_cached_page_oversize_and_stop(monkeypatch, sample_pdf, tmp_path):
    cache = tmp_path / "p001.png"
    cache.write_bytes(b"cached")
    monkeypatch.setattr(run, "safe_dpi", Mock(side_effect=ValueError("слишком большая")))
    assert run.render_pages(sample_pdf, tmp_path, 72) == 2
    assert cache.read_bytes() == b"cached"
    assert not (tmp_path / "p002.png").exists()
    with pytest.raises(Cancelled):
        run.render_pages(sample_pdf, tmp_path, 72, should_stop=lambda: True)


def test_normalization_summary_and_token_cache():
    extra = {"issues": [{"text": "Ёж\0", "places": [{"label": "лёд"}]}], "duplicates": [{"sample": "Ёж"}]}
    clean = run._yo_all(extra)
    assert clean["issues"] == [{"text": "Еж", "places": [{"label": "лед"}]}]
    assert clean["duplicates"] == [{"sample": "Еж"}]
    tracker = run.Coverage([], [])
    for i in range(401):
        tracker.add(f"Блок {i} кВт")
    assert tracker.has("Блок 399 кВт") and tracker.has("Блок 400 кВт")
    assert not tracker.has("Блок 401 кВт")
    dump = {"pages_count": 5, "lines": [{"lines": [{"text": "Товар"}], "foot": ["Версия: 2.1"]}]}
    meta = run.make_meta("тест", dump, [{"type": "Типографика", "rule": "unit", "systemic": 5}],
                         {"placeholders": [1], "curves": [3]}, {}, [], [])
    assert "версия 2.1" in meta["header_lines"][0]
    assert "заглушки" in meta["header_lines"][1] and "в кривых" in meta["header_lines"][1]
    assert "5 мест" in meta["summary"]
    assert not run.report_findings({"findings": [{"type": AUTHOR}]}, {"report_include_author": False})


@pytest.mark.parametrize("stop, failure", [(True, None), (False, Cancelled), (False, MemoryError)])
def test_stage_fatal_errors_propagate(stop, failure):
    stage = run._Stage(print, [], lambda: stop)
    callback = Mock(side_effect=failure)
    with pytest.raises(failure or Cancelled):
        stage("отмена", callback)
    assert callback.called != stop and not stage.completed and not stage.warnings


def test_verifier_cannot_accept_success_phrase_in_error_detail():
    msg = "FAIL  цитата   [ВСЕ ТРЕБОВАНИЯ ВЫПОЛНЕНЫ]\nПРОВЕРОК: 24/25 PASS\nИТОГ: НЕ ВЫПОЛНЕНО ПУНКТОВ: 1"
    result = run.parse_verify(msg)
    assert result["passed"] == 24 and not result["ok"]
    assert not run.parse_verify("ИТОГ: ВСЕ ТРЕБОВАНИЯ ВЫПОЛНЕНЫ")["ok"]


@pytest.fixture
def report_state(tmp_path):
    (tmp_path / "source.rtf").write_bytes(b"{\\rtf1 text}")
    (tmp_path / "dump.json").write_text("{}")
    return {"report_base": "test", "meta": {"header_lines": [], "summary": ""}, "findings": []}


def test_unsafe_export_directory_rejected(tmp_path, report_state):
    (tmp_path / "exports").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(RuntimeError, match="каталог отчетов"):
        run.build_report(tmp_path, report_state, {}, print)


def test_word_build_error_has_explanation(monkeypatch, tmp_path, report_state):
    monkeypatch.setattr(run, "sh", Mock(return_value=(1, "", "traceback\nОшибка DOCX")))
    result = run.build_report(tmp_path, report_state, {}, print)
    assert not result["ok"] and result["error"].endswith("Ошибка DOCX") and "files" not in result


@pytest.mark.parametrize("mode", ["new", "cached", "failure"])
def test_word_conversion_failure_or_cache_and_incomplete_verifier(monkeypatch, tmp_path, report_state, mode):
    def convert(src, dst):
        if mode == "failure":
            raise RuntimeError("нет конвертера")
        Document().save(dst)
    target = tmp_path / "source_converted.docx"
    if mode == "cached":
        Document().save(target)
    converter = Mock(side_effect=convert)
    monkeypatch.setattr(run.office, "to_docx", converter)
    monkeypatch.setattr(run.preflight, "annotate", Mock(side_effect=OSError("нет PDF")))

    def command(args, folder):
        if args[0].endswith("build.py"):
            Document().save(Path(folder) / args[-1])
            return 0, "", ""
        return 1, "", "повреждение"
    monkeypatch.setattr(run, "sh", command)
    logs = []
    result = run.build_report(tmp_path, report_state,
                              {"report_formats": ["csv", "docx_review", "pdf_annot"]}, logs.append)
    assert not result["ok"] and "csv" in result["files"] and "pdf_annot" not in result["files"]
    assert ("docx_review" in result["files"]) == (mode != "failure")
    assert converter.called == (mode != "cached")
    assert any("не выдала результата" in message for message in logs)


@pytest.fixture
def job(tmp_path, monkeypatch):
    monkeypatch.delenv("KORREKTOR_AI_MOCK", raising=False)
    with pymupdf.open() as doc:
        doc.new_page()
        doc.save(tmp_path / "source.pdf")
    dump = {"pages_count": 1, "lines": [{"pdf_page": 1, "lines": [
        {"block": 0, "text": "Мощность 12кВт"}, {"block": 1, "text": "Отдельное слово"}]}]}
    (tmp_path / "dump.json").write_text(json.dumps(dump))
    monkeypatch.setattr(run, "sh", Mock(return_value=(0, "", "")))
    monkeypatch.setattr(run, "render_pages", Mock(return_value=1))
    monkeypatch.setattr(run, "build_report", Mock(return_value={"ok": True}))
    return tmp_path


@pytest.mark.parametrize("reason, expected", [("password", "паролем"), ("empty", "нет страниц"), ("bad", "не открывается")])
def test_encrypted_empty_and_invalid_pdf_inputs(monkeypatch, job, reason, expected):
    doc = Mock(needs_pass=reason == "password", page_count=0)
    doc.authenticate.return_value = False
    monkeypatch.setattr(pymupdf, "open", Mock(return_value=nullcontext(doc),
                                            side_effect=ValueError if reason == "bad" else None))
    with pytest.raises(RuntimeError, match=expected):
        _process(job, _rules())


def test_extraction_failure_and_cancellation_callback(monkeypatch, job):
    doc = Mock(needs_pass=False, page_count=1, metadata={}, is_encrypted=True)
    monkeypatch.setattr(pymupdf, "open", Mock(return_value=nullcontext(doc)))

    def extract(*args, on_progress, **kwargs):
        on_progress(1, 1)
        return 1, "", "точная причина сбоя"
    monkeypatch.setattr(run, "sh", extract)
    logs = []
    with pytest.raises(RuntimeError, match="точная причина сбоя"):
        run.process(job, "тест", _rules(), logs.append, Mock(side_effect=[None, Cancelled]))
    assert "ограничениями" in logs[0]
    assert (job / "extract.log").read_text() == "точная причина сбоя"


def test_too_long_pdf(job):
    (job / "dump.json").write_text('{"pages_count": 3}')
    with pytest.raises(RuntimeError, match="длиннее 2"):
        _process(job, _rules(max_pages=2))


@pytest.mark.parametrize("failure", [Cancelled, MemoryError])
def test_render_cancel_or_exhausted_memory(monkeypatch, job, failure):
    monkeypatch.setattr(run, "render_pages", Mock(side_effect=failure))
    with pytest.raises(failure):
        _process(job, _rules())


@pytest.mark.parametrize("phase", ["preflight", "ocr"])
def test_optional_stage_error_marks_partial_and_retains_findings(monkeypatch, job, phase):
    monkeypatch.setattr(run, "render_pages", Mock(side_effect=OSError))
    monkeypatch.setattr(run.preflight, "preflight", Mock(return_value={"scans": [1], "items": []},
                                                        side_effect=RuntimeError if phase == "preflight" else None))
    monkeypatch.setattr(run.preflight, "ocr_pages", Mock(side_effect=ValueError))
    st = _rules(style_enabled=False, ocr_enabled=True, images_duplicates=False)
    state = _process(job, st)
    assert state["findings"] and state["coverage"]["partial"]
    assert any("изображения страниц" in s for s in state["warnings"])
    if phase == "ocr":
        assert state["preflight"]["ocr_failed"] == [1]
    else:
        assert state["preflight"] is None


@pytest.mark.parametrize("available", [True, False])
def test_catalog_and_optional_modules(monkeypatch, job, available):
    monkeypatch.setattr(style, "check", Mock(return_value=None))
    monkeypatch.setattr(images, "check", Mock(return_value=None))
    monkeypatch.setattr(products, "load", Mock(return_value={"items": {"a": {"article": "А1"}}}))
    catalog = {"loaded": 1, "found": 1, "issues": []} if available else None
    monkeypatch.setattr(products, "check", Mock(return_value=catalog))
    state = _process(job, _rules(products_enabled=True, style_enabled=True, images_duplicates=True))
    assert state["products"] == catalog
    assert images.check.call_args.args[-1] == ["А1"]


@pytest.mark.parametrize("failure", [Cancelled, MemoryError, RuntimeError])
def test_ai_fatal_error_or_partial_report(monkeypatch, job, failure):
    monkeypatch.setattr(run.llm, "run", Mock(side_effect=failure))
    st = _rules(mode="rules_ai", style_enabled=False, images_duplicates=False)
    if failure is RuntimeError:
        state = _process(job, st)
        assert state["findings"] and state["coverage"]["partial"]
        assert state["ai"]["failed"][0]["pages"] == "весь документ"
    else:
        with pytest.raises(failure):
            _process(job, st)


@pytest.mark.parametrize("history", ["match", "none", "error"])
def test_ai_overlap_and_history_classification(monkeypatch, job, history):
    findings = [{"type": "Типографика", "src": "Мощность 12кВт"}, {"type": "Типографика", "src": "12кВт"},
                {"type": AUTHOR, "src": "Отдельное слово", "page": 1, "rule": "ai"}]
    monkeypatch.setattr(run.llm, "run", Mock(return_value=findings))
    learned = {analytics.learn_key("unit", "12кВт"): 4} if history == "match" else {}
    monkeypatch.setattr(analytics, "learned_rejections", Mock(return_value=learned,
                                                             side_effect=RuntimeError if history == "error" else None))
    st = _rules(mode="rules_ai", style_enabled=False, images_duplicates=False, author_review_on_doubt=False,
                learn_reject_threshold=3)
    state = _process(job, st)
    hit, = state["findings"]
    assert hit["rule"] == "unit"
    assert (hit["status"] == "rejected") == (history == "match")


def test_late_stop_before_candidates(job):
    st = _rules(passes=[], preflight_enabled=False, ocr_enabled=False, style_enabled=False, images_duplicates=False)
    with pytest.raises(Cancelled):
        run.process(job, "тест", st, print, lambda *_: None, should_stop=Mock(side_effect=[False, True]))


def test_unresolved_candidates_registered_or_rejected(monkeypatch, job):
    dump = json.loads((job / "dump.json").read_text())
    dump.update(mixed_alphabet_tokens={"слово": [1]}, latin_single_letters=[{"page": 1, "text": "Нет слова"}],
                page_refs=[{"page": 1, "text": "стр. 1", "exists": True}])
    (job / "dump.json").write_text(json.dumps(dump))
    monkeypatch.setattr(run.autofix, "alphabets", Mock(return_value=([], [])))
    st = _rules(style_enabled=False, images_duplicates=False, unresolved_candidates="author")
    state = _process(job, st)
    assert {f["rule"] for f in state["findings"]} == {"candidate", "unit"}
    assert "Нет слова" in {r["text"] for r in state["rejected"]}
    assert "ссылки «стр. N»" in {r["category"] for r in state["reviewed"]}
