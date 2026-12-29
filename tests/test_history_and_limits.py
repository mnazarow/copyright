"""Обучение на решениях из разных документов и предельные размеры макетов."""
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
import test_storage_regressions as fixtures

from app import analytics
from app.pipeline import common

storage = fixtures.storage


@pytest.fixture
def reviews(storage, monkeypatch):
    docs = []
    monkeypatch.setattr(analytics, "_learn_cache", {})
    monkeypatch.setattr(analytics, "DECISION_EPOCH", [0])
    monkeypatch.setattr(analytics, "all_stats", lambda: docs)

    def add(jid, value, status="rejected", auto="", rule="unit"):
        finding = {"rule": rule, "bad": value, "status": status, "auto": auto}
        docs.append({"id": jid, "findings": [finding, dict(finding)]})
        analytics.decisions_changed()

    return add


def test_rejections_need_distinct_manual_decisions(reviews):
    reviews(1, "Ёмкость 5л")
    reviews(2, "емкость 5л", auto="learned")
    reviews(3, "емкость 5л", status="new")
    reviews(4, "емкость 5л", rule="other")
    reviews(5, "")
    reviews(6, "")
    assert analytics.learned_rejections(2) == {}
    reviews(7, "Емкость\xa05л")
    key = analytics.learn_key("unit", "Ёмкость 5л")
    assert analytics.learned_rejections(2) == {key: 2}
    assert analytics.learned_rejections(2, exclude_job=7) == {}
    assert analytics.learned_rejections(2, exclude_job=2) == {key: 2}
    reviews(8, "емкость 5л", status="accepted")
    assert analytics.learned_rejections(2) == {}


@pytest.mark.parametrize("size", [79, 80, 81, 500])
def test_matching_history_uses_same_fragment_as_statistics(size):
    fragment = "ф" * size
    finding = {"rule": "unit", "bad": fragment, "page": 1}
    stored, = analytics._stats_from_state({"findings": [finding]})["findings"]
    assert len(stored["bad"]) == min(size, 80)
    assert analytics.learn_key("unit", fragment) == analytics.learn_key(stored["rule"], stored["bad"])


@pytest.mark.parametrize("width,height,dpi", [(0, 842, 300), (595, 842, 150), (14400, 14400, 300),
                                               (14400, 340, 1200), (432000, 432000, 72)])
def test_raster_size_budget(width, height, dpi):
    page = SimpleNamespace(rect=SimpleNamespace(width=width, height=height))
    actual = common.safe_dpi(page, dpi)
    assert 0 < actual <= dpi
    assert width * height * actual ** 2 <= common.MAX_PIXELS * 72 ** 2


def test_unrenderable_page_reports_problem():
    page = SimpleNamespace(rect=SimpleNamespace(width=432001, height=432001))
    with pytest.raises(ValueError, match="слишком велика"):
        common.safe_dpi(page, 300)


def test_reentrant_pdf_lock_after_timeout(monkeypatch):
    lock = type(common.PDF_LOCK)()
    monkeypatch.setattr(common, "PDF_LOCK", lock)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with common.pdf_lock(), common.pdf_lock():
            assert pool.submit(lock.acquire, False).result(timeout=2) is False
            assert pool.submit(lock.acquire, True, 0.01).result(timeout=2) is False
            with pytest.raises(RuntimeError):
                pool.submit(lock.release).result(timeout=2)
        assert pool.submit(lock.acquire, True, 0.5).result(timeout=2) is True
        pool.submit(lock.release).result(timeout=2)
