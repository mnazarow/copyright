"""Проверки PDF через повторное чтение страниц и контроль календарных границ рассылки."""
import datetime as dt
import runpy
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pymupdf
import pytest
import test_storage_regressions as fixtures

from app import analytics, core, notify
from app import report_pdf as pdf
from app.pipeline.common import pdf_lock
from scripts import build_docs, demo_data

storage = fixtures.storage


def test_service_commands(storage, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["demo_data.py", "--data", core.DATA, "--remove"])
    runpy.run_path(demo_data.__file__, run_name="__main__")
    assert "Удалено демо-заданий: 0" in capsys.readouterr().out
    assert "Совет.** Конец" in build_docs.prepare("tip", "!!! tip\n    Конец")
    # Отсутствие pandoc останавливает сборку до открытия итогового файла.
    command = Mock(side_effect=FileNotFoundError("pandoc"))
    monkeypatch.setattr(subprocess, "run", command)
    with pytest.raises(FileNotFoundError, match="pandoc"):
        runpy.run_path(build_docs.__file__, run_name="__main__")
    assert command.call_args.args[0][0] == "pandoc"
    assert not Path(command.call_args.args[0][2]).parent.exists()


def test_charts_missing_ranges_and_table_continuation():
    with pdf_lock(None):
        d = pdf.Doc()
        with d.doc:
            page = d.new_page()
            assert d.box(40, 40, 180, 40, "Подпись", bold=True) > 0
            pdf.line_chart(d, 40, 80, 500, 100, [], [])
            pdf.line_chart(d, 40, 200, 500, 100, ["нет"], [None])
            pdf.line_chart(d, 40, 330, 500, 100, [str(i) for i in range(22)],
                           [1, 2, None] * 6 + [1, 8_000_000_000])
            assert sum(len(s["items"]) == 1 and s["color"] == pytest.approx(pdf.BRAND)
                       for s in page.get_drawings()) == 7
            assert pdf.hbar_chart(d, 40, 460, 500, [("Метка", 3)]) > 460
            d.y = 510
            pdf.table(d, ["Документ"], [[f"Документ {i}"] for i in range(36)], [400])
            assert len(d.doc) == 2
            assert "Подпись" in d.doc[0].get_text() and "Документ 35" in d.doc[1].get_text()


def test_report_without_optional_resources_and_no_data(storage, monkeypatch, tmp_path):
    monkeypatch.setattr(pdf, "LOGO", str(tmp_path / "missing.svg"))
    monkeypatch.setattr(pymupdf.Document, "subset_fonts", Mock(side_effect=RuntimeError("unsupported")))
    kpi = {"docs": 0, "pages": 0, "density": None, "precision": None, "verify_rate": None}
    empty = {key: [] for key in ("top_rules", "by_department", "by_author", "density", "preflight", "recommendations")}
    monkeypatch.setattr(analytics, "analytics", lambda q: dict(empty, filters={}, kpi=kpi, goals={}))
    compare = {"docs": {"delta": -1, "pct": -100, "verdict": "worse"},
               "pages": {"delta": 0, "pct": 0, "verdict": "same"}}
    monkeypatch.setattr(analytics, "trends", lambda q: {"compare": compare, "labels": [], "series": {"density": []}})
    with pdf_lock(None):
        data = pdf.build({})
        with pymupdf.open("pdf", data) as doc:
            text = doc[0].get_text()
    assert "Качество документации" in text and "хуже" in text and "100 %" in text
    assert "По отделам" not in text and "Интерактивная аналитика" not in text


@pytest.mark.parametrize("month,period,expected", [
    (True, "2024-03", {"from": "2024-02-01", "to": "2024-02-29"}),
    (False, "2024-09", {"from": "2024-02-23", "to": "2024-02-29"}),
])
def test_management_report_calendar_and_attachment(month, period, expected, monkeypatch):
    class LeapDay(dt.date):
        @classmethod
        def today(cls):
            return cls(2024, 3, 1)

    monkeypatch.setattr(pdf, "dt", SimpleNamespace(date=LeapDay, timedelta=dt.timedelta))
    options = {"mgmt_report_enabled": True, "mgmt_report_period": "month" if month else "week",
               "mgmt_report_to": "first@example.org; second@example.org"}
    now = dt.datetime(2024, 3, 1, 8)
    assert pdf.due(options, now, None) == period
    assert pdf.due(options, now, period) is None and pdf.due(options, now.replace(hour=7), None) is None
    monkeypatch.setattr(pdf, "build", Mock(return_value=b"%PDF"))
    monkeypatch.setattr(notify, "send_email", Mock(return_value="ok"))
    assert pdf.send(options) == "ok"
    pdf.build.assert_called_once_with({"period": "custom", **expected})
    mail = notify.send_email.call_args
    assert mail.args[4] == ["first@example.org", "second@example.org"]
    assert mail.kwargs["attachments"] == [(pdf.filename(), b"%PDF", "application", "pdf")]


@pytest.mark.parametrize("mode", ["success", "offline", "bad_settings"])
def test_report_schedule_limits_failures(monkeypatch, tmp_path, mode, caplog):
    st = {"mgmt_report_enabled": True, "mgmt_report_hour": 0}
    monkeypatch.setattr(core, "DATA", str(tmp_path))
    monkeypatch.setattr(core, "load_settings", Mock(return_value=st,
                                                   side_effect=ValueError("broken") if mode == "bad_settings" else None))
    monkeypatch.setattr(pdf, "send", Mock(side_effect=["offline", "ok"] if mode == "success" else OSError("lost")))
    waits = []

    def pause(delay):
        waits.append(delay)
        if waits.count(900) == 9:
            raise SystemExit

    monkeypatch.setattr(pdf, "time", SimpleNamespace(sleep=pause))
    with pytest.raises(SystemExit):
        pdf.loop()
    assert pdf.send.call_count == {"success": 2, "offline": 6, "bad_settings": 0}[mode]
    assert (tmp_path / ".mgmt_report_sent").exists() == (mode == "success")
    if mode == "offline":
        assert waits.count(2700) == 6 and "lost" in caplog.text
    if mode == "bad_settings":
        assert "broken" in caplog.text
