"""Частично доступные отчеты, счётчики, фильтры и экстремальные периоды."""
import collections
import datetime as dt
import math
from pathlib import Path
from unittest.mock import Mock

import pytest
import test_storage_regressions as fixtures
from test_storage_regressions import job

from app import analytics as a
from app import core

storage = fixtures.storage


@pytest.fixture(autouse=True)
def isolated_stats(monkeypatch):
    monkeypatch.setattr(a, "_stats_mem", collections.OrderedDict())
    monkeypatch.setattr(a, "_stats_mem_size", [0])
    monkeypatch.delenv("KORREKTOR_PARENT_PID", raising=False)


def test_cache_excludes_workers_and_evicts_lru(monkeypatch):
    monkeypatch.setattr(a, "STATS_MEM_MAX", 2)
    state = {"findings": [1, 2]}
    with monkeypatch.context() as context:
        context.setenv("KORREKTOR_PARENT_PID", "9")
        a._cache_put(9, "worker", state)
        assert not a._stats_mem
    a._cache_put(1, "first", state)
    a._cache_put(2, "second", state)
    assert list(a._stats_mem) == [2] and a._stats_mem_size == [2]
    a._cache_drop(1)
    assert a._stats_mem_size == [2]


def test_corrupt_sidecars_and_read_only_directory(storage, monkeypatch):
    jid = job()
    row = dict(core.get_job(jid), finished="bad")
    folder = Path(core.job_dir(jid))
    for name in ["stats.json", "timing.json"]:
        (folder / name).write_text("{")
    monkeypatch.setattr(core, "write_json_atomic", Mock(side_effect=PermissionError))
    result = a.job_stats(row)
    assert result["duration"] is None and result["stages"] == [] and result["id"] == jid


@pytest.mark.parametrize("data", [None, "{", "[]", '{"findings":[null]}'])
def test_missing_or_damaged_job_does_not_break_dashboard(storage, data):
    jid = job()
    path = Path(core.job_dir(jid), "state.json")
    if data is None:
        path.unlink()
    else:
        path.write_text(data)
    assert a.job_stats(core.get_job(jid)) is None
    assert not a.all_stats()


def test_bad_timing_rows_do_not_crash_dashboard(storage):
    jid = job()
    path = Path(core.job_dir(jid), "timing.json")
    core.write_json_atomic(path, [None, {"step": "Вход", "sec": "нет"}, {"step": "Текст", "sec": 5}])
    assert a.analytics({})["stages"] == [{"label": "Текст", "n": 5, "docs": 1}]


def test_type_goals_and_period_filters():
    assert a.type_goals({"goal_density_by_type": "без числа\nА: ошибка\nБ: 1,5"}) == {"б": 1.5}
    assert a.parse_filters({"period": "неделя"})["from"] is None
    assert a.nan_safe({"values": [math.nan, math.inf, -math.inf, 0.0]}) == {"values": [None, None, None, 0.0]}
    assert a._d("9999-01-01") is None
    assert not a._in_range("invalid", None, None)
    doc = {"created": "2024-03-03", "owner": "alice", "name": "Тест", "family": "тест", "batch": ""}
    for query in ({"q": "буклет"}, {"family": "другой"}, {"owner": "bob"}):
        assert not a.filter_docs([doc], a.parse_filters(query))
    assert a.filter_docs([doc], a.parse_filters({"owner": "alice"})) == [doc]


def test_analytics_recommendations_and_explorer(storage):
    core.update_settings(lambda s: s.update(hunspell_enabled=True, whitelist="", glossary=""))
    for index in range(3):
        jid = job()
        items = [
            {"rule": "spell", "type": "Орфография", "bad": "Автосборка", "status": "rejected"}
            for _ in range(4)
        ]
        items.extend([{"rule": "batch", "bad": "пропуск"}, {"rule": "spell", "bad": "Новинка"},
                      {"rule": "lt", "bad": "Предлогг", "good": "Предлог", "type": "Орфография"}])
        core.save_state(jid, {"findings": [dict(row, id=i) for i, row in enumerate(items, 1)]})
    data = a.analytics({})
    assert data["unknown"][0]["word"] == "Автосборка" and data["unknown"][0]["rejected"] == 12
    assert all(x["bad"] != "пропуск" for x in data["recurring"])
    actions = {item["action"]["type"]: item["action"] for item in data["recommendations"]}
    assert actions["setting"]["key"] == "hunspell_enabled"
    assert actions["whitelist"]["words"] == ["Автосборка"]
    assert actions["glossary"]["good"] == "Предлог"
    assert a.explore({"rule": "spell", "bad": "Новинка", "text": "нет"})["total"] == 0
    assert a.explore({"rule": "spell", "bad": "Новинка", "text": "нов"})["total"] == 3


def test_critical_goals_and_small_review_sample():
    d = {
        "kpi": {"precision": 25, "accepted": 5, "rejected": 15, "findings": 200, "reviewed_share": 10,
                "density": 15, "verify_rate": 75, "author_share": 42, "ai_share": 0},
        "goals": {"density": 10, "author_share": 20, "precision": 60, "verify_rate": 99},
        "rules": [], "unknown": [], "recurring": [],
    }
    tips = a.recommendations(d, {})
    assert [tip["level"] for tip in tips] == ["critical", "critical", "warning", "warning", "info", "info"]
    assert {t["action"]["href"] for t in tips} == {
        "#c-density", "#c-unknown", "#c-ruletab", "#c-verify", "#explorer", "/settings#ai"
    }
    assert a.plural(1, "день", "дня", "дней") == "1 день"


def test_trend_window_and_invalid_time(storage):
    today = dt.date.today()
    core.update_job(job(), created=(today - dt.timedelta(days=820)).isoformat())
    core.update_job(job(), created=today.isoformat() + "Tbad-time")
    data = a.trends({"period": "all", "gran": "day"})
    assert len(data["keys"]) == 800 and data["keys"][-1] == today.isoformat()
    assert sum(data["series"]["docs"]) == 1
    assert a.linfit([None, 1, 3]) == (-1, 2)


def test_empty_future_interval(storage):
    tomorrow = (dt.date.today() + dt.timedelta(days=2)).isoformat()
    data = a.trends({"period": "custom", "from": tomorrow, "gran": "day"})
    assert data["keys"] == data["future_labels"] == data["series"]["density"] == []
