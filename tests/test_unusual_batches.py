"""Сводка пакета, постраничное сравнение и авторские замечания на настоящих временных заданиях."""
import hashlib
import json
from pathlib import Path

import pytest
import test_storage_regressions as fixtures
from conftest import make_pdf
from test_pipeline_regressions import _rules

from app import batch, core, reports
from app.pipeline import run
from app.pipeline.common import AUTHOR

storage = fixtures.storage
BID = "набор-1"
PHONE = "+7 (495) 111-22-33"


def _page(*lines, head=(), foot=()):
    return {"lines": [{"text": t} for t in lines], "head": list(head), "foot": list(foot)}


def _job(name, *pages, status="done"):
    jid = fixtures.job(BID)
    core.update_job(jid, name=name, status=status, pages=len(pages))
    if pages:
        dump = {"lines": [dict(p, pdf_page=n) for n, p in enumerate(pages, 1)]}
        core.write_json_atomic(Path(core.job_dir(jid)) / "dump.json", dump)
    return core.get_job(jid)


@pytest.mark.parametrize("threshold,expected", [(49, True), (50, True), (51, False), (100, False)])
def test_versions_and_threshold(storage, threshold, expected):
    same = _page("Основные характеристики")
    jobs = [_job("База", same, _page("--10 °С")), _job("Вариант", same, _page("++25 °С")),
            _job("Другая длина", same), _job("Сбой", same, same, status="failed"), _job("Нет текста")]
    result = batch.analyze(jobs, {"batch_similarity": threshold})
    assert bool(result["groups"]) == expected
    if expected:
        group, = result["groups"]
        assert group["base_name"] == "База"
        other, = group["others"]
        assert other["name"] == "Вариант"
        assert other["pages"] == [{"page": 2, "diff": ["---10 °С", "+++25 °С"]}]


def test_similarity_exact_integer_boundary(storage):
    same = [_page("Общая")] * 14
    a = _job("А", *same, *[_page("Проект")] * 86)
    b = _job("Б", *same, *[_page("Выпуск")] * 86)
    assert len(batch.analyze([a, b], {"batch_similarity": 14})["groups"]) == 1
    assert not batch.analyze([a, b], {"batch_similarity": 15})["groups"]


def test_blank_scans_do_not_prove_similarity(storage):
    jobs = [_job("Фото", _page(), _page("Описание насоса")),
            _job("Схема", _page(), _page("Ремонт котла")), _job("Скан", _page(), _page())]
    assert not batch.analyze(jobs, {})["groups"]


def test_version_groups_do_not_duplicate_documents_and_limit_diff(storage):
    left = _page(*(str(i) for i in range(74)))
    right = _page("Вторая версия")
    docs = [_job("А", _page("Серия"), left), _job("Б", _page("Серия"), right),
            _job("В", _page("Другая серия"), right)]
    result = batch.analyze(docs, {})
    first, = result["groups"]
    other, = first["others"]
    assert other["name"] == "Б" and len(other["pages"][0]["diff"]) == 40
    assert batch.analyze(docs, {"batch_compare": False, "batch_requisites": False}) == {
        "groups": [], "requisites": []}


def test_headers_footers_and_legacy_pages(storage):
    a = _job("А", _page("Общее"), {"lines": [{"text": "Текст"}]})
    b = _job("Б", _page("Общее"), _page("Текст", head=["Оглавление"], foot=["Второе издание"]))
    group, = batch.analyze([a, b], {})["groups"]
    assert group["others"][0]["pages"] == [{"page": 2, "diff": ["+Оглавление", "+Второе издание"]}]


def test_addresses_match_by_phone_and_keep_all_supporting_documents(storage):
    docs = [_job("А", _page("ул. Лесная, д. 1", PHONE)),
            _job("Б", _page("ул. Лесная, д. 1", "+7 495 111 22 33")),
            _job("В", _page("Введение"), _page("ул. Лесная, д. 2", PHONE)),
            _job("Г", _page("ул. Лесная, д. 3", "+7 495 999 00 11"))]
    item, = batch.analyze(docs, {"batch_compare": False})["requisites"]
    assert item == {"job": docs[2]["id"], "name": "В", "page": 2, "key": "+74951112233",
                    "address": "ул. Лесная, д. 2", "others": ["ул. Лесная, д. 1"], "docs": ["А", "Б"]}
    assert not batch.analyze(docs, {"batch_requisites": False})["requisites"]


@pytest.mark.parametrize("a,b", [
    ("office-info@a.test", "sales-info@a.test"), ("a@ex-ample.test", "a@example.test"),
    ("office+kazan@a.test", "sales+kazan@a.test"), ("a@ex-ample.test", "a@ex-ample.test"),
])
def test_email_punctuation_is_part_of_the_contact(storage, a, b):
    left = _job("Левый", _page("ул. Лесная, д. 1", a.upper()))
    right = _job("Правый", _page("ул. Лесная, д. 2", b))
    rows = batch.analyze([left, right], {})["requisites"]
    assert [r["key"] for r in rows] == ([a, a] if a == b else [])


def test_address_only_compared_across_documents(storage):
    left = _job("А", _page("ул. Академика, д. 2", PHONE, "ул. Озерная, д. 17", PHONE))
    right = _job("Б", _page("ул. Чижова, д. 7", "test@test.ru", PHONE))
    assert not batch.analyze([left, right], {})["requisites"]


@pytest.mark.parametrize("bad", ["", "../test", "Пакет/1", "пакет.json"])
def test_invalid_batch_never_reads_or_writes(storage, bad):
    assert batch.load(bad) is None
    batch.invalidate(bad)
    assert not list(Path(core.BATCHES).iterdir())


@pytest.mark.parametrize("damage", [b"{", b"null", b"[]", b'{"members":[]}'])
def test_summary_recomputed_if_cache_is_invalid(storage, damage):
    _job("Первый", _page("Одна строка"))
    _job("Другой", _page("Одна строка"))
    path = Path(core.BATCHES) / f"{BID}.json"
    path.write_bytes(damage)
    result = batch.load(BID)
    assert len(result["groups"]) == 1 and result == json.loads(path.read_bytes())
    assert batch.load(BID) == result
    batch.invalidate(BID)
    assert not path.exists()


@pytest.mark.parametrize("when", ["reading", "writing"])
def test_changed_batch_not_published(storage, monkeypatch, when):
    first = _job("Основной", _page("Модель"))
    second = _job("Второй", _page("Модель"), status="running")
    assert batch.load(BID) is None
    core.update_job(second["id"], status="done")
    obj, method = (batch, "analyze") if when == "reading" else (core, "write_json_atomic")
    old = getattr(obj, method)

    def change(*args, **kwargs):
        res = old(*args, **kwargs)
        core.update_job(first["id"], generation=1)
        return res

    monkeypatch.setattr(obj, method, change)
    assert batch.load(BID) is None
    assert not Path(core.BATCHES, f"{BID}.json").exists()


def _real_job(name, address):
    path = Path(core.DATA) / "input.pdf"
    source = Path(make_pdf(str(path), pages=1, lines=[address, PHONE, "info@test.ru"])).read_bytes()
    checksum = hashlib.sha256(source).hexdigest()
    jid = core.create_job(BID, name, name + ".pdf", len(source), {}, source_name="source.pdf", source_sha256=checksum)
    folder = Path(core.job_dir(jid))
    folder.mkdir()
    (folder / "source.pdf").write_bytes(source)
    st = _rules(_source_name="source.pdf", _source_sha256=checksum, check_requisites=False)
    state = run.process(str(folder), name, st, lambda *_: None, lambda *_: None, job_id=jid)
    assert state["verify"]["ok"]
    core.update_job(jid, status="done", verify_ok=1, pages=1)
    return jid


def test_finish_rebuilds_once_and_preserves_locked_document(storage):
    first = _real_job("Москва", "ул. Лесная, д. 1")
    second = _real_job("Регионы", "ул. Лесная, д. 2")
    source = core.load_state(second)
    digest = reports.fingerprint(core.get_job(second), source)
    core.update_job(second, wf_state="signed", wf_digest=digest)
    batch.maybe_finish(BID)
    result = batch.load(BID)
    assert len(result["requisites"]) == 2
    state = reports.current(core.get_job(first))
    issue, = [f for f in state["findings"] if f["rule"] == "batch"]
    assert issue["src"] == "ул. Лесная, д. 1" and issue["type"] == AUTHOR
    assert "Регионы" in issue["note"] and "ул. Лесная, д. 2" in issue["note"]
    assert state["verify"]["ok"] and core.get_job(first)["revision"] == 1
    batch.maybe_finish(BID)
    assert core.get_job(first)["revision"] == 1 and core.load_state(first) == state
    assert reports.current(core.get_job(second)) == source


@pytest.mark.parametrize("damage", [b"{", b'{"lines":true}', b'{"lines":[{}]}'])
def test_broken_dump_has_no_summary_then_can_be_retried(storage, damage):
    job = _job("База", _page("Насос"))
    _job("Вариант", _page("Насос"))
    path = Path(core.job_dir(job["id"])) / "dump.json"
    original = path.read_bytes()
    path.write_bytes(damage)
    batch.invalidate(BID)
    batch.maybe_finish(BID)
    assert batch.load(BID) is None
    path.write_bytes(original)
    assert len(batch.load(BID)["groups"]) == 1


@pytest.mark.parametrize("change", ["restart", "missing_state", "corrupt_state"])
def test_no_edits_on_unavailable_job_or_changed_members(storage, monkeypatch, change):
    jobs = [_job(str(i), _page(f"ул. Лесная, д. {i}", f"{PHONE} mail@test.ru")) for i in (1, 2)]
    first, second = [j["id"] for j in jobs]
    core.update_job(second, wf_state="approved")
    if change == "restart":
        calculate = batch._calculate

        def restarted(*args):
            summary = calculate(*args)
            core.update_job(second, generation=1)
            return summary

        monkeypatch.setattr(batch, "_calculate", restarted)
    elif change == "missing_state":
        Path(core.job_dir(first), "state.json").unlink()
    else:
        core.save_state(first, {"findings": None})
    before = [core.load_state(j) for j in (first, second)]
    batch.maybe_finish(BID)
    assert before == [core.load_state(j) for j in (first, second)]
    assert all(core.get_job(j)["revision"] == 0 for j in (first, second))
