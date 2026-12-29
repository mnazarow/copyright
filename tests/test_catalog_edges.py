"""Публикация справочника, параметры в таблицах, подписи и сравнение фотографий."""
import io
import json
import random
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import openpyxl
import pymupdf
import pytest
from conftest import FONT

from app.pipeline import images, products

CATALOG = ("Артикул;Высота, мм;Ширина, мм;Напор, м\nAB-123;200;300;3\n"
           "AB-320;250;400;5\nAB-899;400;500;8\n").encode()


@pytest.fixture
def database(tmp_path, monkeypatch):
    monkeypatch.setenv("KORREKTOR_DATA", str(tmp_path))
    monkeypatch.setattr(products, "_summary", {"key": None, "value": None})
    path = Path(products.PATH())
    assert products.summary(path) is None
    products.save(CATALOG, "data.csv", path)
    return path


def test_catalog_replacement_and_summary(database, monkeypatch):
    info = products.summary(database)
    assert info["items"] == 3 and info["units"]["Ширина"] == "мм"
    assert products.summary(database) == info
    original = database.read_bytes()
    with monkeypatch.context() as m:
        m.setattr(products.os, "replace", Mock(side_effect=OSError("запись прервана")))
        with pytest.raises(OSError):
            products.save(CATALOG, "copy.csv", database)
    assert not list(database.parent.glob("*.tmp")) and database.read_bytes() == original
    products.save("\n\nАртикул;Напор, м\nАВ-001;2,5".encode("cp1251"), "1С.csv", database)
    assert products.summary(database)["items"] == 1
    assert products.load(database)["items"]["AB-001"]["params"]["Напор"]["value"] == 2.5
    database.write_bytes(b"{")
    assert products.summary(database) is None and products.load(database) is None


@pytest.mark.parametrize("data", [b"", b"SKU", b"SKU;label\n;unknown", b"\x98", b"SKU;label\n" + b"z" * 61])
def test_invalid_catalog_keeps_live_database(database, data):
    previous = database.read_bytes()
    with pytest.raises(ValueError):
        products.save(data, "bad.csv", database)
    assert database.read_bytes() == previous


@pytest.mark.parametrize("fmt", ["csv", "xlsx"])
def test_row_cap_excludes_header(monkeypatch, fmt):
    monkeypatch.setattr(products, "MAX_ROWS", 2)

    def content(n):
        rows = [["SKU"], *[[f"AB-{i}"] for i in range(n)]]
        if fmt == "csv":
            return "\n".join(r[0] for r in rows).encode()
        book = openpyxl.Workbook()
        for r in rows:
            book.active.append(r)
        data = io.BytesIO()
        book.save(data)
        book.close()
        return data.getvalue()

    assert len(products.parse(content(2), "file." + fmt)["items"]) == 2
    with pytest.raises(ValueError, match="больше"):
        products.parse(content(3), "file." + fmt)


def _dump(text, pages=(1,)):
    return {"lines": [{"pdf_page": pg, "lines": [{"text": s, "y": 70 + i} for i, s in enumerate(text)]}
                      for pg in pages]}


@pytest.mark.parametrize("text,expected", [
    ("Высота 300 мм, ширина 200 мм", [("Высота", "300"), ("Ширина", "200")]),
    ("Высота 200 мм, ширина 500 мм", [("Ширина", "500")]),
    ("Ширина 300 мм, высота 200 мм", []),
    ("Размер 300 мм", []),
    ("Высота 205 мм", [("Высота", "205")]),
])
def test_same_unit_uses_value_next_to_parameter(text, expected):
    result = products.check(_dump(["AB-123", text], (1, 4)), products.parse(CATALOG), {})
    assert len(result["issues"]) == len(expected)
    for issue, (name, value) in zip(result["issues"], expected):
        assert issue["pages"] == [1, 4] and issue["title"].endswith(name)
        assert f"в документе {value} мм," in issue["detail"]


@pytest.mark.parametrize("value,tolerance,ok", [
    ("3,015", 0.5, True), ("2,985", 0.5, True), ("3,0151", 0.5, False),
    ("3,001", 0, False), ("3,000", 0, True), ("3,02", 1, True),
])
def test_tolerance_boundary_identical_in_text_and_pdf_tables(tmp_path, value, tolerance, ok):
    cfg = {"products_tolerance": tolerance}
    ref = products.parse(CATALOG)
    result = products.check(_dump(["AB-123", value + " м"]), ref, cfg)
    assert result["ok"] is ok
    path = tmp_path / "table.pdf"
    with pymupdf.open() as pdf:
        p = pdf.new_page()
        for x, y, text in [(40, 80, "Модель"), (180, 80, "Напор, м"), (40, 102, "AB-123"), (190, 102, value),
                           (40, 200, "AB-123"), (190, 200, "100")]:
            p.insert_text((x, y), text, fontfile=FONT, fontname="dv", fontsize=10)
        pdf.save(path)
    issues = products.check_tables(path, ref, cfg)
    assert len(issues) == int(not ok)


def test_typos_unknown_models_and_partial_tables(tmp_path):
    ref = products.parse(CATALOG)
    data = _dump(["AB-124 AB-124 AB-999999 AB-123 AB-320 999 м"])
    result = products.check(data, ref, {}, tmp_path / "absent.pdf")
    assert result["found"] == 2
    assert [(it["kind"], it["suggest"]) for it in result["issues"]] == [("typo", "AB-123"), ("unknown", "")]
    assert products.check(_dump(["AB-999999"]), ref, {"products_unknown": False})["ok"]
    assert products.check(data, {}, {}) is None
    assert products.check_tables("missing.pdf", {}, {}) == []
    assert products._lev("abcd", "a", 1) > 1
    assert products._lev("AB-123", "AB-124", 1) == 1
    assert products._param_cols([(10, 18, "кВт")], ["Мощность"], {"Мощность": "кВт"}) == {"Мощность": 14}


def _publish(monkeypatch, content, *, status=200, limit=4096, url="https://catalog.invalid/export"):
    @contextmanager
    def stream(method, endpoint, **kwargs):
        assert method == "GET" and endpoint == url
        assert kwargs["headers"]["Authorization"] == "Bearer example"
        yield SimpleNamespace(status_code=status, headers={}, iter_bytes=lambda: iter([content[:4], content[4:]]))

    monkeypatch.setattr(httpx, "stream", stream)
    return products.sync({"products_sync_url": url, "products_sync_auth": " Bearer example "}, max_bytes=limit)


@pytest.mark.parametrize("failure", ["oversize", "timeout", "empty", "503", "scheme", "html"])
def test_failed_sync_is_atomic_and_records_reason(database, monkeypatch, failure):
    original = database.read_bytes()
    kwargs = {}
    payload = CATALOG
    if failure == "oversize":
        kwargs["limit"] = 8
    elif failure == "timeout":
        monkeypatch.setattr(products, "time", SimpleNamespace(time=iter([10, 11, 800]).__next__))
    elif failure == "503":
        kwargs["status"] = 503
    elif failure == "scheme":
        kwargs["url"] = "file:///draft.csv"
    elif failure == "empty":
        payload = b""
    else:
        payload = b"<!doctype html>\n<html>\n<title>Access denied</title>\n</html>"
    result = _publish(monkeypatch, payload, **kwargs)
    assert not result["ok"] and result["error"]
    assert database.read_bytes() == original and products.sync_status() == result
    assert "Bearer" not in json.dumps(result)


def test_sync_detects_xlsx_without_extension(database, monkeypatch):
    book = openpyxl.Workbook()
    book.active.append(["Артикул", "Напор [м]"])
    book.active.append(["AB-543", 2.7])
    data = io.BytesIO()
    book.save(data)
    book.close()
    result = _publish(monkeypatch, data.getvalue(), limit=65536)
    assert result["ok"] and result["file"] == "export.xlsx"
    assert products.load(database)["items"]["AB-543"]["params"]["Напор"]["value"] == 2.7


def test_sync_loop_skips_restore_then_tries_only_once(monkeypatch):
    from app import core

    stop = iter([True, False, False])
    monkeypatch.setattr(core, "PAUSED", SimpleNamespace(is_set=lambda: next(stop)))
    sync = Mock(return_value={"ok": False, "error": "offline"})
    monkeypatch.setattr(products, "sync", sync)
    monkeypatch.setattr(products, "sync_status", dict)
    waits = []

    def sleep(seconds):
        waits.append(seconds)
        if len(waits) == 3:
            raise StopIteration

    monkeypatch.setattr(products, "time", SimpleNamespace(sleep=sleep))
    log = Mock()
    with pytest.raises(StopIteration):
        products.sync_loop(lambda: {"products_sync_hour": 0, "products_sync_url": "mock"}, log)
    assert waits == [60, 900, 900] and sync.call_count == log.warning.call_count == 1


def _catalog_pdf(tmp_path, labels):
    rng = random.Random(42)
    image = pymupdf.Pixmap(pymupdf.csGRAY, 64, 64, bytes(rng.randrange(256) for _ in range(4096)), False)
    path = tmp_path / "photos.pdf"
    with pymupdf.open() as pdf:
        for label, rotation in labels:
            p = pdf.new_page(width=300, height=520)
            p.insert_text((50, 320), label)
            p.insert_image((50, 330, 160, 440), stream=image.tobytes("png"))
            p.insert_image((50, 60, 65, 75), stream=image.tobytes("png"))
            p.set_rotation(rotation)
        pdf.save(path)
    return path


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_repeated_product_photo_independent_of_rotation(tmp_path, rotation):
    path = _catalog_pdf(tmp_path, [("AB-123", 0), ("AB-320", rotation)])
    result = images.check(path, {"images_hash_distance": 0}, ["AB-123", "AB-320"])
    assert result["images"] == 2 and not result["ok"]
    duplicate, = result["duplicates"]
    assert duplicate["kind"] == "same"
    assert [p["label"] for p in duplicate["places"]] == ["AB-123", "AB-320"]


def test_article_labels_use_catalog_not_random_nearby_numbers(tmp_path):
    path = _catalog_pdf(tmp_path, [("ab-123", 0), ("ab-320", 0)])
    assert images.check(path, {"images_duplicates": False}) is None
    assert images.check(path, {})["ok"]
    assert images.check(path, {}, ["AB-123"])["ok"]
    assert not images.check(path, {}, ["AB-123", "AB-320"])["ok"]
    assert images.check(path, {"images_max_repeats": 1}, ["AB-123", "AB-320"])["ok"]
    lines = [((60, 30, 100, 40), "AB-123"), ((60, 88, 100, 95), "caption"),
             ((60, 90, 100, 99), "125"), ((300, 85, 390, 90), "AB-320"), ((60, 450, 100, 490), "AB-320")]
    assert images._label(lines, pymupdf.Rect(50, 100, 150, 200), {"AB-123", "AB-320"}) == "AB-123"


def test_incomplete_row_and_spaced_groups():
    ref = products.parse("Артикул;Масса (кг);Напор, м\nCE-321;12 500;н/д".encode())
    result = products.check(_dump(["CE-321 12 500 кг 10 м"]), ref, {})
    assert result["ok"] and result["found"] == 1
    assert products._join_groups([(0, 10, "12"), (12, 28, "500"), (40, 65, "700")]) == [
        (0, 28, "12 500"), (40, 65, "700")]
    assert not products._param_cols([(15, 30, "кг")], [" "], {})


def test_param_issues_are_deduplicated_and_bounded():
    rows = [{"y": i * 10, "text": f"AB-123 Напор {100 + i} м"} for i in range(510)]
    rows.insert(0, dict(rows[0], y=-10))
    result = products.check({"lines": [{"page": 1, "lines": rows}]}, products.parse(CATALOG), {})
    assert 0 < len(result["issues"]) <= 500
    assert result["issues"][0]["pages"] == [1]
    assert len({i["detail"] for i in result["issues"]}) == len(result["issues"])


def test_anonymous_html_response_and_unwritable_status(database, monkeypatch):
    assert products.sync_status() == {}
    original = database.read_bytes()

    @contextmanager
    def reply(method, url, **kwargs):
        assert "Authorization" not in kwargs["headers"]
        yield SimpleNamespace(status_code=200, headers={"content-type": "text/html; charset=UTF-8"},
                              iter_bytes=lambda: iter([b"Login\nPassword"]))

    monkeypatch.setattr(httpx, "stream", reply)
    monkeypatch.setattr(products, "_write_json", Mock(side_effect=OSError("нет места")))
    result = products.sync({"products_sync_url": "https://catalog.invalid/items.csv"})
    assert not result["ok"] and "HTML" in result["error"] and database.read_bytes() == original


def test_connection_failure_then_csv_retry(database, monkeypatch):
    path = "https://catalog.invalid/current.csv"
    monkeypatch.setattr(httpx, "stream", Mock(side_effect=httpx.ConnectTimeout("offline")))
    failure = products.sync({"products_sync_url": path})
    assert not failure["ok"] and "offline" in failure["error"]
    result = _publish(monkeypatch, CATALOG, url=path)
    assert result["ok"] and result["file"] == "current.csv" and result == products.sync_status()


def test_sync_loop_recovers_after_settings_error(monkeypatch):
    from app import core

    monkeypatch.setattr(core, "PAUSED", SimpleNamespace(is_set=lambda: False))
    monkeypatch.setattr(products, "time", SimpleNamespace(sleep=Mock(side_effect=[None, StopIteration])))
    monkeypatch.setattr(products, "sync_status", dict)
    sync = Mock(return_value={"ok": True})
    monkeypatch.setattr(products, "sync", sync)
    load = Mock(side_effect=[ValueError, {"products_sync_hour": 0, "products_sync_url": "mock"}])
    log = Mock()
    with pytest.raises(StopIteration):
        products.sync_loop(load, log)
    assert log.exception.call_count == sync.call_count == 1 and not log.warning.called


def test_unreadable_images_do_not_hide_valid_ones(tmp_path, monkeypatch):
    path = _catalog_pdf(tmp_path, [("AB-123", 0), ("AB-234", 0), ("AB-345", 0)])
    original = pymupdf.Page.get_image_info

    def info(page):
        if page.number == 0:
            raise RuntimeError("Ошибка чтения")
        return original(page)

    monkeypatch.setattr(pymupdf.Page, "get_image_info", info)
    monkeypatch.setattr(images, "_dhash", Mock(side_effect=[RuntimeError("Ошибка растеризации"), 1]))
    assert images.check(path, {}) == {"ok": True, "images": 1, "duplicates": []}


def test_uniform_images_and_backgrounds_are_excluded(tmp_path):
    path = tmp_path / "solid.pdf"
    pix = pymupdf.Pixmap(pymupdf.csGRAY, 64, 64, bytes([110]) * 4096, False)
    with pymupdf.open() as pdf:
        p = pdf.new_page(width=300, height=300)
        p.insert_image(p.rect, stream=pix.tobytes("png"))
        p.insert_image((30, 40, 180, 190), stream=pix.tobytes("png"))
        pdf.save(path)
    assert images.check(path, {}) == {"images": 0, "duplicates": [], "ok": True}


def test_similarity_threshold_and_non_consecutive_occurrences(tmp_path, monkeypatch):
    path = _catalog_pdf(tmp_path, [("AB-123", 0), ("AB-320", 0), ("AB-899", 0)])
    monkeypatch.setattr(images, "_dhash", Mock(side_effect=[0, 255, 3, 0, 255, 3]))
    assert images.check(path, {"images_hash_distance": 1})["ok"]
    pair, = images.check(path, {"images_hash_distance": 2})["duplicates"]
    assert pair["kind"] == "similar" and [p["page"] for p in pair["places"]] == [1, 3]
    memo = {}
    assert images._has_article("AB-123", {"AB-123"}, memo)
    assert images._has_article("AB-123", {"AB-123"}, memo)


def test_dense_table_limits_number_of_pages_to_process(tmp_path, monkeypatch):
    path = tmp_path / "dense.pdf"
    with pymupdf.open() as pdf:
        pdf.new_page()
        pdf.new_page()
        pdf.save(path)
    header = [(30, 80, "Модель"), (180, 220, "Напор")]
    rows = [(30 + i * 6, [(30, 80, "AB-123"), (190, 210, "90")]) for i in range(300)]
    read = Mock(return_value=[(20, header), *rows])
    monkeypatch.setattr(products, "_page_rows", read)
    issues = products.check_tables(path, products.parse(CATALOG), {})
    assert len(issues) == 300 and read.call_count == 1


def test_many_repeated_icons_never_reported_as_product_photos(tmp_path, monkeypatch):
    path = _catalog_pdf(tmp_path, [("AB-123", 0), ("AB-320", 0)])
    infos = Mock(return_value=[{"bbox": (50, 330, 160, 440)}] * 3001)
    monkeypatch.setattr(pymupdf.Page, "get_image_info", infos)
    monkeypatch.setattr(images, "_dhash", lambda *args: 5)
    result = images.check(path, {})
    assert infos.call_count == 1 and result["images"] == 3001 and result["ok"]
